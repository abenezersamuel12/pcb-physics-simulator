"""Stateless B6 coordinator. Only the transport retains state between requests."""
from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import time
from typing import Literal

from schemas.board_ir import loads_strict_board_ir
from schemas.coupled_state import PhysicsMetric
from schemas.errors import (
    AssumptionViolation, CandidateViolation, InfraViolation,
    InfraViolationCode, SkipReason, Verdict,
)
from schemas.facts_bundle import (
    AccountingLedger, ErrorBarGatingHook, FactsBundle, InfraEventRecord, RuntimeTelemetry,
    seal_facts_bundle,
)
from schemas.interfaces import SimulationRequestConfig
from schemas.tokens import SupervisedExecutionReceipt, ThinWaistEnvelope
from supervisor.worker_pool import WorkerFailure, shared_pool, receipt_for, host_identity, render_manifest

_BUILD = ("connectivity", "insulation", "dfm", "rf_keepouts")
_DECODE = "decode:board_ir"
_OPEN = SkipReason.SKIPPED_BY_CONNECTIVITY_FAILURE
_OUTAGE = SkipReason.INFRA_OUTAGE
_INVALID = SkipReason.SCHEMA_INVALID
_BAD = InfraViolationCode.IV_ACCOUNTING
_OK, _FAIL = Verdict.VERIFIED, Verdict.FAILED


def _expected(board):
    rails = sorted("dc:" + r.rail_id for r in board.contract.dc_rails)
    if len(set(rails)) != len(rails):
        raise CandidateViolation("CV-SCHEMA", "Duplicate rail_id")
    return ["build:" + name for name in _BUILD] + rails


def _metrics(fields, states):
    metrics = []
    for rail in fields.dc_rails if fields else ():
        key = "dc:" + rail.rail_id
        state = states.get(key)
        if state not in (_OK, _FAIL) and (state != rail.skip_reason or rail.verdict == _OK):
            continue  # Never publish a rejected result as a verified measurement.
        values = [
            ("loop_resistance_ohm", rail.loop_resistance_ohm, "ohm", rail.resistance_error_bounds),
            ("voltage_drop_v", rail.voltage_drop_v, "V", rail.voltage_drop_error_bounds),
            ("copper_loss_w", rail.copper_loss_w, "W", None),
            ("max_via_current_density_a_per_mm2", rail.max_via_current_density_a_per_mm2, "A/mm²", None),
        ]
        values.extend(("sense:" + v.label, v.voltage_diff_v, "V", v.error_bounds) for v in rail.sense_voltages)
        for name, value, unit, bounds in values:
            metrics.append(PhysicsMetric(key=f"{key}:{name}", domain="dc", value=value, unit=unit,
                method="field_extractor", fidelity_mode=rail.fidelity_mode, verdict=rail.verdict,
                skip_reason=rail.skip_reason, error_bounds=bounds))
    return sorted(metrics, key=lambda m: m.key)


def _seal(receipt, board, states, *, build=None, fields=None, error=None, events=()):
    skips = {key: value for key, value in states.items() if isinstance(value, SkipReason)}
    excluded = [key for key, reason in skips.items() if reason == SkipReason.CONTRACT_EXCLUDED]
    ledger = AccountingLedger(
        expected_ids=list(states), skip_reasons=skips, contract_excluded_ids=excluded,
        held_ids=[key for key in skips if key not in excluded],
        verified_ids=[key for key, value in states.items() if value == Verdict.VERIFIED],
        failed_ids=[key for key, value in states.items() if value == Verdict.FAILED],
    )
    verdicts = [x.overall_verdict for x in (build, fields) if x is not None]
    if error or events or ledger.failed_ids or Verdict.FAILED in verdicts:
        verdict = Verdict.FAILED
    elif ledger.held_ids or excluded or any(v != Verdict.VERIFIED for v in verdicts):
        verdict = Verdict.INCONCLUSIVE
    else:
        verdict = Verdict.VERIFIED
    candidates = [v.model_dump(mode="json") for v in build.all_violations] if build else []
    if isinstance(error, CandidateViolation):
        candidates.append(error.to_dict())
    metrics = _metrics(fields, states)
    gating = ErrorBarGatingHook(all_metrics_carry_e_total=all(m.error_bounds is not None for m in metrics))
    bundle = FactsBundle(
        metrics=metrics, receipt=receipt.model_copy(update={"error_bar_gating": gating}),
        board_id=board.board_id if board else "undecoded",
        envelope=ThinWaistEnvelope(trace_id=receipt.board_ir_sha256, causal_assumptions=["H-07", "H-12"]),
        supervisor_token=SupervisedExecutionReceipt(
            network_disabled=receipt.container_digest.startswith("sha256:"),
            orphan_processes_detected=sum(e.zombies_remaining for e in events)),
        accounting=ledger, overall_verdict=verdict, build_facts=build,
        field_model=fields, candidate_violations=candidates, infra_events=list(events),
        assumption_violations=[error.to_dict()] if isinstance(error, AssumptionViolation) else [],
    )
    return seal_facts_bundle(bundle)[0]


def _event(stage, message, code=InfraViolationCode.IV_OUTAGE, clean=True, zombies=0):
    return InfraEventRecord(code=code, stage=stage, message=message,
                            worker_killed_cleanly=clean, zombies_remaining=zombies)


def _outage(raw, config, receipt, failure, stage="dc_2d"):
    event = _event(stage, str(failure), clean=failure.clean, zombies=failure.zombies)
    try:
        board, _ = loads_strict_board_ir(raw, require_canonical_bytes=config.require_canonical_bytes)
        states = dict.fromkeys(_expected(board), _OUTAGE)
    except (CandidateViolation, AssumptionViolation, RecursionError, ValueError) as exc:
        if isinstance(exc, (RecursionError, ValueError)):
            exc = CandidateViolation("CV-SCHEMA", "Invalid or excessively nested JSON")
        return _seal(receipt, None, {_DECODE: _FAIL}, error=exc, events=[event])
    return _seal(receipt, board, states, events=[event])


def _check_source(result, board, token):
    if result.board_id != board.board_id or result.board_ir_sha256 != token.canonical_sha256:
        raise InfraViolation("IV-ACCOUNTING", "Stage returned facts for a different input")
    return result


def _build_states(board, build, states, events):
    for name in _BUILD:
        value = getattr(build, name).verdict
        states["build:" + name] = value if value in (_OK, _FAIL) else _INVALID
    conn = build.connectivity
    statuses = {r.rail_id: r for r in conn.rail_statuses}
    counts = Counter(r.rail_id for r in conn.rail_statuses)
    blocked = set(conn.open_nets)
    for pair in conn.shorted_net_pairs:
        blocked.update((pair.net_a_id, pair.net_b_id))
    for v in [*conn.violations, *build.all_violations]:
        if v.code in ("CV-OPEN", "CV-SHORT"):
            blocked.update(v.net_ids or [n.net_id for n in board.nets])
    if blocked:
        states["build:connectivity"] = _FAIL
    if counts != Counter(r.rail_id for r in board.contract.dc_rails):
        events.append(_event("connectivity", "Missing, extra or duplicate rail status", _BAD))
    for rail in board.contract.dc_rails:
        status = statuses.get(rail.rail_id)
        key = "dc:" + rail.rail_id
        nets = (rail.supply_net_id, rail.return_net_id)
        if blocked.intersection(nets) or (status and (status.verdict == _FAIL or not (
                status.source_to_load_connected and status.return_connected
                and status.sense_terminals_connected and not status.disconnected_terminal_group_ids))):
            states[key], states["build:connectivity"] = _OPEN, _FAIL
        elif status and (status.supply_net_id, status.return_net_id) != nets:
            events.append(_event("connectivity", f"Net mismatch for {key}", _BAD))
        elif counts[rail.rail_id] == 1 and status.verdict == _OK:
            states[key] = None  # Pending B4.


def _qualified(r):
    values = (r.supply_resistance_ohm, r.return_resistance_ohm, r.loop_resistance_ohm,
              r.voltage_drop_v, r.copper_loss_w, r.max_via_current_density_a_per_mm2,
              r.kcl_residual, r.joule_residual, *(v.voltage_diff_v for v in r.sense_voltages))
    return (r.skip_reason == SkipReason.NONE and all(x is not None and math.isfinite(x) for x in values)
            and r.resistance_error_bounds is not None and r.voltage_drop_error_bounds is not None
            and max(r.kcl_residual, r.joule_residual) <= 1e-7)


def _reconcile(board, fields, states, events, mode):
    nets = {"dc:" + r.rail_id: (r.supply_net_id, r.return_net_id) for r in board.contract.dc_rails}
    counts = Counter("dc:" + r.rail_id for r in fields.dc_rails)
    pending = {k for k, v in states.items() if v is None}
    if fields.fidelity_mode != mode:
        raise InfraViolation(_BAD, "Field fidelity mode mismatch")
    if set(counts) - nets.keys() or pending - counts.keys() or any(n > 1 for n in counts.values()):
        events.append(_event("dc_2d", "Missing, extra or duplicate DC result", _BAD))
    for r in fields.dc_rails:
        key = "dc:" + r.rail_id
        if (nets.get(key) != (r.supply_net_id, r.return_net_id) or r.observable_key != key
                or r.fidelity_mode != mode or (r.verdict == _OK and not _qualified(r))):
            events.append(_event("dc_2d", f"Invalid identity, bounds, values or residuals for {key}", _BAD))
        elif key in pending and counts[key] == 1:
            if r.verdict in (_OK, _FAIL):
                states[key] = r.verdict
            elif r.skip_reason != SkipReason.NONE:
                states[key] = r.skip_reason
            else:
                events.append(_event("dc_2d", f"Missing skip reason for {key}", _BAD))
        elif r.verdict == _OK:
            events.append(_event("dc_2d", f"Unexpected verified result for {key}", _BAD))


def run_pipeline_stages(
    raw_board_ir: bytes, config: SimulationRequestConfig, *, platform_arch: str,
    container_digest: str, git_commit_sha: str, render_out_dir: str | None = None,
    compiler_mod=None, buildability_mod=None, extractor_mod=None,
) -> FactsBundle:
    if render_out_dir:
        config = config.model_copy(update={"render_out_dir": render_out_dir})
    receipt = receipt_for(raw_board_ir, config, platform_arch, container_digest, git_commit_sha)
    if config.fault_injection == "unavailable_dc_2d":
        return _outage(raw_board_ir, config, receipt, WorkerFailure("DC solver unavailable"))
    if config.fault_injection == "hang_dc_2d":
        return _outage(raw_board_ir, config, receipt, WorkerFailure("Hang injection requires a worker"))
    board = build = fields = error = None
    events = []
    states = {_DECODE: Verdict.FAILED}
    stage = "decode"
    try:
        if compiler_mod is None:
            import geometry_compiler.compiler as compiler_mod
        board, token = compiler_mod.decode_board_ir(
            raw_board_ir, require_canonical_bytes=config.require_canonical_bytes)
        states = dict.fromkeys(_expected(board), _INVALID)
        stage = "compile"
        directory = config.render_out_dir
        if directory:
            directory = str(Path(directory).resolve())
            Path(directory).mkdir(parents=True, exist_ok=True)
        canonical = compiler_mod.compile_board(board, token, via_polygon_sides=config.via_polygon_sides,
                                               render_out_dir=directory)
        if canonical.metal_token.shorts_delta != 0 or not canonical.solver_views.dc_view.witness.passed:
            raise AssumptionViolation("H-05", "Canonical geometry failed its topology witness")
        if directory:
            names = render_manifest(directory, canonical.render_artifacts)
            receipt = receipt.model_copy(update={"render_artifact_relpaths": names})
        stage = "buildability"
        if buildability_mod is None:
            import buildability.checker as buildability_mod
        build = _check_source(buildability_mod.check_buildability(board, canonical), board, token)
        _build_states(board, build, states, events)
        if None in states.values():
            stage = "dc_2d"
            if extractor_mod is None:
                import field_extractor.extractor as extractor_mod
            result = extractor_mod.extract_fields(
                board, canonical, build, fidelity_mode=config.fidelity_mode,
                adaptive_max_passes=config.adaptive_max_passes, convergence_tol=config.convergence_tol,
                barrel_only=config.barrel_only, via_polygon_sides=config.via_polygon_sides)
            _check_source(result, board, token)
            try:
                json.dumps(result.model_dump(mode="json"), allow_nan=False)
            except ValueError as exc:
                raise InfraViolation(_BAD, "Non-finite field output") from exc
            _reconcile(board, result, states, events, config.fidelity_mode)
            fields = result
    except (CandidateViolation, AssumptionViolation) as exc:
        error = exc
        check = {"CV-OPEN": "connectivity", "CV-SHORT": "connectivity", "CV-DFM": "dfm",
                 "CV-ISOLATION": "insulation", "CV-KEEPOUT": "rf_keepouts"}.get(exc.code)
        if stage == "buildability" and check:
            states["build:" + check] = _FAIL
        if check == "connectivity" and board:
            for rail in board.contract.dc_rails:
                if exc.context.get("rail_id", rail.rail_id) == rail.rail_id:
                    states["dc:" + rail.rail_id] = _OPEN
        if exc.code == "CV-COMPLEXITY":
            states = {k: SkipReason.COMPLEXITY_CAP_EXCEEDED if v in (None, _INVALID) else v
                      for k, v in states.items()}
    except ImportError as exc:
        if stage == "decode":
            return _outage(raw_board_ir, config, receipt, WorkerFailure("Compiler unavailable"), stage)
        events.append(_event(stage, f"Dependency unavailable: {exc.name}"))
    except InfraViolation as exc:
        events.append(_event(stage, exc.message, exc.violation_code))
    except Exception as exc:
        events.append(_event(stage, f"Stage exception: {type(exc).__name__}"))
    outage = any(e.code == InfraViolationCode.IV_OUTAGE for e in events)
    for key, value in states.items():
        if value is None or (outage and build is None and value == _INVALID):
            states[key] = _OUTAGE if outage else _INVALID
    return _seal(receipt, board, states, build=build, fields=fields, error=error, events=events)


def simulate_board_bytes(
    raw_board_ir: bytes, *, config: SimulationRequestConfig | None = None,
    execution_mode: Literal["inprocess", "subprocess", "docker"] = "subprocess",
    docker_image: str = "blank-slate-pcb-sim:m1", docker_host: str | None = None,
    pipeline_fn: Callable | None = None,
) -> tuple[FactsBundle, RuntimeTelemetry]:
    config = config or SimulationRequestConfig()
    started, start = datetime.now(timezone.utc), time.perf_counter()
    commit, arch = host_identity()
    ipc = 0.0
    if execution_mode == "inprocess" and config.fault_injection != "hang_dc_2d":
        bundle = (pipeline_fn or run_pipeline_stages)(
            raw_board_ir, config, platform_arch=arch, container_digest="local",
            git_commit_sha=commit, render_out_dir=config.render_out_dir)
    else:
        if pipeline_fn is not None:
            raise ValueError("pipeline_fn requires inprocess execution")
        mode = "subprocess" if execution_mode == "inprocess" else execution_mode
        pool = shared_pool(mode, docker_image, docker_host)
        try:
            bundle, ipc = pool.solve(raw_board_ir, config, commit)
        except WorkerFailure as failure:
            receipt = receipt_for(raw_board_ir, config, arch, pool.container_digest, commit)
            bundle = _outage(raw_board_ir, config, receipt, failure)
    bundle, _, digest = seal_facts_bundle(bundle)
    telemetry = RuntimeTelemetry(
        board_id=bundle.board_id, facts_bundle_sha256=digest, started_utc=started.isoformat(),
        finished_utc=datetime.now(timezone.utc).isoformat(), ipc_roundtrip_ms=ipc,
        total_wall_ms=(time.perf_counter() - start) * 1000,
    )
    return bundle, telemetry
