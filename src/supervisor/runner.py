"""Stateless B6 coordinator. Only the transport retains state between requests."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
import json
from pathlib import Path
import time
from typing import Literal

from schemas.board_ir import loads_strict_board_ir
from schemas.errors import (
    AssumptionViolation,
    CandidateViolation,
    InfraViolation,
    InfraViolationCode,
    SkipReason,
    Verdict,
)
from schemas.facts_bundle import (
    AccountingLedger,
    ErrorBarGatingHook,
    FactsBundle,
    RuntimeTelemetry,
    seal_facts_bundle,
)
from schemas.interfaces import SimulationRequestConfig
from schemas.tokens import SupervisedExecutionReceipt, ThinWaistEnvelope
from supervisor.multiphysics import (
    _build_states,
    _check_source,
    _event,
    _expected,
    _metrics,
    _reconcile,
    load_parts_catalog,
    solve_fields,
)
from supervisor.worker_pool import WorkerFailure, shared_pool, receipt_for, host_identity, render_manifest

_DECODE = "decode:board_ir"
_OPEN = SkipReason.SKIPPED_BY_CONNECTIVITY_FAILURE
_OUTAGE = SkipReason.INFRA_OUTAGE
_INVALID = SkipReason.SCHEMA_INVALID
_FAIL = Verdict.FAILED


def _seal(receipt, board, states, *, build=None, fields=None, physics=None, error=None, events=()):
    skips = {key: value for key, value in states.items() if isinstance(value, SkipReason)}
    excluded = [key for key, reason in skips.items() if reason == SkipReason.CONTRACT_EXCLUDED]
    ledger = AccountingLedger(
        expected_ids=list(states),
        skip_reasons=skips,
        contract_excluded_ids=excluded,
        held_ids=[
            k for k, v in states.items() if v == Verdict.INCONCLUSIVE or (k in skips and k not in excluded)
        ],
        verified_ids=[key for key, value in states.items() if value == Verdict.VERIFIED],
        failed_ids=[key for key, value in states.items() if value == Verdict.FAILED],
    )
    verdicts = [x.overall_verdict for x in (build, fields, physics) if x is not None]
    if physics:
        for results in (
            physics.device_thermals,
            physics.pdn_impedances,
            physics.operating_points,
            physics.metrics,
        ):
            verdicts.extend(r.verdict for r in results)
    if error or events or ledger.failed_ids or Verdict.FAILED in verdicts:
        verdict = Verdict.FAILED
    elif ledger.held_ids or excluded or any(v != Verdict.VERIFIED for v in verdicts):
        verdict = Verdict.INCONCLUSIVE
    else:
        verdict = Verdict.VERIFIED
    candidates = [v.model_dump(mode="json") for v in build.all_violations] if build else []
    if isinstance(error, CandidateViolation):
        candidates.append(error.to_dict())
    if physics:
        candidates.extend(physics.candidate_violations)
        candidates = list({json.dumps(v, sort_keys=True): v for v in candidates}.values())
    metrics = _metrics(fields, states, physics, board)
    gating = ErrorBarGatingHook(all_metrics_carry_e_total=all(m.error_bounds is not None for m in metrics))
    bundle = FactsBundle(
        metrics=metrics,
        receipt=receipt.model_copy(update={"error_bar_gating": gating}),
        board_id=board.board_id if board else "undecoded",
        envelope=ThinWaistEnvelope(trace_id=receipt.board_ir_sha256, causal_assumptions=["H-07", "H-12"]),
        supervisor_token=SupervisedExecutionReceipt(
            network_disabled=receipt.container_digest.startswith("sha256:"),
            orphan_processes_detected=sum(e.zombies_remaining for e in events),
        ),
        accounting=ledger,
        overall_verdict=verdict,
        build_facts=build,
        field_model=fields,
        physics_metrics=physics,
        candidate_violations=candidates,
        infra_events=list(events),
        assumption_violations=[error.to_dict()] if isinstance(error, AssumptionViolation) else [],
    )
    return seal_facts_bundle(bundle)[0]


def _worker_failure(raw, config, receipt, failure, stage="dc_2d"):
    events = []
    if isinstance(failure, WorkerFailure):
        events.append(_event(stage, str(failure), clean=failure.clean, zombies=failure.zombies))
    elif isinstance(failure, InfraViolation):
        events.append(_event("catalog", failure.message, failure.violation_code))
    try:
        board, _ = loads_strict_board_ir(raw, require_canonical_bytes=config.require_canonical_bytes)
        states = dict.fromkeys(_expected(board), _OUTAGE if events else _INVALID)
    except (CandidateViolation, AssumptionViolation, RecursionError, ValueError) as exc:
        if isinstance(exc, (RecursionError, ValueError)):
            exc = CandidateViolation("CV-SCHEMA", "Invalid or excessively nested JSON")
        return _seal(receipt, None, {_DECODE: _FAIL}, error=exc, events=events)
    return _seal(receipt, board, states, error=failure if not events else None, events=events)


def run_pipeline_stages(
    raw_board_ir: bytes,
    config: SimulationRequestConfig,
    *,
    platform_arch: str,
    container_digest: str,
    git_commit_sha: str,
    render_out_dir: str | None = None,
    compiler_mod=None,
    buildability_mod=None,
    extractor_mod=None,
    operating_mod=None,
) -> FactsBundle:
    if render_out_dir:
        config = config.model_copy(update={"render_out_dir": render_out_dir})
    receipt = receipt_for(raw_board_ir, config, platform_arch, container_digest, git_commit_sha)
    if config.fault_injection == "unavailable_dc_2d":
        return _worker_failure(raw_board_ir, config, receipt, WorkerFailure("DC solver unavailable"))
    if config.fault_injection == "hang_dc_2d":
        return _worker_failure(
            raw_board_ir, config, receipt, WorkerFailure("Hang injection requires a worker")
        )
    board = build = fields = physics = error = None
    events = []
    states = {_DECODE: Verdict.FAILED}
    stage = "decode"
    try:
        if compiler_mod is None:
            import geometry_compiler.compiler as compiler_mod
        board, token = compiler_mod.decode_board_ir(
            raw_board_ir, require_canonical_bytes=config.require_canonical_bytes
        )
        states = dict.fromkeys(_expected(board), _INVALID)
        stage = "catalog"
        parts = load_parts_catalog(config.parts_catalog_dir) if config.parts_catalog_dir is not None else {}
        stage = "compile"
        directory = config.render_out_dir
        if directory:
            directory = str(Path(directory).resolve())
            Path(directory).mkdir(parents=True, exist_ok=True)
        canonical = compiler_mod.compile_board(
            board, token, via_polygon_sides=config.via_polygon_sides, render_out_dir=directory
        )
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
        stage = "multiphysics"
        fields, physics = solve_fields(
            board, canonical, build, states, config, extractor_mod, operating_mod, parts
        )
        if fields is not None:
            _reconcile(board, fields, physics, states, events, config)
    except (CandidateViolation, AssumptionViolation) as exc:
        error = exc
        check = {
            "CV-OPEN": "connectivity",
            "CV-SHORT": "connectivity",
            "CV-DFM": "dfm",
            "CV-ISOLATION": "insulation",
            "CV-KEEPOUT": "rf_keepouts",
        }.get(exc.code)
        if stage == "buildability" and check:
            states["build:" + check] = _FAIL
        if stage == "buildability" and check == "connectivity":
            for rail in board.contract.dc_rails:
                if exc.context.get("rail_id", rail.rail_id) == rail.rail_id:
                    states["dc:" + rail.rail_id] = _OPEN
        if exc.code == "CV-COMPLEXITY":
            states = {
                k: SkipReason.COMPLEXITY_CAP_EXCEEDED if v in (None, _INVALID) else v
                for k, v in states.items()
            }
    except ImportError as exc:
        if stage == "decode":
            return _worker_failure(
                raw_board_ir, config, receipt, WorkerFailure("Compiler unavailable"), stage
            )
        events.append(_event(stage, f"Dependency unavailable: {exc.name}"))
    except InfraViolation as exc:
        events.append(_event(stage, exc.message, exc.violation_code))
    except Exception as exc:
        events.append(_event(stage, f"Stage exception: {type(exc).__name__}"))
    outage = any(e.code != InfraViolationCode.IV_ACCOUNTING for e in events)
    for key, value in states.items():
        if value is None or (outage and build is None and value == _INVALID):
            states[key] = _OUTAGE if outage else _INVALID
    return _seal(
        receipt, board, states, build=build, fields=fields, physics=physics, error=error, events=events
    )


def simulate_board_bytes(
    raw_board_ir: bytes,
    *,
    config: SimulationRequestConfig | None = None,
    execution_mode: Literal["inprocess", "subprocess", "docker"] = "subprocess",
    docker_image: str = "blank-slate-pcb-sim:m1",
    docker_host: str | None = None,
    pipeline_fn: Callable | None = None,
) -> tuple[FactsBundle, RuntimeTelemetry]:
    config = config or SimulationRequestConfig()
    started, start = datetime.now(timezone.utc), time.perf_counter()
    commit, arch = host_identity()
    ipc = 0.0
    if execution_mode == "inprocess" and config.fault_injection != "hang_dc_2d":
        bundle = (pipeline_fn or run_pipeline_stages)(
            raw_board_ir,
            config,
            platform_arch=arch,
            container_digest="local",
            git_commit_sha=commit,
            render_out_dir=config.render_out_dir,
        )
    else:
        if pipeline_fn is not None:
            raise ValueError("pipeline_fn requires inprocess execution")
        mode = "subprocess" if execution_mode == "inprocess" else execution_mode
        pool = shared_pool(mode, docker_image, docker_host)
        try:
            bundle, ipc = pool.solve(raw_board_ir, config, commit)
        except (WorkerFailure, AssumptionViolation, InfraViolation) as failure:
            receipt = receipt_for(raw_board_ir, config, arch, pool.container_digest, commit)
            bundle = _worker_failure(raw_board_ir, config, receipt, failure)
    bundle, _, digest = seal_facts_bundle(bundle)
    telemetry = RuntimeTelemetry(
        board_id=bundle.board_id,
        facts_bundle_sha256=digest,
        started_utc=started.isoformat(),
        finished_utc=datetime.now(timezone.utc).isoformat(),
        ipc_roundtrip_ms=ipc,
        total_wall_ms=(time.perf_counter() - start) * 1000,
    )
    return bundle, telemetry
