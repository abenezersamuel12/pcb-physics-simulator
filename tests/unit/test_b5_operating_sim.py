"""B5 synthetic contract and analytic regressions. No physical calibration implied."""

import hashlib
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest

from operating_sim._common import bounds, source_bytes, verified
from operating_sim.circuit_cosim import _rails, evaluate_operating_points
from operating_sim.pdn_skrf import _parallel_y, bilinear_s_to_y, evaluate_pdn_impedances, schur_decap_sweep
from operating_sim.simulator import NUMERIC_ONLY_NOTE, simulate_operating_point
from operating_sim.thermal_coupling import evaluate_thermal_coupling
from schemas import board_ir as ir
from schemas import canonical_board as cb
from schemas import field_model as fm
from schemas import part_bundle as pb
from schemas.coupled_state import PhysicsMetrics
from schemas.errors import (
    AssumptionViolation,
    CandidateViolation,
    FidelityMode,
    HypothesisId,
    InfraViolation,
    ProvenanceTier,
    SkipReason,
    Verdict,
)

OK = Verdict.VERIFIED
P = ir.PointNm(x_nm=100, y_nm=100)
live = pytest.mark.skipif(not shutil.which("ngspice"), reason="ngspice host binary unavailable")


def change(obj, **kw):
    return obj.model_copy(update=kw)


def device(i=1, ref="U1", nets=(1, 2), bottom=False, **kw):
    defaults = dict(
        dissipation_uw=1_000_000,
        r_theta_jc_bot_mk_per_w=5000 if bottom or kw.get("thermal_pad_group_id") else None,
        r_theta_jb_mk_per_w=20000,
        tj_max_mk=400000,
    )
    pads = [
        ir.PadSpec(
            pad_id=i * 10 + n,
            component_id=i,
            pin_id=n,
            logical_pin_group_id=n,
            pin_number=str(n),
            net_id=net,
            layer_ids=[1],
            center=P,
            shape="rect",
            width_nm=10,
            height_nm=10,
            is_thermal_pad=bottom and n == 2,
        )
        for n, net in enumerate(nets, 1)
    ]
    return ir.ComponentInstance(
        component_id=i, refdes=ref, part_id=ref, side="top", center=P, pads=pads, **(defaults | kw)
    )


def fixture(*devices, thermal=True, pdn=False, dc=False, cut=False, **fields):
    devices = list(devices) or [device()]
    terminals = [
        ir.TerminalGroupSpec(
            terminal_group_id=n, name=str(n), component_id=1, logical_pin_group_id=n, net_id=net, role=role
        )
        for n, net, role in ((1, 1, "source"), (2, 2, "return"), (3, 3, "source"))
    ]
    rails = (
        [
            ir.DcRailContract(
                rail_id=name,
                supply_net_id=net,
                return_net_id=2,
                source_terminals=[net],
                load_terminals=[net],
                return_terminals=[2],
                load_current_ua=500000,
                source_voltage_mv=v,
            )
            for name, net, v in (("pos", 1, 12000), ("neg", 3, -12000))
        ]
        if dc
        else []
    )
    ports = (
        [
            ir.PdnPortContract(
                port_id="p",
                supply_net_id=1,
                return_net_id=2,
                pos_terminal=1,
                neg_terminal=2,
                decap_component_ids=[2],
                freq_start_hz=100000,
                freq_stop_hz=100000000,
                freq_points=19,
            )
        ]
        if pdn
        else []
    )
    board = ir.BoardIR(
        board_id="fixture",
        source_format="synthetic",
        stackup=ir.StackupSpec(
            layers=[ir.LayerSpec(layer_id=1, name="Cu", kind="copper", thickness_nm=35000, z_bottom_nm=0)]
        ),
        outline=ir.BoardOutline(
            outer_ring=[ir.PointNm(x_nm=x, y_nm=y) for x, y in [(0, 0), (1000, 0), (1000, 1000), (0, 1000)]]
        ),
        nets=[ir.NetSpec(net_id=i, name=str(i)) for i in (1, 2, 3)],
        voltage_domains=ir.VoltageDomainMap(
            domains=[
                ir.VoltageDomainSpec(
                    domain_id=1,
                    name="test",
                    net_ids=[1, 3],
                    min_voltage_mv=-12000,
                    max_voltage_mv=12000,
                    nominal_voltage_mv=5000,
                ),
                ir.VoltageDomainSpec(
                    domain_id=2,
                    name="return",
                    net_ids=[2],
                    min_voltage_mv=0,
                    max_voltage_mv=0,
                    nominal_voltage_mv=0,
                ),
            ]
        ),
        components=devices,
        contract=ir.SchematicAndTerminalContract(
            thermal=ir.ThermalContract() if thermal else None,
            pdn_ports=ports,
            dc_rails=rails,
            terminals=terminals,
        ),
    )
    data = ir.dumps_canonical_board_ir(board)
    identity = dict(board_id=board.board_id, board_ir_sha256=hashlib.sha256(data).hexdigest())
    islands = [
        cb.ConductorComponent(
            topology_component_id=n,
            net_ids_present=[n],
            terminal_group_ids=[n],
            pad_ids=[
                p.pad_id for c in devices for p in c.pads if p.net_id == n and not (cut and p.pad_id == 21)
            ],
            total_area_nm2=500,
        )
        for n in (1, 2, 3)
    ]
    if cut:
        islands.append(
            cb.ConductorComponent(
                topology_component_id=4, net_ids_present=[1], pad_ids=[21], total_area_nm2=100
            )
        )
    topo = cb.PhysicalTopologyGraph(
        components=islands,
        cw_h1_witness=cb.CwComplexH1Witness(
            num_vertices=3,
            num_edges=0,
            num_faces=0,
            betti_0_components=3,
            betti_1_loops=0,
            euler_characteristic=3,
            independent_graph_matches=True,
        ),
    )
    canonical = cb.CanonicalBoard(
        **identity,
        stackup=board.stackup,
        exact_fab_view=cb.ExactFabView(outline=board.outline),
        topology=topo,
        solver_views=cb.SolverGeometryViews(
            dc_view=cb.DcSolverView(
                via_polygon_sides=12,
                witness=cb.GeometryApproximationWitness(
                    view_name="dc",
                    shorts_delta=0,
                    opens_delta=0,
                    max_area_delta_pct=0,
                    max_width_delta_nm=0,
                    max_inter_conductor_gap_delta_nm=0,
                    passed=True,
                ),
            )
        ),
    )
    errors = fm.ErrorDecomposition(
        unit="K", e_numerical=0.03, e_model=0.04, e_dimensional=0.0, e_input=0.0, e_total=0.05
    )
    args = dict(
        ambient_temp_k=298.15, pad_temperatures_k={c.refdes: 310.0 for c in devices}, temp_error_bounds=errors
    )
    field = fm.FieldModel(
        **identity,
        fidelity_mode="2d_only",
        thermal_field=fm.ThermalFieldExtraction(verdict=OK, solver_backend="fixture", **(args | fields))
        if thermal
        else None,
        pdn_ports=[
            fm.PdnExtraction(
                port_id="p",
                observable_key="pdn:p",
                supply_net_id=1,
                return_net_id=2,
                verdict=OK,
                solver_backend="fixture",
                r_dc_ohm=0.01,
                l_loop_h=1e-8,
                c_diff_f=1e-8,
            )
            for _ in ports
        ],
        dc_rails=[
            fm.DcRailExtraction(
                rail_id=r.rail_id,
                observable_key=r.rail_id,
                supply_net_id=r.supply_net_id,
                return_net_id=2,
                verdict=OK,
                load_current_a=0.5,
                loop_resistance_ohm=0.2,
                spatial_joule_heat_map=[
                    fm.SpatialHeatCell(layer_id=n, x_nm=1, y_nm=2, power_w=0.025)
                    for n in (1, r.supply_net_id)
                ],
            )
            for r in rails
        ],
        diagnostics=fm.ExtractionDiagnostics(
            mesher_backend="fixture",
            total_mesh_elements=0,
            max_kcl_residual=0,
            max_joule_residual=0,
            converged_rails=len(rails),
            skipped_rails=0,
            failed_rails=0,
        ),
        overall_verdict=OK,
    )
    return board, canonical, field


def source(path=None):
    return pb.SourceProvenance(
        source_kind="internal_authored",
        source_name="fixture",
        source_path=str(path or "fixture"),
        sha256=hashlib.sha256(path.read_bytes() if path else b"fixture").hexdigest(),
        rights_tag="redistributable",
    )


def sheet(**kw):
    return pb.DatasheetSpec(
        pdf_provenance=source(),
        package_name="pkg",
        extraction_method="manual_verified",
        total_pages=1,
        pin_count=2,
        verdict=OK,
        **kw,
    )


def bundle(name="U1", **kw):
    return {
        name: pb.PartBundle(
            part_id=name,
            mpn=name,
            manufacturer="test",
            package_name="pkg",
            provenance_tier="vendor_verified",
            **(dict(category="test", overall_verdict=OK) | kw),
        )
    }


# Twenty B5 thermal defenses. B4 owns mesh, boundary and transient physics.
def test_01_no_ambient_or_default_resistance():
    with pytest.raises(ValueError):
        device(r_theta_ja_mk_per_w=10000)
    for missing in ("r_theta_jc_bot_mk_per_w", "r_theta_jb_mk_per_w"):
        with pytest.raises(AssumptionViolation, match="H-11"):
            evaluate_thermal_coupling(*fixture(device(bottom=True, **{missing: None})))


def test_bottom_rating_requires_a_thermal_pad():
    for dissipation, spice in [(1_000_000, {}), (0, {"U1": 1.0})]:
        data = fixture(device(dissipation_uw=dissipation, r_theta_jc_bot_mk_per_w=5000))
        with pytest.raises(AssumptionViolation, match="without an attached thermal pad") as exc:
            evaluate_thermal_coupling(*data, spice_powers_w=spice)
        assert exc.value.hypothesis_id == HypothesisId.H11

    ep = pb.PackagePinSpec(pin_number="2", pin_name="EP", role="thermal_pad")
    parts = bundle(datasheets=[sheet(r_theta_jc_bot_k_per_w=5.0, pinout=[ep])])
    with pytest.raises(AssumptionViolation, match="without an attached thermal pad"):
        evaluate_thermal_coupling(*fixture(), parts=parts)
    data = fixture(device(bottom=True, r_theta_jc_bot_mk_per_w=None))
    assert evaluate_thermal_coupling(*data, parts=parts)[0][0].t_junction_k == 314.0


def test_leaded_jb_only():
    row = evaluate_thermal_coupling(*fixture())[0][0]
    assert row.t_junction_k == 330.0
    assert row.r_theta_jc_bot_k_per_w is None
    assert "JB only" in row.notes[0]
    assert any("open path" in note for note in row.notes)
    parts = bundle(datasheets=[sheet(r_theta_jc_bot_k_per_w=5.0)])
    assert evaluate_thermal_coupling(*fixture(), parts=parts)[0][0].t_junction_k == 330.0


def test_02_verified_ratings_only():
    data = fixture(device(r_theta_jb_mk_per_w=None, tj_max_mk=None))
    sheets = [sheet(r_theta_jb_k_per_w=9.0, tj_max_k=318.0)]
    with pytest.raises(AssumptionViolation, match="H-11"):
        evaluate_thermal_coupling(
            *data, parts=bundle(datasheets=sheets, overall_verdict=Verdict.INCONCLUSIVE)
        )
    d = evaluate_thermal_coupling(*data, parts=bundle(datasheets=sheets))[0][0]
    assert d.margin_k == -1 and d.verdict == Verdict.FAILED


def test_03_w36_no_filter_or_truncation():
    refs = "U1 U2 U3 U4 U5 U6 R1 L1 FB1 F1 J1 T1 LED1 Q1 D1".split()
    data = fixture(*(device(i, r) for i, r in enumerate(refs, 1)), device(20, "C1", dissipation_uw=0))
    rows, state, _ = evaluate_thermal_coupling(*data)
    assert [r.refdes for r in rows] == refs
    assert set(state.device_power_map_w) == set(refs)


def test_04_preserve_w40_crosstalk():
    data = fixture(device(), device(2, "U2"), pad_temperatures_k={"U1": 349.0, "comp:2": 315.0})
    assert [d.t_junction_k for d in evaluate_thermal_coupling(*data)[0]] == [369, 335]


def test_05_no_solo_fallback():
    with pytest.raises(AssumptionViolation, match="U2"):
        evaluate_thermal_coupling(*fixture(device(), device(2, "U2"), pad_temperatures_k={"U1": 310.0}))


def test_06_pad_attachment_parallel():
    data = fixture(device(bottom=True))
    assert evaluate_thermal_coupling(*data)[0][0].t_junction_k == 314.0
    data[1].topology.components[1].pad_ids.clear()
    assert evaluate_thermal_coupling(*data)[0][0].t_junction_k == 330.0


def test_07_top_path():
    b, c, f = fixture(device(r_theta_jc_top_mk_per_w=20000))
    boundary = ir.ThermalBoundarySpec(top_convection_mode="cold_plate", cold_plate_temp_mk=290000)
    d = evaluate_thermal_coupling(change(b, thermal_boundary=boundary), c, f)[0][0]
    assert d.t_junction_k == pytest.approx((330 + 290) / 2)
    assert d.t_case_top_k == 290


def test_08_group_all_pads():
    data = fixture(pad_temperatures_k={"pad:11": 305.0, "pad:12": 315.0})
    assert evaluate_thermal_coupling(*data)[0][0].t_board_pad_k == 310.0
    del data[2].thermal_field.pad_temperatures_k["pad:11"]
    with pytest.raises(AssumptionViolation, match="H-11"):
        evaluate_thermal_coupling(*data)


def test_09_w37_all_rails_inner_layers():
    state = evaluate_thermal_coupling(*fixture(dc=True))[1]
    assert [c.layer_id for c in state.spatial_joule_heat_map] == [1, 3]
    assert [c.power_w for c in state.spatial_joule_heat_map] == pytest.approx([0.075, 0.025])


def test_exact_multi_rail_cancellation():
    b, c, f = fixture(dc=True)
    f = change(f, multi_rail_superposed_heat_map=[], multi_rail_cross_term_power_w=-0.1)
    assert evaluate_thermal_coupling(b, c, f)[1].spatial_joule_heat_map == []


def test_10_energy_gate():
    for bad in (1.00001e-6, float("inf")):
        with pytest.raises(AssumptionViolation, match="H-11"):
            evaluate_thermal_coupling(*fixture(energy_balance_residual=bad))
    _, state, _ = evaluate_thermal_coupling(*fixture(energy_balance_residual=1e-6))
    assert state.energy_balance_residual == 1e-6


def test_11_w39_negative_margin():
    metrics = simulate_operating_point(*fixture(device(tj_max_mk=329000)))
    assert metrics.overall_verdict == Verdict.FAILED and not metrics.thermal_runaway_detected
    assert metrics.device_thermals[0].margin_k == -1


def test_12_no_fake_limit():
    d = evaluate_thermal_coupling(*fixture(device(tj_max_mk=None)))[0][0]
    assert d.margin_k is None and d.verdict == Verdict.INCONCLUSIVE


def test_13_e169_damped_picard():
    data = fixture(device(power_temp_coeff_ppm_per_k=2000))
    rows, state, _ = evaluate_thermal_coupling(*data)
    assert state.device_power_map_w["U1"] == pytest.approx(1 + 0.6 * 0.002 * (330 - 298.15))
    assert rows[0].power_w == 1 and not state.converged
    for _ in range(11):
        previous = state
        rows, state, violations = evaluate_thermal_coupling(*data, prior_state=previous)
        assert state.residual_k == abs(rows[0].t_junction_k - previous.temperature_field_k["U1"])
        assert state.converged == (state.residual_k <= 1e-3)
        assert not violations
        if state.converged:
            break
    assert state.converged and rows[0].t_junction_k == pytest.approx((330 - 0.04 * 298.15) / 0.96, abs=0.001)


def test_14_clamp_negative_power():
    data = fixture(device(power_temp_coeff_ppm_per_k=-50000))
    assert evaluate_thermal_coupling(*data, damping_alpha=1.0)[1].device_power_map_w == {"U1": 0.0}


def test_15_w45_fold_at_unity():
    for ppm, unstable in [(49999, False), (50000, True), (51000, True)]:
        m = simulate_operating_point(*fixture(device(power_temp_coeff_ppm_per_k=ppm)))
        assert m.thermal_runaway_detected is unstable
        if unstable:
            assert m.overall_verdict == Verdict.FAILED
            assert m.candidate_violations[0]["code"] == "CV-THERMAL-RUNAWAY"


def test_16_board_gain_no_double_counting():
    data = fixture(device(power_temp_coeff_ppm_per_k=25000), r_theta_board_k_per_w={"U1": 20.0})
    rows, state, _ = evaluate_thermal_coupling(*data)
    assert state.thermal_runaway_detected and rows[0].t_junction_k == 330.0


def test_17_physical_ceiling():
    b, c, f = fixture(pad_temperatures_k={"U1": 481.0})
    assert evaluate_thermal_coupling(change(b, contract=change(b.contract, thermal=None)), c, f)[2]
    assert evaluate_thermal_coupling(*fixture(pad_temperatures_k={"U1": 410.0}))[2]


def test_18_transient_and_board_peak():
    for k in ("transient_peak_temp_k", "max_board_temp_k"):
        assert evaluate_thermal_coupling(*fixture(**{k: 430.0}))[1].thermal_runaway_detected


def test_19_residual_diverges():
    data = fixture()
    state = None
    for pad in (310.0, 311.0, 313.0):
        data[2].thermal_field.pad_temperatures_k["U1"] = pad
        _, state, _ = evaluate_thermal_coupling(*data, prior_state=state)
    assert state.residual_k == 2 and state.thermal_runaway_detected


def test_20_no_stale_or_exhausted_state():
    data = fixture()
    state = evaluate_thermal_coupling(*data)[1]
    for prior in (
        change(state, board_id="stale"),
        change(state, temperature_field_k={}),
        change(state, iteration_idx=12),
    ):
        with pytest.raises(AssumptionViolation, match="H-11"):
            evaluate_thermal_coupling(*data, prior_state=prior)


def pdn_data(**kw):
    return fixture(device(nets=(1, 2, 3)), device(2, "C1", dissipation_uw=0), pdn=True, **kw)


def cap_parts(**kw):
    return bundle(
        "C1", datasheets=[sheet(nominal_capacitance_f=1e-6, nominal_inductance_h=1e-9, esr_ohm=0.02, **kw)]
    )


def test_series_cap_singular_y_unequal_z0():
    y = 2j * np.pi * np.array([1e5, 1e6, 1e7])[:, None, None] * 1e-9 * np.array([[1, -1], [-1, 1]])
    z0 = np.array([50.0, 75.0])
    a = y * np.sqrt(z0[:, None] * z0[None, :])
    eye = np.eye(2)
    s = (eye - a) @ np.linalg.inv(eye + a)
    result, err = bilinear_s_to_y(s, z0)
    assert err <= 1e-12
    assert np.max(abs(result - y)) < 1e-12
    assert np.max(abs(result.sum(axis=1))) < 1e-12


def touchstone(tmp_path, ports=2, shunt=False):
    path = tmp_path / f"capacitor.s{ports}p"
    lines = ["# Hz S RI R 50"]
    for f in np.geomspace(1e5, 1e8, 31):
        a = 2j * np.pi * f * 1e-10 * 50
        s = (
            [(1 - a) / (1 + a)]
            if ports == 1
            else [1 / (1 + 2 * a), 2 * a / (1 + 2 * a), 2 * a / (1 + 2 * a), 1 / (1 + 2 * a)]
        )
        if shunt:
            s = [-a / (2 + a), 2 / (2 + a), 2 / (2 + a), -a / (2 + a)]
        lines.append(str(f) + " " + " ".join(f"{z.real} {z.imag}" for z in s))
    path.write_text("\n".join(lines) + "\n")
    spec = pb.TouchstoneSpec(
        touchstone_provenance=source(path),
        port_count=ports,
        measurement_topology="one_port" if ports == 1 else "two_port_series_thru",
        port_z0_ohm=[50.0] * ports,
        freq_count=31,
        freq_min_hz=1e5,
        freq_max_hz=1e8,
        utf8_comment_hygiene_ok=True,
        kurokawa_max_sv=1.0,
        kurokawa_passive=True,
        reciprocity_max_err=0.0,
        verdict=OK,
    )
    return spec


@pytest.mark.parametrize("ports", [1, 2])
def test_live_touchstone(tmp_path, ports):
    spec = touchstone(tmp_path, ports)
    path = Path(spec.touchstone_provenance.source_path)
    parts = bundle("C1", touchstones=[spec])
    result = evaluate_pdn_impedances(*pdn_data(), parts=parts)[0]
    assert result.bilinear_s_to_y_max_err <= 1e-12
    jw = 2j * np.pi * np.array(result.freqs_hz)
    np.testing.assert_allclose(result.z_mag_ohm, abs(1 / (1 / (0.01 + jw * 1e-8) + jw * 1.01e-8)), rtol=1e-11)
    path.write_text("tampered")
    with pytest.raises(AssumptionViolation, match="digest"):
        evaluate_pdn_impedances(*pdn_data(), parts=parts)


def test_e125_same_net_cut_carries_zero_and_peak_refined():
    cut = evaluate_pdn_impedances(*pdn_data(cut=True))[0]
    assert cut.attached_decap_ids == [] and cut.detached_decap_ids == [2]
    assert "0 A" in cut.notes[-1]
    jw = 2j * np.pi * np.array(cut.freqs_hz)
    np.testing.assert_allclose(cut.z_mag_ohm, abs(1 / (1 / (0.01 + jw * 1e-8) + jw * 1e-8)), atol=1e-13)
    assert len(jw) > 19 and cut.f_peak_hz == pytest.approx(1 / (2 * np.pi * 1e-8), rel=1e-6)
    attached = evaluate_pdn_impedances(*pdn_data(), parts=cap_parts())[0]
    assert attached.attached_decap_ids == [2] and attached.z_peak_ohm < cut.z_peak_ohm
    assert attached.bilinear_s_to_y_max_err is None


def test_attachment_veto():
    data = pdn_data()
    data[1].topology.component_attachments.append(
        cb.ComponentAttachmentFlag(component_id=2, attached=False, attached_pad_count=1, total_pad_count=2)
    )
    assert evaluate_pdn_impedances(*data)[0].detached_decap_ids == [2]


def test_missing_model_and_target_failure():
    b, c, f = pdn_data()
    with pytest.raises(AssumptionViolation, match="H-02"):
        evaluate_pdn_impedances(b, c, f)
    b.contract.pdn_ports[0] = change(b.contract.pdn_ports[0], target_z_mohm=1)
    assert simulate_operating_point(b, c, f, parts=cap_parts()).overall_verdict == Verdict.FAILED


def test_bias_no_invented_derating():
    parts = cap_parts(max_voltage_v=16.0, dielectric_class="X7R")
    parts["C1"] = change(parts["C1"], category="MLCC")
    with pytest.raises(AssumptionViolation, match="curve"):
        evaluate_pdn_impedances(*pdn_data(), parts=parts)
    parts["C1"].notes.append(f"dc_bias:{source().sha256}:[[0,1e-6],[10,4e-7]]")
    result = evaluate_pdn_impedances(*pdn_data(), parts=parts)[0]
    jw = 2j * np.pi * np.array(result.freqs_hz)
    y = 1 / (0.01 + jw * 1e-8) + jw * 1e-8 + 1 / (0.02 + jw * 1e-9 + 1 / (jw * 7e-7))
    np.testing.assert_allclose(result.z_mag_ohm, abs(1 / y), rtol=1e-12)


def test_schur_batched_direct_inversion_and_open():
    z = np.array([[2 + 1j, 0.5, 0.3], [0.5, 1 - 0.1j, 0.2], [0.3, 0.2, 3 + 0.01j]])
    loads = np.array([[0, 0], [1j, 2], [0.3, 0.2j], [0, 1]])
    sweep = schur_decap_sweep(z, loads)
    exact = [np.linalg.inv(np.linalg.inv(z) + np.diag([0, *y]))[0, 0] for y in loads]
    assert max(abs(sweep - exact)) < 1e-12
    assert abs(schur_decap_sweep(z, loads[2]) - exact[2]) < 1e-12


def test_signed_bipolar():
    b, _, f = fixture(dc=True)
    pos, neg = evaluate_operating_points(b, f, ngspice_bin="not-needed")
    assert pos.node_voltages_v == {"source": 12, "load": 11.9}
    assert neg.node_voltages_v == {"source": -12, "load": -11.9}
    assert neg.device_currents_a["load"] == -0.5
    assert neg.device_powers_w == pos.device_powers_w
    b.contract.dc_rails[1] = change(b.contract.dc_rails[1], max_ir_drop_mv=99)
    assert evaluate_operating_points(b, f)[1].verdict == Verdict.FAILED


@pytest.mark.parametrize(
    "source_mv, limit_mv, expected",
    [(0, None, OK), (0, 100, OK), (0, 99, Verdict.FAILED), (99, None, Verdict.FAILED)],
)
def test_kelvin_drop_and_source_limits(source_mv, limit_mv, expected):
    b, c, f = fixture(dc=True, thermal=False)
    # 0.5 A through 0.2 ohm gives a 100 mV drop, even with a zero-volt reference.
    b.contract.dc_rails[0] = change(
        b.contract.dc_rails[0], source_voltage_mv=source_mv, max_ir_drop_mv=limit_mv
    )
    result = simulate_operating_point(b, c, f)
    case = result.operating_points[0]
    assert case.node_voltages_v["load"] == pytest.approx(source_mv / 1000 - 0.1)
    if source_mv == 0:
        assert case.device_powers_w == {}
    assert case.verdict == result.overall_verdict == expected


@pytest.mark.parametrize("source_mv", [0, 12000])
def test_single_net_rail_does_not_drive_spice(source_mv):
    b, _, f = fixture(dc=True, thermal=False)
    rail = change(b.contract.dc_rails[0], source_voltage_mv=source_mv, return_net_id=1, return_terminals=[1])
    b.contract.dc_rails[:] = [rail]
    f.dc_rails[:] = [change(f.dc_rails[0], return_net_id=1)]

    (case,), voltages = _rails(b, f)
    assert case.verdict == OK
    assert case.node_voltages_v["load"] == pytest.approx(source_mv / 1000 - 0.1)
    assert voltages == {}


def test_kelvin_probes_sharing_a_net_do_not_drive_spice():
    b, _, f = fixture(dc=True, thermal=False)
    # Net 1 is the first probe's supply and the second probe's return.
    first, second = b.contract.dc_rails
    b.contract.dc_rails[:] = [
        change(first, source_voltage_mv=0),
        change(second, source_voltage_mv=0, return_net_id=1, return_terminals=[1]),
    ]
    f.dc_rails[1] = change(f.dc_rails[1], return_net_id=1)

    cases, voltages = _rails(b, f)
    assert [case.verdict for case in cases] == [OK, OK]
    assert [case.node_voltages_v["load"] for case in cases] == pytest.approx([-0.1, -0.1])
    assert voltages == {}


def binding(terminal, *numbers, unit=1):
    return pb.SubcktPinBinding(
        subckt_terminal=terminal, role=terminal, package_pin_numbers=list(numbers), unit_index=unit
    )


def spice(path, terminals=("hi", "lo"), numbers=("1", "2"), **kw):
    pins = [binding(t, n) for t, n in zip(terminals, numbers, strict=True)]
    defaults = dict(
        security_scan_passed=True,
        qualification_status="pass_behavioral",
        verdict=OK,
        subckt_terminals=list(terminals),
        pin_bindings=pins,
        pin_binding_verified=True,
    )
    return bundle(
        spice_models=[
            pb.SpiceModelSpec(
                model_provenance=source(path),
                subckt_name="divider",
                transitive_closure_files=[path.name],
                behavioral_fixture="dc",
                behavioral_measurements={"r": 100.0},
                ngspice_version="ngspice-44.2",
                **(defaults | kw),
            )
        ]
    )


@pytest.mark.parametrize(
    "bad",
    [
        dict(qualification_status="syntax_only_held"),
        dict(verdict=Verdict.INCONCLUSIVE),
        dict(security_scan_passed=False),
        dict(security_flags=["blocked"]),
    ],
)
def test_reject_spice_before_outage(tmp_path, bad):
    path = tmp_path / "test.lib"
    path.write_text(".subckt divider hi lo\nR1 hi lo 100\n.ends divider\n")
    b, _, f = fixture(dc=True)
    with pytest.raises(AssumptionViolation, match="H-02"):
        evaluate_operating_points(b, f, parts=spice(path, **bad), ngspice_bin="not-a-real-binary")
    with pytest.raises(InfraViolation, match="IV-OUTAGE"):
        evaluate_operating_points(b, f, parts=spice(path), ngspice_bin="not-a-real-binary")


@live
def test_live_ngspice_bipolar_closure_and_replay(tmp_path):
    path = tmp_path / "test.lib"
    path.write_text(".subckt divider hi lo\nR1 hi mid 40\nR2 mid lo 60\n.ends divider\n")
    b, _, f = fixture(device(nets=(1, 3)), dc=True)
    parts = spice(path)
    result = evaluate_operating_points(b, f, parts=parts)[-1]
    assert result.node_voltages_v == pytest.approx({"1": 11.9, "2": -11.9})
    assert result.device_currents_a == pytest.approx({"1": 0.238, "2": -0.238})
    assert result.device_powers_w["U1"] == pytest.approx(23.8**2 / 100)
    assert result == evaluate_operating_points(b, f, parts=parts)[-1]
    path.write_text(".control\n.endc")
    with pytest.raises(AssumptionViolation, match="digest"):
        evaluate_operating_points(b, f, parts=parts)
    with pytest.raises(AssumptionViolation, match="directive"):
        evaluate_operating_points(b, f, parts=spice(path))


def ibis(**kw):
    return bundle(
        ibis_endpoints=[
            pb.IbisEndpointSpec(
                ibis_provenance=source(),
                ibis_version="5.1",
                component_name="driver",
                model_name="output",
                pin_name="1",
                direction="output",
                vcc_v=3.3,
                ibischk_executed=True,
                ibischk_version="7.2.1",
                ibischk_errors=0,
                ibischk_warnings=0,
                load_line_r_on_ohm=25.0,
                c_comp_f=2e-12,
                vi_vt_consistency_passed=True,
                verdict=OK,
                **(dict(power_clamp_vcc_minus_vpin_verified=True) | kw),
            )
        ]
    )


@live
def test_ibis_load_line():
    b, _, f = fixture()
    result = evaluate_operating_points(b, f, parts=ibis())[0]
    assert result.verdict == OK
    assert result.node_voltages_v == pytest.approx({"pin": 2.2, "vcc_minus_vpin": 1.1}, abs=1e-12)
    assert result.device_currents_a["load"] == pytest.approx(0.044, abs=1e-12)


@pytest.mark.parametrize("direction", ["input", "series", "terminator", "io", "output"])
@pytest.mark.parametrize(
    "bad",
    [
        {"verdict": Verdict.INCONCLUSIVE},
        {"ibischk_errors": 1},
        {"vi_vt_consistency_passed": False},
        {"ibischk_executed": False},
    ],
)
def test_unverified_ibis(direction, bad):
    b, _, f = fixture()
    parts = ibis(power_clamp_vcc_minus_vpin_verified=False)
    endpoints = parts["U1"].ibis_endpoints
    endpoints.append(change(endpoints[0], component_name="bad", direction=direction, **bad))
    with pytest.raises(AssumptionViolation, match="H-02"):
        evaluate_operating_points(b, f, parts=parts, ngspice_bin="must-not-run")


def test_roundtrip_and_repeatability():
    data = pdn_data(dc=True)
    parts = cap_parts()
    initial = simulate_operating_point(*data, parts=parts)
    assert initial.overall_verdict == Verdict.INCONCLUSIVE

    def run():
        return simulate_operating_point(*data, parts=parts, prior_state=initial.final_coupled_state)

    result = run()
    assert result.overall_verdict == OK and result.final_coupled_state.converged
    assert result.final_coupled_state.energy_balance_residual <= 1e-6
    (device_result,) = result.device_thermals
    assert device_result.refdes == "U1"
    assert device_result.t_junction_k == result.final_coupled_state.temperature_field_k["U1"] == 330.0
    assert device_result.margin_k == 70.0
    assert {m.domain for m in result.metrics} == {"thermal", "dc", "pi"}
    assert all(m.executed_fidelity_mode == FidelityMode.TWO_D_ONLY for m in result.metrics)
    assert all(NUMERIC_ONLY_NOTE in m.notes for m in result.metrics if m.domain == "dc")
    assert all(m.error_bounds and m.unit == m.error_bounds.unit for m in result.metrics)
    assert result.metrics[0].error_bounds.e_model == 0.04
    serialized = result.model_dump_json()
    assert serialized == run().model_dump_json()
    assert PhysicsMetrics.model_validate_json(serialized) == result


def test_executed_fidelity_tracks_each_extraction_and_circuit(stub_ibis_ngspice):
    full, roi, two_d = FidelityMode.FULL_3D, FidelityMode.TWO_D_PLUS_3D_ROI, FidelityMode.TWO_D_ONLY
    b, c, f = pdn_data(dc=True, max_board_temp_k=315.0, fidelity_mode=full, executed_fidelity_mode=roi)
    f = change(f, fidelity_mode=full)
    f.pdn_ports[0] = change(f.pdn_ports[0], fidelity_mode=roi, executed_fidelity_mode=two_d)
    result = simulate_operating_point(b, c, f, parts=cap_parts() | ibis())
    modes = {m.key: (m.fidelity_mode, m.executed_fidelity_mode) for m in result.metrics}
    for key in (f.thermal_field.observable_key, "thermal:U1:tj", "thermal:U1:margin"):
        assert modes[key] == (full, roi)
    assert modes["pdn:p"] == (roi, two_d)
    assert modes["pos:load"] == (two_d, two_d)
    assert {m.executed_fidelity_mode for m in result.metrics if m.domain == "si"} == {two_d}


def test_no_activity():
    assert simulate_operating_point(*fixture(thermal=False)).overall_verdict == Verdict.SKIPPED


def test_ideal_through_short_regularized():
    y, err = bilinear_s_to_y(np.array([[[0.0, 1.0], [1.0, 0.0]]]))
    assert np.isfinite(y).all() and err <= 1e-12 and abs(1 / y[0, 0, 0]) < 1e-10


def test_lossless_series_resonance_is_a_short():
    parts = bundle(
        "C1", datasheets=[sheet(nominal_capacitance_f=1e-6, nominal_inductance_h=1e-9, esr_ohm=0.0)]
    )
    result = evaluate_pdn_impedances(*pdn_data(), parts=parts)[0]
    assert min(result.z_mag_ohm) < 1e-14


@live
def test_verified_include_closure(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    data = tmp_path / "pcb-data"
    data.mkdir()
    monkeypatch.setenv("PCB_DATA_DIR", str(data))
    child = data / "load.lib"
    child.write_text(".subckt divider hi lo\nR1 hi lo 100\n.ends divider\n")
    (data / "manifest.json").write_text(
        '{"entries":[{"relpath":"load.lib","sha256":"' + source(child).sha256 + '"}]}'
    )
    root = data / "root.lib"
    root.write_text(".include load.lib\n")
    parts = spice(root)
    parts["U1"].spice_models[0].transitive_closure_files.append("load.lib")
    b, _, field = fixture(dc=True)
    result = evaluate_operating_points(b, field, parts=parts)[-1]
    assert result.device_currents_a["1"] == pytest.approx(0.119)
    child.write_text(child.read_text().replace("100", "1000"))
    with pytest.raises(AssumptionViolation, match="dependency digest"):
        evaluate_operating_points(b, field, parts=parts)


def test_thermal_terminal_to_logical_group():
    data = fixture(device(thermal_pad_group_id=22))
    data[0].contract.terminals.append(change(data[0].contract.terminals[1], terminal_group_id=22))
    assert evaluate_thermal_coupling(*data)[0][0].t_junction_k == 314.0


def test_explicit_thermal_group_excludes_nc_pads():
    component = device(thermal_pad_group_id=2)
    component.pads[1] = change(component.pads[1], is_nc=True)
    with pytest.raises(AssumptionViolation, match="unresolved thermal pad group 2") as exc:
        evaluate_thermal_coupling(*fixture(component))
    assert exc.value.hypothesis_id == HypothesisId.H11


def test_board_only_and_bound_provenance():
    data = fixture(device(dissipation_uw=0), max_board_temp_k=350.0)
    result = simulate_operating_point(*data)
    assert result.overall_verdict == OK and result.metrics[0].value == 350.0
    assert result.metrics[0].error_bounds.e_model == 0.04

    parts = cap_parts()
    parts["C1"] = change(parts["C1"], provenance_tier=ProvenanceTier.BOUNDED_FAMILY_PRIOR)
    result = simulate_operating_point(*pdn_data(thermal=False), parts=parts)
    assert result.metrics[0].provenance_tier == ProvenanceTier.BOUNDED_FAMILY_PRIOR


def test_failed_or_incomplete_domains_cannot_pass():
    board, canonical, field = pdn_data(thermal=False)
    field.pdn_ports[0] = change(field.pdn_ports[0], verdict=Verdict.FAILED)
    result = simulate_operating_point(board, canonical, field)
    assert result.pdn_impedances[0].verdict == result.overall_verdict == Verdict.FAILED
    field.pdn_ports.clear()
    with pytest.raises(AssumptionViolation, match="mismatch"):
        simulate_operating_point(board, canonical, field)


def test_no_success_on_missing_measurements(monkeypatch):
    def empty(args, **kw):
        return subprocess.CompletedProcess(args, 0, b"ngspice-44.2\n" if "--version" in args else b"")

    monkeypatch.setattr(shutil, "which", lambda _: "/test/ngspice")
    monkeypatch.setattr(subprocess, "run", empty)
    board, _, field = fixture()
    with pytest.raises(AssumptionViolation, match="probe"):
        evaluate_operating_points(board, field, parts=ibis())


def test_solver_timeout(monkeypatch):
    def timeout(args, **kw):
        raise subprocess.TimeoutExpired(args, kw["timeout"])

    monkeypatch.setattr(shutil, "which", lambda _: "/test/ngspice")
    monkeypatch.setattr(subprocess, "run", timeout)
    with pytest.raises(InfraViolation, match="IV-TIMEOUT"):
        simulate_operating_point(*fixture(), parts=ibis())


@live
def test_full_live_metric_replay(tmp_path):
    root = tmp_path / "bipolar.lib"
    root.write_text(".subckt divider hi g lo\nR1 hi g 100\nR2 g lo 100\n.ends divider\n")
    data = pdn_data(dc=True)
    parts = cap_parts() | spice(root, ("hi", "g", "lo"), ("1", "2", "3"))
    parts["U1"] = change(parts["U1"], ibis_endpoints=ibis()["U1"].ibis_endpoints)
    initial = simulate_operating_point(*data, parts=parts)

    def replay():
        return simulate_operating_point(*data, parts=parts, prior_state=initial.final_coupled_state)

    result = replay()
    assert result.overall_verdict == OK
    assert len(result.operating_points) == 4
    assert {m.domain for m in result.metrics} == {"thermal", "si", "dc", "pi"}
    assert result.model_dump_json() == replay().model_dump_json()


@pytest.mark.parametrize("direction", ["input", "series", "terminator"])
def test_verified_non_drivers_filtered_without_solver(direction):
    b, c, f = fixture(thermal=False)
    parts = ibis(power_clamp_vcc_minus_vpin_verified=False)
    eps = parts["U1"].ibis_endpoints
    eps[0] = change(eps[0], direction=direction, load_line_r_on_ohm=None, c_comp_f=None)
    assert evaluate_operating_points(b, f, parts=parts, ngspice_bin="must-not-run") == []
    assert simulate_operating_point(b, c, f, parts=parts).overall_verdict == Verdict.SKIPPED


@live
def test_ioff_no_power_clamp_and_multi_package():
    parts = ibis(power_clamp_vcc_minus_vpin_verified=False)
    eps = parts["U1"].ibis_endpoints
    eps.extend(
        [
            change(eps[0], component_name="pkg2", direction="io"),
            change(eps[0], component_name="pkg3", direction="input", load_line_r_on_ohm=None),
        ]
    )
    result = simulate_operating_point(*fixture(thermal=False), parts=parts)
    assert result.overall_verdict == OK
    assert {c.case_id for c in result.operating_points} == {
        "ibis:U1:driver:output:1:typ",
        "ibis:U1:pkg2:output:1:typ",
    }
    assert len(result.metrics) == 2 and all(m.domain == "si" for m in result.metrics)
    for case in result.operating_points:
        assert case.node_voltages_v == pytest.approx({"pin": 2.2})
        assert any("No verified POWER Clamp" in n for n in case.notes)
        assert case.device_powers_w["driver"] == pytest.approx(0.044 * 1.1)


@live
@pytest.mark.parametrize(
    "model,nets,stimuli",
    [
        ("D(IS=1e-12)", (1, 2), (650, -1000)),
        ("NPN(Is=1e-15 Bf=100)", (1, 3, 2), (1100, 710)),
        ("PNP(Is=1e-15 Bf=100)", (1, 3, 2), (-1100, -710)),
        ("NMOS(VTO=1 KP=.01)", (1, 3, 2), (1100, 5100)),
        ("PMOS(VTO=-1 KP=.01)", (1, 3, 2), (-1100, -5100)),
        ("NMOS(VTO=1 KP=.01)", (1, 3, 2, 2), (1100, 5100)),
        ("VDMOS(VTO=1 KP=.01)", (1, 3, 2), (1100, 5100)),
    ],
)
def test_spice_primitive_live(tmp_path, model, nets, stimuli):
    path = tmp_path / "device.lib"
    path.write_text(f".model helper D\n.MODEL DiViDeR {model}\n")
    b, _, f = fixture(device(nets=nets), dc=True)
    for i, mv in enumerate(stimuli):
        b.contract.dc_rails[i] = change(b.contract.dc_rails[i], source_voltage_mv=mv)
    if model.startswith("D"):
        parts = spice(path, ("A", "K"))
    elif model.startswith(("NPN", "PNP")):
        parts = spice(path, ("C", "B", "E"), ("1", "2", "3"))
    elif len(nets) == 4:
        parts = spice(path, ("D", "G", "S", "B"), ("1", "2", "3", "4"))
    else:
        parts = spice(path, ("D", "G", "S"), ("1", "2", "3"))
    case = evaluate_operating_points(b, f, parts=parts)[-1]
    assert case.verdict == OK and len(case.device_currents_a) == len(nets)
    assert case.device_currents_a["1"] * stimuli[0] > 0
    assert abs(sum(case.device_currents_a.values())) < 1e-9
    assert case.device_powers_w["U1"] > 0
    assert ("Discrete MOS bulk tied to source" in case.notes) == (
        model.startswith(("NMOS", "PMOS")) and len(nets) == 3
    )


@pytest.fixture
def stub_ibis_ngspice(monkeypatch):
    def fake(argv, **kwargs):
        output = b"44.2\n" if "--version" in argv else b"v(pin) = 2.2\ni(vcc) = -0.044\nv(clamp) = 1.1\n"
        return subprocess.CompletedProcess(argv, 0, output)

    monkeypatch.setattr(shutil, "which", lambda _: "/test/ngspice")
    monkeypatch.setattr(subprocess, "run", fake)


def test_bare_ngspice_version(stub_ibis_ngspice):
    b, _, f = fixture()
    case = evaluate_operating_points(b, f, parts=ibis())[0]
    assert case.verdict == OK and "44.2" in case.notes


@pytest.mark.parametrize("relative", ["manifest.json", "pcb-data/manifest.json"])
def test_data_path_from_worker_cwd(tmp_path, monkeypatch, relative):
    monkeypatch.delenv("PCB_DATA_DIR", raising=False)
    manifest = Path(__file__).resolve().parents[2] / "pcb-data" / "manifest.json"
    ref = change(source(manifest), source_path=relative)
    monkeypatch.chdir(tmp_path)
    assert source_bytes(ref) == manifest.read_bytes()


@pytest.mark.parametrize("bad", [-1.0, float("nan"), float("inf")])
def test_bad_uncertainty(bad):
    with pytest.raises(AssumptionViolation, match="H-03"):
        bounds("V", 1.0, numerical=bad)
    with pytest.raises(AssumptionViolation, match="H-11"):
        bounds("K", 300.0, numerical=bad, hypothesis=HypothesisId.H11)


def test_unstable_feedback_never_converges_at_zero_residual():
    data = fixture(device(power_temp_coeff_ppm_per_k=50000))
    first = simulate_operating_point(*data)
    prior = change(first.final_coupled_state, device_power_map_w={"U1": 1.0})
    result = simulate_operating_point(*data, prior_state=prior)
    state = result.final_coupled_state
    assert state.residual_k == 0.0 and state.thermal_runaway_detected
    assert result.candidate_violations and not state.converged


@pytest.mark.parametrize("field", ["max_board_temp_k", "transient_peak_temp_k"])
@pytest.mark.parametrize("limit", [None, 550_000])
def test_always_enforce_board_ceiling(field, limit):
    b, c, f = fixture(device(dissipation_uw=0), **{field: 501.0})
    b = change(
        b, contract=change(b.contract, thermal=ir.ThermalContract(max_board_temp_mk=limit) if limit else None)
    )
    result = simulate_operating_point(b, c, f)
    assert result.overall_verdict == Verdict.FAILED and result.thermal_runaway_detected
    assert not result.final_coupled_state.converged
    if field == "max_board_temp_k":
        assert result.metrics[0].verdict == Verdict.FAILED
    for bad in (float("nan"), float("inf")):
        invalid = change(f, thermal_field=change(f.thermal_field, **{field: bad}))
        with pytest.raises(AssumptionViolation, match="H-11"):
            simulate_operating_point(b, c, invalid)


@pytest.mark.parametrize("mode", [None, True, False])
def test_joule_contract(mode):
    b, c, f = fixture(dc=True)
    thermal = None if mode is None else ir.ThermalContract(couple_dc_joule_heat=mode)
    result = simulate_operating_point(change(b, contract=change(b.contract, thermal=thermal)), c, f)
    assert bool(result.final_coupled_state.spatial_joule_heat_map) == (mode is not False)
    assert f.dc_rails[0].spatial_joule_heat_map


@pytest.mark.parametrize("side", ["top", "bottom"])
def test_top_case_only_with_matching_sink(side):
    b, c, f = fixture(
        change(device(r_theta_jc_top_mk_per_w=1000), side=side), pad_temperatures_k={"U1": 370.0}
    )
    other = "bottom" if side == "top" else "top"
    wrong = ir.ThermalBoundarySpec(**{f"{other}_convection_mode": "cold_plate"}, cold_plate_temp_mk=290000)
    for boundary in (None, ir.ThermalBoundarySpec(), wrong):
        row = evaluate_thermal_coupling(change(b, thermal_boundary=boundary), c, f)[0][0]
        assert row.t_case_top_k is None and row.t_junction_k == 390.0
    cold = ir.ThermalBoundarySpec(**{f"{side}_convection_mode": "cold_plate"}, cold_plate_temp_mk=290000)
    row = evaluate_thermal_coupling(change(b, thermal_boundary=cold), c, f)[0][0]
    assert row.t_case_top_k == 290.0 and row.t_junction_k == pytest.approx((390 + 20 * 290) / 21)
    with pytest.raises(AssumptionViolation, match="H-11"):
        evaluate_thermal_coupling(change(b, thermal_boundary=change(cold, cold_plate_temp_mk=None)), c, f)


def test_inter_decap_antiresonance_on_two_point_grid():
    # Both series resonances fall inside the sole grid interval. At either
    # minimum the impedance is tiny compared with the intervening peak.
    b, c, f = fixture(
        device(),
        device(2, "C1", dissipation_uw=0),
        device(3, "C2", dissipation_uw=0),
        pdn=True,
        thermal=False,
    )
    b.contract.pdn_ports[0] = change(
        b.contract.pdn_ports[0],
        decap_component_ids=[2, 3],
        freq_points=2,
        freq_start_hz=8_000_000,
        freq_stop_hz=19_000_000,
        target_z_mohm=1000,
    )
    f.pdn_ports[0] = change(f.pdn_ports[0], l_loop_h=1e-6, c_diff_f=1e-11)
    parts = {}
    for name, cap in (("C1", 100e-9), ("C2", 40e-9)):
        parts.update(
            bundle(
                name, datasheets=[sheet(nominal_capacitance_f=cap, nominal_inductance_h=2.5e-9, esr_ohm=1e-4)]
            )
        )
    peak = evaluate_pdn_impedances(b, c, f, parts=parts)[0]
    freq = np.linspace(8e6, 19e6, 220001)
    jw = 2j * np.pi * freq
    y = 1 / (0.01 + jw * 1e-6) + jw * 1e-11
    for cap in (100e-9, 40e-9):
        y += 1 / (1e-4 + jw * 2.5e-9 + 1 / (jw * cap))
    expected = abs(1 / y)
    assert peak.f_peak_hz == pytest.approx(freq[expected.argmax()], abs=50.0)
    assert peak.z_peak_ohm == pytest.approx(expected.max(), rel=3e-5)
    assert peak.verdict == Verdict.FAILED


@pytest.mark.parametrize(
    ("supply", "ret", "bias"), [(5000, 2000, 3.0), (5000, -3000, 8.0), (-3000, -3000, 0.0)]
)
def test_mlcc_differential_bias(supply, ret, bias):
    b, c, f = pdn_data()
    for i, value in enumerate((supply, ret)):
        b.voltage_domains.domains[i] = change(
            b.voltage_domains.domains[i], nominal_voltage_mv=value, min_voltage_mv=value, max_voltage_mv=value
        )
    parts = cap_parts(max_voltage_v=10.0, dielectric_class="X7S")
    parts["C1"] = change(
        parts["C1"], category="MLCC", notes=[f"dc_bias:{source().sha256}:[[0,1e-6],[10,4e-7]]"]
    )
    result = evaluate_pdn_impedances(b, c, f, parts=parts)[0]
    jw = 2j * np.pi * np.array(result.freqs_hz)
    cap = (1.0 - 0.06 * bias) * 1e-6
    y = 1 / (0.01 + jw * 1e-8) + jw * 1e-8 + 1 / (0.02 + jw * 1e-9 + 1 / (jw * cap))
    np.testing.assert_allclose(result.z_mag_ohm, abs(1 / y), rtol=1e-12)


def test_h07_skip_reasons_no_phantom_values():
    b, c, f = pdn_data(dc=True, thermal=False)
    dc_reason = SkipReason.SKIPPED_BY_CONNECTIVITY_FAILURE
    pdn_reason = SkipReason.FIDELITY_MODE_EXCLUDED
    f.dc_rails[0] = change(f.dc_rails[0], verdict=Verdict.SKIPPED, skip_reason=dc_reason, voltage_drop_v=23.0)
    f.pdn_ports[0] = change(
        f.pdn_ports[0],
        verdict=Verdict.SKIPPED,
        skip_reason=pdn_reason,
        fidelity_mode=FidelityMode.FULL_3D,
        executed_fidelity_mode=FidelityMode.FULL_3D,
    )
    result = simulate_operating_point(b, c, f)
    case = result.operating_points[0]
    assert case.skip_reason == dc_reason
    assert case.verdict == Verdict.SKIPPED and not case.node_voltages_v
    assert not case.device_powers_w and not case.device_currents_a
    skipped = [m for m in result.metrics if m.verdict == Verdict.SKIPPED]
    assert {m.key: m.skip_reason for m in skipped} == {"pos": dc_reason, "pdn:p": pdn_reason}
    assert {m.key: m.executed_fidelity_mode for m in skipped} == {
        "pos": FidelityMode.TWO_D_ONLY,
        "pdn:p": FidelityMode.FULL_3D,
    }
    assert all(m.value is None and m.error_bounds is None for m in skipped)
    assert all(m.value is not None and m.key.startswith("neg:") for m in result.metrics if m.verdict == OK)
    assert result.overall_verdict == Verdict.INCONCLUSIVE


def test_skipped_rail_cannot_inject_stale_joule_heat():
    b, c, f = fixture(dc=True)
    f.dc_rails[1] = change(
        f.dc_rails[1], verdict=Verdict.SKIPPED, skip_reason=SkipReason.FIDELITY_MODE_EXCLUDED
    )
    state = simulate_operating_point(b, c, f).final_coupled_state
    assert [(cell.layer_id, cell.power_w) for cell in state.spatial_joule_heat_map] == [(1, 0.05)]


@pytest.mark.parametrize("domain", ["dc_rails", "pdn_ports"])
def test_h07_no_reasonless_skips(domain):
    b, c, f = pdn_data(dc=True, thermal=False)
    rows = getattr(f, domain)
    rows[0] = change(rows[0], verdict=Verdict.SKIPPED, skip_reason=SkipReason.NONE)
    with pytest.raises(AssumptionViolation, match="H-07"):
        simulate_operating_point(b, c, f, parts=cap_parts())


def test_spice_reference_and_eligible_model(tmp_path, monkeypatch):
    path = tmp_path / "part.lib"
    path.write_text(".subckt divider hi ref lo\nR1 hi lo 100\nR2 hi ref 1k\n.ends divider\n")
    ground = pb.SubcktPinBinding(subckt_terminal="ref", role="reference", reference_kind="spice_ground_ref")
    parts = spice(
        path,
        subckt_terminals=["hi", "ref", "lo"],
        pin_bindings=[binding("hi", "1"), ground, binding("lo", "2")],
    )
    part = parts["U1"]
    part.aliases.append("legacy")
    assert verified(part, "legacy") and not verified(part, "LEGACY")
    model = part.spice_models[0]
    held = change(model, verdict=Verdict.INCONCLUSIVE)
    part.spice_models.insert(0, held)

    def solve(binary, lines, probes, tol):
        assert "Xdut0 p0 0 p1 divider" in lines
        assert probes == ["v(n1)", "v(n2)", "i(vs0)", "i(vs1)"]
        return [11.9, 0, 0.1309, -0.119], []

    monkeypatch.setattr("operating_sim.circuit_cosim._solve", solve)
    b, _, f = fixture(dc=True)
    case = evaluate_operating_points(b, f, parts=parts)[-1]
    assert case.node_voltages_v == {"1": 11.9, "2": 0}
    assert case.device_currents_a == {"1": 0.1309, "2": -0.119}
    extra, _, fields = fixture(device(nets=(1, 2, 3)), dc=True)
    with pytest.raises(AssumptionViolation, match="unmapped"):
        evaluate_operating_points(extra, fields, parts=parts)
    for models in ([held], [model, model]):
        part.spice_models[:] = models
        with pytest.raises(AssumptionViolation, match="exactly one verified"):
            evaluate_operating_points(b, f, parts=parts)


def test_filter_verified_touchstone(tmp_path):
    spec = touchstone(tmp_path)
    held = change(spec, verdict=Verdict.INCONCLUSIVE)
    parts = bundle("C1", touchstones=[held, spec])
    assert evaluate_pdn_impedances(*pdn_data(), parts=parts)[0].z_mag_ohm
    for models in ([held], [spec, spec]):
        parts["C1"].touchstones[:] = models
        with pytest.raises(AssumptionViolation, match="exactly one verified"):
            evaluate_pdn_impedances(*pdn_data(), parts=parts)


def test_no_positional_or_partial_spice_binding(tmp_path, monkeypatch):
    path = tmp_path / "part.lib"
    path.write_text(".subckt divider hi lo\nR1 hi lo 100\n.ends divider\n")
    b, _, f = fixture(dc=True)
    for invalid in (
        dict(pin_binding_verified=False),
        dict(pin_bindings=[binding("hi", "1")]),
        dict(pin_bindings=[binding("hi", "1"), binding("lo", "1")]),
        dict(subckt_terminals=["lo", "hi"]),
    ):
        with pytest.raises(AssumptionViolation) as exc:
            evaluate_operating_points(b, f, parts=spice(path, **invalid), ngspice_bin="must-not-run")
        assert exc.value.hypothesis_id == HypothesisId.H02
    monkeypatch.setattr("operating_sim.circuit_cosim._solve", lambda *args: ([11.9, 0, 0.119, -0.119], []))
    case = evaluate_operating_points(b, f, parts=spice(path, pin_binding_verified=True))[-1]
    assert case.device_currents_a == {"1": 0.119, "2": -0.119}
    # Both pads are accounted for, but the same unit uses pad 1 twice.
    b, _, f = fixture(device(nets=(1, 1)), dc=True)
    parts = spice(path, pin_bindings=[binding("hi", "1", "2"), binding("lo", "1")])
    with pytest.raises(AssumptionViolation, match="ambiguous SPICE pin"):
        evaluate_operating_points(b, f, parts=parts, ngspice_bin="must-not-run")
    for nets, numbers in [((1, 2, 3), ("1",)), ((1, 2, 3), ("1", "3"))]:
        b, _, f = fixture(device(nets=nets), dc=True)
        parts = spice(path, pin_bindings=[binding("hi", *numbers), binding("lo", "2")])
        with pytest.raises(AssumptionViolation, match="unmapped|split nets"):
            evaluate_operating_points(b, f, parts=parts, ngspice_bin="must-not-run")


@live
def test_verified_package_pin_map_and_spice_heat(tmp_path):
    path = tmp_path / "part.lib"
    path.write_text(".subckt divider hi lo\nR1 hi lo 100\n.ends divider\n")
    parts = spice(path, pin_binding_verified=False)
    parts["U1"].package_pin_map.extend(
        [
            pb.PackagePinSpec(pin_number="2", pin_name="hi", role="supply"),
            pb.PackagePinSpec(pin_number="1", pin_name="lo", role="return"),
        ]
    )
    b, _, f = fixture(device(nets=(2, 1)), dc=True)
    with pytest.raises(AssumptionViolation, match="no verified SPICE pin binding"):
        evaluate_operating_points(b, f, parts=parts, ngspice_bin="must-not-run")
    parts["U1"].spice_models[0] = change(
        parts["U1"].spice_models[0],
        pin_binding_verified=True,
        pin_bindings=[binding("hi", "2"), binding("lo", "1")],
    )
    for nominal in (0, 1_000_000):
        data = fixture(device(nets=(2, 1), dissipation_uw=nominal), dc=True)
        result = simulate_operating_point(*data, parts=parts)
        case = result.operating_points[-1]
        assert case.device_currents_a == pytest.approx({"1": -0.119, "2": 0.119})
        assert result.final_coupled_state.device_power_map_w == pytest.approx({"U1": 11.9**2 / 100})
        assert result.device_thermals[0].t_junction_k == pytest.approx(310 + 20 * 11.9**2 / 100)


@live
def test_sot23_mosfet_and_jedec_diode_pin_order(tmp_path):
    path = tmp_path / "part.lib"
    path.write_text(".model divider VDMOS(VTO=1 KP=.01)\n")
    b, _, f = fixture(device(nets=(3, 2, 1)), dc=True)
    for i, mv in enumerate((1100, 5100)):
        b.contract.dc_rails[i] = change(b.contract.dc_rails[i], source_voltage_mv=mv)
    mos = spice(path, ("D", "G", "S"), ("3", "1", "2"))
    case = evaluate_operating_points(b, f, parts=mos)[-1]
    assert case.node_voltages_v == pytest.approx({"1": 5, "2": 0, "3": 1})
    assert case.device_currents_a["3"] > 0.01
    assert abs(case.device_currents_a["1"]) < 1e-9
    path.write_text(".model divider D(IS=1e-12)\n")
    b, _, f = fixture(device(nets=(2, 1)), dc=True)
    b.contract.dc_rails[0] = change(b.contract.dc_rails[0], source_voltage_mv=650)
    diode = spice(path, ("A", "K"), ("2", "1"))
    case = evaluate_operating_points(b, f, parts=diode)[-1]
    assert case.node_voltages_v == pytest.approx({"1": 0, "2": 0.55})
    assert case.device_currents_a["2"] > 1e-4


@live
def test_bav99_series_diodes_share_pin_3(tmp_path):
    path = tmp_path / "bav99.lib"
    path.write_text(".model divider D(IS=1e-12)\n")
    b, _, f = fixture(device(nets=(1, 2, 3)), dc=True)
    # Only drive the outer pins. The two identical diodes set the midpoint.
    b.contract.dc_rails[:] = [change(b.contract.dc_rails[0], source_voltage_mv=1200)]
    f.dc_rails.pop()
    pins = [binding("A", "1"), binding("K", "3"), binding("A", "3", unit=2), binding("K", "2", unit=2)]
    parts = spice(path, ("A", "K"), pin_bindings=pins)
    case = evaluate_operating_points(b, f, parts=parts)[-1]
    assert case.node_voltages_v == pytest.approx({"1": 1.1, "2": 0.0, "3": 0.55})
    current = case.device_currents_a["1"]
    assert current > 1e-4
    assert case.device_currents_a == pytest.approx({"1": current, "2": -current, "3": 0.0}, abs=1e-9)


@live
def test_parallel_package_pads_and_repeated_units(tmp_path):
    path = tmp_path / "part.lib"
    path.write_text(".subckt divider D G S\nR1 D S 100\nR2 G S 1meg\n.ends divider\n")
    q = device(nets=(2, 2, 2, 3, 1, 1, 1, 1))
    q.pads[1:3] = [change(pad, logical_pin_group_id=1) for pad in q.pads[1:3]]
    b, _, f = fixture(q, dc=True)
    pins = [binding("S", "1"), binding("D", "5", "6", "7", "8"), binding("G", "4")]
    parts = spice(path, ("D", "G", "S"), ("5", "4", "1"), pin_bindings=pins)
    case = evaluate_operating_points(b, f, parts=parts)[-1]
    assert len(case.node_voltages_v) == 8
    assert case.device_currents_a["5,6,7,8"] == pytest.approx(0.119)
    assert abs(sum(case.device_currents_a.values())) < 1e-9
    path.write_text(".subckt divider hi lo\nR1 hi lo 100\n.ends divider\n")
    b, _, f = fixture(device(nets=(1, 2, 3, 2)), dc=True)
    parts = spice(path)
    parts["U1"].spice_models[0].pin_bindings.extend([binding("hi", "3", unit=2), binding("lo", "4", unit=2)])
    case = evaluate_operating_points(b, f, parts=parts)[-1]
    assert case.device_currents_a == pytest.approx({"1": 0.119, "2": -0.119, "3": -0.119, "4": 0.119})


@live
@pytest.mark.parametrize("load", [50.0, 73.0])
def test_ibis_independent_pullup_pulldown_and_route_load(load):
    b, _, f = fixture()
    if load != 50:
        f.si_lines.append(
            fm.SiLineExtraction(
                route_id="tx",
                observable_key="si:tx",
                net_id=1,
                verdict=OK,
                solver_backend="fixture",
                z0_ohm=load,
            )
        )
    parts = ibis(pullup_r_on_ohm=688.83, pulldown_r_on_ohm=86.99)
    result = evaluate_operating_points(b, f, parts=parts)[0]
    assert result.verdict == OK
    assert result.node_voltages_v["pin"] == pytest.approx(3.3 * load / (load + 688.83))
    assert result.node_voltages_v["pin_low"] == pytest.approx(3.3 * 86.99 / (load + 86.99))
    assert any("50 ohm" in note for note in result.notes) == (load == 50)
    assert result.device_currents_a["load_low"] == pytest.approx(3.3 / (86.99 + load))


def test_ibis_invalid_pin_directional_data_or_route():
    b, _, f = fixture()
    for invalid in ({"pin_name": "99"}, {"pulldown_r_on_ohm": 86.99}, {"pullup_r_on_ohm": 688.83}):
        parts = ibis()
        endpoints = parts["U1"].ibis_endpoints
        endpoints[0] = change(endpoints[0], **invalid)
        with pytest.raises(AssumptionViolation, match="H-02"):
            evaluate_operating_points(b, f, parts=parts, ngspice_bin="must-not-run")
    f.si_lines.append(
        fm.SiLineExtraction(
            route_id="tx",
            observable_key="si:tx",
            net_id=1,
            verdict=Verdict.INCONCLUSIVE,
            solver_backend="fixture",
        )
    )
    with pytest.raises(AssumptionViolation, match="SI impedance"):
        evaluate_operating_points(b, f, parts=ibis(), ngspice_bin="must-not-run")


def test_touchstone_explicit_topology(tmp_path):
    spec = touchstone(tmp_path)
    data = pdn_data()
    # A floating series element draws zero combined current with equal drive.
    for topology, c in [("two_port_series_thru", 1e-10), ("two_port_shunt_thru", 0)]:
        parts = bundle("C1", touchstones=[change(spec, measurement_topology=topology)])
        result = evaluate_pdn_impedances(*data, parts=parts)[0]
        jw = 2j * np.pi * np.array(result.freqs_hz)
        expected = abs(1 / (1 / (0.01 + jw * 1e-8) + jw * (1e-8 + c)))
        np.testing.assert_allclose(result.z_mag_ohm, expected, rtol=1e-10)
    spec = change(touchstone(tmp_path, shunt=True), measurement_topology="two_port_shunt_thru")
    result = evaluate_pdn_impedances(*data, parts=bundle("C1", touchstones=[spec]))[0]
    jw = 2j * np.pi * np.array(result.freqs_hz)
    expected = abs(1 / (1 / (0.01 + jw * 1e-8) + jw * 1.01e-8))
    np.testing.assert_allclose(result.z_mag_ohm, expected, rtol=1e-10)
    for bad in ("multi_port_coupled", "unspecified", "one_port"):
        with pytest.raises(AssumptionViolation, match="topology"):
            evaluate_pdn_impedances(
                *data, parts=bundle("C1", touchstones=[change(spec, measurement_topology=bad)])
            )


def shunt_fixture(tmp_path, refs, samples):
    path = tmp_path / "fixture.s2p"
    lines = [
        "[Version] 2.0",
        "# Hz S RI R 50",
        "[Number of Ports] 2",
        "[Two-Port Data Order] 21_12",
        f"[Number of Frequencies] {len(samples)}",
        f"[Reference] {refs[0]} {refs[1]}",
        "[Network Data]",
    ]
    for freq, s in samples:
        lines.append(f"{freq} " + " ".join(f"{x.real:.17g} {x.imag:.17g}" for x in s.T.flat))
    path.write_text("\n".join([*lines, "[End]", ""]))
    return change(
        touchstone(tmp_path),
        touchstone_provenance=source(path),
        measurement_topology="two_port_shunt_thru",
        port_z0_ohm=refs,
        freq_count=len(samples),
        reciprocity_max_err=max(abs(s[0, 1] - s[1, 0]) for _, s in samples),
    )


@pytest.mark.parametrize(
    ("refs", "leads", "noisy"),
    [
        ([50.0, 75.0], [0.0, 0.0], False),
        ([50.0, 50.0], [0.025 + 0.01j, 0.07 + 0.03j], False),
        ([50.0, 75.0], [0.0, 0.0], True),
    ],
)
def test_shunt_thru_extracts_only_t_network_center(tmp_path, refs, leads, noisy):
    dut = 0.04 + 0.03j
    # Synthesize S from known Z, including distinct series arms on the fixture.
    z = (np.full((2, 2), dut) + np.diag(leads)) / np.sqrt(np.outer(refs, refs))
    s = np.linalg.solve(z + np.eye(2), z - np.eye(2))
    if noisy:
        s = np.round(s * (1 - 2e-8), 11)
        s[0, 1] += 2e-7
        s[1, 0] -= 2e-7
    assert np.linalg.svd(s, compute_uv=False)[0] <= 1 + 1e-14
    spec = shunt_fixture(tmp_path, refs, [(1e5, s), (1e8, s)])
    result = evaluate_pdn_impedances(*pdn_data(), parts=bundle("C1", touchstones=[spec]))[0]
    assert result.bilinear_s_to_y_max_err <= 1e-12
    jw = 2j * np.pi * np.array(result.freqs_hz)
    expected = abs(1 / (1 / (0.01 + jw * 1e-8) + jw * 1e-8 + 1 / dut))
    np.testing.assert_allclose(result.z_mag_ohm, expected, rtol=5e-8 if noisy else 1e-12)


def test_shunt_thru_disconnected_ports_are_indeterminate(tmp_path):
    s = np.array([[-0.5, 0.5], [0.5, -0.5]])
    spec = shunt_fixture(tmp_path, [50.0, 50.0], [(1e5, s), (1e6, np.eye(2)), (1e8, s)])
    with pytest.raises(AssumptionViolation, match="Indeterminate 0/0") as exc:
        evaluate_pdn_impedances(*pdn_data(), parts=bundle("C1", touchstones=[spec]))
    assert exc.value.hypothesis_id == HypothesisId.H02


def test_shunt_thru_zero_transmission_is_an_isolated_short(tmp_path):
    s = np.array([[-0.5, 0.5], [0.5, -0.5]])
    spec = shunt_fixture(tmp_path, [50.0, 50.0], [(1e5, s), (1e6, -np.eye(2)), (1e8, s)])
    result = evaluate_pdn_impedances(*pdn_data(), parts=bundle("C1", touchstones=[spec]))[0]
    assert result.bilinear_s_to_y_max_err <= 1e-12
    assert result.z_mag_ohm[result.freqs_hz.index(1e6)] == 0.0
    assert result.z_mag_ohm.count(0.0) == 1


def test_x5r_touchstone_rating_bias_and_no_double_correction(tmp_path):
    spec = change(touchstone(tmp_path), dc_bias_v=0.0, dielectric_class="X5R")
    data = pdn_data()
    parts = bundle("C1", touchstones=[spec], datasheets=[sheet(max_voltage_v=4.0)])
    for invalid in (parts, cap_parts(max_voltage_v=4.0, dielectric_class="X5R")):
        with pytest.raises(CandidateViolation, match="exceeds voltage rating"):
            evaluate_pdn_impedances(*data, parts=invalid)
    parts["C1"].datasheets[0] = sheet(max_voltage_v=5.0)
    with pytest.raises(AssumptionViolation, match="bias mismatch"):
        evaluate_pdn_impedances(*data, parts=parts)
    parts["C1"].notes.append(f"dc_bias:{source().sha256}:[[0,1e-10],[5,4e-11]]")
    for measured, cap in ((0.0, 4e-11), (5.0, 1e-10)):
        parts["C1"].touchstones[0] = change(spec, dc_bias_v=measured)
        result = evaluate_pdn_impedances(*data, parts=parts)[0]
        jw = 2j * np.pi * np.array(result.freqs_hz)
        expected = abs(1 / (1 / (0.01 + jw * 1e-8) + jw * (1e-8 + cap)))
        np.testing.assert_allclose(result.z_mag_ohm, expected, rtol=1e-10)


def test_schur_placement_matches_independent_series_path(monkeypatch):
    from operating_sim import pdn_skrf

    calls = []

    def observe(matrix, loads):
        calls.append(matrix.shape)
        return schur_decap_sweep(matrix, loads)

    monkeypatch.setattr(pdn_skrf, "schur_decap_sweep", observe)
    b, c, f = pdn_data()
    peaks = []
    for mm in (0, 40):
        # Synthetic B4 paths, 0.5 nH/mm and 0.2 mOhm/mm.
        f.pdn_ports[0] = change(
            f.pdn_ports[0],
            decap_mounting_inductance_h={2: 0.2e-9},
            decap_spreading_resistance_ohm={2: mm * 0.0002},
            decap_spreading_inductance_h={2: mm * 0.5e-9},
        )
        result = evaluate_pdn_impedances(b, c, f, parts=cap_parts())[0]
        peaks.append(result.z_peak_ohm)
        jw = 2j * np.pi * np.array(result.freqs_hz)
        zc = 0.02 + mm * 0.0002 + jw * (1.2e-9 + mm * 0.5e-9) + 1 / (jw * 1e-6)
        expected = abs(1 / (1 / (0.01 + jw * 1e-8) + jw * 1e-8 + 1 / zc))
        np.testing.assert_allclose(result.z_mag_ohm, expected, rtol=1e-10)
    assert calls and peaks[1] > 2 * peaks[0]
    f.pdn_ports[0] = change(f.pdn_ports[0], decap_spreading_inductance_h={3: 1e-9})
    with pytest.raises(AssumptionViolation, match="placement"):
        evaluate_pdn_impedances(b, c, f, parts=cap_parts())


def four_decap_pdn(mutual, *, cut=False):
    ids = [5, 2, 4, 3]  # B4 matrix order differs from the contract and the sorted live IDs.
    caps = [change(device(i, f"C{i}", dissipation_uw=0), part_id="C1") for i in ids]
    b, c, f = fixture(device(), *caps, pdn=True, thermal=False, cut=cut)
    b.contract.pdn_ports[0] = change(b.contract.pdn_ports[0], decap_component_ids=[2, 3, 4, 5])
    resistance = 0.0015 * np.eye(4) + 0.0005
    inductance = 2e-9 * ((1 - mutual) * np.eye(4) + mutual)
    mounting = dict.fromkeys(ids, 0.2e-9)
    if cut:
        # C2 is isolated. The other paths have equal total self L only after ID alignment.
        resistance[1, 1] += 0.1
        inductance[1, 1] += 10e-9
        mounting[5] += 0.1e-9
        inductance[0, 0] -= 0.1e-9
    f.pdn_ports[0] = change(
        f.pdn_ports[0],
        port_decap_ids=ids,
        plane_r_matrix_ohm=resistance.tolist(),
        plane_l_matrix_h=inductance.tolist(),
        decap_mounting_inductance_h=mounting,
        r_dc_ohm=0.0 if cut else 0.01,
    )
    return b, c, f


def test_bunched_decaps_have_higher_peak_than_distributed_decaps():
    peaks = []
    for mutual in (0.0, 0.9):
        result = evaluate_pdn_impedances(*four_decap_pdn(mutual), parts=cap_parts())[0]
        assert result.attached_decap_ids == [2, 3, 4, 5]
        # Symmetry forces equal currents. Each cap sees its row sum, then four paths parallel.
        jw = 2j * np.pi * np.array(result.freqs_hz)
        row = 0.0235 + jw * (3.2e-9 + 3 * mutual * 2e-9) + 1 / (jw * 1e-6)
        expected = abs(1 / (1 / (0.01 + jw * 1e-8) + jw * 1e-8 + 4 / row))
        np.testing.assert_allclose(result.z_mag_ohm, expected, rtol=1e-10)
        peaks.append(result.z_peak_ohm)
    assert peaks[1] > 2 * peaks[0]


def test_mutual_plane_cut_and_lossless_bare_pole():
    result = evaluate_pdn_impedances(*four_decap_pdn(0.9, cut=True), parts=cap_parts())[0]
    assert result.attached_decap_ids == [3, 4, 5] and result.detached_decap_ids == [2]
    jw = 2j * np.pi * np.array(result.freqs_hz)
    row = 0.023 + jw * (3.2e-9 + 2 * 1.8e-9) + 1 / (jw * 1e-6)
    pole = result.freqs_hz.index(1 / (2 * np.pi * 1e-8))
    assert result.z_mag_ohm[pole] == pytest.approx(abs(row[pole]) / 3)
    expected = abs(1 / (1 / (jw * 1e-8) + jw * 1e-8 + 3 / row))
    np.testing.assert_allclose(result.z_mag_ohm, expected, rtol=1e-10)


def test_unequal_decaps_follow_shared_and_private_paths():
    b, c, f = fixture(device(), device(2, "C1"), device(3, "C2"), pdn=True, thermal=False)
    b.contract.pdn_ports[0] = change(b.contract.pdn_ports[0], decap_component_ids=[2, 3])
    f.pdn_ports[0] = change(
        f.pdn_ports[0],
        port_decap_ids=[3, 2],
        plane_r_matrix_ohm=[[0.006, 0.001], [0.001, 0.003]],
        plane_l_matrix_h=[[6e-9, 2e-9], [2e-9, 3e-9]],
        decap_mounting_inductance_h={2: 0.2e-9, 3: 0.5e-9},
        decap_spreading_resistance_ohm={2: 0.003, 3: 0.006},
        decap_spreading_inductance_h={2: 3e-9, 3: 6e-9},
    )
    cap = sheet(nominal_capacitance_f=100e-9, nominal_inductance_h=2e-9, esr_ohm=0.01)
    parts = cap_parts() | bundle("C2", datasheets=[cap])
    result = evaluate_pdn_impedances(b, c, f, parts=parts)[0]
    # Equivalent T network: both currents pass through the mutual impedance once.
    jw = 2j * np.pi * np.array(result.freqs_hz)
    private1 = 0.022 + jw * 2.2e-9 + 1 / (jw * 1e-6)
    private2 = 0.015 + jw * 6.5e-9 + 1 / (jw * 100e-9)
    loaded = 0.001 + jw * 2e-9 + 1 / (1 / private1 + 1 / private2)
    expected = abs(1 / (1 / (0.01 + jw * 1e-8) + jw * 1e-8 + 1 / loaded))
    np.testing.assert_allclose(result.z_mag_ohm, expected, rtol=1e-10)


@pytest.mark.parametrize("shared_h", [0.0, 2e-9])
def test_resonant_shorts_at_bare_pole_with_singular_plane(shared_h):
    b, c, f = four_decap_pdn(0.0)
    # Isolate the coincident resonance from genuine lossless parallel poles.
    b.contract.pdn_ports[0] = change(
        b.contract.pdn_ports[0], freq_start_hz=14_000_000, freq_stop_hz=18_000_000
    )
    f.pdn_ports[0] = change(
        f.pdn_ports[0],
        r_dc_ohm=0.0,
        plane_r_matrix_ohm=np.zeros((4, 4)).tolist(),
        plane_l_matrix_h=np.full((4, 4), shared_h).tolist(),
        decap_mounting_inductance_h={},
    )
    cap = sheet(nominal_capacitance_f=1e-8, nominal_inductance_h=1e-8, esr_ohm=0.0)
    result = evaluate_pdn_impedances(b, c, f, parts=bundle("C1", datasheets=[cap]))[0]
    pole = result.freqs_hz.index(1 / (2 * np.pi * 1e-8))
    assert result.z_mag_ohm[pole] == pytest.approx(1e8 * shared_h)


def test_singular_plane_with_high_impedance_bypass_at_bare_pole():
    ids = [2, 3, 4]
    b, c, f = fixture(device(), device(2, "C1"), device(3, "C2"), device(4, "C3"), pdn=True, thermal=False)
    b.contract.pdn_ports[0] = change(
        b.contract.pdn_ports[0], decap_component_ids=ids, freq_start_hz=159_150, freq_stop_hz=159_160
    )
    shared_h = 0.3e-9
    plane = shared_h * np.array([[1, 1, 0.5], [1, 1, 0.5], [0.5, 0.5, 2]])
    f.pdn_ports[0] = change(
        f.pdn_ports[0],
        r_dc_ohm=0.0,
        l_loop_h=1e-6,
        c_diff_f=1e-6,
        port_decap_ids=ids,
        plane_r_matrix_ohm=np.zeros((3, 3)).tolist(),
        plane_l_matrix_h=plane.tolist(),
        decap_mounting_inductance_h=dict.fromkeys(ids, 0.0),
    )
    resonant = sheet(nominal_capacitance_f=1e-6, nominal_inductance_h=1e-6, esr_ohm=0.0)
    bypass = sheet(nominal_capacitance_f=100e-12, nominal_inductance_h=1e-9, esr_ohm=0.0)
    parts = bundle("C1", datasheets=[resonant]) | bundle("C2", datasheets=[resonant])
    parts |= bundle("C3", datasheets=[bypass])
    result = evaluate_pdn_impedances(b, c, f, parts=parts)[0]
    assert result.attached_decap_ids == ids
    pole = result.freqs_hz.index(1 / (2 * np.pi * 1e-6))
    # The identical rows combine into one path. The finite bypass shifts |Z| by 7.5 ppb.
    jw = 1j * 1e6
    shared = jw * shared_h
    third = 2 * shared + jw * 1e-9 + 1 / (jw * 100e-12)
    expected = (shared * third - (shared / 2) ** 2) / third
    assert result.z_mag_ohm[pole] == pytest.approx(abs(expected), rel=1e-12, abs=0)


def test_rank_deficient_plane_with_distinct_rows_at_bare_pole():
    ids = [2, 3, 4, 5]
    caps = [change(device(i, f"C{i}"), part_id="C1") for i in ids[:3]]
    b, c, f = fixture(device(), *caps, device(5, "C5"), pdn=True, thermal=False)
    b.contract.pdn_ports[0] = change(
        b.contract.pdn_ports[0], decap_component_ids=ids, freq_start_hz=159_150, freq_stop_hz=159_160
    )
    # The null mode [1, 1, -2, 0] changes the current split but not the total.
    q = np.array([[1, 1, -2, 0], [1, -1, 0, 0], [1, 1, 1, 4], [4, 4, 4, -3]]).T
    q = q / np.linalg.norm(q, axis=0)
    plane = q @ np.diag([0, 1.13, 2.87, 1.0]) @ q.T * 1e-9
    f.pdn_ports[0] = change(
        f.pdn_ports[0],
        r_dc_ohm=0.0,
        l_loop_h=1e-6,
        c_diff_f=1e-6,
        port_decap_ids=ids,
        plane_r_matrix_ohm=np.zeros((4, 4)).tolist(),
        plane_l_matrix_h=plane.tolist(),
    )
    resonant = sheet(nominal_capacitance_f=1e-6, nominal_inductance_h=1e-6, esr_ohm=0.0)
    bypass = sheet(nominal_capacitance_f=0.1e-12, nominal_inductance_h=1e-9, esr_ohm=0.0)
    parts = bundle("C1", datasheets=[resonant]) | bundle("C5", datasheets=[bypass])
    result = evaluate_pdn_impedances(b, c, f, parts=parts)[0]
    assert result.attached_decap_ids == ids
    pole = result.freqs_hz.index(1 / (2 * np.pi * 1e-6))
    # Rows 3 and 4 depend only on the total resonant current and the bypass current.
    jw = 1e6j
    shared, mutual = jw * plane[2, 2], jw * plane[2, 3]
    fourth = jw * (plane[3, 3] + 1e-9) + 1 / (jw * 0.1e-12)
    expected = (shared * fourth - mutual**2) / (shared + fourth - 2 * mutual)
    assert result.z_mag_ohm[pole] == pytest.approx(abs(expected), rel=1e-12, abs=0)


def test_multidecade_decap_bank_at_first_series_resonance():
    b, c, f = fixture(device(), device(2, "C1"), device(3, "C2"), pdn=True, thermal=False)
    b.contract.pdn_ports[0] = change(b.contract.pdn_ports[0], decap_component_ids=[2, 3])
    f.pdn_ports[0] = change(
        f.pdn_ports[0],
        port_decap_ids=[2, 3],
        plane_r_matrix_ohm=np.zeros((2, 2)).tolist(),
        plane_l_matrix_h=(1e-9 * np.array([[2, 1], [1, 2]])).tolist(),
    )
    first = sheet(nominal_capacitance_f=100e-6, nominal_inductance_h=1e-9, esr_ohm=1e-9)
    second = sheet(nominal_capacitance_f=10e-12, nominal_inductance_h=0.5e-9, esr_ohm=0.01)
    parts = bundle("C1", datasheets=[first]) | bundle("C2", datasheets=[second])
    result = evaluate_pdn_impedances(b, c, f, parts=parts)[0]
    f0 = 1 / (2 * np.pi * np.sqrt((2e-9 + 1e-9) * 100e-6))
    jw = 2j * np.pi * f0
    # At resonance Z11 is just ESR. Invert the two-port analytically at unit voltage.
    z11, z12 = 1e-9, jw * 1e-9
    z22 = 0.01 + jw * 2.5e-9 + 1 / (jw * 10e-12)
    y_bank = (z11 + z22 - 2 * z12) / (z11 * z22 - z12**2)
    y_bare = 1 / (0.01 + jw * 1e-8) + jw * 1e-8
    expected = abs(1 / (y_bare + y_bank))
    assert result.z_mag_ohm[result.freqs_hz.index(f0)] == pytest.approx(expected, rel=1e-8, abs=0)


def test_full_rank_resonant_branch_with_high_impedance_bypass():
    plane = 1e-6 * np.array([[2, 1], [1, 2]])
    jw = 1j / np.sqrt(3e-6 * 1e-12)
    first = 1e-6 + jw * 1e-6 + 1 / (jw * 1e-12)
    loads = 1 / np.array([[first, -1e10j]])
    y = _parallel_y(jw * plane[None], loads)[0]
    z11, z12, z22 = 1e-6, jw * 1e-6, jw * 2e-6 - 1e10j
    expected = (z11 * z22 - z12**2) / (z11 + z22 - 2 * z12)
    assert abs(1 / y) == pytest.approx(abs(expected), rel=1e-8, abs=0)


def test_resonant_short_with_small_retained_singular_value_at_bare_pole():
    # The null vector [-5, 1, 7] overlaps the drive even though the weak mode
    # carries large opposing currents. No unit-voltage solution exists.
    q = np.array([[1, -2, 1], [5, 4, 3], [-5, 1, 7]]).T
    q = q / np.linalg.norm(q, axis=0)
    cos, sin = np.cos(0.2), np.sin(0.2)
    q = q @ np.array([[cos, -sin, 0], [sin, cos, 0], [0, 0, 1]])
    plane = q @ np.diag([1, 2e-12, 0]) @ q.T * 1e-9
    y = _parallel_y(1e6j * plane[None], np.full((1, 3), np.inf, dtype=complex))
    assert y[0] == np.inf

    ids = [2, 3, 4]
    caps = [change(device(i, f"C{i}"), part_id="C1") for i in ids]
    b, c, f = fixture(device(), *caps, pdn=True, thermal=False)
    b.contract.pdn_ports[0] = change(
        b.contract.pdn_ports[0], decap_component_ids=ids, freq_start_hz=159_150, freq_stop_hz=159_160
    )
    f.pdn_ports[0] = change(
        f.pdn_ports[0],
        r_dc_ohm=0.0,
        l_loop_h=1e-6,
        c_diff_f=1e-6,
        port_decap_ids=ids,
        plane_r_matrix_ohm=np.zeros((3, 3)).tolist(),
        plane_l_matrix_h=plane.tolist(),
    )
    resonant = sheet(nominal_capacitance_f=1e-6, nominal_inductance_h=1e-6, esr_ohm=0.0)
    result = evaluate_pdn_impedances(b, c, f, parts=bundle("C1", datasheets=[resonant]))[0]
    assert result.attached_decap_ids == ids
    pole = result.freqs_hz.index(1 / (2 * np.pi * 1e-6))
    assert result.z_mag_ohm[pole] == 0.0


def test_internal_odd_mode_resonance_pivots_to_parallel_admittance(monkeypatch):
    from operating_sim import pdn_skrf

    calls = []

    def observe(branch, loads):
        calls.append(branch.shape)
        return _parallel_y(branch, loads)

    monkeypatch.setattr(pdn_skrf, "_parallel_y", observe)
    plane = (np.zeros((3, 3)), 1e-9 * (np.eye(3) + 1))
    f_odd = 1 / (2 * np.pi * np.sqrt((1e-9 + 1e-9) * 89.1e-9))
    jw = 2j * np.pi * f_odd
    y_bare = 1 / (0.01 + jw * 1e-8) + jw * 1e-8
    cap = jw * 1e-9 + 1 / (jw * 89.1e-9)
    z = pdn_skrf._coupled_response(jw, y_bare, plane, np.full(3, 1 / cap), admittance=False)
    # The drive excites only the common mode, whose plane inductance is the row sum.
    expected = 1 / (y_bare + 3 / (jw * 4e-9 + cap))
    assert abs(z) == pytest.approx(abs(expected), rel=1e-11, abs=0)
    assert calls == [(1, 3, 3)]


@pytest.mark.parametrize("reactance", [3e-4, 1e-10])
def test_singular_plane_with_open_bypass(reactance):
    branch = 1j * reactance * np.array([[1, 1, 0.5], [1, 1, 0.5], [0.5, 0.5, 2]])
    y = _parallel_y(branch[None], np.array([[np.inf, np.inf, 0.0]], dtype=complex))
    assert y[0] == pytest.approx(1 / (1j * reactance), rel=1e-12, abs=0)


def test_batched_open_ports_follow_each_frequency_mask():
    branch = np.broadcast_to(1j * np.array([[2, 1], [1, 4]]), (3, 2, 2))
    loads = np.array([[np.inf, 0.0], [0.0, np.inf], [0.0, 0.0]], dtype=complex)
    np.testing.assert_array_equal(_parallel_y(branch, loads), [-0.5j, -0.25j, 0j])


@pytest.mark.parametrize("plane", [np.zeros((2, 2)), np.array([[1, -1], [-1, 1]])])
def test_even_mode_short_has_infinite_admittance(plane):
    f = np.geomspace(1e5, 1e8, 20)
    reactance = np.r_[1j, 2j * np.pi * f * 1e-9, 1e-3j, 1e-5j]
    loads = np.full((len(reactance), 2), np.inf, dtype=complex)
    y = _parallel_y(reactance[:, None, None] * plane, loads)
    assert y.dtype == np.complex128
    np.testing.assert_array_equal(y, np.full(len(reactance), np.inf))


@pytest.mark.parametrize(
    "plane",
    [
        np.array([[0.3e-9, np.sqrt(0.21e-18)], [np.sqrt(0.21e-18), 0.7e-9]]),
        np.outer(np.sqrt([2, 3]), np.sqrt([2, 3])) * 1e-9,
    ],
)
def test_rounded_rank_one_plane_has_infinite_admittance(plane):
    jw = 2j * np.pi * np.geomspace(1e5, 1e8, 50)
    loads = np.full((len(jw), 2), np.inf, dtype=complex)
    y = _parallel_y(jw[:, None, None] * plane, loads)
    np.testing.assert_array_equal(y, np.full(len(jw), np.inf))


def test_lossless_even_mode_series_resonance_is_a_short():
    plane = 1e-9 * np.array([[2, 1], [1, 2]])
    f_even = 1 / (2 * np.pi * np.sqrt(4e-9 * 100e-9))
    jw = 2j * np.pi * f_even
    loads = np.full((1, 2), 1 / (jw * 1e-9 + 1 / (jw * 100e-9)))
    assert _parallel_y(jw * plane[None], loads)[0] == np.inf


def test_high_q_even_mode_near_resonance_has_finite_impedance():
    plane = 1e-6 * np.array([[2, 1], [1, 2]])
    f_even = 1 / (2 * np.pi * np.sqrt(4e-6 * 1e-12))
    jw = 2j * np.pi * (f_even * (1 + 1e-9))
    loads = np.full((1, 2), 1 / (1e-6 + jw * 1e-6 + 1 / (jw * 1e-12)))
    y = _parallel_y(jw * plane[None], loads)[0]
    # Each identical branch sees the plane row sum plus its own ESL.
    expected = (1e-6 + jw * 4e-6 + 1 / (jw * 1e-12)) / 2
    assert abs(1 / y) == pytest.approx(abs(expected), rel=1e-6, abs=0)


@pytest.mark.parametrize(
    "invalid",
    [
        {"port_decap_ids": [2, 2, 3, 4]},
        {"port_decap_ids": [2, 3, 4, 6]},
        {"plane_l_matrix_h": []},
        {"plane_r_matrix_ohm": [[0.0], []]},
        {"plane_r_matrix_ohm": np.zeros((4, 3)).tolist()},
        {"plane_l_matrix_h": np.eye(3).tolist()},
        {"plane_r_matrix_ohm": np.diag([0.0, np.nan, 0.0, 0.0]).tolist()},
        {"plane_l_matrix_h": np.triu(np.full((4, 4), 1e-9)).tolist()},
        {"plane_l_matrix_h": (np.full((4, 4), 2e-9) - np.eye(4) * 1e-9).tolist()},
        {"plane_r_matrix_ohm": np.diag([0.0, -0.01, 0.0, 0.0]).tolist()},
    ],
)
def test_invalid_mutual_plane_fails_h02_before_slicing(invalid):
    b, c, f = four_decap_pdn(0.9, cut=True)
    f.pdn_ports[0] = change(f.pdn_ports[0], **invalid)
    with pytest.raises(AssumptionViolation) as exc:
        evaluate_pdn_impedances(b, c, f, parts=cap_parts())
    assert exc.value.hypothesis_id == HypothesisId.H02


def test_lossless_bare_pole_with_placement():
    b, c, f = pdn_data()
    f.pdn_ports[0] = change(
        f.pdn_ports[0],
        r_dc_ohm=0.0,
        decap_mounting_inductance_h={2: 1e-9},
        decap_spreading_resistance_ohm={2: 0.005},
    )
    result = evaluate_pdn_impedances(b, c, f, parts=cap_parts())[0]
    jw = 2j * np.pi * np.array(result.freqs_hz)
    path = 0.025 + jw * 2e-9 + 1 / (jw * 1e-6)
    pole = result.freqs_hz.index(1 / (2 * np.pi * 1e-8))
    assert result.z_mag_ohm[pole] == pytest.approx(abs(path[pole]))
    expected = abs(1 / (1 / (jw * 1e-8) + jw * 1e-8 + 1 / path))
    np.testing.assert_allclose(result.z_mag_ohm, expected, rtol=1e-11)


def test_coincident_lossless_decaps_with_placement():
    b, c, f = fixture(device(), device(2, "C1"), device(3, "C2"), pdn=True, thermal=False)
    b.contract.pdn_ports[0] = change(b.contract.pdn_ports[0], decap_component_ids=[2, 3])
    f.pdn_ports[0] = change(f.pdn_ports[0], decap_mounting_inductance_h={2: 0.0, 3: 0.0})
    cap = sheet(nominal_capacitance_f=1e-6, nominal_inductance_h=1e-8, esr_ohm=0.0)
    parts = bundle("C1", datasheets=[cap]) | bundle("C2", datasheets=[cap])
    result = evaluate_pdn_impedances(b, c, f, parts=parts)[0]
    resonance = result.freqs_hz.index(1 / (2 * np.pi * np.sqrt(1e-8 * 1e-6)))
    assert result.attached_decap_ids == [2, 3]
    assert result.z_mag_ohm[resonance] == 0.0
    assert np.all(np.isfinite(result.z_mag_ohm))


def test_picard_keeps_superposed_heat_and_device_reference():
    b, c, f = fixture(device(power_temp_ref_mk=320000, power_temp_coeff_ppm_per_k=1000), dc=True)
    prior = None
    for watts in (0.14, 0.15):
        heat = [fm.SpatialHeatCell(layer_id=1, x_nm=1, y_nm=2, power_w=watts)]
        f = change(f, multi_rail_superposed_heat_map=heat, multi_rail_cross_term_power_w=watts - 0.1)
        devices, state, _ = evaluate_thermal_coupling(b, c, f, prior_state=prior, damping_alpha=1.0)
        assert state.spatial_joule_heat_map == heat
        assert state.device_power_map_w["U1"] == pytest.approx(1 + 0.001 * (devices[0].t_junction_k - 320))
        prior = state


def test_datasheet_case_sink_and_stackup_glass_transition():
    b, c, f = fixture(max_board_temp_k=350.0)
    boundary = ir.ThermalBoundarySpec(top_convection_mode="cold_plate", cold_plate_temp_mk=290000)
    b = change(b, thermal_boundary=boundary, stackup=change(b.stackup, board_tg_mk=340000))
    parts = bundle(datasheets=[sheet(r_theta_jc_top_k_per_w=20.0)])
    result = simulate_operating_point(b, c, f, parts=parts)
    assert result.device_thermals[0].t_junction_k == pytest.approx(310)
    assert result.thermal_runaway_detected and result.metrics[0].verdict == Verdict.FAILED


def test_fixed_heat_without_junctions_preserves_picard_power_and_evidence():
    data = fixture(
        device(3, "L1", thermal_model_kind="junction_2r", r_theta_jb_mk_per_w=None),
        device(2, "R1", thermal_model_kind="pad_surface_only"),
        device(r_theta_jb_mk_per_w=None),
    )
    parts = bundle(datasheets=[sheet(document_kind="other", r_theta_jb_k_per_w=9)])
    result = simulate_operating_point(*data, parts=parts)
    state = result.final_coupled_state
    assert state.converged and state.residual_k == 0 and state.temperature_field_k == {}
    assert state.device_power_map_w == {"U1": 1, "R1": 1, "L1": 1}
    assert not result.device_thermals and result.unverified_thermal_refdes == ["U1", "L1"]
    assert result.overall_verdict == Verdict.INCONCLUSIVE
    metrics = {m.key: m for m in result.metrics}
    for ref in result.unverified_thermal_refdes:
        hold = metrics[f"thermal:{ref}:tj"]
        assert hold.value is hold.error_bounds is None and hold.verdict == Verdict.INCONCLUSIVE
        assert hold.skip_reason == SkipReason.MISSING_THERMAL_EVIDENCE
    pad = metrics["thermal:R1:pad_temp"]
    assert pad.value == 310 and pad.verdict == OK and pad.error_bounds.e_total == pytest.approx(0.05)
    assert simulate_operating_point(*data, prior_state=state).final_coupled_state.converged
    with pytest.raises(AssumptionViolation, match="H-11"):
        evaluate_thermal_coupling(*data, prior_state=change(state, device_power_map_w={}))


@pytest.mark.parametrize("mode", [None, "pad_surface_only"])
def test_no_junction_ceiling_and_disallowed_paths(mode):
    kw = dict(thermal_model_kind=mode, r_theta_jb_mk_per_w=None)
    result = simulate_operating_point(*fixture(device(**kw), pad_temperatures_k={"U1": 600.0}))
    assert result.overall_verdict == Verdict.FAILED and result.thermal_runaway_detected
    assert not result.final_coupled_state.converged
    if mode:
        assert result.metrics[0].verdict == Verdict.FAILED
    for extra in (dict(power_temp_coeff_ppm_per_k=1), dict(bottom=True)):
        with pytest.raises(AssumptionViolation, match="H-11"):
            evaluate_thermal_coupling(*fixture(device(**kw, **extra)))
    with pytest.raises(AssumptionViolation, match="package escape"):
        evaluate_thermal_coupling(*fixture(device(**kw), notes=["package.v1 [1,1,0,310,0]"]))
    with pytest.raises(AssumptionViolation, match="H-11"):
        evaluate_thermal_coupling(*fixture(device(**kw)), parts=bundle(overall_verdict=Verdict.FAILED))


@pytest.mark.parametrize("nets", [(1, 3), (2, 3), (1, 1)])
def test_unstimulated_before_closure_and_internal_reference(tmp_path, monkeypatch, nets):
    path = tmp_path / "ref.lib"
    path.write_text(".subckt divider hi ref lo\nR1 hi lo 100\n.ends divider\n")
    ground = pb.SubcktPinBinding(subckt_terminal="ref", role="reference", reference_kind="spice_ground_ref")
    parts = spice(
        path,
        subckt_terminals=["hi", "ref", "lo"],
        pin_bindings=[binding("hi", "1"), ground, binding("lo", "2")],
    )
    data = fixture(device(nets=nets, thermal_model_kind="pad_surface_only"), dc=True)
    b, c, f = data
    # Leave net 3 floating by removing the negative supply and its extraction.
    b.contract.dc_rails.pop()
    f.dc_rails.pop()
    explicit = change(b, contract=change(b.contract, spice_component_ids=[1]))
    with pytest.raises(AssumptionViolation, match="Missing DC stimulus"):
        simulate_operating_point(explicit, c, f, parts=parts)
    monkeypatch.setattr("operating_sim.circuit_cosim._closure", lambda *_: pytest.fail("unexpected closure"))
    result = simulate_operating_point(*data, parts=parts)
    case = result.operating_points[-1]
    assert case.verdict == Verdict.SKIPPED and case.skip_reason == SkipReason.NOT_APPLICABLE_UNSTIMULATED
    assert result.overall_verdict == OK and not result.unverified_thermal_refdes
    assert result.final_coupled_state.device_power_map_w == {"U1": 1}


def test_stimulated_binding_containment_and_explicit_scope(tmp_path, monkeypatch):
    path = tmp_path / "part.lib"
    path.write_text(".subckt divider hi lo\nR1 hi lo 100\n.ends divider\n")
    parts = spice(path, pin_binding_verified=False)
    b, c, f = fixture(device(thermal_model_kind="pad_surface_only"), dc=True)
    f = change(f, fidelity_mode=FidelityMode.FULL_3D)
    result = simulate_operating_point(b, c, f, parts=parts)
    case = result.operating_points[-1]
    assert result.overall_verdict == case.verdict == Verdict.INCONCLUSIVE
    metric = next(m for m in result.metrics if m.key == "spice:U1")
    assert metric.fidelity_mode == FidelityMode.FULL_3D
    assert metric.executed_fidelity_mode == FidelityMode.TWO_D_ONLY
    assert metric.skip_reason == case.skip_reason == SkipReason.CIRCUIT_BINDING_UNAVAILABLE
    assert metric.value is metric.error_bounds is None and metric.notes == case.notes
    selected = change(b, contract=change(b.contract, spice_component_ids=[1]))
    with pytest.raises(AssumptionViolation, match="H-02"):
        simulate_operating_point(selected, c, f, parts=parts)
    with pytest.raises(AssumptionViolation, match="H-02"):
        simulate_operating_point(selected, c, f)
    parts = spice(path)
    monkeypatch.setattr("operating_sim.circuit_cosim._solve", lambda *_: ([11.9, 0, 0.119, -0.119], []))
    result = simulate_operating_point(selected, c, f, parts=parts)
    assert result.final_coupled_state.device_power_map_w["U1"] == pytest.approx(11.9 * 0.119)
    excluded = change(b, contract=change(b.contract, spice_component_ids=[]))
    monkeypatch.setattr("operating_sim.circuit_cosim._solve", lambda *_: pytest.fail("unexpected SPICE"))
    result = simulate_operating_point(excluded, c, f, parts=parts)
    assert result.final_coupled_state.device_power_map_w == {"U1": 1}
    assert [case.case_id for case in result.operating_points] == ["pos", "neg"]


@pytest.mark.parametrize("mode", [None, "pad_surface_only"])
def test_generic_bottom_rating_without_exposed_pad(mode):
    data = fixture(device(thermal_model_kind=mode, r_theta_jb_mk_per_w=None))
    parts = bundle(datasheets=[sheet(r_theta_jc_bot_k_per_w=30.0, r_theta_jb_k_per_w=None)])
    devices, state, _ = evaluate_thermal_coupling(*data, parts=parts)
    assert not devices and state.device_power_map_w == {"U1": 1}
    _, updated, _ = evaluate_thermal_coupling(
        *data, parts=parts, prior_state=state, spice_powers_w={"U1": 2.0}, damping_alpha=0.6
    )
    assert updated.device_power_map_w["U1"] == pytest.approx(1.6)
    assert not updated.converged


@pytest.mark.parametrize("tamper", [False, True])
def test_auxiliary_spice_security_fails_loudly(tmp_path, tamper):
    path = tmp_path / "part.lib"
    path.write_text(".subckt divider hi lo\nR1 hi lo 100\n.ends divider\n")
    parts = spice(path, security_scan_passed=tamper)
    if tamper:
        path.write_text(path.read_text().replace("100", "200"))
    with pytest.raises(AssumptionViolation, match="H-02"):
        simulate_operating_point(*fixture(device(), dc=True), parts=parts)
