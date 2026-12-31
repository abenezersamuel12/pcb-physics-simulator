"""B6 field/operating-point coordination and closed-world observable accounting."""

from collections import Counter, defaultdict
import hashlib
import json
import math
from pathlib import Path

from schemas.board_ir import ThermalBoundarySpec
from schemas.coupled_state import PhysicsMetric
from schemas.errors import (
    AssumptionViolation,
    CandidateViolation,
    FidelityMode,
    InfraViolation,
    InfraViolationCode,
    SkipReason,
    Verdict,
)
from schemas.facts_bundle import InfraEventRecord
from schemas.field_model import ErrorDecomposition, ThermalFieldExtraction
from schemas.part_bundle import PartBundle, PartCatalogEntry, PartCatalogManifest

_BUILD = ("connectivity", "insulation", "dfm", "rf_keepouts")
_OPEN = SkipReason.SKIPPED_BY_CONNECTIVITY_FAILURE
_OUTAGE = SkipReason.INFRA_OUTAGE
_INVALID = SkipReason.SCHEMA_INVALID
_BAD = InfraViolationCode.IV_ACCOUNTING
_OK, _FAIL = Verdict.VERIFIED, Verdict.FAILED


def infra_event(stage, message, code=InfraViolationCode.IV_OUTAGE, clean=True, zombies=0):
    return InfraEventRecord(
        code=code, stage=stage, message=message, worker_killed_cleanly=clean, zombies_remaining=zombies
    )


def check_source(result, board, canonical):
    if result.board_id != board.board_id or result.board_ir_sha256 != canonical.board_ir_sha256:
        raise InfraViolation("IV-ACCOUNTING", "Stage returned facts for a different input")
    return result


def build_states(board, build, states, events):
    for name in _BUILD:
        value = getattr(build, name).verdict
        states["build:" + name] = value if value in (_OK, _FAIL) else _INVALID
    if (
        build.insulation.verdict == Verdict.SKIPPED
        and build.insulation.skip_reason == SkipReason.NOT_APPLICABLE_SELV
        and build.insulation.voltage_regime == "SELV_NO_BARRIER"
        and not board.voltage_domains.galvanic_barriers
        and board.voltage_domains.voltage_regime != "BARRIER_RATED"
    ):
        states["build:insulation"] = SkipReason.NOT_APPLICABLE_SELV
    for key in states:
        if not key.startswith(("build:", "dc:")):
            states[key] = None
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
        events.append(infra_event("connectivity", "Missing, extra or duplicate rail status", _BAD))
    for rail in board.contract.dc_rails:
        status = statuses.get(rail.rail_id)
        key = "dc:" + rail.rail_id
        nets = (rail.supply_net_id, rail.return_net_id)
        if blocked.intersection(nets) or (
            status
            and (
                status.verdict == _FAIL
                or not (
                    status.source_to_load_connected
                    and status.return_connected
                    and status.sense_terminals_connected
                    and not status.disconnected_terminal_group_ids
                )
            )
        ):
            states[key], states["build:connectivity"] = _OPEN, _FAIL
        elif status and (status.supply_net_id, status.return_net_id) != nets:
            events.append(infra_event("connectivity", f"Net mismatch for {key}", _BAD))
        elif counts[rail.rail_id] == 1 and status.verdict == _OK:
            states[key] = None  # Pending B4.


def _qualified(r):
    values = (
        r.supply_resistance_ohm,
        r.return_resistance_ohm,
        r.loop_resistance_ohm,
        r.voltage_drop_v,
        r.copper_loss_w,
        r.max_via_current_density_a_per_mm2,
        r.kcl_residual,
        r.joule_residual,
        *(v.voltage_diff_v for v in r.sense_voltages),
    )
    return (
        r.skip_reason == SkipReason.NONE
        and all(x is not None and math.isfinite(x) for x in values)
        and r.resistance_error_bounds is not None
        and r.voltage_drop_error_bounds is not None
        and r.copper_loss_error_bounds is not None
        and r.max_via_current_density_error_bounds is not None
        and max(r.kcl_residual, r.joule_residual) <= 1e-7
    )


def _executed(row):
    return row.executed_fidelity_mode or row.fidelity_mode


def _valid_mode(domain, row, config):
    if domain in ("dc", "si"):
        return row.fidelity_mode == _executed(row) == FidelityMode.TWO_D_ONLY
    requested = config.domain_fidelity.get(domain, config.fidelity_mode)
    if (
        domain == "thermal"
        and requested == FidelityMode.TWO_D_PLUS_3D_ROI
        and row.crop_box is None
        and _executed(row) == FidelityMode.FULL_3D
    ):
        return row.fidelity_mode in (requested, FidelityMode.FULL_3D)
    return row.fidelity_mode == _executed(row) == requested


def _reconcile_dc(board, fields, states, events, config):
    nets = {"dc:" + r.rail_id: (r.supply_net_id, r.return_net_id) for r in board.contract.dc_rails}
    counts = Counter("dc:" + r.rail_id for r in fields.dc_rails)
    pending = {k for k in nets if states[k] is None}
    if set(counts) - nets.keys() or pending - counts.keys() or any(n > 1 for n in counts.values()):
        events.append(infra_event("dc_2d", "Missing, extra or duplicate DC result", _BAD))
    for r in fields.dc_rails:
        key = "dc:" + r.rail_id
        if (
            nets.get(key) != (r.supply_net_id, r.return_net_id)
            or r.observable_key != key
            or not _valid_mode("dc", r, config)
            or (r.verdict == _OK and not _qualified(r))
        ):
            events.append(
                infra_event("dc_2d", f"Invalid identity, bounds, values or residuals for {key}", _BAD)
            )
        elif key in pending and counts[key] == 1:
            if r.verdict in (_OK, _FAIL):
                states[key] = r.verdict
            elif r.skip_reason != SkipReason.NONE:
                states[key] = r.skip_reason
            else:
                events.append(infra_event("dc_2d", f"Missing skip reason for {key}", _BAD))
        elif r.verdict == _OK:
            events.append(infra_event("dc_2d", f"Unexpected verified result for {key}", _BAD))


def _dc_metrics(fields, states):
    metrics = []
    for rail in fields.dc_rails if fields else ():
        key = "dc:" + rail.rail_id
        state = states.get(key)
        if not isinstance(state, Verdict) and (state != rail.skip_reason or rail.verdict == _OK):
            continue  # Never publish a rejected result as a verified measurement.
        values = [
            ("loop_resistance_ohm", rail.loop_resistance_ohm, "ohm", rail.resistance_error_bounds),
            ("voltage_drop_v", rail.voltage_drop_v, "V", rail.voltage_drop_error_bounds),
            ("copper_loss_w", rail.copper_loss_w, "W", rail.copper_loss_error_bounds),
            (
                "max_via_current_density_a_per_mm2",
                rail.max_via_current_density_a_per_mm2,
                "A/mm²",
                rail.max_via_current_density_error_bounds,
            ),
        ]
        values.extend(
            ("sense:" + v.label, v.voltage_diff_v, "V", v.error_bounds) for v in rail.sense_voltages
        )
        for name, value, unit, bounds in values:
            metrics.append(
                PhysicsMetric(
                    key=f"{key}:{name}",
                    domain="dc",
                    value=value,
                    unit=unit,
                    method="field_extractor",
                    fidelity_mode=rail.fidelity_mode,
                    executed_fidelity_mode=_executed(rail),
                    verdict=state if isinstance(state, Verdict) else rail.verdict,
                    skip_reason=rail.skip_reason,
                    error_bounds=bounds,
                )
            )
    return metrics


def _contracts(contract):
    yield "dc", contract.dc_rails, "rail_id"
    yield "thermal", [contract.thermal] if contract.thermal else [], "study_id"
    yield "si", contract.si_routes, "route_id"
    yield "pi", contract.pdn_ports, "port_id"
    yield "rf", contract.rf_ports, "port_id"


def expected_ids(board):
    keys = ["build:" + name for name in _BUILD]
    for domain, rows, attr in _contracts(board.contract):
        ids = sorted(getattr(row, attr) for row in rows)
        if len(set(ids)) != len(ids):
            raise CandidateViolation("CV-SCHEMA", f"Duplicate {domain} {attr}")
        keys.extend(f"{domain}:{name}" for name in ids)
    return keys


def load_parts_catalog(catalog_dir: str | Path) -> dict[str, PartBundle]:
    """Verify all referenced bytes and metadata before exposing unambiguous aliases."""
    return read_catalog(catalog_dir)[0]


def read_catalog(catalog_dir, snapshot=None):
    """Optionally stage only the files listed by the manifest for a read-only VM mount."""

    def read(relative):
        target = (root / relative).resolve(strict=True)
        if (
            Path(relative).is_absolute()
            or ".." in Path(relative).parts
            or not target.is_relative_to(root)
            or not target.is_file()
        ):
            raise ValueError("Invalid catalog path")
        data = target.read_bytes()
        if snapshot is not None:
            dest = snapshot / relative
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            dest.chmod(0o644)
        return data

    try:
        if not catalog_dir:
            raise ValueError("Empty catalog path")
        root = Path(catalog_dir).resolve(strict=True)
        raw_manifest = read("catalog_manifest.json")
        manifest = PartCatalogManifest.model_validate_json(raw_manifest)
        parts = {}
        common = PartBundle.model_fields.keys() & PartCatalogEntry.model_fields.keys()
        for entry in manifest.entries:
            data = read(entry.bundle_relpath)
            if hashlib.sha256(data).hexdigest() != entry.bundle_sha256:
                raise InfraViolation("IV-REPLAY-DRIFT", f"Catalog SHA-256 mismatch: {entry.part_id}")
            part = PartBundle.model_validate_json(data)
            if part.part_id in parts or part.model_dump(include=common) != entry.model_dump(include=common):
                raise ValueError("Duplicate or inconsistent part identity")
            parts[part.part_id] = part
        counts = Counter(p.overall_verdict for p in parts.values())
        if (len(parts), counts[_OK], counts[_FAIL], counts[Verdict.INCONCLUSIVE]) != (
            manifest.total_parts,
            manifest.verified_parts,
            manifest.failed_parts,
            manifest.inconclusive_parts,
        ):
            raise ValueError("Inconsistent manifest counts")
    except (ValueError, OSError, RuntimeError, RecursionError) as exc:
        raise AssumptionViolation("H-02", "Missing, unsafe or invalid parts catalog") from exc
    owners = {}
    for part in parts.values():
        for key in (part.part_id, part.mpn, *part.aliases):
            if key and key.strip():
                owners.setdefault(key.casefold(), set()).add(part.part_id)
    index = parts.copy()
    for part in parts.values():
        for key in (part.mpn, *part.aliases):
            if key and key.strip() and len(owners[key.casefold()]) == 1:
                index.setdefault(key, part)
    return index, hashlib.sha256(raw_manifest).hexdigest()


def _validate(result, board, build):
    if result.board_id != board.board_id or result.board_ir_sha256 != build.board_ir_sha256:
        raise InfraViolation(_BAD, "Solver returned facts for a different input")
    try:
        json.dumps(result.model_dump(mode="json"), allow_nan=False)
    except ValueError as exc:
        raise InfraViolation(_BAD, "Non-finite solver output") from exc


def _extract(board, canonical, build, config, extractor, state):
    options = dict(
        fidelity_mode=config.fidelity_mode,
        adaptive_max_passes=config.adaptive_max_passes,
        convergence_tol=config.convergence_tol,
        barrel_only=config.barrel_only,
        via_polygon_sides=config.via_polygon_sides,
    )
    if extractor is None:
        import field_extractor.extractor as extractor

    if config.domain_fidelity:
        options["domain_fidelity"] = config.domain_fidelity
    if state is not None:
        options["coupled_state"] = state
    return extractor.extract_fields(board, canonical, build, **options)


def _runaway(physics):
    violations = list(physics.candidate_violations)
    if not any(v.get("code") == "CV-THERMAL-RUNAWAY" for v in violations):
        violations.append(CandidateViolation("CV-THERMAL-RUNAWAY", "Thermal runaway detected").to_dict())
    return physics.model_copy(
        update=dict(thermal_runaway_detected=True, overall_verdict=_FAIL, candidate_violations=violations)
    )


def _operating_point(operating, board, canonical, fields, **controls):
    """B5 consumes absolute ohms. Defer Palace's relative impedance bound until Zpeak is known."""
    relative = {
        r.port_id: r.impedance_error_bounds
        for r in fields.pdn_ports
        if r.verdict == _OK and r.impedance_error_bounds and r.impedance_error_bounds.unit == "%"
    }
    if relative:
        ports = [
            r.model_copy(update={"impedance_error_bounds": None}) if r.port_id in relative else r
            for r in fields.pdn_ports
        ]
        fields = fields.model_copy(update={"pdn_ports": ports})
    physics = operating.simulate_operating_point(board, canonical, fields, **controls)
    if not relative:
        return physics

    from operating_sim.simulator import NUMERIC_ONLY_NOTE

    updates = {}
    for result in physics.pdn_impedances:
        pct = relative.get(result.port_id)
        if pct is None or result.z_peak_ohm is None or result.error_bounds is None:
            continue
        absolute = result.error_bounds
        if absolute.unit != "ohm":
            raise AssumptionViolation("H-03", "PDN peak uncertainty must be in ohms")
        scale = result.z_peak_ohm / 100
        terms = {
            name: getattr(absolute, name) + scale * getattr(pct, name)
            for name in ("e_numerical", "e_model", "e_dimensional", "e_input")
        }
        rule = "l1" if "l1" in (pct.combination_rule, absolute.combination_rule) else "rss"
        total = sum(terms.values()) if rule == "l1" else math.hypot(*terms.values())
        updates[result.observable_key] = ErrorDecomposition(
            **terms, unit="ohm", e_total=total, combination_rule=rule
        )

    def annotate(row, key):
        if key not in updates:
            return row
        note = "B6 added B4 relative impedance uncertainty at Zpeak to the B5 numerical bound."
        notes = [n for n in row.notes if n != NUMERIC_ONLY_NOTE]
        return row.model_copy(update=dict(error_bounds=updates[key], notes=[*notes, note]))

    return physics.model_copy(
        update=dict(
            pdn_impedances=[annotate(p, p.observable_key) for p in physics.pdn_impedances],
            metrics=[annotate(m, m.key) if m.domain == "pi" else m for m in physics.metrics],
        )
    )


def solve_fields(board, canonical, build, states, config, extractor, operating, parts):
    """B5 damps device powers. B6 closes the loop against successive B4 copper temperatures."""
    contract = board.contract
    models = any(
        (part := parts.get(c.part_id)) and (part.spice_models or part.ibis_endpoints)
        for c in board.components
    )
    if operating is None and (contract.thermal or contract.pdn_ports or models):
        import operating_sim.simulator as operating
    if operating is None and None not in states.values():
        return None, None, None

    if contract.thermal and board.thermal_boundary is None:
        # Materialize the stackup default for B4 solvers that otherwise create
        # their own default boundary. Leave the canonical input unchanged.
        boundary = ThermalBoundarySpec(ambient_temp_mk=board.stackup.ambient_temp_mk)
        board = board.model_copy(update={"thermal_boundary": boundary})
    prior = feedback = previous = None
    limit, tol = config.max_electrothermal_iters, config.electrothermal_tol_k
    for step in range(1, limit + 1):
        fields = _extract(board, canonical, build, config, extractor, feedback)
        _validate(fields, board, build)
        if fields.fidelity_mode != config.fidelity_mode or fields.requested_fidelity_mode not in (
            None,
            config.fidelity_mode,
        ):
            raise InfraViolation(_BAD, "Field fidelity mode mismatch")
        if operating is None:
            return fields, None, None

        thermal = fields.thermal_field
        if contract.thermal and thermal is None:
            # Give B5 an explicit skip so independent PDN and circuit cases still run.
            study = contract.thermal.study_id
            mode = config.domain_fidelity.get("thermal", config.fidelity_mode)
            thermal = ThermalFieldExtraction(
                study_id=study,
                observable_key=f"thermal:{study}",
                verdict=Verdict.SKIPPED,
                skip_reason=_OUTAGE,
                solver_backend="unavailable",
                fidelity_mode=mode,
                executed_fidelity_mode=mode,
                ambient_temp_k=board.thermal_boundary.ambient_temp_mk / 1000,
                notes=["B4 returned no thermal field"],
            )
            fields = fields.model_copy(update={"thermal_field": thermal})
        try:
            physics = _operating_point(
                operating,
                board,
                canonical,
                fields,
                parts=parts,
                prior_state=prior,
                max_iterations=limit,
                damping_alpha=config.damping_alpha,
                tol_k=tol,
            )
        except AssumptionViolation as error:
            # Retain this iteration's validated extraction, never a previous B5 result.
            return fields, None, error
        _validate(physics, board, build)
        state = physics.final_coupled_state
        if state and state.board_id != board.board_id:
            raise InfraViolation(_BAD, "Coupled state board mismatch")
        if physics.thermal_runaway_detected or (state and state.thermal_runaway_detected):
            return fields, _runaway(physics), None
        if not contract.thermal or thermal.verdict != _OK or state is None:
            return fields, physics, None

        mean, peak = thermal.mean_board_temp_k, thermal.max_board_temp_k
        if mean is None or peak is None:
            raise InfraViolation(_BAD, "Missing verified board temperatures")
        cells = thermal.spatial_temp_map_k
        temperatures = {(c.layer_id, c.x_nm, c.y_nm): c.temp_k for c in cells}
        if len(temperatures) != len(cells):
            raise InfraViolation(_BAD, "Duplicate spatial temperature cell")
        delta = 0.0
        if previous:
            delta = max(abs(mean - previous[0]), abs(peak - previous[1]))
            if temperatures.keys() != previous[2].keys():
                raise InfraViolation(_BAD, "Spatial temperature grid changed during Picard iteration")
            for key, temp in temperatures.items():
                delta = max(delta, abs(temp - previous[2][key]))
        elif any(r.verdict != Verdict.SKIPPED for r in fields.dc_rails):
            # The first DC solve uses the stackup's reference resistivity.
            reference = board.stackup.copper_rho_ref_temp_mk / 1000.0
            delta = abs(mean - reference)
            for temp in temperatures.values():
                delta = max(delta, abs(temp - reference))
        # The first junction residual compares against ambient, not a prior solve.
        # A changed heat source must reach B4 even if that residual is zero.
        power_shift = False
        if step == 1:
            for component in board.components:
                if component.dissipation_uw > 0 or component.refdes in state.device_power_map_w:
                    updated = state.device_power_map_w.get(component.refdes)
                    if updated is None:
                        raise InfraViolation(_BAD, f"Missing coupled power for {component.refdes}")
                    nominal = component.dissipation_uw * 1e-6
                    power_shift |= not math.isclose(updated, nominal, rel_tol=1e-12)
        if state.converged and delta <= tol and not power_shift:
            return fields, physics, None
        if step == limit:
            final = state.model_copy(update=dict(converged=False, residual_k=max(delta, state.residual_k)))
            verdict = _FAIL if physics.overall_verdict == _FAIL else Verdict.INCONCLUSIVE
            physics = physics.model_copy(update=dict(final_coupled_state=final, overall_verdict=verdict))
            return fields, physics, None
        previous, prior = (mean, peak, temperatures), state
        # Keep junction keys out of the copper namespace. Older DC solvers
        # consume layer means, spatial solvers receive the full cell map.
        copper = {"board:mean": mean}
        layers = defaultdict(list)
        for cell in cells:
            layers[cell.layer_id].append(cell.temp_k)
        for layer, values in layers.items():
            copper[f"layer:{layer}"] = math.fsum(values) / len(values)
        feedback = state.model_copy(update={"temperature_field_k": copper, "spatial_temp_map_k": cells})


def _field_rows(fields):
    return {
        "thermal": [fields.thermal_field] if fields.thermal_field else [],
        "si": fields.si_lines,
        "pi": fields.pdn_ports,
        "rf": fields.rf_ports,
    }


def _valid_key(key, row):
    # Palace names its upstream observable pdn:<id>. The ledger always uses pi:<id>.
    return row.observable_key == key or (key.startswith("pi:") and row.observable_key == "pdn:" + key[3:])


def _qualified_field(domain, row):
    if domain == "thermal":
        return (
            row.temp_error_bounds is not None
            and row.mean_board_temp_k is not None
            and row.max_board_temp_k is not None
        )
    if domain == "si":
        return (
            row.z0_error_bounds is not None
            and row.z0_ohm is not None
            and (row.companion_net_id is None or row.z_diff_ohm is not None)
        )
    if domain == "pi":
        return (
            row.impedance_error_bounds is not None
            and row.l_loop_h is not None
            and row.l_loop_h > 0
            and row.c_diff_f is not None
            and row.c_diff_f > 0
        )
    return (
        row.rf_error_bounds is not None
        and row.f_res_ghz is not None
        and row.s11_min_db is not None
        and (row.kurokawa_max_sv is None or row.kurokawa_max_sv <= 1.02)
    )


def _assessment(row, qualified):
    if row.verdict == _FAIL:
        return _FAIL
    if row.verdict == _OK:
        return _OK if qualified and row.skip_reason == SkipReason.NONE else _INVALID
    if row.skip_reason != SkipReason.NONE:
        return row.skip_reason
    return Verdict.INCONCLUSIVE if row.verdict == Verdict.INCONCLUSIVE else _INVALID


def reconcile_results(board, fields, physics, states, events, config, *, operating_failed=False):
    def invalid(key):
        events.append(infra_event("multiphysics", f"Missing, duplicate or invalid result for {key}", _BAD))
        if key in states:
            states[key] = _INVALID

    _reconcile_dc(board, fields, states, events, config)
    results = _field_rows(fields)
    identity = {"si": ("net_id", "companion_net_id"), "pi": ("supply_net_id", "return_net_id")}
    for domain, specs, attr in _contracts(board.contract):
        if domain == "dc":
            continue
        rows = results[domain]
        by_id = {getattr(r, attr): r for r in rows}
        counts = Counter(getattr(r, attr) for r in rows)
        for spec in specs:
            name = getattr(spec, attr)
            key = f"{domain}:{name}"
            row = by_id.pop(name, None)
            if (
                counts[name] != 1
                or not _valid_key(key, row)
                or any(getattr(row, n) != getattr(spec, n) for n in identity.get(domain, ()))
                or not _valid_mode(domain, row, config)
            ):
                invalid(key)
                continue
            states[key] = _assessment(row, _qualified_field(domain, row))
            if states[key] == _INVALID:
                invalid(key)
        for name in sorted(by_id):
            invalid(f"{domain}:{name}")

    study = board.contract.thermal
    thermal = fields.thermal_field
    if physics is None:
        # DC-only requests can complete in B4 without requesting an operating point.
        needs_dc = operating_failed or study or board.contract.pdn_ports
        dependent = ("thermal:", "pi:", "dc:") if needs_dc else ("thermal:", "pi:")
        for key in states:
            if key.startswith(dependent) and states[key] == _OK:
                states[key] = Verdict.INCONCLUSIVE
        return
    for case in physics.operating_points:
        key = "dc:" + case.case_id
        if states.get(key) == _OK and case.verdict != _OK:
            states[key] = _FAIL if case.verdict == _FAIL else Verdict.INCONCLUSIVE
    if (
        study and study.couple_dc_joule_heat and thermal
        and thermal.verdict == Verdict.SKIPPED
        and thermal.skip_reason == SkipReason.COMPLEXITY_CAP_EXCEEDED
    ):
        for key in states:
            if key.startswith("dc:") and states[key] == _OK:
                states[key] = Verdict.INCONCLUSIVE
    expected = {p.port_id for p in board.contract.pdn_ports}
    ports = {p.port_id: p for p in physics.pdn_impedances}
    counts = Counter(p.port_id for p in physics.pdn_impedances)
    extra = ports.keys() - expected
    for name in sorted(extra):
        invalid("pi:" + name)
    for name in sorted(expected):
        key = "pi:" + name
        if extra or counts[name] != 1:
            invalid(key)
            continue
        port = ports[name]
        status = _assessment(port, port.z_peak_ohm is not None and port.error_bounds is not None)
        if not _valid_key(key, port) or status == _INVALID:
            invalid(key)
        elif states[key] == _OK or (status == _FAIL and states[key] != _INVALID):
            states[key] = status

    if study:
        key = "thermal:" + study.study_id
        peak = thermal.max_board_temp_k if thermal else None
        devices = {r.verdict for r in physics.device_thermals}
        state = physics.final_coupled_state
        if (
            physics.thermal_runaway_detected
            or _FAIL in devices
            or (peak is not None and peak > study.max_board_temp_mk / 1000)
        ):
            states[key] = _FAIL
        elif states[key] == _OK and (
            devices - {_OK} or physics.unverified_thermal_refdes or not state or not state.converged
        ):
            states[key] = Verdict.INCONCLUSIVE


def _device_status(physics, status):
    # A missing rating on another part does not invalidate a converged measurement.
    state = physics.final_coupled_state
    if status == Verdict.INCONCLUSIVE and state and state.converged and (
        physics.unverified_thermal_refdes or any(d.verdict != _OK for d in physics.device_thermals)
    ):
        return _OK
    return status


def _physics_metrics(physics, states):
    """Resolve aliases against the ledger, including IDs containing colons."""
    owners = {}
    for key in states:
        owners[key] = key
        if key.startswith("pi:"):
            owners["pdn:" + key[3:]] = key
        elif key.startswith("thermal:"):
            owners["thermal"] = key
    for metric in physics.metrics:
        name = metric.key
        if metric.domain == "dc" and not name.startswith("dc:"):
            name = "dc:" + name
        while name and name not in owners:
            name = name.rpartition(":")[0]
        if not name:
            # Circuit cases do not have their own H-07 contract IDs.
            if metric.key.startswith(("op:", "spice:", "ibis:")):
                yield metric
            continue
        status = states[owners[name]]
        if not isinstance(status, Verdict):
            continue
        if (
            metric.domain == "thermal"
            and metric.key != owners[name]
            and metric.key.endswith((":tj", ":margin", ":pad_temp"))
        ):
            status = _device_status(physics, status)
        if metric.verdict == _OK and status != _OK:
            metric = metric.model_copy(update={"verdict": status})
        yield metric


def pdn_parameter_bounds(port, contract, unit, value):
    """Propagate B4's fractional extraction uncertainty to each static parameter."""
    bounds = port.impedance_error_bounds
    if bounds is None or value is None:
        return None
    if bounds.unit == "%":
        reference = 100.0
    elif bounds.unit == "ohm":
        if port.r_dc_ohm is None or not 0 < port.r_dc_ohm < math.inf:
            return None
        # Undo B4's scaling at the *bare* peak. A decap-loaded peak would
        # make a static L/C uncertainty depend on the choice of capacitors.
        from field_extractor.extractor import bare_pdn_peak_ohm

        if not contract or not port.l_loop_h or not port.c_diff_f:
            return None
        reference = bare_pdn_peak_ohm(contract, port.r_dc_ohm, port.l_loop_h, port.c_diff_f)
        if not math.isfinite(reference) or reference <= 0:
            return None
    else:
        return None
    return ErrorDecomposition(
        unit=unit,
        combination_rule=bounds.combination_rule,
        **{k: v * value / reference for k, v in bounds.model_dump().items() if k.startswith("e_")},
    )


def collect_metrics(fields, states, physics, board):
    if not fields:
        return []
    metrics = {m.key: m for m in _dc_metrics(fields, states)}
    if physics:
        for m in _physics_metrics(physics, states):
            if m.executed_fidelity_mode is None:
                m = m.model_copy(update={"executed_fidelity_mode": m.fidelity_mode})
            metrics.setdefault(m.key, m)

    def add(key, name, row, unit, bounds, *, extraction=None, method=None):
        domain = key.split(":", 1)[0]
        status = states.get(key)
        if not isinstance(status, Verdict) or row.verdict == Verdict.SKIPPED:
            return
        value = getattr(row, name)
        if value is None:
            return
        metric_key = f"{key}:{name}"
        if metric_key in metrics:
            return
        # Preserve upstream units (% and |S| in particular), never relabel them as absolute errors.
        metrics[metric_key] = PhysicsMetric(
            key=metric_key,
            domain=domain,
            value=value,
            unit=unit,
            error_bounds=bounds,
            method=method or row.solver_backend,
            fidelity_mode=(extraction or row).fidelity_mode,
            executed_fidelity_mode=_executed(extraction or row),
            provenance_tier=board.stackup.provenance,
            verdict=status if row.verdict == _OK else row.verdict,
            skip_reason=getattr(row, "skip_reason", SkipReason.NONE),
            notes=row.notes,
        )

    for line in fields.si_lines:
        for name in ("z0_ohm", "z_diff_ohm"):
            add("si:" + line.route_id, name, line, "ohm", line.z0_error_bounds)
    port_fields = {}
    contracts = {p.port_id: p for p in board.contract.pdn_ports}
    for port in fields.pdn_ports:
        port_fields[port.port_id] = port
        for name, unit in (("l_loop_h", "H"), ("c_diff_f", "F")):
            bounds = pdn_parameter_bounds(port, contracts.get(port.port_id), unit, getattr(port, name))
            add("pi:" + port.port_id, name, port, unit, bounds)
    for port in fields.rf_ports:
        for name, unit in (("f_res_ghz", "GHz"), ("s11_min_db", "dB"), ("realized_gain_dbi", "dBi")):
            add("rf:" + port.port_id, name, port, unit, port.rf_error_bounds)
    thermal = fields.thermal_field
    if thermal:
        key = "thermal:" + thermal.study_id
        add(key, "max_board_temp_k", thermal, "K", thermal.temp_error_bounds)
        if physics and states.get(key) in (_OK, _FAIL, Verdict.INCONCLUSIVE):
            for device in physics.device_thermals:
                for name, value in (("tj", device.t_junction_k), ("margin", device.margin_k)):
                    if value is not None:
                        metric_key = f"thermal:{device.refdes}:{name}"
                        metrics.setdefault(
                            metric_key,
                            PhysicsMetric(
                                key=metric_key,
                                domain="thermal",
                                value=value,
                                unit="K",
                                verdict=(
                                    _device_status(physics, states[key])
                                    if device.verdict == _OK else device.verdict
                                ),
                                error_bounds=device.error_bounds,
                                fidelity_mode=thermal.fidelity_mode,
                                executed_fidelity_mode=_executed(thermal),
                                method="JEDEC 2R Picard",
                                notes=device.notes,
                                provenance_tier=board.stackup.provenance,
                            ),
                        )
    if physics:
        for port in physics.pdn_impedances:
            if port.port_id in port_fields:
                add(
                    "pi:" + port.port_id,
                    "z_peak_ohm",
                    port,
                    "ohm",
                    port.error_bounds,
                    extraction=port_fields[port.port_id],
                    method="Direct differential PDN",
                )
    return sorted(metrics.values(), key=lambda m: m.key)
