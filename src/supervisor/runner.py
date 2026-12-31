"""Stateless B6 coordinator. Only the transport retains state between requests."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
import time
from typing import Literal

from schemas.board_ir import loads_strict_board_ir
from schemas.errors import (
    AssumptionViolation,
    CandidateViolation,
    HypothesisId,
    InfraViolation,
    InfraViolationCode,
    SkipReason,
    Verdict,
)
from schemas.facts_bundle import (
    FactsBundle,
    RuntimeTelemetry,
    seal_facts_bundle,
)
from schemas.interfaces import SimulationRequestConfig
from supervisor.multiphysics import (
    build_states,
    check_source,
    infra_event,
    expected_ids,
    reconcile_results,
    load_parts_catalog,
    solve_fields,
)
from supervisor.sealing import seal_bundle
from supervisor.timing import measure
from supervisor.worker_pool import (
    PARENT_DECODE_LIMIT,
    close_cached_pools,
    WorkerFailure,
    shared_pool,
    receipt_for,
    host_identity,
    render_manifest,
)

_DECODE = "decode:board_ir"
_OPEN = SkipReason.SKIPPED_BY_CONNECTIVITY_FAILURE
_OUTAGE = SkipReason.INFRA_OUTAGE
_INVALID = SkipReason.SCHEMA_INVALID
_FAIL = Verdict.FAILED


def close_shared_pools() -> None:
    """Retire every cached transport. Subsequent requests start fresh workers."""
    close_cached_pools()


def _worker_failure(raw, config, receipt, failure, *, timings=None):
    if timings is None:
        timings = {}
    events = []
    error = failure if isinstance(failure, AssumptionViolation) else None
    if isinstance(failure, WorkerFailure):
        events.append(infra_event(failure.stage, str(failure), failure.code, failure.clean, failure.zombies))
        if failure.zombies or "solver left surviving descendants" in str(failure):
            error = AssumptionViolation(HypothesisId.H12, str(failure))
    elif isinstance(failure, InfraViolation):
        events.append(infra_event("catalog", failure.message, failure.violation_code))
    elif error and error.hypothesis_id == HypothesisId.H12:
        ctx = error.context
        events.append(
            infra_event(
                ctx.get("stage", "worker"),
                error.message,
                ctx.get("code", InfraViolationCode.IV_OUTAGE),
                clean=ctx.get("clean", False),
                zombies=ctx.get("zombies_remaining", 0),
            )
        )

    board = None
    states = {_DECODE: _OUTAGE if events else _FAIL}
    if len(raw) <= PARENT_DECODE_LIMIT:
        with measure(timings, "decode"):
            try:
                board, _ = loads_strict_board_ir(raw, require_canonical_bytes=config.require_canonical_bytes)
                states = dict.fromkeys(expected_ids(board), _OUTAGE if events else _INVALID)
            except (CandidateViolation, AssumptionViolation, RecursionError, ValueError) as exc:
                if isinstance(exc, (RecursionError, ValueError)):
                    exc = CandidateViolation("CV-SCHEMA", "Invalid or excessively nested JSON")
                error = error or exc
                board, states = None, {_DECODE: _FAIL}
    with measure(timings, "seal"):
        return seal_bundle(receipt, board, states, error=error, events=events)


def run_pipeline_stages(
    raw_board_ir: bytes,
    config: SimulationRequestConfig,
    *,
    platform_arch: str,
    container_digest: str,
    git_commit_sha: str,
    render_out_dir: str | None = None,
    execution_mode: str = "inprocess",
    compiler_mod=None,
    buildability_mod=None,
    extractor_mod=None,
    operating_mod=None,
) -> tuple[FactsBundle, dict[str, float]]:
    timings = {}
    if render_out_dir:
        config = config.model_copy(update={"render_out_dir": render_out_dir})
    receipt = receipt_for(
        raw_board_ir, config, platform_arch, container_digest, git_commit_sha, execution_mode
    )
    if config.fault_injection != "none":
        reason = (
            "DC solver unavailable"
            if config.fault_injection == "unavailable_dc_2d"
            else "Hang injection requires a worker"
        )
        return _worker_failure(raw_board_ir, config, receipt, WorkerFailure(reason), timings=timings), timings
    board = build = fields = physics = error = None
    board_id = "undecoded"
    events = []
    states = {_DECODE: Verdict.FAILED}
    stage = "decode"
    try:
        with measure(timings, stage):
            if compiler_mod is None:
                import geometry_compiler.compiler as compiler_mod
            # Establish the ledger even if the catalog or B2 witness subsequently fails.
            # B2 compiles from the original bytes, so release the preflight object graph.
            preflight = compiler_mod.decode_board_ir(
                raw_board_ir, require_canonical_bytes=config.require_canonical_bytes
            )
            board_id = preflight.board_id
            states = dict.fromkeys(expected_ids(preflight), _INVALID)
            del preflight
        stage = "catalog"
        with measure(timings, stage):
            parts = (
                load_parts_catalog(config.parts_catalog_dir) if config.parts_catalog_dir is not None else {}
            )
        stage = "compile"
        with measure(timings, stage):
            directory = config.render_out_dir
            if directory:
                directory = str(Path(directory).resolve())
                Path(directory).mkdir(parents=True, exist_ok=True)
            board, canonical = compiler_mod.compile_board_bytes(
                raw_board_ir,
                require_canonical_bytes=config.require_canonical_bytes,
                via_polygon_sides=config.via_polygon_sides,
                render_out_dir=directory,
                require_dc_witness=True,
            )
            if board.board_id != board_id or expected_ids(board) != list(states):
                raise InfraViolation(InfraViolationCode.IV_ACCOUNTING, "Compiler changed the board contract")
            witness = canonical.solver_views.dc_view.witness
            if witness.shorts_delta != 0 or not witness.passed:
                raise AssumptionViolation(HypothesisId.H05, "Canonical geometry failed its topology witness")
            if directory:
                names = render_manifest(directory, canonical.render_artifacts)
                receipt = receipt.model_copy(update={"render_artifact_relpaths": names})
        stage = "buildability"
        with measure(timings, stage):
            if buildability_mod is None:
                import buildability.checker as buildability_mod
            build = check_source(buildability_mod.check_buildability(board, canonical), board, canonical)
            build_states(board, build, states, events)
        stage = "multiphysics"
        with measure(timings, stage):
            fields, physics, error = solve_fields(
                board, canonical, build, states, config, extractor_mod, operating_mod, parts
            )
            if fields is not None:
                reconcile_results(
                    board, fields, physics, states, events, config, operating_failed=error is not None
                )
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
                raw_board_ir,
                config,
                receipt,
                WorkerFailure("Compiler unavailable", stage=stage),
                timings=timings,
            ), timings
        events.append(infra_event(stage, f"Dependency unavailable: {exc.name}"))
    except InfraViolation as exc:
        events.append(infra_event(stage, exc.message, exc.violation_code))
    except Exception as exc:
        events.append(infra_event(stage, f"Stage exception: {type(exc).__name__}"))
    outage = any(e.code != InfraViolationCode.IV_ACCOUNTING for e in events)
    for key, value in states.items():
        if value is None or (outage and build is None and value == _INVALID):
            states[key] = _OUTAGE if outage else _INVALID
    with measure(timings, "seal"):
        bundle = seal_bundle(
            receipt,
            board,
            states,
            decoded_board_id=board_id,
            build=build,
            fields=fields,
            physics=physics,
            error=error,
            events=events,
        )
    return bundle, timings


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
        bundle, timings = (pipeline_fn or run_pipeline_stages)(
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
            bundle, ipc, timings = pool.solve(raw_board_ir, config, commit)
        except (WorkerFailure, AssumptionViolation, InfraViolation) as failure:
            receipt = receipt_for(raw_board_ir, config, arch, pool.container_digest, commit, mode)
            timings = {}
            bundle = _worker_failure(raw_board_ir, config, receipt, failure, timings=timings)
    bundle, _, digest = seal_facts_bundle(bundle)
    telemetry = RuntimeTelemetry(
        board_id=bundle.board_id,
        facts_bundle_sha256=digest,
        started_utc=started.isoformat(),
        finished_utc=datetime.now(timezone.utc).isoformat(),
        ipc_roundtrip_ms=ipc,
        stage_wall_ms=timings,
        total_wall_ms=(time.perf_counter() - start) * 1000,
    )
    return bundle, telemetry
