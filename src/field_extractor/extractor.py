"""B4 public DC entrypoint and complete per-rail accounting."""

import math

from schemas.board_ir import BoardIR
from schemas.build_facts import BuildFacts
from schemas.canonical_board import CanonicalBoard
from schemas.errors import AssumptionViolation, HypothesisId, FidelityMode, SkipReason, Verdict
from schemas.field_model import DcRailExtraction, ExtractionDiagnostics, FieldModel
from schemas.tokens import DcConductanceModel, QualifiedFieldModel
from .dc_2d import solve_rail
from .gmsh_mesher import backend


def extract_fields(
    board: BoardIR,
    canonical: CanonicalBoard,
    build_facts: BuildFacts,
    *,
    fidelity_mode: FidelityMode = FidelityMode.TWO_D_ONLY,
    adaptive_max_passes: int = 4,
    convergence_tol: float = 1e-3,
    barrel_only: bool = True,
    via_polygon_sides: int = 12,
) -> FieldModel:
    if fidelity_mode != FidelityMode.TWO_D_ONLY:
        raise AssumptionViolation(HypothesisId.H06, "Milestone 1 supports only 2D DC")
    if not (
        isinstance(adaptive_max_passes, int)
        and not isinstance(adaptive_max_passes, bool)
        and 1 <= adaptive_max_passes <= 8
        and isinstance(via_polygon_sides, int)
        and not isinstance(via_polygon_sides, bool)
        and 8 <= via_polygon_sides <= 16
        and isinstance(barrel_only, bool)
        and isinstance(convergence_tol, (int, float))
        and not isinstance(convergence_tol, bool)
        and math.isfinite(convergence_tol)
        and convergence_tol > 0
    ):
        raise AssumptionViolation(HypothesisId.H09, "Invalid adaptive passes, tolerance or via resolution")
    if (
        board.board_id != canonical.board_id
        or board.board_id != build_facts.board_id
        or canonical.board_ir_sha256 != build_facts.board_ir_sha256
        or board.stackup != canonical.stackup
    ):
        raise AssumptionViolation(HypothesisId.H09, "Inconsistent B4 inputs")
    statuses = build_facts.connectivity.rail_statuses
    lookup = {s.rail_id: s for s in statuses}
    contracts = board.contract.dc_rails
    if len(lookup) != len(statuses) or len({r.rail_id for r in contracts}) != len(contracts):
        raise AssumptionViolation(HypothesisId.H09, "Duplicate rail ID")
    rows = []
    for rail in contracts:
        status = lookup.get(rail.rail_id)
        if status is None or (status.supply_net_id, status.return_net_id) != (
            rail.supply_net_id,
            rail.return_net_id,
        ):
            raise AssumptionViolation(HypothesisId.H09, f"Missing matching connectivity for {rail.rail_id}")
        base = dict(
            rail_id=rail.rail_id,
            observable_key=f"dc:{rail.rail_id}",
            supply_net_id=rail.supply_net_id,
            return_net_id=rail.return_net_id,
            load_current_a=rail.load_current_ua * 1e-6,
            barrel_only=barrel_only,
            via_polygon_sides=via_polygon_sides,
            fidelity_mode=fidelity_mode,
        )
        if (
            status.verdict == Verdict.FAILED
            or status.disconnected_terminal_group_ids
            or not (
                status.source_to_load_connected
                and status.return_connected
                and status.sense_terminals_connected
            )
        ):
            row = DcRailExtraction(
                **base, verdict=Verdict.SKIPPED, skip_reason=SkipReason.SKIPPED_BY_CONNECTIVITY_FAILURE
            )
        elif status.verdict != Verdict.VERIFIED:
            row = DcRailExtraction(**base, verdict=Verdict.INCONCLUSIVE, notes=["Connectivity unverified"])
        else:
            row = solve_rail(
                board, canonical, rail, passes=adaptive_max_passes, tol=convergence_tol, base=base
            )
        rows.append(row)
    verified = sum(r.verdict == Verdict.VERIFIED for r in rows)
    skipped = sum(r.verdict == Verdict.SKIPPED for r in rows)
    verdict = (
        Verdict.SKIPPED
        if skipped == len(rows)
        else Verdict.VERIFIED
        if verified == len(rows)
        else Verdict.INCONCLUSIVE
    )
    kcl = max((r.kcl_residual or 0.0 for r in rows), default=0.0)
    solved = any(r.adaptive_passes for r in rows)
    diagnostics = ExtractionDiagnostics(
        mesher_backend=backend() if solved else "unused",
        total_mesh_elements=sum(r.mesh_element_count for r in rows),
        max_kcl_residual=kcl,
        max_joule_residual=max((r.joule_residual or 0.0 for r in rows), default=0.0),
        converged_rails=verified,
        skipped_rails=skipped,
        failed_rails=sum(r.verdict == Verdict.FAILED for r in rows),
    )
    return FieldModel(
        board_id=board.board_id,
        board_ir_sha256=canonical.board_ir_sha256,
        fidelity_mode=fidelity_mode,
        field_token=QualifiedFieldModel(fidelity_mode=FidelityMode.TWO_D_ONLY.value),
        dc_token=DcConductanceModel(
            barrel_only=barrel_only, via_polygon_sides=via_polygon_sides, max_kcl_residual=kcl
        )
        if solved
        else None,
        dc_rails=rows,
        diagnostics=diagnostics,
        overall_verdict=verdict,
    )
