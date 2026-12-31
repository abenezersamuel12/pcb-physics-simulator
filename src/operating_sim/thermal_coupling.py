"""One externally driven, energy-gated Picard step. State keys are reference designators."""

import json
import math
from collections import defaultdict
from decimal import Decimal

from shapely import Polygon

from common_primitives.pads import (
    courtyard_fallback_ids,
    has_trusted_package_body,
    outer_copper_layer_ids,
    pad_shapely_nm,
    resolve_thermal_pads,
)
from schemas.coupled_state import CoupledIterationState, DeviceThermalResult
from schemas.errors import CandidateViolation, CandidateViolationCode, HypothesisId, Verdict
from schemas.field_model import SpatialHeatCell

from ._common import NUMERIC_ONLY, bounds, require, verified

ENERGY_LIMIT = 1e-6


def _check(condition, message):
    require(condition, message, HypothesisId.H11)


def _ratings(c, part, heat_pads):
    _check(part is None or verified(part, c.part_id), f"{c.refdes}: unverified thermal bundle")
    sheets = (
        [s for s in part.datasheets if s.verdict == Verdict.VERIFIED and s.document_kind == "datasheet"]
        if part else []
    )

    def rating(name, explicit):
        values = {getattr(s, name) for s in sheets} - {None}
        _check(len(values) <= 1, f"{c.refdes}: conflicting {name}")
        catalog = next(iter(values), None)
        if explicit is not None:
            if catalog is not None:
                _check(
                    round(Decimal(str(catalog)) * 1000) == explicit,
                    f"{c.refdes}: explicit {name} conflicts with verified datasheet",
                )
            return explicit / 1000
        return catalog

    bot = rating("r_theta_jc_bot_k_per_w", c.r_theta_jc_bot_mk_per_w)
    pins = [*part.package_pin_map, *(p for s in sheets for p in s.pinout)] if part else []
    expects_pad = any(
        label.casefold().replace(" ", "_") in {"ep", "epad", "thermal_pad", "exposed_pad"}
        for pin in pins
        for label in (pin.role, pin.pin_name)
    )
    _check(
        heat_pads or (c.r_theta_jc_bot_mk_per_w is None and not expects_pad),
        "Powered component declares R_theta_JC_bot or exposed pin without an attached thermal pad",
    )
    top = rating("r_theta_jc_top_k_per_w", c.r_theta_jc_top_mk_per_w)
    jb = rating("r_theta_jb_k_per_w", c.r_theta_jb_mk_per_w)
    limit = rating("tj_max_k", c.tj_max_mk)
    if jb is not None:
        _check(0 < jb < math.inf, f"{c.refdes}: invalid JB")
    if bot is not None:
        _check(0 < bot < math.inf, f"{c.refdes}: invalid JC_bot")
    if heat_pads:
        _check(
            jb is not None and c.thermal_model_kind != "pad_surface_only",
            f"{c.refdes}: verified JB required",
        )
        _check(bot is not None, f"{c.refdes}: verified JC_bot required")
    return bot, jb, top, limit


def _contact(canonical, component, pads):
    """Require positive same-net copper area on an outer face per pad after drilling."""
    if not pads:
        return False
    outer_lids = set(outer_copper_layer_ids(canonical))
    fab = canonical.exact_fab_view
    if not fab.post_drill_copper and not fab.pre_drill_copper:
        # Topology-only legacy fields have no polygon view. Use the per-pad
        # physical island witness, never the component routing flag.
        copper = {
            pid
            for island in canonical.topology.components
            if island.total_area_nm2 > 0
            for pid in island.pad_ids
        }
        return all(p.pad_id in copper and outer_lids.intersection(p.layer_ids) for p in pads)

    def ring(points):
        return [(v.x_nm, v.y_nm) for v in points]

    for pad in pads:
        footprint = pad_shapely_nm(pad)
        faces = outer_lids.intersection(pad.layer_ids)
        if not any(
            footprint.intersection(Polygon(ring(poly.exterior), list(map(ring, poly.holes)))).area > 0
            for sheet in fab.post_drill_copper
            if sheet.layer_id in faces and sheet.net_id == pad.net_id
            for poly in sheet.polygons
        ):
            return False
    return True


def _partitions(field):
    # The frozen ThermalFieldExtraction carries versioned energy receipts in notes.
    result = {}
    for line in field.notes:
        if line.startswith("package.v1 "):
            try:
                cid, qb, qt, case, conductance = json.loads(line.split(" ", 1)[1])
                _check(
                    type(cid) is int
                    and cid > 0
                    and cid not in result
                    and all(map(math.isfinite, (qb, qt, case, conductance)))
                    and case > 0
                    and conductance >= 0,
                    "Invalid package partition",
                )
                result[cid] = qb, qt, case, conductance
            except (TypeError, ValueError, OverflowError) as exc:
                _check(False, f"Malformed package partition {exc}")
    return result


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
    unrated_out: dict[int, float | None] | None = None,
) -> tuple[list[DeviceThermalResult], CoupledIterationState, list[dict]]:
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
            names <= prior_state.device_power_map_w.keys(),
            "Incomplete prior state",
        )
    terminals = {
        (t.component_id, t.terminal_group_id): t.logical_pin_group_id for t in board.contract.terminals
    }
    courtyard_ids = courtyard_fallback_ids(board)
    partitions = _partitions(field)
    results, violations = [], []
    temps, powers = {}, {}
    residual = 0.0
    fixed_power_stable = True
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
        heat_pads = resolve_thermal_pads(terminals, c, require_explicit_group=True, fallback_to_non_nc=False)
        bot, jb, top, limit = _ratings(c, (parts or {}).get(c.part_id), heat_pads)
        pad = _sample(field.pad_temperatures_k, c, heat_pads)
        _check(pad is not None and 0 < pad < math.inf, f"{ref}: missing or invalid coupled pad temperature")
        sink = _case_sink(c, board.thermal_boundary, top)
        split = partitions.pop(c.component_id, None)
        b4_body = (
            c.r_theta_jc_top_mk_per_w
            and c.r_theta_jb_mk_per_w
            and has_trusted_package_body(board, c, courtyard_ids=courtyard_ids)
        )
        nominal = spice.get(ref, c.dissipation_uw / 1e6)
        _check(0 <= nominal < math.inf, f"{ref}: invalid nominal heat input")
        prev = prior_state.device_power_map_w[ref] if prior_state else nominal
        _check(0 <= prev < math.inf, f"{ref}: invalid prior power")
        surface = c.thermal_model_kind == "pad_surface_only"
        if jb is None or surface:
            _check(c.power_temp_coeff_ppm_per_k == 0, f"{ref}: feedback requires junction model")
            _check(sink is None and not b4_body and split is None, f"{ref}: package escape requires junction")
            if pad > ceiling:
                reason = (
                    "Pad surface ceiling exceeded"
                    if surface else "Unrated component pad temperature ceiling exceeded"
                )
                runaway(reason, refdes=ref, pad_k=pad, limit_k=ceiling)
            powers[ref] = nominal
            if nominal != prev:
                powers[ref] = (1 - damping_alpha) * prev + damping_alpha * nominal
                fixed_power_stable &= math.isclose(prev, nominal, rel_tol=ENERGY_LIMIT, abs_tol=1e-12)
            if unrated_out is not None:
                # Only explicit surface models publish the pad sample as their measurement.
                unrated_out[c.component_id] = pad if surface else None
            continue
        _check(not prior_state or ref in prior_state.temperature_field_k, f"{ref}: incomplete prior state")
        old = prior_state.temperature_field_k[ref] if prior_state else ambient
        _check(0 < old < math.inf, f"{ref}: invalid prior state")
        attached = _contact(canonical, c, heat_pads)
        gb = 1 / jb + (1 / bot if attached else 0)
        gt = 1 / top if sink is not None else 0.0
        tj = pad + prev / gb if sink is None else pad + (prev + gt * (sink - pad)) / (gb + gt)
        if field.solver_backend == "thermal_2d_territories" and prev:
            expected = sink is not None or b4_body
            _check(bool(expected) == (split is not None), f"{ref}: missing or unexpected package partition")
        elif field.solver_backend == "elmer_3d_conformal" and prev and sink is not None:
            _check(split is not None, f"{ref}: missing package partition")
        if split is not None:
            qb, qt, sink, gt = split
            tj = pad + qb / gb
            _check(
                top
                and gt <= (1 + 1e-12) / top
                and math.isclose(qb + qt, prev, rel_tol=1e-8, abs_tol=1e-12)
                and math.isclose(tj, sink + qt * top, rel_tol=1e-10, abs_tol=1e-8),
                f"{ref}: inconsistent B4 package partition",
            )
        coefficient = c.power_temp_coeff_ppm_per_k / 1e6
        factor = 1 + coefficient * (tj - c.power_temp_ref_mk / 1000)
        powers[ref] = (1 - damping_alpha) * prev + damping_alpha * nominal * max(0.0, factor)
        _check(0 < tj < math.inf and math.isfinite(powers[ref]), f"{ref}: nonfinite Picard step")
        temps[ref] = tj
        residual = max(residual, abs(tj - old))
        notes = ["JC_bot || JB" if attached else "JB only (no attached bottom thermal pad)"]
        if split is not None:
            notes.append(f"Board {qb:.12g} W, package {qt:.12g} W")
        if bot is None:
            notes.append("JC_bot unavailable (open path).")
        if ref in spice:
            notes.append(
                f"SPICE operating-point power {nominal:.12g} W at {c.power_temp_ref_mk / 1000:g} K reference"
            )
        if top and sink is None:
            notes.append("Top path open. No case sink or modeled package escape.")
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
                r_theta_jc_bot_k_per_w=bot,
                r_theta_jb_k_per_w=jb,
                verdict=verdict,
                error_bounds=bounds("K", tj, field.temp_error_bounds, hypothesis=HypothesisId.H11),
                notes=notes,
            )
        )
    _check(not partitions, "Unmatched B4 package partition")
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
        converged=fixed_power_stable and residual <= tol_k and energy <= ENERGY_LIMIT and not violations,
        thermal_runaway_detected=bool(violations),
    )
    return results, state, violations
