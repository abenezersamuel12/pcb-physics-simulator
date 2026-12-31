"""B4 multiphysics dispatch and complete per-observable accounting."""

from collections import defaultdict
import math

import shapely as sh

from schemas.board_ir import BoardIR, PdnPortContract, RfPortContract, SiRouteContract
from schemas.build_facts import BuildFacts
from schemas.canonical_board import CanonicalBoard
from schemas.coupled_state import CoupledIterationState
from schemas.errors import (
    AssumptionViolation,
    CandidateViolation,
    CandidateViolationCode,
    FidelityMode,
    HypothesisId,
    SkipReason,
    Verdict,
)
from schemas.field_model import (
    CropBoxNm,
    DcRailExtraction,
    ErrorDecomposition,
    ExtractionDiagnostics,
    FieldModel,
    PdnExtraction,
    RfExtraction,
    SiLineExtraction,
    ThermalFieldExtraction,
)
from . import pdn_palace_3d, roi_crop, thermal_2d
from .dc_2d import Superposition, heat_cells, solve_rail, solve_rail_group
from .gmsh_mesher import GMSH_LOCKS, backend
from .pdn_palace_3d import extract_pdn_ports
from .rf_openems_3d import extract_rf_ports
from .si_2d_tem import extract_si_lines
from .thermal_2d import extract_thermal_2d
from .thermal_elmer_3d import ELMER_BACKEND, extract_thermal_elmer_3d


class _Connectivity:
    """Keep short participants together so a shunt exemption cannot hide other faults."""

    def __init__(self, board, canonical, connectivity):
        self.opens = set(connectivity.open_nets)
        self.shorts = {frozenset((p.net_a_id, p.net_b_id)) for p in connectivity.shorted_net_pairs}
        for violation in connectivity.violations:
            if violation.code == CandidateViolationCode.CV_OPEN:
                self.opens.update(violation.net_ids)
            elif violation.code == CandidateViolationCode.CV_SHORT:
                self.shorts.add(frozenset(violation.net_ids))
        self.blocked = self.opens.union(*self.shorts)
        self.terminal_nets = defaultdict(set)
        for terminals in (board.contract.terminals, canonical.topology.resolved_terminals):
            for terminal in terminals:
                self.terminal_nets[terminal.terminal_group_id].add(terminal.net_id)

    def rf_blocked(self, port, allowed):
        feed = {port.feed_net_id, port.return_net_id}
        nets = feed.copy()
        for tid in (port.port2_feed_terminal, port.port2_return_terminal):
            if tid is not None:
                nets.update(self.terminal_nets[tid])
        if not allowed:
            return bool(nets & self.blocked)
        return bool(nets & self.opens) or any(short & nets and not short <= feed for short in self.shorts)


def _skip(item, mode, connectivity):
    """Connectivity takes precedence over fidelity exclusions."""
    blocked = connectivity.blocked
    base = dict(
        verdict=Verdict.SKIPPED,
        skip_reason=SkipReason.SKIPPED_BY_CONNECTIVITY_FAILURE,
        solver_backend="skipped_connectivity",
        fidelity_mode=mode,
        executed_fidelity_mode=mode,
    )
    if isinstance(item, SiRouteContract):
        if item.net_id not in blocked and item.companion_net_id not in blocked:
            return None
        return SiLineExtraction(
            **base,
            route_id=item.route_id,
            observable_key=f"si:{item.route_id}",
            net_id=item.net_id,
            companion_net_id=item.companion_net_id,
        )
    if isinstance(item, PdnPortContract):
        if item.supply_net_id not in blocked and item.return_net_id not in blocked:
            if mode != FidelityMode.TWO_D_ONLY:
                return None
            # The standalone adapter also offers a plane estimate. The dispatcher
            # contract excludes Palace observations in 2D-only mode.
            base.update(skip_reason=SkipReason.FIDELITY_MODE_EXCLUDED, solver_backend="skipped_fidelity")
        return PdnExtraction(
            **base,
            port_id=item.port_id,
            observable_key=f"pdn:{item.port_id}",
            supply_net_id=item.supply_net_id,
            return_net_id=item.return_net_id,
            ports_clipped_div_js_zero=False,
        )
    if isinstance(item, RfPortContract):
        allowed = item.allow_dc_short_shunt or item.kind == "shunt_fed_antenna"
        if not connectivity.rf_blocked(item, allowed):
            return None
        return RfExtraction(
            **base,
            port_id=item.port_id,
            observable_key=f"rf:{item.port_id}",
            shunt_dc_short_allowed=allowed,
            fixed_timestep_cap=item.max_timesteps,
        )
    raise AssumptionViolation(HypothesisId.H06, "Unsupported line or port contract")


def _dispatch(board, canonical, field, mode, solver, connectivity):
    items = getattr(board.contract, field)
    rows = [_skip(item, mode, connectivity) for item in items]
    pending = [i for i, row in enumerate(rows) if row is None]
    if pending:
        contract = board.contract.model_copy(update={field: [items[i] for i in pending]})
        subset = board.model_copy(update={"contract": contract})
        results = solver(subset, canonical, fidelity_mode=mode)
        if len(results) != len(pending):
            raise AssumptionViolation(HypothesisId.H06, f"Incomplete {field} extraction")
        for i, result in zip(pending, results, strict=True):
            rows[i] = result
    return rows


def _copper_loss_estimate(board, canonical, port, notes):
    nets = (port.supply_net_id, port.return_net_id)
    pads = [
        roi_crop.terminal_group(board, canonical, tid, net)
        for tid, net in zip((port.pos_terminal, port.neg_terminal), nets)
    ]
    pads = roi_crop.contact_pairs(pads)[0]
    layers = {layer.layer_id: layer for layer in board.stackup.layers if layer.kind == "copper"}
    metal = roi_crop.sheets(canonical)
    try:
        _, _, resistance = pdn_palace_3d._plates(board, metal, nets, pads, layers)
        return resistance
    except AssumptionViolation as exc:
        if exc.message != "No adjacent supply/return overlap for parallel plate model":
            raise

    # Palace also accepts coplanar rails. Estimate squares on each contacted
    # island from its long dimension and effective width (area / length).
    resistance = 0.0
    for pad in pads:
        lid = pad.layer_ids[0]
        layer = layers[lid]
        landing = roi_crop.polygon(pad.polygon)
        islands = [g for g in sh.get_parts(metal[lid, pad.net_id]) if g.intersection(landing).area > 0]
        if not islands:
            raise AssumptionViolation(HypothesisId.H10, "Missing PDN landing copper")
        foil = max(islands, key=lambda g: g.area)
        x, y, right, top = foil.bounds
        length = max(right - x, top - y)
        rho = (layer.copper_rho_pohm_m or board.stackup.default_copper_rho_pohm_m) * 1e-12
        resistance += rho / (layer.thickness_nm * 1e-9) * length**2 / foil.area
    notes.append("No adjacent plane overlap. Estimated squares on driven foils only.")
    return resistance


def bare_pdn_peak_ohm(port, resistance, inductance, capacitance):
    """Maximum of |(R + jwL) / (1 - w²LC + jwRC)| over the requested band."""
    # The stationary point in x = w²LC satisfies (x + q)² = 1 + 2q.
    q = resistance**2 * capacitance / inductance
    x = max(0.0, math.sqrt(1 + 2 * q) - q)
    omega = math.sqrt(x / (inductance * capacitance))
    omega = min(max(omega, math.tau * port.freq_start_hz), math.tau * port.freq_stop_hz)
    branch = complex(resistance, omega * inductance)
    return abs(branch / (1 + 1j * omega * capacitance * branch))


def _pdn_handoff(board, canonical, port, row, rails):
    if row.verdict != Verdict.VERIFIED or row.fidelity_mode == FidelityMode.TWO_D_ONLY:
        return row
    notes = list(row.notes)
    resistance = row.r_dc_ohm
    if resistance is None:
        for rail in rails:
            if (
                rail.verdict == Verdict.VERIFIED
                and {rail.supply_net_id, rail.return_net_id} == {port.supply_net_id, port.return_net_id}
                and rail.loop_resistance_ohm is not None
                and 0 < rail.loop_resistance_ohm < math.inf
            ):
                resistance = rail.loop_resistance_ohm
                notes.append(f"r_dc_ohm coupled from dc:{rail.rail_id}")
                break
        else:
            resistance = _copper_loss_estimate(board, canonical, port, notes)
            notes.append("r_dc_ohm estimated from physical copper stackup (Palace PEC sheets omit DC loss)")
    if not 0 < resistance < math.inf:
        raise AssumptionViolation(HypothesisId.H10, "Invalid PDN copper resistance")

    # Palace exports percent. The impedance consumer requires absolute ohms.
    bounds = row.impedance_error_bounds
    if bounds and bounds.unit == "%":
        if not row.l_loop_h or not row.c_diff_f:
            raise AssumptionViolation(HypothesisId.H10, "Missing Palace L or C")
        peak = bare_pdn_peak_ohm(port, resistance, row.l_loop_h, row.c_diff_f)
        notes.append(f"Palace bounds {bounds.model_dump_json()} scaled by bare in-band peak {peak:.12g} ohm.")
        bounds = ErrorDecomposition(
            unit="ohm",
            combination_rule=bounds.combination_rule,
            **{key: value * peak / 100 for key, value in bounds.model_dump().items() if key.startswith("e_")},
        )
    return row.model_copy(update={"r_dc_ohm": resistance, "notes": notes, "impedance_error_bounds": bounds})


def _thermal_crop(board, canonical, power) -> CropBoxNm | None:
    required = set(board.contract.thermal.monitored_component_ids)
    for c in board.components:
        if c.dissipation_uw or f"comp:{c.component_id}" in power or c.refdes in power:
            required.add(c.component_id)
    centers = [p.center for c in board.components if c.component_id in required for p in c.pads]
    if not centers:
        return None
    domain = thermal_2d._domain(board, canonical, device_power_map_w=power)
    halo = thermal_2d.healing_halo_nm(domain)
    crop = roi_crop.compute_roi_crop_box(
        board,
        target_points_nm=centers,
        halo_nm=halo,
        trigger_reason="Thermal healing length, estimated films at 10 K rise",
    )
    box = (crop.min_x_nm, crop.min_y_nm, crop.max_x_nm, crop.max_y_nm)
    outline = roi_crop._bounds(board.outline.outer_ring)
    if box == outline or not all(outline[i] <= box[i] < box[i + 2] <= outline[i + 2] for i in (0, 1)):
        return None

    def contains(bounds):
        return all(box[i] <= bounds[i] and bounds[i + 2] <= box[i + 2] for i in (0, 1))

    # The geometric halo also contains passive neighbours. Only thermal
    # sources and monitors should impose mandatory pad contacts in Elmer.
    crop = crop.model_copy(update={"included_component_ids": sorted(required)})
    for c in board.components:
        if c.component_id in required and any(not contains(roi_crop._pad_bounds(p)) for p in c.pads):
            return None
    for p in canonical.topology.resolved_terminals:
        if p.component_id in required and not contains(roi_crop._bounds(p.polygon.exterior)):
            return None
    for drill in board.drills:
        bounds = roi_crop._drill_bounds(drill)
        if roi_crop._touch(box, bounds) and not contains(bounds):
            return None
    for via in canonical.solver_views.dc_view.via_barrels:
        # Elmer uses the circular bore, which can extend past an inscribed facet.
        bounds = roi_crop._union(
            roi_crop._bounds(via.outer_disc_polygon.exterior),
            roi_crop._grow(roi_crop._bounds([via.center]), (via.drill_diameter_nm + 1) // 2),
        )
        if roi_crop._touch(box, bounds) and not contains(bounds):
            return None
    # Reuse Elmer's exact side, pad group, copper and bore contact checks.
    # The full-outline solve still raises on an invalid source or monitor.
    try:
        thermal_2d._domain(board, canonical, device_power_map_w=power, crop_box=crop)
    except AssumptionViolation as exc:
        if exc.hypothesis_id != HypothesisId.H11:
            raise
        return None
    return crop


def _rail_groups(pending, passes):
    """Keep disjoint solves independent. One-pass results cannot be VERIFIED."""
    by_net = defaultdict(list)
    if passes > 1:
        for rid, (rail, _) in pending.items():
            for n in {rail.supply_net_id, rail.return_net_id}:
                by_net[n].append(rid)
    seen = set()
    for rid in sorted(pending):
        if rid in seen:
            continue
        stack = [rid]
        group = []
        while stack:
            key = stack.pop()
            if key in seen:
                continue
            seen.add(key)
            group.append(key)
            rail, _ = pending[key]
            for n in (rail.supply_net_id, rail.return_net_id):
                stack.extend(by_net.pop(n, ()))
        yield [pending[key] for key in sorted(group)]


def _thermal(board, canonical, mode, state, rails, superposed):
    if board.contract.thermal is None:
        return None
    power = state.device_power_map_w if state and state.device_power_map_w else None
    heat = None
    if board.contract.thermal.couple_dc_joule_heat:
        # An empty simultaneous map can mean exact cancellation.
        heat = (
            superposed
            if superposed is not None
            else [
                cell for row in rails if row.verdict != Verdict.SKIPPED for cell in row.spatial_joule_heat_map
            ]
        )
        if not heat and not any(row.adaptive_passes for row in rails):
            heat = state.spatial_joule_heat_map if state else None
    kwargs = dict(fidelity_mode=mode, device_power_map_w=power, spatial_joule_heat_map=heat)
    try:
        if mode == FidelityMode.TWO_D_ONLY:
            return extract_thermal_2d(board, canonical, **kwargs)
        # The airflow domain is the complete cavity. An artificial PCB cut
        # would expose a fictitious radiating surface and open a bypass duct.
        enclosed = board.thermal_boundary and board.thermal_boundary.enclosure
        crop = (
            _thermal_crop(board, canonical, power or {})
            if mode == FidelityMode.TWO_D_PLUS_3D_ROI and not enclosed
            else None
        )
        return extract_thermal_elmer_3d(board, canonical, crop_box=crop, **kwargs)
    except CandidateViolation as exc:
        if exc.violation_code != CandidateViolationCode.CV_COMPLEXITY:
            raise
        study_id = board.contract.thermal.study_id
        return ThermalFieldExtraction(
            study_id=study_id,
            observable_key=f"thermal:{study_id}",
            verdict=Verdict.SKIPPED,
            skip_reason=SkipReason.COMPLEXITY_CAP_EXCEEDED,
            fidelity_mode=mode,
            executed_fidelity_mode=mode,
            solver_backend="skipped_complexity_cap",
            ambient_temp_k=(board.thermal_boundary or board.stackup).ambient_temp_mk / 1000,
            notes=[exc.message],
        )


def _overall(observables):
    verdicts = {row.verdict for row in observables}
    if not verdicts or verdicts == {Verdict.SKIPPED}:
        return Verdict.SKIPPED
    if Verdict.FAILED in verdicts:
        return Verdict.FAILED
    return Verdict.VERIFIED if verdicts == {Verdict.VERIFIED} else Verdict.INCONCLUSIVE


def extract_fields(
    board: BoardIR,
    canonical: CanonicalBoard,
    build_facts: BuildFacts,
    *,
    fidelity_mode: FidelityMode = FidelityMode.TWO_D_ONLY,
    domain_fidelity: dict[str, FidelityMode] | None = None,
    coupled_state: CoupledIterationState | None = None,
    adaptive_max_passes: int = 4,
    convergence_tol: float = 1e-3,
    barrel_only: bool = True,
    via_polygon_sides: int = 12,
) -> FieldModel:
    overrides = {} if domain_fidelity is None else domain_fidelity
    if (
        not isinstance(fidelity_mode, FidelityMode)
        or not isinstance(overrides, dict)
        or overrides.keys() - {"dc", "thermal", "pi", "si", "rf"}
        or any(not isinstance(mode, FidelityMode) for mode in overrides.values())
    ):
        raise AssumptionViolation(HypothesisId.H06, "Invalid fidelity mode or domain")
    for domain in ("dc", "si"):
        mode = overrides.get(domain, FidelityMode.TWO_D_ONLY)
        if mode != FidelityMode.TWO_D_ONLY:
            raise AssumptionViolation(
                HypothesisId.H06,
                f"Unsupported 3D fidelity override for {domain}: {mode.value}; 2d_only is required",
            )
    thermal_2d.validate_thermal_inputs(board)
    if coupled_state is not None and coupled_state.board_id != board.board_id:
        raise AssumptionViolation(HypothesisId.H04, "Coupled state belongs to another board")

    def _mode(domain):
        return overrides.get(domain, fidelity_mode)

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
    results = {}
    pending = {}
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
            fidelity_mode=FidelityMode.TWO_D_ONLY,
            executed_fidelity_mode=FidelityMode.TWO_D_ONLY,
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
            pending[rail.rail_id] = rail, base
            continue
        results[rail.rail_id] = row

    options = dict(passes=adaptive_max_passes, tol=convergence_tol, coupled_state=coupled_state)
    total = Superposition()
    combined = defaultdict(float)
    cross_terms = []
    singles = []
    total_elements = 0
    for group in _rail_groups(pending, adaptive_max_passes):
        if len(group) == 1:
            rail, base = group[0]
            row = solve_rail(board, canonical, rail, base=base, **options)
            results[rail.rail_id] = row
            singles.append(row)
            total_elements += row.mesh_element_count
        else:
            solved_group, cross, elements = solve_rail_group(
                board, canonical, group, combined=combined, total=total, **options
            )
            results.update((row.rail_id, row) for row in solved_group)
            cross_terms.append(cross)
            total_elements += elements
    superposed = None
    if cross_terms:
        for row in singles:
            total.vias.extend(row.via_currents)
            total.drops[row.rail_id] = row.voltage_drop_v
            for cell in row.spatial_joule_heat_map:
                combined[cell.layer_id, cell.x_nm, cell.y_nm] += cell.power_w
        superposed = heat_cells(combined)
    rows = [results[rail.rail_id] for rail in contracts]
    verified = sum(r.verdict == Verdict.VERIFIED for r in rows)
    skipped = sum(r.verdict == Verdict.SKIPPED for r in rows)
    thermal = _thermal(board, canonical, _mode("thermal"), coupled_state, rows, superposed)
    connectivity = _Connectivity(board, canonical, build_facts.connectivity)
    si = _dispatch(board, canonical, "si_routes", FidelityMode.TWO_D_ONLY, extract_si_lines, connectivity)
    pdn = _dispatch(board, canonical, "pdn_ports", _mode("pi"), extract_pdn_ports, connectivity)
    pdn = [
        _pdn_handoff(board, canonical, port, row, rows)
        for port, row in zip(board.contract.pdn_ports, pdn, strict=True)
    ]
    rf = _dispatch(board, canonical, "rf_ports", _mode("rf"), extract_rf_ports, connectivity)
    thermal_rows = [thermal] if thermal is not None else []
    verdict = _overall([*rows, *thermal_rows, *si, *pdn, *rf])
    kcl = max((r.kcl_residual or 0.0 for r in rows), default=0.0)
    solved = any(r.adaptive_passes for r in rows)
    mesher = backend() if solved else "unused"
    gmsh_3d = (thermal is not None and thermal.solver_backend == ELMER_BACKEND) or any(
        row.solver_backend == pdn_palace_3d.PALACE_BACKEND for row in pdn
    )
    used_gmsh = mesher in ("gmsh", "gmsh_2d") or gmsh_3d
    diagnostics = ExtractionDiagnostics(
        mesher_backend="gmsh_3d" if gmsh_3d and not solved else mesher,
        gmsh_random_seed=GMSH_LOCKS["Mesh.RandomSeed"] if used_gmsh else None,
        gmsh_num_threads=GMSH_LOCKS["General.NumThreads"] if used_gmsh else None,
        total_mesh_elements=total_elements,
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
        requested_fidelity_mode=fidelity_mode,
        thermal_field=thermal,
        si_lines=si,
        pdn_ports=pdn,
        rf_ports=rf,
        dc_rails=rows,
        superposed_via_currents=sorted(total.vias, key=lambda v: v.drill_id),
        superposed_rail_voltage_drops_v=dict(total.drops),
        multi_rail_superposed_heat_map=superposed or [],
        multi_rail_cross_term_power_w=math.fsum(cross_terms),
        diagnostics=diagnostics,
        overall_verdict=verdict,
    )
