"""Public, stateless B5 entry point. B6 owns the outer field/temperature loop."""

from schemas.board_ir import BoardIR
from schemas.canonical_board import CanonicalBoard
from schemas.coupled_state import CoupledIterationState, PhysicsMetric, PhysicsMetrics
from schemas.errors import FidelityMode, HypothesisId, ProvenanceTier, SkipReason, Verdict
from schemas.field_model import FieldModel
from schemas.part_bundle import PartBundle

from ._common import NUMERIC_ONLY, bounds, require
from .circuit_cosim import circuit_case_id, evaluate_operating_points
from .pdn_skrf import evaluate_pdn_impedances
from .thermal_coupling import board_ceiling_k, evaluate_thermal_coupling

NUMERIC_ONLY_NOTE: str = NUMERIC_ONLY


def _executed_mode(extraction) -> FidelityMode:
    if extraction is None:
        return FidelityMode.TWO_D_ONLY
    if isinstance(extraction, FieldModel):
        return extraction.fidelity_mode
    return extraction.executed_fidelity_mode or extraction.fidelity_mode


def _overall(verdicts):
    if not verdicts or set(verdicts) == {Verdict.SKIPPED}:
        return Verdict.SKIPPED
    if Verdict.FAILED in verdicts:
        return Verdict.FAILED
    if any(v != Verdict.VERIFIED for v in verdicts):
        return Verdict.INCONCLUSIVE
    return Verdict.VERIFIED


def simulate_operating_point(
    board: BoardIR,
    canonical: CanonicalBoard,
    field_model: FieldModel,
    *,
    parts: dict[str, PartBundle] | None = None,
    prior_state: CoupledIterationState | None = None,
    max_iterations: int = 12,
    damping_alpha: float = 0.6,
    tol_k: float = 1e-3,
) -> PhysicsMetrics:
    require(
        board.board_id == canonical.board_id == field_model.board_id
        and canonical.board_ir_sha256 == field_model.board_ir_sha256,
        "Board and field identity mismatch",
        HypothesisId.H04,
    )
    metrics = []
    verdicts = []
    by_id = {c.component_id: c for c in board.components}

    def provenance(*components):
        # A successful behavioral test must never promote an unofficial
        # part to the vendor-verified tier.
        tiers = [board.stackup.provenance]
        for c in components:
            part = (parts or {}).get(c.part_id)
            tiers.append(part.provenance_tier if part else ProvenanceTier.DATASHEET_EXTRACTED)
        return max(tiers, key=list(ProvenanceTier).index)

    def metric(
        key,
        domain,
        value,
        unit,
        result,
        method,
        *,
        extraction,
        skip_reason=SkipReason.NONE,
        tier=ProvenanceTier.DATASHEET_EXTRACTED,
    ):
        verdicts.append(result.verdict)
        if result.verdict == Verdict.SKIPPED:
            require(skip_reason != SkipReason.NONE, f"{key}: missing skip reason", HypothesisId.H07)
            value = None
        elif value is None:
            if result.verdict != Verdict.INCONCLUSIVE:
                return
        else:
            require(result.error_bounds is not None, f"Missing error bounds for {key}", HypothesisId.H03)
        metrics.append(
            PhysicsMetric(
                key=key,
                domain=domain,
                value=value,
                unit=unit,
                verdict=result.verdict,
                skip_reason=skip_reason,
                method=method,
                error_bounds=result.error_bounds if value is not None else None,
                notes=result.notes,
                fidelity_mode=extraction.fidelity_mode if extraction else field_model.fidelity_mode,
                executed_fidelity_mode=_executed_mode(extraction),
                provenance_tier=tier,
            )
        )

    pdn = []
    if field_model.pdn_ports or board.contract.pdn_ports:
        pdn = evaluate_pdn_impedances(board, canonical, field_model, parts=parts)

    cases = []
    ids = board.contract.spice_component_ids
    selected = set(ids) if ids is not None else None
    owners = {}
    for component in board.components:
        part = (parts or {}).get(component.part_id)
        if part:
            if part.spice_models and (selected is None or component.component_id in selected):
                owners[circuit_case_id(component)] = component
            for endpoint in part.ibis_endpoints:
                owners[circuit_case_id(component, endpoint)] = component
    if field_model.dc_rails or board.contract.dc_rails or owners or selected:
        cases = evaluate_operating_points(board, field_model, parts=parts, contain_unrequested_errors=True)
    # Signed rail loads and IBIS test fixtures are not package heat sources.
    spice_powers = {
        owner.refdes: case.device_powers_w[owner.refdes]
        for case in cases
        if case.verdict == Verdict.VERIFIED
        and (owner := owners.get(case.case_id)) is not None
        and case.case_id == circuit_case_id(owner)
    }
    thermal = field_model.thermal_field
    devices, violations = [], []
    unverified_refs = []
    unrated = {}
    state = None
    if thermal or board.contract.thermal or prior_state:
        if thermal and thermal.verdict != Verdict.VERIFIED:
            verdicts.append(thermal.verdict)
        else:
            devices, state, violations = evaluate_thermal_coupling(
                board,
                canonical,
                field_model,
                parts=parts,
                prior_state=prior_state,
                spice_powers_w=spice_powers,
                max_iterations=max_iterations,
                damping_alpha=damping_alpha,
                tol_k=tol_k,
                unrated_out=unrated,
            )
            if violations:
                verdicts.append(Verdict.FAILED)
            if not state.converged:
                verdicts.append(Verdict.INCONCLUSIVE)
            if thermal.max_board_temp_k is not None:
                peak = thermal.max_board_temp_k
                exceeded = peak > board_ceiling_k(board)
                verdict = Verdict.FAILED if exceeded else thermal.verdict
                verdicts.append(verdict)
                metrics.append(
                    PhysicsMetric(
                        key=thermal.observable_key,
                        domain="thermal",
                        value=peak,
                        unit="K",
                        verdict=verdict,
                        method=thermal.solver_backend,
                        fidelity_mode=thermal.fidelity_mode,
                        executed_fidelity_mode=_executed_mode(thermal),
                        provenance_tier=board.stackup.provenance,
                        error_bounds=bounds(
                            "K", peak, thermal.temp_error_bounds, hypothesis=HypothesisId.H11
                        ),
                        notes=thermal.notes if thermal.temp_error_bounds else [*thermal.notes, NUMERIC_ONLY],
                    )
                )
            for cid, pad in unrated.items():
                component = by_id[cid]
                ref = component.refdes
                if pad is None:
                    unverified_refs.append(ref)
                    verdict = Verdict.INCONCLUSIVE
                else:
                    verdict = Verdict.FAILED if pad > board_ceiling_k(board) else Verdict.VERIFIED
                verdicts.append(verdict)
                metrics.append(
                    PhysicsMetric(
                        key=f"thermal:{ref}:tj" if pad is None else f"thermal:{ref}:pad_temp",
                        domain="thermal",
                        value=pad,
                        unit="K",
                        verdict=verdict,
                        skip_reason=SkipReason.MISSING_THERMAL_EVIDENCE if pad is None else SkipReason.NONE,
                        method="JEDEC 2R Picard" if pad is None else "Pad surface ceiling",
                        fidelity_mode=thermal.fidelity_mode,
                        executed_fidelity_mode=_executed_mode(thermal),
                        provenance_tier=provenance(component),
                        error_bounds=bounds("K", pad, thermal.temp_error_bounds, hypothesis=HypothesisId.H11)
                        if pad is not None else None,
                        notes=[NUMERIC_ONLY] if pad is not None and thermal.temp_error_bounds is None else [],
                    )
                )
            for d in devices:
                metric(
                    f"thermal:{d.refdes}:tj",
                    "thermal",
                    d.t_junction_k,
                    "K",
                    d,
                    "JEDEC 2R Picard",
                    extraction=thermal,
                    tier=provenance(by_id[d.component_id]),
                )
                if d.margin_k is not None:
                    metric(
                        f"thermal:{d.refdes}:margin",
                        "thermal",
                        d.margin_k,
                        "K",
                        d,
                        "Tj limit minus Tj",
                        extraction=thermal,
                        tier=provenance(by_id[d.component_id]),
                    )
    if pdn:
        for port, e in zip(pdn, field_model.pdn_ports, strict=True):
            metric(
                port.observable_key,
                "pi",
                port.z_peak_ohm,
                "ohm",
                port,
                "Direct differential PDN",
                skip_reason=port.skip_reason,
                extraction=e,
                tier=provenance(*(by_id[cid] for cid in port.attached_decap_ids)),
            )
    if cases:
        rails = {rail.rail_id: rail for rail in field_model.dc_rails}
        for case in cases:
            owner = owners.get(case.case_id)
            ibis = owner is not None and case.case_id.startswith("ibis:")
            tier = provenance(owner) if owner else board.stackup.provenance
            method = "IBIS DC load line" if ibis else "ngspice DC" if owner else "Signed DC rail"
            rail = rails.get(case.case_id)
            reason = rail.skip_reason if rail else case.skip_reason
            if case.verdict == Verdict.SKIPPED or (
                rail is None and case.verdict == Verdict.INCONCLUSIVE and not case.node_voltages_v
            ):
                if (
                    rail is None
                    and case.verdict == Verdict.SKIPPED
                    and reason == SkipReason.NOT_APPLICABLE_UNSTIMULATED
                ):
                    continue
                metric(
                    rail.observable_key if rail else case.case_id,
                    "si" if ibis else "dc",
                    None,
                    "V",
                    case,
                    method,
                    tier=tier,
                    skip_reason=reason,
                    extraction=rail or field_model,
                )
                continue
            for node, v in case.node_voltages_v.items():
                metric(
                    f"{case.case_id}:{node}",
                    "si" if ibis else "dc",
                    v,
                    "V",
                    case,
                    method,
                    skip_reason=reason,
                    extraction=rail,
                    tier=tier,
                )
    return PhysicsMetrics(
        board_id=board.board_id,
        board_ir_sha256=field_model.board_ir_sha256,
        metrics=metrics,
        device_thermals=devices,
        unverified_thermal_refdes=unverified_refs,
        pdn_impedances=pdn,
        operating_points=cases,
        final_coupled_state=state,
        thermal_runaway_detected=bool(violations),
        candidate_violations=violations,
        overall_verdict=_overall(verdicts),
    )
