"""One externally driven, energy-gated Picard step. State keys are reference designators."""

import math
import sys
from collections import defaultdict

from schemas.coupled_state import CoupledIterationState, DeviceThermalResult
from schemas.errors import CandidateViolation, CandidateViolationCode, HypothesisId, Verdict
from schemas.field_model import SpatialHeatCell
from schemas.tokens import CoupledThermalResult

from ._common import NUMERIC_ONLY, bounds, require, verified

ENERGY_LIMIT = 1e-6


def _check(condition, message):
    require(condition, message, HypothesisId.H11)


def _ratings(c, part, heat_pads):
    sheets = (
        [s for s in part.datasheets if s.verdict == Verdict.VERIFIED] if verified(part, c.part_id) else []
    )

    def rating(name, explicit):
        if explicit is not None:
            return explicit / 1000
        values = {getattr(s, name) for s in sheets} - {None}
        _check(len(values) <= 1, f"{c.refdes}: conflicting {name}")
        return next(iter(values), None)

    bot = rating("r_theta_jc_bot_k_per_w", c.r_theta_jc_bot_mk_per_w)
    if not heat_pads and bot is not None:
        # A generic case rating alone does not establish an exposed pad.
        pins = [*part.package_pin_map, *(p for s in sheets for p in s.pinout)] if sheets else []
        expects_pad = any(
            label.casefold().replace(" ", "_") in {"ep", "epad", "thermal_pad", "exposed_pad"}
            for pin in pins
            for label in (pin.role, pin.pin_name)
        )
        _check(
            c.r_theta_jc_bot_mk_per_w is None and not expects_pad,
            "Powered component declares R_theta_JC_bot without an attached thermal pad",
        )
    top = rating("r_theta_jc_top_k_per_w", c.r_theta_jc_top_mk_per_w)
    jb = rating("r_theta_jb_k_per_w", c.r_theta_jb_mk_per_w)
    limit = rating("tj_max_k", c.tj_max_mk)
    _check(jb and math.isfinite(jb) and jb > 0, f"{c.refdes}: verified JB required")
    if heat_pads or bot is not None:
        _check(bot and math.isfinite(bot) and bot > 0, f"{c.refdes}: verified JC_bot required")
    return bot, jb, top, limit


def _pads(c, terminals):
    group = c.thermal_pad_group_id
    if group is None:
        return [p for p in c.pads if not p.is_nc and p.is_thermal_pad]
    logical = terminals.get((c.component_id, group), group)
    pads = [p for p in c.pads if not p.is_nc and p.logical_pin_group_id == logical]
    _check(pads, f"{c.refdes}: unresolved thermal pad group {group}")
    return pads


def _sample(mapping, c, heat_pads):
    values = {
        mapping[key] for key in (c.refdes, f"comp:{c.component_id}", str(c.component_id)) if key in mapping
    }
    _check(len(values) <= 1, f"{c.refdes}: inconsistent field aliases")
    if values:
        return values.pop()
    # Use the whole heat source, never a single arbitrarily chosen pin.
    pads = heat_pads or [p for p in c.pads if not p.is_nc]
    keys = [f"pad:{p.pad_id}" for p in pads]
    if keys and all(k in mapping for k in keys):
        _check(
            all(math.isfinite(mapping[k]) and mapping[k] >= 0 for k in keys),
            f"{c.refdes}: invalid pad sample",
        )
        return math.fsum(mapping[k] for k in keys) / len(keys)
    return None


def board_ceiling_k(board):
    contract = board.contract.thermal
    ceiling = (board.stackup.board_tg_mk or 500_000) / 1000
    return min(ceiling, contract.max_board_temp_mk / 1000) if contract else ceiling


def _case_sink(component, boundary, top):
    """A JC rating alone supplies no case-to-air conductance."""
    if boundary is None or top is None:
        return None
    mode = boundary.top_convection_mode if component.side == "top" else boundary.bottom_convection_mode
    if mode != "cold_plate":
        return None
    _check(boundary.cold_plate_temp_mk is not None, "Missing cold plate temperature")
    return boundary.cold_plate_temp_mk / 1000


def _joule(field_model):
    if field_model.multi_rail_superposed_heat_map or field_model.multi_rail_cross_term_power_w != 0.0:
        return field_model.multi_rail_superposed_heat_map
    cells = defaultdict(list)
    for rail in field_model.dc_rails:
        if rail.verdict == Verdict.SKIPPED:
            continue
        for cell in rail.spatial_joule_heat_map:
            cells[cell.layer_id, cell.x_nm, cell.y_nm].append(cell.power_w)
    return [
        SpatialHeatCell(layer_id=layer, x_nm=x, y_nm=y, power_w=math.fsum(p))
        for (layer, x, y), p in sorted(cells.items())
    ]


def evaluate_thermal_coupling(
    board,
    canonical,
    field_model,
    *,
    parts=None,
    spice_powers_w=None,
    prior_state=None,
    max_iterations=12,
    damping_alpha=0.6,
    tol_k=1e-3,
) -> tuple[list[DeviceThermalResult], CoupledIterationState, list[dict], CoupledThermalResult]:
    field = field_model.thermal_field
    _check(field is not None and field.verdict == Verdict.VERIFIED, "Verified coupled thermal field required")
    energy = field.energy_balance_residual
    _check(0 <= energy <= ENERGY_LIMIT, f"Energy balance residual {energy}")
    _check(
        0 < damping_alpha <= 1 and 0 <= tol_k < math.inf and max_iterations >= 1, "Invalid Picard controls"
    )
    ambient = field.ambient_temp_k
    _check(0 < ambient < math.inf, "Invalid ambient temperature")
    contract = board.contract.thermal
    if contract:
        _check(contract.study_id == field.study_id, "Mismatched thermal study")
        _check(
            set(contract.monitored_component_ids) <= {c.component_id for c in board.components},
            "Unknown monitored device",
        )
    spice = spice_powers_w or {}
    components = sorted(
        (c for c in board.components if c.dissipation_uw > 0 or c.refdes in spice),
        key=lambda c: c.component_id,
    )
    names = {c.refdes for c in components}
    _check(len(names) == len(components), "Duplicate thermal designator")
    if prior_state:
        _check(
            prior_state.board_id == board.board_id and prior_state.iteration_idx < max_iterations,
            "Wrong board or exhausted Picard budget",
        )
        _check(
            names <= prior_state.temperature_field_k.keys()
            and names <= prior_state.device_power_map_w.keys(),
            "Incomplete prior state",
        )
    terminals = {
        (t.component_id, t.terminal_group_id): t.logical_pin_group_id for t in board.contract.terminals
    }
    copper = {p for island in canonical.topology.components for p in island.pad_ids}
    detached = {a.component_id for a in canonical.topology.component_attachments if not a.attached}
    results, violations = [], []
    temps, powers = {}, {}
    residual = 0.0
    ceiling = board_ceiling_k(board)

    def runaway(reason, **context):
        violations.append(
            CandidateViolation(CandidateViolationCode.CV_THERMAL_RUNAWAY, reason, context).to_dict()
        )

    if prior_state and prior_state.thermal_runaway_detected:
        runaway("Prior runaway persists")
    for peak in (field.max_board_temp_k, field.transient_peak_temp_k):
        if peak is not None:
            _check(0 < peak < math.inf, "Invalid board peak temperature")
            if peak > ceiling:
                runaway("Board temperature ceiling exceeded", peak_k=peak, limit_k=ceiling)
    for c in components:
        ref = c.refdes
        heat_pads = _pads(c, terminals)
        bot, jb, top, limit = _ratings(c, (parts or {}).get(c.part_id), heat_pads)
        pad = _sample(field.pad_temperatures_k, c, heat_pads)
        _check(pad is not None and 0 < pad < math.inf, f"{ref}: missing or invalid coupled pad temperature")
        attached = (
            bool(heat_pads) and c.component_id not in detached and all(p.pad_id in copper for p in heat_pads)
        )
        gb = 1 / jb + (1 / bot if attached else 0)
        sink = _case_sink(c, board.thermal_boundary, top)
        gt = 1 / top if sink is not None else 0.0
        nominal = spice.get(ref, c.dissipation_uw / 1e6)
        _check(0 <= nominal < math.inf, f"{ref}: invalid nominal heat input")
        prev = prior_state.device_power_map_w[ref] if prior_state else nominal
        old = prior_state.temperature_field_k[ref] if prior_state else ambient
        _check(0 <= prev < math.inf and 0 < old < math.inf, f"{ref}: invalid prior state")
        tj = pad + prev / gb if sink is None else pad + (prev + gt * (sink - pad)) / (gb + gt)
        coefficient = c.power_temp_coeff_ppm_per_k / 1e6
        factor = 1 + coefficient * (tj - c.power_temp_ref_mk / 1000)
        powers[ref] = (1 - damping_alpha) * prev + damping_alpha * nominal * max(0.0, factor)
        _check(0 < tj < math.inf and math.isfinite(powers[ref]), f"{ref}: nonfinite Picard step")
        temps[ref] = tj
        residual = max(residual, abs(tj - old))
        notes = ["JC_bot || JB" if attached else "JB only (no attached bottom thermal pad)"]
        if bot is None:
            # The v1 result requires a finite positive float even for an absent path.
            notes.append("JC_bot unavailable. Maximum finite float marks the open path.")
        if ref in spice:
            notes.append(
                f"SPICE operating-point power {nominal:.12g} W at {c.power_temp_ref_mk / 1000:g} K reference"
            )
        if top and sink is None:
            notes.append("Top path open. No cold plate on the component side.")
        if field.temp_error_bounds is None:
            notes.append(NUMERIC_ONLY)
        rb = _sample(field.r_theta_board_k_per_w, c, heat_pads)
        if rb is None:
            notes.append("Package gain only. Board resistance unavailable.")
        else:
            _check(0 <= rb < math.inf, f"{ref}: invalid board resistance")
        # Board spreading resistance belongs in the small-signal gain only.
        # Its steady rise is already present in the B4 pad temperature.
        total = 1 / (gt + 1 / (1 / gb + (rb if rb is not None else 0)))
        gain = nominal * coefficient * total if factor >= 0 else 0.0
        unsafe = max(pad, tj) > ceiling or gain >= 1
        if unsafe:
            runaway(
                "Temperature ceiling or feedback gain reached",
                refdes=ref,
                t_junction_k=tj,
                pad_k=pad,
                gain=gain,
            )
        margin = limit - tj if limit is not None else None
        verdict = Verdict.INCONCLUSIVE if margin is None else Verdict.VERIFIED
        if unsafe or (margin is not None and margin < 0):
            verdict = Verdict.FAILED
        results.append(
            DeviceThermalResult(
                component_id=c.component_id,
                refdes=ref,
                part_id=c.part_id,
                power_w=prev,
                t_board_pad_k=pad,
                t_junction_k=tj,
                t_case_top_k=sink,
                tj_max_k=limit,
                margin_k=margin,
                r_theta_jc_bot_k_per_w=bot if bot is not None else sys.float_info.max,
                r_theta_jb_k_per_w=jb,
                verdict=verdict,
                error_bounds=bounds("K", tj, field.temp_error_bounds, hypothesis=HypothesisId.H11),
                notes=notes,
            )
        )
    # The first residual is against ambient. Compare only real successive steps.
    if prior_state and prior_state.iteration_idx >= 2 and residual > max(tol_k, prior_state.residual_k):
        runaway("Growing junction residual", prior_k=prior_state.residual_k, residual_k=residual)
    state = CoupledIterationState(
        board_id=board.board_id,
        iteration_idx=prior_state.iteration_idx + 1 if prior_state else 1,
        max_iterations=max_iterations,
        damping_alpha=damping_alpha,
        residual_k=residual,
        energy_balance_residual=energy,
        temperature_field_k=temps,
        device_power_map_w=powers,
        spatial_temp_map_k=field.spatial_temp_map_k,
        spatial_joule_heat_map=_joule(field_model)
        if contract is None or contract.couple_dc_joule_heat
        else [],
        converged=residual <= tol_k and energy <= ENERGY_LIMIT and not violations,
        thermal_runaway_detected=bool(violations),
    )
    return results, state, violations, CoupledThermalResult(energy_balance_residual=energy)
