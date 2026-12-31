"""B4 public dispatch on analytic DC, thermal, microstrip and port coupons."""

import importlib.util
import math
import shutil
from unittest.mock import Mock

import pytest

from field_extractor import extractor as ex, thermal_2d
from operating_sim.pdn_skrf import evaluate_pdn_impedances
from schemas import board_ir as ir, build_facts as bf, canonical_board as cb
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
    ErrorDecomposition,
    PdnExtraction,
    RfExtraction,
    SpatialHeatCell,
    ThermalFieldExtraction,
)

from test_b4_dc_2d import MM, SQUARE, disc, fixture, point, rect, shared_strip, state
from test_b4_em_3d import coupon, revised_coupon, via_coupon
from test_b4_thermal import case, cold

TWO = FidelityMode.TWO_D_ONLY
ROI = FidelityMode.TWO_D_PLUS_3D_ROI
FULL = FidelityMode.FULL_3D
BLOCKED = SkipReason.SKIPPED_BY_CONNECTIVITY_FAILURE
EXCLUDED = SkipReason.FIDELITY_MODE_EXCLUDED


def inputs(board, canonical, facts=None, **contracts):
    """Rebind the synthetic geometry and connectivity to the edited contract."""
    contract = board.contract.model_copy(update=contracts)
    board, canonical = revised_coupon(board.model_copy(update={"contract": contract}), canonical)
    if facts is None:
        facts = fixture()[2]
        facts.connectivity.rail_statuses.clear()
    facts = facts.model_copy(
        update={"board_id": board.board_id, "board_ir_sha256": canonical.board_ir_sha256}
    )
    return board, canonical, facts


def test_m1_dc_only():
    args = fixture()
    model = ex.extract_fields(*args)
    assert model.overall_verdict == Verdict.VERIFIED
    assert model.fidelity_mode == model.requested_fidelity_mode == TWO
    assert model.thermal_field is None
    assert not (model.si_lines or model.pdn_ports or model.rf_ports)
    assert model.dc_rails[0].loop_resistance_ohm == pytest.approx(10 / 4 * SQUARE, rel=1e-8)
    assert (
        model.model_dump_json()
        == ex.extract_fields(
            *args, fidelity_mode=TWO, domain_fidelity={"dc": TWO}, coupled_state=None
        ).model_dump_json()
    )


@pytest.mark.parametrize(
    "kwargs",
    [
        {"fidelity_mode": "bad"},
        {"domain_fidelity": {"pdn": TWO}},
        {"domain_fidelity": {"pi": "bad"}},
    ],
)
def test_invalid_policy(kwargs):
    with pytest.raises(AssumptionViolation, match="H-06"):
        ex.extract_fields(*fixture(), **kwargs)


def test_wrong_coupled_board():
    with pytest.raises(AssumptionViolation, match="H-04"):
        ex.extract_fields(*fixture(), coupled_state=state(fixture("bridge")[0]))


def test_thermal_complexity_preserves_dc_and_si(monkeypatch):
    board, canonical, facts = fixture("return")
    line = coupon(line=True)[0]
    args = inputs(
        board.model_copy(update={"stackup": line.stackup}),
        canonical.model_copy(update={"stackup": line.stackup}),
        facts,
        thermal=ir.ThermalContract(study_id="hot"),
        si_routes=line.contract.si_routes,
    )
    cap = CandidateViolation(CandidateViolationCode.CV_COMPLEXITY, "thermal grid cap")
    monkeypatch.setattr(ex, "extract_thermal_2d", Mock(side_effect=cap))
    model = ex.extract_fields(*args)
    row = model.thermal_field
    assert row.verdict == Verdict.SKIPPED
    assert row.skip_reason == SkipReason.COMPLEXITY_CAP_EXCEEDED
    assert row.study_id == "hot" and row.observable_key == "thermal:hot"
    assert row.fidelity_mode == row.executed_fidelity_mode == TWO
    assert row.solver_backend == "skipped_complexity_cap"
    assert row.ambient_temp_k == line.stackup.ambient_temp_mk / 1000
    assert row.notes == [cap.message]
    assert model.dc_rails[0].verdict == model.si_lines[0].verdict == Verdict.VERIFIED
    assert model.overall_verdict == Verdict.INCONCLUSIVE


@pytest.mark.parametrize("error", [
    AssumptionViolation(HypothesisId.H11, "Unattached pad U1:50"),
    CandidateViolation(CandidateViolationCode.CV_THERMAL_RUNAWAY, "runaway"),
])
def test_other_thermal_errors_propagate(monkeypatch, error):
    args = inputs(*case(cold()), thermal=ir.ThermalContract())
    monkeypatch.setattr(ex, "extract_thermal_2d", Mock(side_effect=error))
    with pytest.raises(type(error)) as caught:
        ex.extract_fields(*args)
    assert caught.value is error


def test_mixed_fidelity_real_2d():
    routes = coupon(line=True)[0].contract.si_routes
    args = inputs(*coupon(), si_routes=routes, thermal=ir.ThermalContract())
    modes = dict(dc=TWO, si=TWO, pi=TWO, rf=TWO, thermal=TWO)
    model = ex.extract_fields(*args, fidelity_mode=FULL, domain_fidelity=modes)
    assert model.fidelity_mode == model.requested_fidelity_mode == FULL
    assert model.thermal_field.fidelity_mode == model.thermal_field.executed_fidelity_mode == TWO
    assert model.si_lines[0].fidelity_mode == model.si_lines[0].executed_fidelity_mode == TWO
    assert model.thermal_field.verdict == model.si_lines[0].verdict == Verdict.VERIFIED
    assert 48 < model.si_lines[0].z0_ohm < 52
    assert model.pdn_ports[0].skip_reason == model.rf_ports[0].skip_reason == EXCLUDED
    assert model.overall_verdict == Verdict.INCONCLUSIVE


@pytest.mark.skipif(not shutil.which("ElmerSolver"), reason="ElmerSolver unavailable")
def test_live_elmer_dispatch():
    args = inputs(*case(cold()), thermal=ir.ThermalContract())
    result = ex.extract_fields(*args, fidelity_mode=FULL)
    print(result.model_dump_json())
    assert result.thermal_field.solver_backend == "elmer_3d_conformal"
    assert result.thermal_field.executed_fidelity_mode == result.thermal_field.fidelity_mode == FULL
    assert result.diagnostics.gmsh_random_seed == result.diagnostics.gmsh_num_threads == 1
    assert result.thermal_field.energy_balance_residual <= 1e-6
    assert result.thermal_field.r_theta_board_k_per_w["U1"] == pytest.approx(0.001 / 0.3 / 1e-4, rel=0.01)
    assert result.overall_verdict == Verdict.VERIFIED


@pytest.mark.skipif(not importlib.util.find_spec("palace_solver"), reason="Palace unavailable")
def test_live_palace_dispatch():
    args = inputs(*coupon(), rf_ports=[])
    result = ex.extract_fields(*args, domain_fidelity={"pi": ROI})
    print(result.model_dump_json())
    (port,) = result.pdn_ports
    assert port.l_loop_h > 0 and port.c_diff_f > 0
    assert port.r_dc_ohm == pytest.approx(2 * SQUARE)
    sweep = check_pdn_sweep(args, result)
    print(sweep.model_dump_json())
    assert port.convergence_delta_pct < 1
    assert port.executed_fidelity_mode == port.fidelity_mode == ROI
    assert result.diagnostics.gmsh_random_seed == result.diagnostics.gmsh_num_threads == 1
    assert result.overall_verdict == Verdict.VERIFIED


@pytest.mark.skipif(not shutil.which("openEMS"), reason="openEMS unavailable")
def test_live_openems_dispatch():
    args = inputs(*coupon(rf=True), pdn_ports=[])
    result = ex.extract_fields(*args, domain_fidelity={"rf": ROI})
    print(result.model_dump_json())
    (port,) = result.rf_ports
    assert port.executed_fidelity_mode == port.fidelity_mode == ROI
    assert result.diagnostics.gmsh_random_seed is result.diagnostics.gmsh_num_threads is None
    assert port.kurokawa_max_sv <= 1.02 and len(port.s11_db) == 11
    assert result.overall_verdict == Verdict.VERIFIED


def test_dc_joule_and_power_coupling(monkeypatch):
    b, c, facts = fixture()
    rail = b.contract.dc_rails[0]
    rails = [rail, rail.model_copy(update={"rail_id": "second", "load_current_ua": 500_000})]
    facts.connectivity.rail_statuses.append(
        facts.connectivity.rail_statuses[0].model_copy(update={"rail_id": "second"})
    )
    args = inputs(b, c, facts, dc_rails=rails, thermal=ir.ThermalContract())
    prior = state(
        b,
        temperature_field_k={"board:mean": 398.15},
        device_power_map_w={"comp:1": 0.05},
        spatial_joule_heat_map=[SpatialHeatCell(layer_id=1, x_nm=MM, y_nm=MM, power_w=10.0)],
    )
    solver = Mock(wraps=ex.extract_thermal_2d)
    monkeypatch.setattr(ex, "extract_thermal_2d", solver)
    model = ex.extract_fields(
        *args, fidelity_mode=ROI, domain_fidelity={"dc": TWO, "thermal": TWO}, coupled_state=prior
    )
    assert all(r.fidelity_mode == TWO for r in model.dc_rails)
    assert model.dc_rails[0].loop_resistance_ohm == pytest.approx(1.41265 * 10 / 4 * SQUARE)
    assert solver.call_args.kwargs["device_power_map_w"] == prior.device_power_map_w
    assert solver.call_args.kwargs["spatial_joule_heat_map"] == model.multi_rail_superposed_heat_map
    resistance = 1.41265 * 10 / 4 * SQUARE
    assert model.multi_rail_cross_term_power_w == pytest.approx(2 * 1.0 * 0.5 * resistance)
    assert model.thermal_field.total_input_power_w == pytest.approx(0.05 + 1.5**2 * resistance)
    assert model.overall_verdict == Verdict.VERIFIED


def test_shared_ground_electrothermal_peak():
    def solve(reverse):
        args = inputs(*shared_strip(reverse=reverse), thermal=ir.ThermalContract())
        model = ex.extract_fields(*args)
        assert model.overall_verdict == Verdict.VERIFIED
        field = model.thermal_field
        assert field.energy_balance_residual <= 1e-6
        assert field.total_input_power_w == pytest.approx(
            2 * 5**2 * SQUARE * 10 / 1.5 + (0 if reverse else 10**2 * SQUARE * 10 / 4)
        )
        return field.max_board_temp_k

    assert solve(False) > solve(True)


@pytest.mark.parametrize("couple", [True, False])
def test_elmer_shared_heat_dispatch(monkeypatch, couple):
    solver = Mock(side_effect=mock_thermal)
    monkeypatch.setattr(ex, "extract_thermal_elmer_3d", solver)
    args = inputs(*shared_strip(), thermal=ir.ThermalContract(couple_dc_joule_heat=couple))
    model = ex.extract_fields(*args, domain_fidelity={"thermal": FULL})
    assert model.multi_rail_superposed_heat_map
    expected = model.multi_rail_superposed_heat_map if couple else None
    assert solver.call_args.kwargs["spatial_joule_heat_map"] == expected


def test_complete_cancellation_does_not_restore_independent_heat():
    b, c, facts = fixture()
    rail = b.contract.dc_rails[0]
    reverse = rail.model_copy(update=dict(rail_id="reverse", source_voltage_mv=-5000))
    facts.connectivity.rail_statuses.append(
        facts.connectivity.rail_statuses[0].model_copy(update=dict(rail_id="reverse"))
    )
    args = inputs(b, c, facts, dc_rails=[rail, reverse], thermal=ir.ThermalContract())
    model = ex.extract_fields(*args)
    assert model.multi_rail_cross_term_power_w == pytest.approx(-2 * SQUARE * 10 / 4)
    assert model.thermal_field.total_input_power_w == 0


@pytest.mark.parametrize("couple", [True, False])
def test_heat_fallback_skipped_rail(couple):
    args = inputs(*fixture(failed=True), thermal=ir.ThermalContract(couple_dc_joule_heat=couple))
    cell = SpatialHeatCell(layer_id=1, x_nm=500_000, y_nm=500_000, power_w=0.02)
    result = ex.extract_fields(*args, coupled_state=state(args[0], spatial_joule_heat_map=[cell]))
    assert result.thermal_field.total_input_power_w == pytest.approx(0.02 if couple else 0)
    assert result.dc_rails[0].skip_reason == BLOCKED
    assert result.overall_verdict == Verdict.INCONCLUSIVE


def violation(code, net):
    return bf.ViolationRecord(
        code=code, net_ids=[net], rule_id="connectivity", severity="fatal", message="synthetic fault"
    )


def test_connectivity_order_and_shunt_exemption(monkeypatch):
    b, c = coupon()
    (route,) = coupon(line=True)[0].contract.si_routes
    (pdn,) = b.contract.pdn_ports
    (rf,) = b.contract.rf_ports
    pair = route.model_copy(update={"route_id": "pair", "companion_net_id": 3})
    bad_pi = pdn.model_copy(update={"port_id": "blocked", "return_net_id": 3})
    bad_rf = rf.model_copy(update={"port_id": "blocked", "feed_net_id": 3})
    shunt = bad_rf.model_copy(update={"port_id": "shunt", "return_net_id": 3, "allow_dc_short_shunt": True})
    args = inputs(b, c, si_routes=[pair, route], pdn_ports=[bad_pi, pdn], rf_ports=[rf, bad_rf, shunt])
    connectivity = args[2].connectivity
    connectivity.violations.append(violation(CandidateViolationCode.CV_SHORT, 3))
    si_solver = Mock(wraps=ex.extract_si_lines)
    monkeypatch.setattr(ex, "extract_si_lines", si_solver)
    model = ex.extract_fields(*args)
    assert si_solver.call_args.args[0].contract.si_routes == [route]
    assert args[0].contract.si_routes == [pair, route]
    assert [r.route_id for r in model.si_lines] == ["pair", "SI"]
    assert [r.verdict for r in model.si_lines] == [Verdict.SKIPPED, Verdict.VERIFIED]
    assert [r.skip_reason for r in model.pdn_ports] == [BLOCKED, EXCLUDED]
    assert all(not row.ports_clipped_div_js_zero for row in model.pdn_ports)
    assert [r.skip_reason for r in model.rf_ports] == [EXCLUDED, BLOCKED, EXCLUDED]
    assert model.rf_ports[2].shunt_dc_short_allowed
    for row in (model.si_lines[0], model.pdn_ports[0], model.rf_ports[1]):
        assert row.solver_backend == "skipped_connectivity" and row.skip_reason == BLOCKED
    connectivity.violations.append(violation(CandidateViolationCode.CV_OPEN, 3))
    assert ex.extract_fields(*args).rf_ports[2].skip_reason == BLOCKED


def test_all_blocked_no_solver_invocations(monkeypatch):
    b, c, facts = fixture("return", failed=True)
    (route,) = coupon(line=True)[0].contract.si_routes
    ports = coupon()[0].contract
    shunt = ports.rf_ports[0].model_copy(update={"allow_dc_short_shunt": True})
    args = inputs(b, c, facts, si_routes=[route], pdn_ports=ports.pdn_ports, rf_ports=[shunt])
    facts.connectivity.shorted_net_pairs.append(cb.NetShortPair(net_a_id=2, net_b_id=1))
    assert ex.extract_fields(*args).rf_ports[0].skip_reason == EXCLUDED
    facts.connectivity.open_nets.append(2)
    for name in ("solve_rail", "extract_si_lines", "extract_pdn_ports", "extract_rf_ports"):
        monkeypatch.setattr(ex, name, Mock(side_effect=AssertionError(name)))
    model = ex.extract_fields(*args, fidelity_mode=FULL)
    for rows in (model.dc_rails, model.si_lines, model.pdn_ports, model.rf_ports):
        assert rows[0].skip_reason == BLOCKED
    assert model.dc_rails[0].executed_fidelity_mode == model.si_lines[0].executed_fidelity_mode == TWO
    assert model.pdn_ports[0].fidelity_mode == model.rf_ports[0].fidelity_mode == FULL
    assert model.diagnostics.gmsh_random_seed is model.diagnostics.gmsh_num_threads is None
    assert model.overall_verdict == Verdict.SKIPPED


def mock_thermal(board, canonical, *, fidelity_mode, crop_box, **kwargs):
    return ThermalFieldExtraction(
        verdict=Verdict.VERIFIED,
        solver_backend="mock_elmer",
        fidelity_mode=fidelity_mode,
        ambient_temp_k=298.15,
        crop_box=crop_box,
    )


def roi_case():
    b, c = case(cold(), size=60, pads=[(24, 24, 26, 26)], power=0)
    b.components[0] = b.components[0].model_copy(update={"center": point(25, 25)})
    return b, c


@pytest.mark.parametrize("mode", [ROI, FULL])
def test_thermal_3d_crop_and_mode(monkeypatch, mode):
    args = inputs(*roi_case(), thermal=ir.ThermalContract())
    solver = Mock(side_effect=mock_thermal)
    monkeypatch.setattr(ex, "extract_thermal_elmer_3d", solver)
    prior = state(args[0], device_power_map_w={"U1": 1.0})
    model = ex.extract_fields(*args, domain_fidelity={"thermal": mode}, coupled_state=prior)
    assert model.thermal_field.fidelity_mode == mode
    assert model.diagnostics.gmsh_random_seed is model.diagnostics.gmsh_num_threads is None
    assert solver.call_args.kwargs["device_power_map_w"] == prior.device_power_map_w
    box = model.thermal_field.crop_box
    if mode == ROI:
        assert box.halo_nm == 10 * MM and box.included_component_ids == [1]
        assert box.min_x_nm == box.min_y_nm == 15 * MM
        assert box.max_x_nm == box.max_y_nm == 35 * MM
    else:
        assert box is None


@pytest.mark.parametrize("reason", ["outline", "pad", "barrel"])
def test_roi_unsafe_or_redundant_uses_full_outline(monkeypatch, reason):
    b, c = case(power=0) if reason == "outline" else roi_case()
    args = inputs(b, c, thermal=ir.ThermalContract(monitored_component_ids=[1]))
    if reason == "barrel":
        # A separate canonical barrel crosses the candidate ROI boundary.
        barrel = fixture("bridge")[1].solver_views.dc_view.via_barrels[0]
        c.solver_views.dc_view.via_barrels.append(
            barrel.model_copy(
                update={
                    "center": point(35, 25),
                    "outer_disc_polygon": cb.IntPolygonNm(exterior=disc(35, 25, 0.2)),
                }
            )
        )
    if reason == "pad":
        pad = fixture()[1].topology.resolved_terminals[0]
        c.topology.resolved_terminals.append(pad.model_copy(update={"polygon": rect(14, 24, 26, 26)}))
    monkeypatch.setattr(ex, "extract_thermal_elmer_3d", mock_thermal)
    result = ex.extract_fields(*args, fidelity_mode=ROI)
    assert result.thermal_field.crop_box is None


@pytest.mark.parametrize("verdict", [Verdict.VERIFIED, Verdict.FAILED, Verdict.INCONCLUSIVE])
def test_3d_filtered_ports_convergence_and_verdict(monkeypatch, verdict):
    b, c = coupon()
    (port,) = b.contract.pdn_ports
    (rf,) = b.contract.rf_ports
    blocked_pi = port.model_copy(update={"port_id": "bad", "supply_net_id": 3})
    blocked_rf = rf.model_copy(update={"port_id": "bad", "return_net_id": 3})
    second = port.model_copy(update={"port_id": "second"})
    args = inputs(b, c, pdn_ports=[port, blocked_pi, second], rf_ports=[blocked_rf, rf])
    args[2].connectivity.open_nets.append(3)

    def palace(sub, canonical, *, fidelity_mode):
        assert sub.contract.pdn_ports == [port, second] and fidelity_mode == FULL
        return [
            PdnExtraction(
                port_id=p.port_id,
                observable_key=f"pdn:{p.port_id}",
                supply_net_id=1,
                return_net_id=2,
                verdict=verdict,
                fidelity_mode=fidelity_mode,
                solver_backend="mock_palace",
                convergence_delta_pct=delta,
            )
            for p, delta in zip(sub.contract.pdn_ports, [0.4, 0.7], strict=True)
        ]

    def openems(sub, canonical, *, fidelity_mode):
        assert sub.contract.rf_ports == [rf] and fidelity_mode == ROI
        return [
            RfExtraction(
                port_id="RF",
                observable_key="rf:RF",
                verdict=verdict,
                fidelity_mode=fidelity_mode,
                solver_backend="mock_openems",
            )
        ]

    monkeypatch.setattr(ex, "extract_pdn_ports", palace)
    monkeypatch.setattr(ex, "extract_rf_ports", openems)
    model = ex.extract_fields(*args, fidelity_mode=FULL, domain_fidelity={"rf": ROI})
    assert [p.port_id for p in model.pdn_ports] == ["PI", "bad", "second"]
    assert [p.port_id for p in model.rf_ports] == ["bad", "RF"]
    assert model.overall_verdict == (Verdict.FAILED if verdict == Verdict.FAILED else Verdict.INCONCLUSIVE)
    assert [model.pdn_ports[i].convergence_delta_pct for i in (0, 2)] == [0.4, 0.7]


@pytest.mark.parametrize("by_kind", [True, False])
@pytest.mark.parametrize("violation_only", [True, False])
def test_rf_shunt_exempts_only_the_intended_pair(by_kind, violation_only):
    board, canonical = coupon(rf=True)
    port = board.contract.rf_ports[0].model_copy(
        update={
            "kind": "shunt_fed_antenna" if by_kind else "antenna",
            "allow_dc_short_shunt": not by_kind,
        }
    )
    args = inputs(board, canonical, rf_ports=[port], pdn_ports=[])
    connectivity = args[2].connectivity

    def short(a, b):
        if violation_only:
            record = violation(CandidateViolationCode.CV_SHORT, a)
            record.net_ids.append(b)
            connectivity.violations.append(record)
        else:
            connectivity.shorted_net_pairs.append(cb.NetShortPair(net_a_id=a, net_b_id=b))

    short(2, 1)
    assert ex.extract_fields(*args).rf_ports[0].skip_reason == EXCLUDED
    short(1, 3)
    (row,) = ex.extract_fields(*args, fidelity_mode=FULL).rf_ports
    assert row.skip_reason == BLOCKED and row.shunt_dc_short_allowed


@pytest.mark.parametrize("fault", ["open", "short"])
@pytest.mark.parametrize("terminal_index", [2, 3])
def test_rf_second_port_faults(fault, terminal_index):
    board, canonical = coupon(rf=True, dual=True)
    port = board.contract.rf_ports[0].model_copy(update={"allow_dc_short_shunt": True})
    terminals = board.contract.terminals
    terminals[terminal_index] = terminals[terminal_index].model_copy(update={"net_id": 3})
    pads = canonical.topology.resolved_terminals
    if fault == "open":
        # The contract alone reports the second terminal net.
        pads.pop(terminal_index)
    else:
        # A fault on a resolved pad must also gate the solver.
        terminals[terminal_index] = terminals[terminal_index].model_copy(update={"net_id": 1})
        pads[terminal_index] = pads[terminal_index].model_copy(update={"net_id": 3})
    args = inputs(board, canonical, pdn_ports=[], rf_ports=[port])
    conn = args[2].connectivity
    if fault == "open":
        conn.open_nets.append(3)
    else:
        conn.shorted_net_pairs.append(cb.NetShortPair(net_a_id=2, net_b_id=3))
    (row,) = ex.extract_fields(*args, fidelity_mode=ROI).rf_ports
    assert row.skip_reason == BLOCKED and row.solver_backend == "skipped_connectivity"


def checked_domain(board, canonical, *, fidelity_mode, **kwargs):
    # Exercise Elmer's actual contact and barrel checks without launching the binary.
    thermal_2d._domain(board, canonical, **kwargs)
    return mock_thermal(board, canonical, fidelity_mode=fidelity_mode, **kwargs)


@pytest.mark.parametrize("attached", [True, False])
def test_thermal_roi_passive_neighbours_and_zero_override(monkeypatch, attached):
    b, c = roi_case()
    if not attached:
        c.exact_fab_view.post_drill_copper[:] = [
            sheet for sheet in c.exact_fab_view.post_drill_copper if sheet.layer_id != 1
        ]
    source = b.components[0]
    shield = source.model_copy(
        update={"component_id": 2, "refdes": "SH1", "is_shield": True, "pads": [], "center": point(28, 25)}
    )
    # Top-side component with a bottom-foil pad or no outer contact.
    pad = source.pads[0].model_copy(
        update={"pad_id": 3, "component_id": 3, "center": point(30, 25), "layer_ids": [1]}
    )
    loose = source.model_copy(update={"component_id": 3, "refdes": "U3", "center": pad.center, "pads": [pad]})
    b.components.extend([shield, loose])
    args = inputs(b, c, thermal=ir.ThermalContract(monitored_component_ids=[1]))
    monkeypatch.setattr(ex, "extract_thermal_elmer_3d", checked_domain)
    result = ex.extract_fields(*args, fidelity_mode=ROI)
    assert result.thermal_field.crop_box.included_component_ids == [1]
    # A zero-valued explicit power entry still requests inclusion. If it
    # cannot be attached, use the full outline, where it dissipates nothing.
    prior = state(b, device_power_map_w={"comp:3": 0.0})
    crop = ex.extract_fields(*args, fidelity_mode=ROI, coupled_state=prior).thermal_field.crop_box
    if attached:
        assert crop.included_component_ids == [1, 3]
    else:
        assert crop is None


def test_thermal_roi_checks_circular_barrel_beyond_octagon(monkeypatch):
    b, c = roi_case()
    x = 34.81

    def octagon(radius):
        angles = [math.pi / 8 + i * math.pi / 4 for i in range(8)]
        return [point(x + radius * math.cos(a), 25 + radius * math.sin(a)) for a in angles]

    outer = cb.IntPolygonNm(exterior=octagon(0.2))
    assert max(p.x_nm for p in outer.exterior) < 35 * MM < point(x + 0.2, 25).x_nm
    via = (
        fixture("bridge")[1]
        .solver_views.dc_view.via_barrels[0]
        .model_copy(
            update={
                "center": point(x, 25),
                "polygon_sides": 8,
                "end_layer_id": 3,
                "outer_disc_polygon": outer,
                "barrel_ring_polygon": outer.model_copy(update={"holes": [octagon(0.175)]}),
            }
        )
    )
    c.solver_views.dc_view.via_barrels.append(via)
    args = inputs(b, c, thermal=ir.ThermalContract(monitored_component_ids=[1]))
    monkeypatch.setattr(ex, "extract_thermal_elmer_3d", checked_domain)
    assert ex.extract_fields(*args, fidelity_mode=ROI).thermal_field.crop_box is None


def check_pdn_sweep(args, model):
    (sweep,) = evaluate_pdn_impedances(*args[:2], model)
    assert sweep.verdict == Verdict.VERIFIED and sweep.z_peak_ohm > 0
    assert all(math.isfinite(z) for z in sweep.z_mag_ohm)
    assert sweep.error_bounds.unit == "ohm"
    assert sweep.error_bounds.e_model == pytest.approx(0.10 * sweep.z_peak_ohm, rel=1e-6)
    return sweep


def pec_result(board, canonical, *, fidelity_mode):
    (port,) = board.contract.pdn_ports
    return [
        PdnExtraction(
            port_id=port.port_id,
            observable_key=f"pdn:{port.port_id}",
            supply_net_id=port.supply_net_id,
            return_net_id=port.return_net_id,
            verdict=Verdict.VERIFIED,
            fidelity_mode=fidelity_mode,
            solver_backend="mock_palace",
            l_loop_h=1e-9,
            c_diff_f=1e-9,
            notes=["PEC"],
            impedance_error_bounds=ErrorDecomposition(
                e_numerical=0.5,
                e_model=10.0,
                e_dimensional=5.0,
                e_input=5.0,
                e_total=math.hypot(0.5, 10, 5, 5),
                unit="%",
            ),
        )
    ]


def test_palace_uses_matching_verified_dc_and_sweeps_through_resonance(monkeypatch):
    b, c, facts = fixture("return")
    # Reversed orientation is the same passive loop.
    port = ir.PdnPortContract(port_id="PI", supply_net_id=2, return_net_id=1, pos_terminal=3, neg_terminal=1)
    args = inputs(b, c, facts, pdn_ports=[port])
    monkeypatch.setattr(ex, "extract_pdn_ports", pec_result)
    model = ex.extract_fields(*args, domain_fidelity={"pi": FULL})
    (row,) = model.pdn_ports
    assert row.r_dc_ohm == model.dc_rails[0].loop_resistance_ohm > 0
    assert "r_dc_ohm coupled from dc:return" in row.notes and "PEC" in row.notes
    sweep = check_pdn_sweep(args, model)
    assert sweep.f_peak_hz == pytest.approx(1e9 / math.tau, rel=1e-6)
    peak = ex.bare_pdn_peak_ohm(port, row.r_dc_ohm, row.l_loop_h, row.c_diff_f)
    assert peak == pytest.approx(sweep.z_peak_ohm, rel=1e-6)


@pytest.mark.parametrize("geometry", ["planes", "vias", "coplanar"])
def test_palace_copper_estimate_and_b5_sweep(monkeypatch, geometry):
    b, c = via_coupon() if geometry == "coplanar" else coupon()
    if geometry == "vias":
        for i, x in enumerate((0.3, 1.7), 1):
            b.drills.append(
                ir.DrillHole(
                    kind="via",
                    drill_id=i,
                    net_id=i,
                    center=point(x, 1),
                    drill_diameter_nm=100_000,
                    pad_diameter_nm=300_000,
                    plating_thickness_nm=25_000,
                    start_layer_id=1,
                    end_layer_id=2,
                )
            )
    args = inputs(b, c, rf_ports=[])
    monkeypatch.setattr(ex, "extract_pdn_ports", pec_result)
    model = ex.extract_fields(*args, fidelity_mode=ROI)
    (row,) = model.pdn_ports
    assert "r_dc_ohm estimated from physical copper stackup (Palace PEC sheets omit DC loss)" in row.notes
    if geometry == "planes":
        assert row.r_dc_ohm == pytest.approx(2 * SQUARE)
    else:
        assert row.r_dc_ohm > 2 * SQUARE
    check_pdn_sweep(args, model)


def test_thermal_field_roundtrip_to_dc():
    b, c, facts = fixture()
    args = inputs(b, c, facts, thermal=ir.ThermalContract())
    first = ex.extract_fields(*args, coupled_state=state(b, device_power_map_w={"1": 0.01}))
    feedback = first.thermal_field.spatial_temp_map_k
    assert feedback and max(p.temp_k for p in feedback) > min(p.temp_k for p in feedback)
    mean = {"board:mean": 293.15}
    coupled = ex.extract_fields(
        *args,
        coupled_state=state(b, temperature_field_k=mean, spatial_temp_map_k=feedback),
        convergence_tol=0.01,
    )
    assert coupled.dc_rails[0].loop_resistance_ohm > first.dc_rails[0].loop_resistance_ohm
    assert coupled.thermal_field.total_input_power_w == pytest.approx(coupled.dc_rails[0].copper_loss_w)


def test_dispatch_crop_uses_board_healing_length():
    board, canonical = roi_case()
    boundary = ir.ThermalBoundarySpec(
        top_convection_mode="fixed_h",
        bottom_convection_mode="fixed_h",
        top_h_mw_per_m2k=30000,
        bottom_h_mw_per_m2k=30000,
        radiation_enabled=False,
    )
    args = inputs(
        board.model_copy(update={"thermal_boundary": boundary}),
        canonical,
        thermal=ir.ThermalContract(monitored_component_ids=[1]),
    )
    crop = ex._thermal_crop(*args[:2], {})
    assert crop.halo_nm == math.ceil(math.sqrt((385 * 70e-6 + 0.8 * 0.001) / 60) * 1e9)
    assert crop.min_x_nm == 25 * MM - crop.halo_nm


def test_global_full_3d_keeps_dc_and_si_2d():
    dc = ex.extract_fields(*fixture(), fidelity_mode=FULL)
    si = ex.extract_fields(*inputs(*coupon(line=True)), fidelity_mode=FULL)
    for model, row in [(dc, dc.dc_rails[0]), (si, si.si_lines[0])]:
        assert model.requested_fidelity_mode == model.fidelity_mode == FULL
        assert row.verdict == Verdict.VERIFIED
        assert row.executed_fidelity_mode == row.fidelity_mode == TWO


@pytest.mark.parametrize("domain", ["dc", "si"])
@pytest.mark.parametrize("mode", [ROI, FULL])
def test_explicit_3d_override_rejected(domain, mode):
    with pytest.raises(AssumptionViolation) as exc:
        ex.extract_fields(*fixture(), domain_fidelity={domain: mode})
    assert exc.value.hypothesis_id == HypothesisId.H06
    assert exc.value.message == (
        f"Unsupported 3D fidelity override for {domain}: {mode.value}; 2d_only is required"
    )


def test_gmsh_diagnostics_follow_dc_backend(monkeypatch):
    for mesher, expected in [("scipy_constrained_2d_host", None), ("gmsh_2d", 1)]:
        monkeypatch.setattr(ex, "backend", lambda: mesher)
        diag = ex.extract_fields(*fixture()).diagnostics
        assert diag.gmsh_random_seed == diag.gmsh_num_threads == expected
        unused = ex.extract_fields(*fixture(failed=True)).diagnostics
        assert unused.gmsh_random_seed is unused.gmsh_num_threads is None


def test_thermal_guard_precedes_dc_and_roi_dispatch(monkeypatch):
    board, canonical, facts = fixture()
    board = board.model_copy(update={"thermal_boundary": cold(ambient_max_temp_mk=320000)})
    args = inputs(board, canonical, facts, thermal=ir.ThermalContract())
    monkeypatch.setattr(ex, "solve_rail", Mock(side_effect=AssertionError("DC solver called")))
    with pytest.raises(AssumptionViolation, match="H-11.*ambient_max_temp_mk"):
        ex.extract_fields(*args, fidelity_mode=ROI)


@pytest.mark.parametrize("domain", ["thermal", "pi"])
def test_gmsh_diagnostics_from_3d_backend_without_dc(monkeypatch, domain):
    if domain == "thermal":
        args = inputs(*case(cold()), thermal=ir.ThermalContract())
        result = mock_thermal(*args[:2], fidelity_mode=FULL, crop_box=None)
        result = result.model_copy(update={"solver_backend": "elmer_3d_conformal"})
        monkeypatch.setattr(ex, "extract_thermal_elmer_3d", Mock(return_value=result))
    else:
        args = inputs(*coupon(), rf_ports=[])
        (result,) = pec_result(*args[:2], fidelity_mode=FULL)
        result = result.model_copy(update={"solver_backend": "Palace 0.20"})
        monkeypatch.setattr(ex, "extract_pdn_ports", Mock(return_value=[result]))
    diag = ex.extract_fields(*args, fidelity_mode=FULL).diagnostics
    assert diag.mesher_backend == "gmsh_3d"
    assert diag.gmsh_random_seed == diag.gmsh_num_threads == 1
