"""B4 field checks on dimensioned coupons and B2-compiled port geometry."""

import hashlib
import importlib.util
import math
import shutil
import xml.etree.ElementTree as ET

import numpy as np
import pytest
import shapely as sh
from field_extractor import roi_crop as roi
from scipy.constants import epsilon_0

from schemas import board_ir as ir, canonical_board as cb
from schemas.errors import (
    AssumptionViolation,
    CandidateViolation,
    FidelityMode,
    InfraViolation,
    SkipReason,
    Verdict,
)
from field_extractor import pdn_palace_3d as pdn, si_2d_tem as si
from field_extractor import rf_openems_3d as rf
from field_extractor.roi_crop import compute_roi_crop_box

TWO = FidelityMode.TWO_D_ONLY
MM = 1_000_000


def point(x, y):
    return ir.PointNm(x_nm=round(x * MM), y_nm=round(y * MM))


def rect(x, y, X, Y):
    return cb.IntPolygonNm(exterior=[point(x, y), point(X, y), point(X, Y), point(x, Y)])


def coupon(*, gap=False, pair=False, overetch=0, loss=0, rf=False, line=False, dual=False, thick=False):
    height = 1.6 if thick else 0.75 if rf else 0.2
    span = 8 if rf else 2
    outline = ir.BoardOutline(outer_ring=rect(0, 0, span, span).exterior)
    stack = ir.StackupSpec(
        layers=[
            ir.LayerSpec(
                layer_id=1,
                name="top",
                kind="copper",
                z_bottom_nm=35000 + int(height * MM),
                thickness_nm=35000,
            ),
            ir.LayerSpec(layer_id=2, name="bottom", kind="copper", z_bottom_nm=0, thickness_nm=35000),
            ir.LayerSpec(
                layer_id=3,
                name="core",
                kind="dielectric",
                z_bottom_nm=35000,
                thickness_nm=int(height * MM),
                er_ppm=4400000 if thick else 4300000,
                tan_delta_ppm=loss,
            ),
        ]
    )
    regions = []
    copper = []
    pads = []
    terms = []
    components = []
    for i in (1, 2):
        face = rect(0, 0, span, span)
        if rf and i == 1:
            face = rect(1, 1, 7, 7)
        regions.append(
            cb.LayerNetCopperRegion(
                layer_id=i,
                net_id=i,
                region_id=i,
                polygons=[face],
                total_area_nm2=round((6 if rf and i == 1 else span) ** 2 * MM**2),
            )
        )
        copper.append(
            ir.CopperPrimitive(
                layer_id=i, net_id=i, primitive_id=i, kind="pour", polygon=face.exterior, holes=face.holes
            )
        )
        x = span / 2
        kw = dict(
            component_id=i, logical_pin_group_id=i, pad_id=i, net_id=i, layer_ids=[i], center=point(x, x)
        )
        pads.append(
            cb.ResolvedTerminalPad(
                **kw, terminal_group_id=i, polygon=rect(x - 0.5, x - 0.5, x + 0.5, x + 0.5)
            )
        )
        terms.append(
            ir.TerminalGroupSpec(
                terminal_group_id=i,
                name=str(i),
                component_id=i,
                logical_pin_group_id=i,
                net_id=i,
                role="rf_port",
            )
        )
        components.append(
            ir.ComponentInstance(
                component_id=i,
                refdes=f"P{i}",
                part_id="test",
                side="top" if i == 1 else "bottom",
                center=kw["center"],
                pads=[ir.PadSpec(**kw, pin_id=i, pin_number=str(i), shape="rect", width_nm=MM, height_nm=MM)],
            )
        )
    if line:
        # 100 mm of uniform trace. Keep the reference cutout separate from the trace geometry.
        outline = ir.BoardOutline(outer_ring=rect(0, 0, 102, 2).exterior)
        copper, regions, components, pads, terms = [], [], [], [], []
        traces = [(1, 1, rect(1, 0.4, 101, 0.76)), (2, 2, rect(0, 0, 102, 2))]
        if pair:
            traces.append((1, 3, rect(1, 0.91, 101, 1.27)))
        for lid, net, shape in traces:
            area = 36 * MM**2
            if net == 2:
                area = 204 * MM**2
                if gap:
                    shape.holes.append(rect(49, 0.3, 50, 0.8).exterior)
                    area -= MM**2 // 2
            copper.append(
                ir.CopperPrimitive(
                    layer_id=lid,
                    net_id=net,
                    primitive_id=net,
                    kind="region",
                    polygon=shape.exterior,
                    holes=shape.holes,
                )
            )
            regions.append(
                cb.LayerNetCopperRegion(
                    region_id=net, net_id=net, layer_id=lid, polygons=[shape], total_area_nm2=area
                )
            )
    route = ir.SiRouteContract(
        route_id="SI",
        net_id=1,
        layer_id=1,
        trace_width_nm=360000,
        length_nm=100 * MM,
        reference_net_ids=[2],
        companion_net_id=3 if pair else None,
        trace_spacing_nm=150000 if pair else None,
        freq_stop_hz=14000000000,
    )
    port = ir.PdnPortContract(port_id="PI", supply_net_id=1, return_net_id=2, pos_terminal=1, neg_terminal=2)
    antenna = ir.RfPortContract(
        port_id="RF",
        feed_net_id=1,
        return_net_id=2,
        feed_terminal=1,
        return_terminal=2,
        freq_start_hz=2500000000 if thick else 5000000000,
        freq_stop_hz=6000000000 if thick else 12000000000,
        freq_points=11,
        max_timesteps=3600,
    )
    if dual:
        antenna = antenna.model_copy(
            update={"kind": "through", "port2_feed_terminal": 3, "port2_return_terminal": 4}
        )
        for i, x in enumerate((2.5, 2.5, 5.5, 5.5)):
            j = i % 2
            center = point(x, 4)
            pad = pads[j].model_copy(
                update={
                    "terminal_group_id": i + 1,
                    "component_id": i + 1,
                    "pad_id": i + 1,
                    "center": center,
                    "polygon": rect(x - 0.5, 3.5, x + 0.5, 4.5),
                }
            )
            component = components[j]
            landing = component.pads[0].model_copy(
                update={"center": center, "pad_id": i + 1, "component_id": i + 1}
            )
            component = component.model_copy(
                update={"component_id": i + 1, "refdes": f"P{i + 1}", "center": center, "pads": [landing]}
            )
            term = terms[j].model_copy(
                update={"component_id": i + 1, "terminal_group_id": i + 1, "name": str(i + 1)}
            )
            pads[i : i + 1] = [pad]
            terms[i : i + 1] = [term]
            components[i : i + 1] = [component]
    board = ir.BoardIR(
        board_id="coupon",
        source_format="synthetic",
        stackup=stack,
        outline=outline,
        nets=[ir.NetSpec(net_id=i, name=str(i)) for i in (1, 2, 3)],
        components=components,
        copper=copper,
        fab_process_calibration=ir.FabProcessCalibration(trace_overetch_per_edge_nm=overetch),
        voltage_domains=ir.VoltageDomainMap(
            domains=[
                ir.VoltageDomainSpec(
                    domain_id=1,
                    name="v",
                    net_ids=[1, 2, 3],
                    min_voltage_mv=0,
                    max_voltage_mv=5000,
                    nominal_voltage_mv=5000,
                )
            ]
        ),
        contract=ir.SchematicAndTerminalContract(
            terminals=terms,
            si_routes=[route] if line else [],
            pdn_ports=[] if line else [port],
            rf_ports=[] if line else [antenna],
        ),
    )
    raw = ir.dumps_canonical_board_ir(board)
    sha = hashlib.sha256(raw).hexdigest()
    canonical = cb.CanonicalBoard(
        board_id="coupon",
        board_ir_sha256=sha,
        stackup=stack,
        exact_fab_view=cb.ExactFabView(outline=outline, post_drill_copper=regions),
        topology=cb.PhysicalTopologyGraph(
            resolved_terminals=pads,
            cw_h1_witness=cb.CwComplexH1Witness(
                num_vertices=0,
                num_edges=0,
                num_faces=0,
                betti_0_components=0,
                betti_1_loops=0,
                euler_characteristic=0,
                independent_graph_matches=True,
            ),
        ),
        solver_views=cb.SolverGeometryViews(
            dc_view=cb.DcSolverView(
                via_polygon_sides=12,
                witness=cb.GeometryApproximationWitness(
                    view_name="test",
                    shorts_delta=0,
                    opens_delta=0,
                    max_area_delta_pct=0.0,
                    max_width_delta_nm=0,
                    max_inter_conductor_gap_delta_nm=0,
                    passed=True,
                ),
            )
        ),
    )
    return board, canonical


@pytest.mark.skipif(not importlib.util.find_spec("palace_solver"), reason="Palace missing")
def test_live_palace():
    (result,) = pdn.extract_pdn_ports(*coupon())
    print(result)
    assert result.c_diff_f > epsilon_0 * 4.3 * 4e-6 / 0.0002 and result.l_loop_h > 0
    assert result.convergence_delta_pct < 1 and result.ports_clipped_div_js_zero


@pytest.mark.skipif(not shutil.which("openEMS"), reason="openEMS missing")
def test_live_openems():
    (result,) = rf.extract_rf_ports(*coupon(rf=True))
    print(result)
    assert result.kurokawa_max_sv <= 1.02 and math.isfinite(result.realized_gain_dbi)


def test_crop_expands_and_clips():
    board, _ = coupon()
    trace = ir.CopperPrimitive(
        primitive_id=7,
        net_id=3,
        kind="track",
        layer_id=1,
        start=point(1.7, 1),
        end=point(2.01, 1),
        width_nm=100001,
    )
    board = board.model_copy(update={"copper": [trace]})

    def crop():
        return compute_roi_crop_box(
            board,
            target_points_nm=[(1600000, MM)],
            halo_nm=10000,
            coupled_decay_nm=100000,
            trigger_reason="hot neighbor",
        )

    first = crop()
    board.components.reverse()
    assert crop() == first
    assert first.included_component_ids == [1, 2] and first.included_net_ids == [1, 2, 3]
    assert first.clipped_to_outline and first.max_x_nm == 2 * MM and first.min_x_nm == 500000


@pytest.mark.parametrize(
    "points,halo", [([], 10), ([(0, 0)], 0), ([(0, 0)], -1), ([(1.5, 0)], 1), ([(3 * MM, 0)], 2)]
)
def test_bad_crop(points, halo):
    with pytest.raises(AssumptionViolation, match="H-06"):
        compute_roi_crop_box(coupon()[0], target_points_nm=points, halo_nm=halo, trigger_reason="test")


@pytest.mark.parametrize("radius", [None, 0, 75_123, 300_000])
def test_roundrect_footprint_matches_fab_dfm_and_thermal(radius):
    from buildability.dfm_checker import pad_geometry
    from field_extractor import thermal_2d
    from geometry_compiler.lowerer import pad_polygon
    from shapely.affinity import scale

    template = coupon()[0].components[0].pads[0]
    pad = template.model_copy(
        update=dict(shape="roundrect", height_nm=600_000, corner_radius_nm=radius, rotation_mdeg=31000)
    )
    footprint = roi.pad_footprint(pad)
    assert footprint.equals(roi.polygon(pad_polygon(pad)))
    assert footprint.equals(pad_geometry(pad))
    thermal = scale(thermal_2d._pad(pad), MM, MM, origin=(0, 0))
    assert footprint.equals_exact(thermal, tolerance=1e-6)


def test_roundrect_footprint_rejects_oversize_radius():
    template = coupon()[0].components[0].pads[0]
    pad = template.model_copy(update=dict(shape="roundrect", corner_radius_nm=500_001))
    with pytest.raises(CandidateViolation, match="corner_radius_nm"):
        roi.pad_footprint(pad)


@pytest.mark.parametrize("h,er", [(0.2, 4.3), (0.254, 3.48), (0.76, 3.48)])
@pytest.mark.parametrize("w,s", [(0.35, 0.18), (0.2, 0.1), (0.8, 0.15)])
def test_cbcpw(h, er, w, s):
    w, s, h = np.array([w, s, h]) * 1e-3
    exact = si.analytical_cbcpw_z0(w, s, h, er)
    fem = si.solve_2d_tem_cross_section(w, h, er, coplanar_gap_m=s)
    print(w, s, h, er, exact, fem.z0_ohm)
    assert abs(fem.z0_ohm / exact - 1) < 0.01


def test_microstrip_sweep():
    (result,) = si.extract_si_lines(
        *coupon(
            line=True,
        )
    )
    assert result.verdict == Verdict.VERIFIED and result.g_s_per_m == 0 and result.z0_error_bounds
    assert 48 < result.z0_ohm < 52 and 560 < result.delay_ps < 630
    assert result.freqs_hz[0] == 1e8 and result.freqs_hz[-1] == 14e9
    assert len(result.s21_db) == len(result.s11_db) == len(result.freqs_hz)
    assert result.s21_db[-1] < result.s21_db[0] < 0
    (changed,) = si.extract_si_lines(*coupon(line=True, loss=20000, overetch=20000))
    assert changed.z0_ohm > result.z0_ohm and changed.s21_db[-1] < result.s21_db[-1]
    assert changed.g_s_per_m == pytest.approx(2 * math.pi * 1e8 * changed.c_f_per_m * 0.02)


def test_plane_and_pair():
    (cut,) = si.extract_si_lines(*coupon(line=True, gap=True))
    assert cut.ref_plane_discontinuity_detected and cut.verdict == Verdict.INCONCLUSIVE
    (pair,) = si.extract_si_lines(*coupon(line=True, pair=True))
    assert pair.verdict == Verdict.VERIFIED
    assert pair.z_diff_ohm == 2 * pair.z_odd_ohm and pair.z_even_ohm > pair.z_odd_ohm
    near = si.solve_2d_tem_cross_section(0.36, 0.2, 4.3, upper_h_m=0.4, thickness_m=0.035)
    assert near.eps_eff == pytest.approx(4.3) and near.z0_ohm < 50


def test_planes_and_via_mutual():
    b, k = coupon()
    (r,) = pdn.extract_pdn_ports(b, k, fidelity_mode=TWO)
    assert r.fidelity_mode == r.executed_fidelity_mode == TWO
    assert r.port_decap_ids == r.plane_r_matrix_ohm == r.plane_l_matrix_h == []
    assert r.c_diff_f == pytest.approx(epsilon_0 * 4.3 * 4e-6 / 0.0002, abs=1e-19)
    assert r.l_loop_h > 0 and r.r_dc_ohm > 0 and r.impedance_error_bounds.e_dimensional >= 40

    def loop(x):
        vias = [
            ir.DrillHole(
                kind="via",
                drill_id=i,
                net_id=i,
                center=point(u, 1),
                drill_diameter_nm=100000,
                pad_diameter_nm=300000,
                plating_thickness_nm=25000,
                start_layer_id=1,
                end_layer_id=2,
            )
            for i, u in enumerate((0.3, x), 1)
        ]
        return pdn.extract_pdn_ports(b.model_copy(update={"drills": vias}), k, fidelity_mode=TWO)[0].l_loop_h

    assert r.l_loop_h < loop(0.7) < loop(1.7)


def test_overhang_and_limits():
    b, k = coupon()
    pads = k.topology.resolved_terminals
    pads[0] = pads[0].model_copy(update={"polygon": rect(1, 1, 2.1, 2)})
    with pytest.raises(AssumptionViolation, match="overhang"):
        pdn.extract_pdn_ports(b, k)
    assert pdn.THREADS["OPENBLAS_NUM_THREADS"] == pdn.THREADS["OMP_NUM_THREADS"] == "1"
    assert pdn.OPTIONS["Mesh.RandomSeed"] == pdn.OPTIONS["General.NumThreads"] == 1
    assert pdn.OPTIONS["Mesh.RandomFactor"] == 1e-9
    for fn, n in [(pdn._budget, 6000), (rf._budget, 1200000)]:
        fn(n)
        with pytest.raises(CandidateViolation, match="CV-COMPLEXITY"):
            fn(n + 1)


def test_maxwell(tmp_path):
    folder = tmp_path / "postpro"
    folder.mkdir()
    file = folder / "terminal-C.csv"
    header = "i, C[i][1] (F), C[i][2] (F)\n"
    file.write_text(header + "1,3,-1\n2,-1,3\n")
    assert pdn._matrix(tmp_path, "C", 2) == pytest.approx(2.0)
    for bad in ["1,1,-2\n2,-2,1", "1,3,-1\n2,-2,3", "1,3,nan\n2,nan,3"]:
        file.write_text(header + bad)
        with pytest.raises(AssumptionViolation):
            pdn._matrix(tmp_path, "C", 2)


def test_short_and_skip():
    b, k = coupon(rf=True)
    k.topology.cross_net_shorts.append(cb.NetShortPair(net_a_id=1, net_b_id=2))
    (r,) = rf.extract_rf_ports(b, k, fidelity_mode=TWO)
    assert r.fidelity_mode == r.executed_fidelity_mode == TWO
    assert (
        r.verdict == Verdict.SKIPPED and r.skip_reason == SkipReason.FIDELITY_MODE_EXCLUDED and not r.s11_db
    )
    with pytest.raises(CandidateViolation, match="CV-SHORT"):
        rf.extract_rf_ports(b, k)
    ports = b.contract.rf_ports
    for edit in ({"allow_dc_short_shunt": True}, {"kind": "shunt_fed_antenna"}):
        ports[0] = ports[0].model_copy(update={"allow_dc_short_shunt": False, **edit})
        with pytest.raises(InfraViolation, match="IV-OUTAGE"):
            rf.extract_rf_ports(b, k, openems_bin="/missing-em")


def test_grid():
    b, k = coupon(rf=True)
    port = b.contract.rf_ports[0]
    scene = rf._scene(b, k, port, FidelityMode.FULL_3D, False)
    axes = rf._grid(scene, 0.6)
    raw = rf._write_xml(port, k, scene, axes, 0, 8e9)
    assert raw == rf._write_xml(port, k, scene, axes, 0, 8e9)
    doc = ET.fromstring(raw)
    assert doc.find("FDTD").get("NumberOfTimesteps") == str(port.max_timesteps)
    assert list(doc.find(".//BoundaryCond").attrib.values()) == ["PML_8"] * 6
    for name, lines in zip("XYZ", axes):
        assert np.array_equal(lines, np.fromstring(doc.find(".//" + name + "Lines").text, sep=","))
        d = np.diff(lines)
        assert d.max() <= scene[-2] * 1.000001
        assert max(d[:-1] / d[1:]) < 1.3 and max(d[1:] / d[:-1]) < 1.3
    assert axes[0][8] <= -scene[-1] / 4 and axes[0][-9] >= 8 * MM + scene[-1] / 4
    assert len(doc.findall(".//DumpBox")) == 12
    h = doc.find(".//ProbeBox[@Type='1']//P1")
    assert float(h.get("Z")) == 410000 and 410000 not in axes[2]
    assert len(doc.findall(".//LumpedElement")) == 1
    assert np.diff(rf._grid(scene._replace(maximum=700000), 0.8)[2]).max() <= 700001


def test_power_waves():
    assert rf._gate(np.array([[[0, 0.8], [0.8, 0]]])) == pytest.approx((0.8, 0))
    for s in ([[0, 0.8], [0.7, 0]], [[0.8, 0.8], [0.8, 0.8]], [[np.nan]]):
        with pytest.raises(AssumptionViolation):
            rf._gate(np.array([s]))


@pytest.mark.skipif(not shutil.which("openEMS"), reason="openEMS missing")
def test_live_through():
    (result,) = rf.extract_rf_ports(*coupon(rf=True, dual=True), fidelity_mode=FidelityMode.FULL_3D)
    print(result)
    assert len(result.s21_db) == 11 and result.reciprocity_max_err < 0.02
    assert result.kurokawa_max_sv <= 1.02 and result.directivity_dbi is None


def test_shunt_stub_is_retained():
    b, k = coupon(rf=True)
    pads = k.topology.resolved_terminals
    for i, x in enumerate((3, 4.5)):
        pads[i] = pads[i].model_copy(
            update={"layer_ids": [1], "center": point(x, 4), "polygon": rect(x - 0.5, 3.5, x + 0.5, 4.5)}
        )
    # A U-shaped DC path leaves exactly 0.5 mm of air at the feed.
    regions = k.exact_fab_view.post_drill_copper
    regions[0] = regions[0].model_copy(update={"polygons": [rect(2.5, 3.5, 3.5, 6), rect(3.5, 5, 5, 6)]})
    regions.append(
        cb.LayerNetCopperRegion(
            region_id=3, net_id=2, layer_id=1, polygons=[rect(4, 3.5, 5, 5)], total_area_nm2=1500000000000
        )
    )
    port = b.contract.rf_ports[0]
    with pytest.raises(CandidateViolation, match="CV-SHORT"):
        rf._scene(b, k, port, FidelityMode.FULL_3D, False)
    scene = rf._scene(b, k, port, FidelityMode.FULL_3D, True)
    axes = rf._grid(scene, 0.8)
    doc = ET.fromstring(rf._write_xml(port, k, scene, axes, 0))
    assert doc.find(".//LumpedElement").get("Direction") == "0"
    assert any(
        float(v.get("X1")) == 5 * MM and float(v.get("X2")) == 6 * MM for v in doc.findall(".//Metal//Vertex")
    )
    assert not np.any((axes[0] > 3.5 * MM) & (axes[0] < 4 * MM))


def test_probe_rejects_copper_snap_and_nondecay(tmp_path):
    (tmp_path / "u0").write_text("-> [4,4,2]\n-> [4,4,3]\n")
    (tmp_path / "i0").write_text("-> [3,3,3]\n-> [4,4,3]\n")
    with pytest.raises(AssumptionViolation, match="dual-Yee"):
        rf._verify_stagger(tmp_path, 0, 2)
    np.savetxt(tmp_path / "i0", np.column_stack((np.arange(20) * 1e-12, np.ones(20))))
    with pytest.raises(AssumptionViolation, match="decayed"):
        rf._phasor(tmp_path / "i0", [1e9])


def test_missing_palace(monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "palace_solver", None)
    with pytest.raises(InfraViolation, match="IV-OUTAGE"):
        pdn.extract_pdn_ports(*coupon())


def test_nearest_stripline_reference():
    board, canonical = coupon(line=True)
    stack = board.stackup.layers
    stack.extend(
        [
            ir.LayerSpec(
                layer_id=4,
                name="upper dielectric",
                kind="dielectric",
                z_bottom_nm=270000,
                thickness_nm=400000,
                er_ppm=4300000,
                tan_delta_ppm=0,
            ),
            ir.LayerSpec(layer_id=5, name="farther", kind="copper", z_bottom_nm=670000, thickness_nm=35000),
        ]
    )
    regions = canonical.exact_fab_view.post_drill_copper
    regions.insert(0, regions[1].model_copy(update={"region_id": 3, "layer_id": 5}))
    (result,) = si.extract_si_lines(board, canonical)
    expected = si.solve_2d_tem_cross_section(0.36, 0.2, 4.3, upper_h_m=0.4, thickness_m=0.035)
    assert not result.ref_plane_discontinuity_detected
    assert result.z0_ohm == pytest.approx(expected.z0_ohm, rel=0.0001)


def test_noop_solver_rejected(tmp_path, monkeypatch):
    import subprocess

    def noop(*args, **kwargs):
        return subprocess.CompletedProcess(args, 0, "")

    monkeypatch.setattr(subprocess, "run", noop)
    with pytest.raises(AssumptionViolation, match="convergence"):
        pdn._run("palace", tmp_path, {1: 1.0}, False, [0, 1, 0], True, 2)
    (tmp_path / "case.xml").write_text('<openEMS><FDTD NumberOfTimesteps="3600"/></openEMS>')
    with pytest.raises(AssumptionViolation, match="fixed-step"):
        rf._run(tmp_path, "openEMS", "case.xml")


@pytest.mark.parametrize("converges_at", [2, 3, 4, 5, None])
@pytest.mark.parametrize("drifting", ["C", "M"])
def test_palace_adaptive_refinement(monkeypatch, tmp_path, converges_at, drifting):
    import sys
    import types

    monkeypatch.setitem(
        sys.modules, "palace_solver", types.SimpleNamespace(binary_path=lambda: sys.executable)
    )
    monkeypatch.setitem(sys.modules, "gmsh", types.SimpleNamespace())
    monkeypatch.setattr(pdn.tempfile, "tempdir", str(tmp_path))
    meshes = []
    solves = []

    def mesh(*args, domain_scale, rims):
        meshes.append((args[-2], domain_scale))
        return {1: 1.0}, False

    def solve(binary, folder, materials, other, direction, magnetic, order):
        key = "M" if magnetic else "C"
        solves.append((key, order))
        # One stable observable cannot certify the other. Keep drifting
        # until the requested pair of successive refinements agrees.
        step = (len(solves) - 1) // 2
        change = min(step, converges_at - 2) if converges_at else step
        return (1e-9 if magnetic else 1e-12) * (1.1**change if key == drifting else 1)

    monkeypatch.setattr(pdn, "_mesh", mesh)
    monkeypatch.setattr(pdn, "_run", solve)
    if converges_at is None:
        with pytest.raises(AssumptionViolation, match="refinement shift") as error:
            pdn.extract_pdn_ports(*coupon())
        message = str(error.value)
    else:
        (result,) = pdn.extract_pdn_ports(*coupon())
        message = str(result.notes)
        assert result.convergence_delta_pct == 0
        assert result.fidelity_mode == result.executed_fidelity_mode == FidelityMode.TWO_D_PLUS_3D_ROI

    assert not any(part in message for part in (str(tmp_path), "/tmp/", "palace-"))
    assert not list(tmp_path.iterdir())
    count = converges_at or 5
    orders = [1, 2, 2, 2, 2][:count]
    assert solves == [(key, order) for order in orders for key in ("C", "M")]
    assert meshes[::2] == meshes[1::2]
    sizes = [local * domain / meshes[0][0] for local, domain in meshes[::2]]
    assert sizes == pytest.approx([1, 1, 0.65, 0.5, 0.325][:count])
    assert [domain for _, domain in meshes[::2]] == [1, 1, 1, 0.5, 0.5][:count]


def revised_coupon(board, canonical):
    """Rebind the synthetic geometry to the serialized board after a fixture edit."""
    raw = ir.dumps_canonical_board_ir(board)
    sha = hashlib.sha256(raw).hexdigest()
    return board, canonical.model_copy(update={"board_ir_sha256": sha})


def elongated(length):
    b, k = coupon()
    face = rect(0, 0, length, 2)
    b.outline.outer_ring[:] = face.exterior
    for i, p in enumerate(b.copper):
        b.copper[i] = p.model_copy(update={"polygon": face.exterior})
    regions = k.exact_fab_view.post_drill_copper
    for i, r in enumerate(regions):
        regions[i] = r.model_copy(update={"polygons": [face], "total_area_nm2": length * 2 * MM**2})
    return revised_coupon(b, k)


@pytest.mark.skipif(not importlib.util.find_spec("palace_solver"), reason="Palace missing")
def test_live_palace_length():
    loops = []
    for length in (2, 5):
        (result,) = pdn.extract_pdn_ports(*elongated(length), fidelity_mode=FidelityMode.FULL_3D)
        print(length, result)
        assert result.convergence_delta_pct < 1
        loops.append(result.l_loop_h)
    assert loops[1] > 2 * loops[0]


def test_thick_grid():
    b, k = coupon(rf=True, thick=True)
    port = b.contract.rf_ports[0]
    scene = rf._scene(b, k, port, FidelityMode.FULL_3D, False)
    assert port.freq_stop_hz == 6e9 and scene.maximum < 1600000
    axes = rf._grid(scene, 0.6)
    for axis in axes:
        widths = np.diff(axis)
        assert widths.max() <= scene.maximum * 1.00001
        ratios = widths[1:] / widths[:-1]
        assert max(ratios) < 1.3 and min(ratios) > 1 / 1.3
    doc = ET.fromstring(rf._write_xml(port, k, scene, axes, 0))
    u = doc.find(".//ProbeBox[@Type='0']")
    a, b = [float(u.find(".//" + tag).get("Z")) for tag in ("P1", "P2")]
    assert b - a == 1600000 and np.searchsorted(axes[2], b) - np.searchsorted(axes[2], a) >= 2
    h = doc.find(".//ProbeBox[@Type='1']")
    start, end = [float(h.find(".//" + tag).get("Z")) for tag in ("P1", "P2")]
    assert a < start == end < b and start not in axes[2]


@pytest.mark.skipif(not shutil.which("openEMS"), reason="openEMS missing")
def test_live_thick_probe():
    (result,) = rf.extract_rf_ports(*coupon(rf=True, thick=True))
    print(result)
    assert result.kurokawa_max_sv <= 1.02 and result.rf_error_bounds.e_numerical < 0.01
    assert math.isfinite(result.realized_gain_dbi)


def test_roi_plane_and_trace_do_not_drag_edges():
    board, k = elongated(100)
    board.copper.extend(
        [
            ir.CopperPrimitive(
                primitive_id=5,
                net_id=3,
                layer_id=1,
                kind="track",
                start=point(0, 1),
                end=point(99, 1),
                width_nm=100000,
            ),
            ir.CopperPrimitive(primitive_id=6, net_id=1, layer_id=1, kind="pad", pad_id=1),
        ]
    )
    crop, mask = roi.domain(board, k.topology.resolved_terminals, FidelityMode.TWO_D_PLUS_3D_ROI, "plane", MM)
    assert crop.max_x_nm == 2_500_000 and crop.included_net_ids == [1, 2, 3]
    assert mask.area == 5 * MM**2
    full, _ = roi.domain(board, k.topology.resolved_terminals, FidelityMode.FULL_3D, "plane", MM)
    assert full.max_x_nm == 100 * MM
    # The reference has no polygon of its own.
    board.copper[-1] = board.copper[-1].model_copy(update={"pad_id": 999})
    with pytest.raises(AssumptionViolation, match="H-06"):
        roi.compute_roi_crop_box(board, target_points_nm=[point(1, 1)], halo_nm=MM, trigger_reason="bad pad")


def test_explicit_zero_decay_and_empty_substrate():
    board, k = coupon()

    def box(decay):
        return roi.compute_roi_crop_box(
            board,
            target_points_nm=[point(0.4, 1)],
            halo_nm=200000,
            coupled_decay_nm=decay,
            trigger_reason="zero",
        )

    assert box(0).max_x_nm == 600000
    assert box(None).max_x_nm == 1500000
    board.outline.cutouts.append(rect(0.1, 0.1, 1.9, 1.9).exterior)
    with pytest.raises(AssumptionViolation, match="H-06"):
        roi.domain(board, k.topology.resolved_terminals, FidelityMode.TWO_D_PLUS_3D_ROI, "cutout", 1000)


def test_final_crop_rechecks_drill_chain():
    board, _ = elongated(10)
    for i, x in enumerate((3.05, 1.55)):
        board.drills.append(
            ir.DrillHole(
                drill_id=i + 1,
                kind="via" if not i else "slot_pth",
                center=point(x, 1),
                drill_diameter_nm=200000,
                pad_diameter_nm=200000,
                plating_thickness_nm=25000,
                start_layer_id=1,
                end_layer_id=2,
                net_id=3,
                slot_outline=[] if not i else rect(1.45, 0.9, 3, 1.1).exterior,
            )
        )

    def crop():
        return roi.compute_roi_crop_box(
            board, target_points_nm=[point(1, 1)], halo_nm=10000, trigger_reason="via"
        )

    result = crop()
    board.drills.reverse()
    assert crop() == result and result.max_x_nm == 3150000 and 3 in result.included_net_ids


def multilayer(count=4, obstruct=False):
    b, k = coupon(rf=True, thick=True)
    layers = b.stackup.layers
    layers.clear()
    height = 0

    def add(kind, lid, thickness):
        nonlocal height
        layers.append(
            ir.LayerSpec(
                kind=kind,
                name=str(lid),
                layer_id=lid,
                z_bottom_nm=height,
                thickness_nm=thickness,
                er_ppm=4400000 if kind == "dielectric" else None,
                tan_delta_ppm=0,
            )
        )
        height += thickness

    add("dielectric", 30, 20000)
    add("copper", 2, 35000)
    for i in range(count - 1):
        add("dielectric", 10 + i, 300000)
        add("copper", 1 if i == count - 2 else i + 3, 35000)
    if obstruct:
        k.exact_fab_view.post_drill_copper.append(
            cb.LayerNetCopperRegion(
                layer_id=3, net_id=3, region_id=7, polygons=[rect(0, 0, 8, 8)], total_area_nm2=64 * MM**2
            )
        )
    return revised_coupon(b, k)


@pytest.mark.parametrize("count", [2, 4, 6])
def test_stack_and_rf_slabs(count):
    b, k = multilayer(count)
    z, slabs = roi.sheet_stack(b)
    assert min(z.values()) == 55000
    assert [d.z_bottom_nm + d.thickness_nm for d in slabs] == sorted(z.values())
    assert [d.z_bottom_nm for d in slabs] == [35000, *sorted(z.values())[:-1]]
    assert [d.thickness_nm for d in slabs] == [20000] + [300000] * (count - 1)
    port = b.contract.rf_ports[0]
    scene = rf._scene(b, k, port, FidelityMode.FULL_3D, False)
    axes = rf._grid(scene, 0.6)
    xml = ET.fromstring(rf._write_xml(port, k, scene, axes, 0))
    sections = [
        (int(item.get("Elevation")), int(item.get("Length"))) for item in xml.findall(".//Material//LinPoly")
    ]
    assert sections == [(d.z_bottom_nm, d.thickness_nm) for d in slabs]
    assert all(a + w == b for (a, w), (b, _) in zip(sections, sections[1:]))
    h = float(xml.find(".//ProbeBox[@Type='1']//P1").get("Z"))
    assert h not in axes[2] and min(z.values()) < h < max(z.values())


def test_vertical_obstructions():
    b, k = multilayer(obstruct=True)
    with pytest.raises(AssumptionViolation, match="inner copper"):
        rf._scene(b, k, b.contract.rf_ports[0], FidelityMode.FULL_3D, False)
    with pytest.raises(AssumptionViolation, match="inner copper"):
        pdn.extract_pdn_ports(b, k)


def test_plating_inside_and_maxwell_roundoff(tmp_path):
    b, k = coupon()
    (bare,) = pdn.extract_pdn_ports(b, k, fidelity_mode=TWO)
    for i, x in enumerate((0.6, 1.4), 1):
        b.drills.append(
            ir.DrillHole(
                drill_id=i,
                kind="via",
                net_id=i,
                center=point(x, 1),
                drill_diameter_nm=200000,
                pad_diameter_nm=200000,
                plating_thickness_nm=25000,
                start_layer_id=1,
                end_layer_id=2,
            )
        )
    (plated,) = pdn.extract_pdn_ports(b, k, fidelity_mode=TWO)
    area = math.pi * ((100e-6) ** 2 - (75e-6) ** 2)
    assert plated.r_dc_ohm - bare.r_dc_ohm == pytest.approx(2 * 235e-6 * 1.724e-8 / area)
    out = tmp_path / "postpro"
    out.mkdir()
    (out / "terminal-C.csv").write_text("i,C[i][1](F),C[i][2](F)\n1,1,-1.0000000001\n2,-1.0000000001,2\n")
    assert pdn._matrix(tmp_path, "C", 2) > 0


def test_dense_plane_no_triangulation(monkeypatch):
    def forbidden(*args):
        pytest.fail("CDT must never run")

    monkeypatch.setattr(sh, "constrained_delaunay_triangles", forbidden)
    b, k = coupon(rf=True)
    plane = k.exact_fab_view.post_drill_copper[1].polygons[0]
    for i in range(20):
        for j in range(20):
            x, y = 0.1 + i * 0.15, 0.1 + j * 0.15
            plane.holes.append(rect(x, y, x + 0.06, y + 0.06).exterior)
    port = b.contract.rf_ports[0]
    scene = rf._scene(b, k, port, FidelityMode.FULL_3D, False)
    doc = ET.fromstring(rf._write_xml(port, k, scene, rf._grid(scene, 0.6), 0))
    pieces = [
        sh.Polygon([(float(v.get("X1")), float(v.get("X2"))) for v in poly.findall("Vertex")])
        for poly in doc.findall(".//Metal//Polygon")
        if int(poly.get("Elevation")) == 35000
    ]
    assert len(pieces) > 1 and sh.union_all(pieces).equals(roi.polygon(plane))


def test_si_overetch_gaps_and_extreme_aspect():
    b, k = coupon(line=True, pair=True, overetch=10000)
    (pair,) = si.extract_si_lines(b, k)
    expected = si.solve_2d_tem_cross_section(0.34, 0.2, 4.3, thickness_m=0.035, spacing_m=0.17)
    assert pair.z_diff_ohm == pytest.approx(expected.z_diff_ohm)
    b, k = coupon(line=True, overetch=10000)
    routes = b.contract.si_routes
    routes[0] = routes[0].model_copy(update={"coplanar_gap_nm": 990000})
    for i, (y, Y) in enumerate([(0, 0.27), (0.89, 2)], 3):
        b.copper.append(
            ir.CopperPrimitive(
                primitive_id=i, layer_id=1, net_id=2, kind="pour", polygon=rect(1, y, 101, Y).exterior
            )
        )
    (single,) = si.extract_si_lines(b, k)
    expected = si.solve_2d_tem_cross_section(0.34, 0.2, 4.3, thickness_m=0.035, coplanar_gap_m=0.15)
    assert single.z0_ohm == pytest.approx(expected.z0_ohm)
    assert single.cbcpw_2h_z0_ohm == pytest.approx(si.analytical_cbcpw_z0(0.34, 0.15, 0.2, 4.3))
    assert 0 < si.analytical_cbcpw_z0(0.01, 0.001, 1e-6, 4.3) < 1


def test_track_edge_trim():
    b, k = coupon(line=True)
    b.copper[0] = ir.CopperPrimitive(
        primitive_id=1,
        kind="track",
        layer_id=1,
        net_id=1,
        start=point(0, 0.1),
        end=point(102, 0.1),
        width_nm=360000,
    )
    k.exact_fab_view.post_drill_copper.pop(0)
    assert not si.extract_si_lines(b, k)[0].ref_plane_discontinuity_detected
    b.copper[0] = b.copper[0].model_copy(update={"start": point(0, -1), "end": point(102, -1)})
    assert si.extract_si_lines(b, k)[0].ref_plane_discontinuity_detected


def via_coupon():
    b, k = coupon(rf=True)
    regions = k.exact_fab_view.post_drill_copper
    view = k.solver_views.dc_view
    b.contract.terminals[1] = b.contract.terminals[1].model_copy(update={"launch_layer_id": 1})
    # Two coplanar lands are drilled after placement. A remote X edge projects into the feed.
    regions.clear()
    for i, x in enumerate((3.0, 4.5), 1):
        p = k.topology.resolved_terminals[i - 1]
        land = rect(x - 0.5, 3.5, x + 0.5, 4.5)
        k.topology.resolved_terminals[i - 1] = p.model_copy(
            update={"layer_ids": [1, 2], "center": point(x, 4), "polygon": land}
        )
        args = dict(
            drill_id=i,
            net_id=i,
            center=point(x, 4),
            drill_diameter_nm=400000,
            pad_diameter_nm=1000000,
            plating_thickness_nm=25000,
            start_layer_id=1,
            end_layer_id=2,
        )
        b.drills.append(ir.DrillHole(**args, kind="pth_pad", pad_id=i))

        def circle(r, n):
            return [
                point(x + r * math.cos(j * 2 * math.pi / n), 4 + r * math.sin(j * 2 * math.pi / n))
                for j in range(n)
            ]

        outer = circle(0.2, 12)
        via = cb.SolverViaBarrel(
            **args,
            polygon_sides=12,
            barrel_ring_polygon=cb.IntPolygonNm(exterior=outer, holes=[circle(0.175, 12)]),
            outer_disc_polygon=cb.IntPolygonNm(exterior=outer),
        )
        view.via_barrels.append(via)
        for lid in (1, 2):
            shape = rect(x - 0.5, 2, x + 0.5, 6)
            region = cb.LayerNetCopperRegion(
                layer_id=lid, net_id=i, region_id=i * 2 + lid, polygons=[shape], total_area_nm2=4 * MM**2
            )
            k.exact_fab_view.pre_drill_copper.append(region)
            for target, hole in ((regions, circle(0.2, 48)), (view.copper_sheets, outer)):
                target.append(
                    region.model_copy(update={"polygons": [shape.model_copy(update={"holes": [hole]})]})
                )
    distant = cb.LayerNetCopperRegion(
        region_id=8,
        layer_id=1,
        net_id=3,
        polygons=[rect(3.500001, 0.2, 3.75, 0.3)],
        total_area_nm2=24999900000,
    )
    regions.append(distant)
    view.copper_sheets.append(distant)
    k.exact_fab_view.pre_drill_copper.append(distant)
    b.copper[:] = [
        ir.CopperPrimitive(
            primitive_id=r.region_id,
            net_id=r.net_id,
            layer_id=r.layer_id,
            kind="region",
            polygon=r.polygons[0].exterior,
        )
        for r in k.exact_fab_view.pre_drill_copper
    ]
    for i, component in enumerate(b.components):
        pad = component.pads[0].model_copy(
            update={"center": b.drills[i].center, "layer_ids": [1, 2], "drill_id": i + 1}
        )
        b.components[i] = component.model_copy(update={"center": pad.center, "pads": [pad], "is_tht": True})
    return revised_coupon(b, k)


@pytest.mark.parametrize("before", [True, False])
def test_pth_and_distant_edge(before):
    b, k = via_coupon()
    if not before:
        k.exact_fab_view.pre_drill_copper.clear()
    port = b.contract.rf_ports[0]
    scene = rf._scene(b, k, port, FidelityMode.FULL_3D, False)
    axis, lo, hi = scene.gaps[0]
    assert axis == 0 and (lo[0], hi[0]) == (3500000, 4000000)
    axes = rf._grid(scene, 0.8)
    rf._grid(scene, 0.6)
    assert 3500001 not in axes[0] and 3750000 not in axes[0]
    assert max(axes[0][1:] - axes[0][:-1]) <= scene.maximum
    doc = ET.fromstring(rf._write_xml(port, k, scene, axes, 0))
    assert len(doc.findall(".//Metal//LinPoly")) >= 4
    pads = k.topology.resolved_terminals
    solver = roi.sheets(k, match_barrels=True)
    closure, drive, _ = pdn._port(
        pads, scene.z, solver, exact=scene.metal, vias=k.solver_views.dc_view.via_barrels
    )
    for i, (a, c) in enumerate(((0, 1), (2, 3)), 1):
        assert scene.metal[1, i].covers(sh.LineString([drive[a][:2], drive[c][:2]]))
    assert min(math.dist(drive[0], p) for p in closure) > MM
    for via in k.solver_views.dc_view.via_barrels:
        rim = roi.polygon(via.outer_disc_polygon).boundary
        for lid in (1, 2):
            assert solver[lid, via.net_id].covers(rim)
            assert not scene.metal[lid, via.net_id].covers(rim)


def test_bore_avoiding_vertical_contacts():
    b, k = coupon(rf=True)
    post = k.exact_fab_view.post_drill_copper
    k.exact_fab_view.pre_drill_copper.extend([r.model_copy(deep=True) for r in post])
    for r in post:
        r.polygons[0].holes.append(rect(3.8, 3.8, 4.2, 4.2).exterior)
    scene = rf._scene(b, k, b.contract.rf_ports[0], FidelityMode.FULL_3D, False)
    _, lo, _ = scene.gaps[0]
    drive, _ = pdn._drive(k.topology.resolved_terminals, scene.z, scene.metal)
    for g in scene.metal.values():
        assert g.covers(sh.Point(lo[:2]))
        assert g.covers(sh.LineString([p[:2] for p in drive[:2]]))


@pytest.mark.skipif(not importlib.util.find_spec("gmsh"), reason="Gmsh missing")
@pytest.mark.parametrize("case", ["four", "via"])
def test_live_conformal_mesh(tmp_path, case):
    import gmsh

    b, k = multilayer() if case == "four" else via_coupon()
    z, slabs = roi.sheet_stack(b)
    metal = roi.sheets(k, match_barrels=True)
    mask = sh.box(0, 0, 8 * MM, 8 * MM)
    if case == "four":
        mask = sh.GeometryCollection([mask, sh.LineString([(8 * MM, 0), (9 * MM, 0)])])
    pdn._mesh(gmsh, tmp_path, b, mask, metal, z, (1, 2), [], 0.4, k)
    gmsh.initialize()
    try:
        gmsh.option.setNumber("General.Terminal", 0)
        gmsh.open(str(tmp_path / "case.msh"))
        model = gmsh.model
        node_ids, coords, _ = model.mesh.getNodes()
        elevations = dict(zip(node_ids, coords[2::3]))

        def mesh_nodes(dim, tag):
            ids = np.unique(np.concatenate(model.mesh.getElements(dim, tag)[2]))
            return ids, np.array([elevations[n] for n in ids])

        for slab in slabs:
            tags = model.getEntitiesForPhysicalGroup(3, 10 + slab.layer_id)
            heights = np.concatenate([mesh_nodes(3, t)[1] for t in tags])
            assert heights.min() == pytest.approx(slab.z_bottom_nm / MM)
            assert heights.max() == pytest.approx((slab.z_bottom_nm + slab.thickness_nm) / MM)
        if case == "via":
            for attr in (3, 4):
                sheets = {level: set() for level in z.values()}
                barrel = set()
                for tag in model.getEntitiesForPhysicalGroup(2, attr):
                    ids, heights = mesh_nodes(2, tag)
                    if np.ptp(heights) > 1e-6:
                        barrel.update(ids)
                    else:
                        sheets[round(heights[0] * MM)].update(ids)
                assert all(len(nodes & barrel) >= 12 for nodes in sheets.values())
    finally:
        gmsh.finalize()


def test_exact_bore_when_no_faceted_sheets():
    b, k = via_coupon()
    k.solver_views.dc_view.copper_sheets.clear()
    metal = roi.sheets(k, match_barrels=True)
    z, _ = roi.sheet_stack(b)
    for via in k.solver_views.dc_view.via_barrels:
        rim = pdn._barrel_rim(via, z, metal)
        assert len(rim.coords) == 49
        assert all(metal[lid, via.net_id].covers(rim) for lid in z)


def test_disconnected_foil_cannot_close_loop():
    b, k = coupon()
    z, _ = roi.sheet_stack(b)
    metal = roi.sheets(k)
    for key in metal:
        metal[key] = metal[key].union(sh.box(10 * MM, 0, 20 * MM, 2 * MM))
    closure, _, _ = pdn._port(k.topology.resolved_terminals, z, metal)
    assert max(p[0] for p in closure) <= 2 * MM
    for key in metal:
        metal[key] = sh.box(500000, 500000, 1500000, 1500000)
    with pytest.raises(AssumptionViolation, match="No remote"):
        pdn._port(k.topology.resolved_terminals, z, metal)


def _compile_port_board(board):
    # Exercise the public B2 boundary in tests only. B4 consumes passive schemas.
    from geometry_compiler.compiler import compile_board_bytes

    board, canonical = compile_board_bytes(ir.dumps_canonical_board_ir(board))
    assert canonical.solver_views.dc_view.witness.passed
    assert not canonical.topology.cross_net_shorts
    return board, canonical


def _four_foil_port(*, tied):
    board, _ = coupon()
    layers = []
    for lid in range(1, 5):
        bottom = (4 - lid) * 235000
        layers.append(
            ir.LayerSpec(layer_id=lid, name=f"L{lid}", kind="copper", thickness_nm=35000, z_bottom_nm=bottom)
        )
        if lid < 4:
            layers.append(
                ir.LayerSpec(
                    layer_id=lid + 4,
                    name=f"D{lid}",
                    kind="dielectric",
                    thickness_nm=200000,
                    z_bottom_nm=bottom - 200000,
                    er_ppm=4300000,
                    tan_delta_ppm=0,
                )
            )
    board.stackup.layers[:] = layers
    if tied:
        # L1/L4 have the widest far edge, but L2 obstructs it. Buried vias
        # connect each rail pair through an antipad in the intervening foil.
        board.outline.outer_ring[:] = rect(0, 0, 6, 2).exterior
        board.copper.clear()
        for lid, face in enumerate(
            [rect(0, 0, 6, 2), rect(0, 0.1, 6, 1.9), rect(0, 0, 5, 2), rect(0, 0, 6, 2)], 1
        ):
            if lid in (2, 3):
                x = lid + 0.5
                face.holes.append(rect(x - 0.35, 0.65, x + 0.35, 1.35).exterior)
            board.copper.append(
                ir.CopperPrimitive(
                    primitive_id=lid,
                    layer_id=lid,
                    kind="pour",
                    polygon=face.exterior,
                    holes=face.holes,
                    net_id=1 if lid % 2 else 2,
                )
            )
        for net in (1, 2):
            board.drills.append(
                ir.DrillHole(
                    drill_id=net,
                    kind="via",
                    net_id=net,
                    center=point(net + 1.5, 1),
                    drill_diameter_nm=200000,
                    pad_diameter_nm=400000,
                    plating_thickness_nm=25000,
                    start_layer_id=net,
                    end_layer_id=net + 2,
                )
            )
    return _compile_port_board(board)


def _round_port(shape):
    board, _ = via_coupon()
    # Feed on the curved top lands and close remotely on the two back traces.
    board.copper.clear()
    for i, comp in enumerate(board.components):
        pad = comp.pads[0].model_copy(
            update={"shape": shape, "width_nm": MM if shape == "circle" else 1300000}
        )
        board.components[i] = comp.model_copy(update={"pads": [pad]})
        x = pad.center.x_nm / MM
        board.copper.append(
            ir.CopperPrimitive(
                primitive_id=i + 1,
                layer_id=2,
                net_id=pad.net_id,
                kind="region",
                polygon=rect(x - 0.35, 2, x + 0.35, 6).exterior,
            )
        )
    return _compile_port_board(board)


def _extract_geometry(monkeypatch, tmp_path, board, canonical):
    """Run Palace when installed. Otherwise stop at the magnetic deck without inventing a result."""
    import sys
    from types import SimpleNamespace

    palace = importlib.util.find_spec("palace_solver") is not None
    if not palace:
        monkeypatch.setitem(sys.modules, "palace_solver", SimpleNamespace(binary_path=lambda: sys.executable))
    native = importlib.util.find_spec("gmsh") is not None
    if not native:
        monkeypatch.setitem(sys.modules, "gmsh", SimpleNamespace())
    monkeypatch.setattr(pdn.tempfile, "tempdir", str(tmp_path))
    captured = {}
    mesh = pdn._mesh

    class DeckReady(Exception):
        pass

    def capture(gmsh, folder, board, mask, metal, z, nets, bridges, size, canonical, **kwargs):
        if native:
            materials = mesh(gmsh, folder, board, mask, metal, z, nets, bridges, size, canonical, **kwargs)
            assert (folder / "case.msh").stat().st_size
        if bridges and not captured:
            captured.update(closure=bridges[0], drive=bridges[1], z=z, size_mm=size)
            if not (native and palace):
                raise DeckReady
        return materials if native else ({}, False)

    monkeypatch.setattr(pdn, "_mesh", capture)
    if native and palace:
        (result,) = pdn.extract_pdn_ports(board, canonical, fidelity_mode=FidelityMode.FULL_3D)
        print(result)
        assert result.verdict == Verdict.VERIFIED and result.convergence_delta_pct < 1
        assert result.c_diff_f > 0 and result.l_loop_h > 0
    else:
        monkeypatch.setattr(pdn, "_run", lambda *args: None)
        with pytest.raises(DeckReady):
            pdn.extract_pdn_ports(board, canonical, fidelity_mode=FidelityMode.FULL_3D)
    return captured


def test_b2_top_to_inner_port(monkeypatch, tmp_path):
    b, k = _four_foil_port(tied=False)
    port = b.contract.rf_ports[0]
    scene = rf._scene(b, k, port, FidelityMode.FULL_3D, False)
    axes = rf._grid(scene, 0.6)
    xml = ET.fromstring(rf._write_xml(port, k, scene, axes, 0))
    lump = xml.find(".//LumpedElement")
    assert lump.get("Direction") == "2"
    assert {int(lump.find(".//" + p).get("Z")) for p in ("P1", "P2")} == {scene.z[1], scene.z[2]}
    deck = _extract_geometry(monkeypatch, tmp_path, b, k)
    for bridge in ("closure", "drive"):
        assert {pt[2] for pt in deck[bridge]} == {scene.z[1], scene.z[2]}


def test_b2_multiplane_termination(monkeypatch, tmp_path):
    b, k = _four_foil_port(tied=True)
    deck = _extract_geometry(monkeypatch, tmp_path, b, k)
    z = deck["z"]
    closure = deck["closure"]
    assert {pt[2] for pt in closure} in ({z[1], z[2]}, {z[3], z[2]}, {z[3], z[4]})
    assert all(pt[0] == 6 * MM for pt in closure)
    metal = roi.sheets(k, match_barrels=True)
    far = sh.LineString([(6 * MM, 0), (6 * MM, 2 * MM)])
    assert not pdn._vertical_clear(far, z[1], z[4], z, metal)
    assert abs(closure[0][1] - closure[1][1]) == 1800000


@pytest.mark.parametrize("shape", ["circle", "oval"])
def test_b2_curved_pth_drive(monkeypatch, tmp_path, shape):
    b, k = _round_port(shape)
    pads = k.topology.resolved_terminals
    metal = roi.sheets(k)
    z, _ = roi.sheet_stack(b)
    drive, direction = pdn._drive(pads, z, metal)
    assert len(drive) > 4 and direction == [-1, 0, 0]
    gap = sh.Polygon([v[:2] for v in drive])
    assert gap.is_valid and gap.area > 0
    assert gap.area / gap.envelope.area > 0.95  # Palace uniform-element requirement
    contacts = []
    for pad in pads:
        land = roi.polygon(pad.polygon).intersection(metal[1, pad.net_id])
        assert land.interiors and gap.intersection(land).area < 1e-3
        contact = gap.boundary.intersection(land.boundary)
        assert contact.length > 0
        contacts.append(land.boundary)
    free = gap.boundary.difference(sh.union_all(contacts).buffer(0.001))
    sides = list(pdn._segments(free))
    assert len(sides) == 2 and all(line.bounds[1] == line.bounds[3] for line in sides)
    deck = _extract_geometry(monkeypatch, tmp_path, b, k)
    assert deck["drive"] == drive
    assert deck["size_mm"] <= (gap.bounds[3] - gap.bounds[1]) / MM
    assert all(pt[2] == z[2] for pt in deck["closure"])


@pytest.mark.parametrize("shape,width,height,pitch", [("circle", 1.5, 1.5, 1.6), ("oval", 1.2, 0.8, 1.23)])
def test_b2_tight_pitch_pth(shape, width, height, pitch):
    board, _ = via_coupon()
    # Keep the fine strip mesh local to a thin two-foil test coupon.
    board.outline.outer_ring[:] = rect(
        3 - width / 2 - 0.1, 3.4 - height / 2, 3 + pitch + width / 2 + 0.1, 4.1 + height / 2
    ).exterior
    top, bottom, core = board.stackup.layers
    board.stackup.layers[:] = [
        top.model_copy(update={"z_bottom_nm": 100000}),
        bottom,
        core.model_copy(update={"thickness_nm": 65000}),
    ]
    board.copper.clear()
    for i, comp in enumerate(board.components):
        x = 3 + i * pitch
        center = point(x, 4)
        pad = comp.pads[0].model_copy(
            update=dict(shape=shape, center=center, width_nm=round(width * MM), height_nm=round(height * MM))
        )
        board.components[i] = comp.model_copy(update={"center": center, "pads": [pad]})
        board.drills[i] = board.drills[i].model_copy(
            update={"center": center, "pad_diameter_nm": pad.height_nm}
        )
        board.copper.append(
            ir.CopperPrimitive(
                primitive_id=i + 1,
                layer_id=2,
                net_id=pad.net_id,
                kind="region",
                polygon=rect(x - 0.25, 3.5 - height / 2, x + 0.25, 4).exterior,
            )
        )
    b, k = _compile_port_board(board)
    z, _ = roi.sheet_stack(b)
    closure, drive, direction = pdn._port(
        k.topology.resolved_terminals,
        z,
        roi.sheets(k, match_barrels=True),
        exact=roi.sheets(k),
        vias=k.solver_views.dc_view.via_barrels,
    )
    assert direction == [-1, 0, 0]
    assert all(p[2] == z[2] for p in closure)
    assert all(p[2] == z[1] for p in drive)
    if importlib.util.find_spec("gmsh") and importlib.util.find_spec("palace_solver"):
        (result,) = pdn.extract_pdn_ports(b, k, fidelity_mode=FidelityMode.FULL_3D)
        print(result)
        assert result.verdict == Verdict.VERIFIED and result.convergence_delta_pct < 1
        assert result.c_diff_f > 0 and result.l_loop_h > 0


def _routed_microstrip(width=360000):
    b, _ = coupon(line=True)
    b = b.model_copy(update={"source_format": "kicad"})
    b.contract.si_routes[0] = b.contract.si_routes[0].model_copy(
        update={"length_nm": 50 * MM, "trace_width_nm": width}
    )
    b.copper[0] = ir.CopperPrimitive(
        primitive_id=1,
        layer_id=1,
        net_id=1,
        kind="track",
        start=point(1, 1),
        end=point(51, 1),
        width_nm=width,
    )
    for cid, (net, x, y) in enumerate([(1, 1, 1), (1, 51, 1), (2, 1, 1.48)], 1):
        center = point(x, y)
        pad = ir.PadSpec(
            component_id=cid,
            pad_id=cid,
            logical_pin_group_id=cid,
            pin_id=cid,
            pin_number="1",
            net_id=net,
            layer_ids=[1],
            center=center,
            shape="rect",
            width_nm=300000,
            height_nm=300000,
        )
        b.components.append(
            ir.ComponentInstance(
                component_id=cid,
                refdes=f"J{cid}",
                part_id="test",
                side="top",
                center=center,
                pads=[pad],
            )
        )
    return b


@pytest.mark.parametrize("pour", [False, True])
def test_b2_si_ground_requires_sustained_coplanar_copper(pour):
    b = _routed_microstrip()
    if pour:
        b.copper.append(
            ir.CopperPrimitive(
                primitive_id=4,
                kind="pad",
                net_id=2,
                layer_id=1,
                polygon=rect(0.85, 1.33, 1.15, 1.63).exterior,
            )
        )
        b.copper.append(
            ir.CopperPrimitive(
                primitive_id=3,
                kind="pour",
                net_id=2,
                layer_id=1,
                polygon=rect(0, 1.68, 52, 2).exterior,
            )
        )
    b, k = _compile_port_board(b)
    (row,) = si.extract_si_lines(b, k)
    assert row.verdict == Verdict.VERIFIED
    if pour:
        assert row.cbcpw_2h_z0_ohm == pytest.approx(si.analytical_cbcpw_z0(0.36, 0.5, 0.2, 4.3))
    else:
        assert row.cbcpw_2h_z0_ohm is None
        assert row.z0_ohm == pytest.approx(50, abs=0.5)
        coarse = si.solve_2d_tem_cross_section(0.36, 0.2, 4.3, thickness_m=0.035, resolution=24)
        assert row.z0_error_bounds.e_numerical == pytest.approx(abs(row.z0_ohm - coarse.z0_ohm))


def test_b2_si_isolated_via_lands_and_short_ground_stub_are_not_coplanar_rails():
    b = _routed_microstrip()
    for i in range(1, 10):
        b.drills.append(
            ir.DrillHole(
                drill_id=i,
                kind="via",
                net_id=2,
                center=point(1 + 5 * i, 1.48),
                drill_diameter_nm=100000,
                pad_diameter_nm=300000,
                plating_thickness_nm=25000,
                start_layer_id=1,
                end_layer_id=2,
            )
        )
    b, k = _compile_port_board(b)
    assert si._geometry(b, k, b.contract.si_routes[0], [])[3] is None
    b.copper.append(
        ir.CopperPrimitive(
            primitive_id=3,
            kind="track",
            net_id=2,
            layer_id=1,
            width_nm=100000,
            start=point(25, 1.48),
            end=point(27, 1.48),
        )
    )
    b, k = _compile_port_board(b)
    assert si._geometry(b, k, b.contract.si_routes[0], [])[3] is None


@pytest.mark.parametrize("kind", ["pad", "pour", "fill", None])
def test_b2_si_no_routed_signal(kind):
    b = _routed_microstrip()
    if kind is None:
        # Leave only an elongated component pad in the canonical signal copper.
        b.components[1:] = []
        pads = b.components[0].pads
        pads[0] = pads[0].model_copy(update={"width_nm": 900000})
        b.copper.clear()
    else:
        b.components.clear()
        b.copper[0] = ir.CopperPrimitive(
            primitive_id=1,
            layer_id=1,
            net_id=1,
            kind=kind,
            polygon=rect(1, 0.82, 51, 1.18).exterior,
        )
    b, k = _compile_port_board(b)
    with pytest.raises(AssumptionViolation, match="Missing trace geometry"):
        si.extract_si_lines(b, k)


@pytest.mark.parametrize("kind", ["track", "pour"])
def test_b2_si_overlapping_tracks_use_contiguous_physical_width(kind):
    b = _routed_microstrip(100000)
    if kind == "track":
        overlap = b.copper[0].model_copy(
            update={"primitive_id": 3, "start": point(1, 1.05), "end": point(51, 1.05)}
        )
    else:
        overlap = ir.CopperPrimitive(
            primitive_id=3, kind="pour", layer_id=1, net_id=1, polygon=rect(1, 1, 51, 1.1).exterior
        )
    b.copper.append(overlap)
    (wide,) = si.extract_si_lines(*_compile_port_board(b))
    (narrow,) = si.extract_si_lines(*_compile_port_board(_routed_microstrip(100000)))
    (control,) = si.extract_si_lines(*_compile_port_board(_routed_microstrip(150000)))
    assert wide.z0_ohm < narrow.z0_ohm
    assert wide.z0_ohm == pytest.approx(control.z0_ohm)
    assert wide.delay_ps == pytest.approx(control.delay_ps)


def test_b2_si_concentric_arcs_follow_normal_and_share_one_sweep():
    b = _routed_microstrip(100000)
    b.components.clear()
    for i, radius in enumerate((0.60, 0.65)):
        arc = ir.CopperPrimitive(
            primitive_id=1 + 2 * i,
            kind="arc",
            layer_id=1,
            net_id=1,
            width_nm=100000,
            start=point(1.6 - radius, 1),
            mid=point(1.6, 1 + radius),
            end=point(1.6 + radius, 1),
        )
        if i:
            b.copper.append(arc)
        else:
            b.copper[0] = arc
    b, k = _compile_port_board(b)
    width, length, *_ = si._geometry(b, k, b.contract.si_routes[0], [])
    assert width == pytest.approx(150000, abs=200)  # faceted B2 arc
    assert length == pytest.approx(math.pi * 625000)


def test_si_layout_edits_override_frozen_contract():
    b, k = coupon(line=True)
    track = ir.CopperPrimitive(
        primitive_id=1,
        layer_id=1,
        net_id=1,
        kind="track",
        start=point(1, 1),
        end=point(101, 1),
        width_nm=360000,
    )

    def solve(**updates):
        b.copper[0] = track.model_copy(update=updates)
        return si.extract_si_lines(b, k)[0]

    base = solve()
    wide = solve(width_nm=540000)
    assert wide.z0_ohm < base.z0_ohm and wide.delay_ps != base.delay_ps
    assert wide.s21_db != base.s21_db and wide.s11_db != base.s11_db
    short = solve(end=point(51, 1))
    assert short.delay_ps == pytest.approx(base.delay_ps / 2)
    assert short.z0_ohm == pytest.approx(base.z0_ohm)
    assert short.s21_db != base.s21_db and short.s11_db != base.s11_db
    arc = solve(kind="arc", start=point(1, 1), mid=point(1.5, 1.5), end=point(2, 1))
    assert arc.delay_ps == pytest.approx(math.pi / 200 * base.delay_ps)
    b, k = coupon(line=True, pair=True)
    close = si.extract_si_lines(b, k)[0]
    b.copper[-1] = b.copper[-1].model_copy(update={"polygon": rect(1, 1.4, 101, 1.76).exterior})
    far = si.extract_si_lines(b, k)[0]
    assert far.z_diff_ohm > close.z_diff_ohm
    assert far.s11_db != close.s11_db and far.s21_db != close.s21_db
    b.copper.clear()
    assert si.extract_si_lines(b, k)[0].z_diff_ohm == pytest.approx(close.z_diff_ohm)


def test_si_reference_and_synthetic_fallback():
    b, k = coupon()
    route = coupon(line=True)[0].contract.si_routes[0]
    b.contract.si_routes.append(route)
    assert any("SiRouteContract" in n for n in si.extract_si_lines(b, k)[0].notes)
    with pytest.raises(AssumptionViolation, match="Missing trace geometry"):
        si.extract_si_lines(b.model_copy(update={"source_format": "kicad"}), k)
    b.contract.si_routes[0] = route.model_copy(update={"reference_net_ids": []})
    with pytest.raises(AssumptionViolation, match="ground net"):
        si.extract_si_lines(b, k)
    b.nets[1] = b.nets[1].model_copy(update={"is_ground": True})
    assert si.extract_si_lines(b, k)[0].verdict == Verdict.VERIFIED


def test_roughness_and_missing_loss():
    b, k = coupon(line=True)
    layers = b.stackup.layers
    layers[-1] = layers[-1].model_copy(update={"tan_delta_ppm": None})
    prior = si.extract_si_lines(b, k)[0]
    assert "roughness" in str(prior.notes) and "tan_delta_ppm" in str(prior.notes)
    layers[-1] = layers[-1].model_copy(update={"tan_delta_ppm": 20000})
    layers[0] = layers[0].model_copy(update={"copper_roughness_rms_nm": 0})
    smooth = si.extract_si_lines(b, k)[0]
    assert prior.g_s_per_m == smooth.g_s_per_m and prior.r_ohm_per_m > smooth.r_ohm_per_m
    assert prior.z0_error_bounds.e_input > smooth.z0_error_bounds.e_input
    assert prior.s21_db[-1] < smooth.s21_db[-1]


@pytest.mark.parametrize("ppm", [None, 0, 3000])
def test_rf_loss_tangent(ppm):
    b, k = coupon(rf=True)
    b.stackup.layers[-1] = b.stackup.layers[-1].model_copy(update={"tan_delta_ppm": ppm})
    p = b.contract.rf_ports[0]
    scene = rf._scene(b, k, p, FidelityMode.FULL_3D, False)
    doc = ET.fromstring(rf._write_xml(p, k, scene, rf._grid(scene, 0.6), 0))
    kappa = float(doc.find(".//Material/Property").get("Kappa"))
    assert kappa == pytest.approx(
        math.pi * (p.freq_start_hz + p.freq_stop_hz) * epsilon_0 * 4.3 * (0.02 if ppm is None else ppm * 1e-6)
    )


def test_four_layer_outer_prepreg():
    b, _ = multilayer()
    layers = b.stackup.layers
    for i, layer in enumerate(layers):
        if layer.layer_id == 12:
            layers[i] = layer.model_copy(update={"thickness_nm": 100000})
        if layer.layer_id == 1:
            layers[i] = layer.model_copy(update={"z_bottom_nm": layer.z_bottom_nm - 200000})
    z, slabs = roi.sheet_stack(b)
    assert z[1] - z[4] == slabs[-1].thickness_nm == 100000
    assert sum(s.thickness_nm for s in slabs) == 720000


def test_multi_pad_shield_and_launch_layer(monkeypatch, tmp_path):
    b, k = via_coupon()
    terminals = b.contract.terminals
    pads = k.topology.resolved_terminals
    pads[0] = pads[0].model_copy(update={"layer_ids": [2, 1]})
    assert roi.terminal_group(b, k, 1)[0].layer_ids == [1]
    assert roi.terminal_group(b, k, 2)[0].layer_ids == [1]
    terminals[1] = terminals[1].model_copy(update={"launch_layer_id": None})
    assert roi.terminal_group(b, k, 2)[0].layer_ids == [2]
    terminals[1] = terminals[1].model_copy(update={"launch_layer_id": 1})
    for i, y in enumerate([2.25, 2.9, 5.6], 3):
        pads.append(
            pads[1].model_copy(
                update=dict(pad_id=i, center=point(4.5, y), polygon=rect(4, y - 0.2, 5, y + 0.2))
            )
        )
    p = b.contract.rf_ports[0]
    scene = rf._scene(b, k, p, FidelityMode.FULL_3D, False)
    assert len(scene.gaps) == 1 and scene.gaps[0][1][2] == scene.z[1]
    deck = _extract_geometry(monkeypatch, tmp_path, b, k)
    assert all(v[2] == scene.z[1] for v in deck["drive"])
    terminals[1] = terminals[1].model_copy(update={"launch_layer_id": 3})
    with pytest.raises(AssumptionViolation, match="launch layer"):
        rf._scene(b, k, p, FidelityMode.FULL_3D, False)


@pytest.mark.parametrize("magnetic", [True, False])
def test_unrelated_metal_is_not_a_reference(magnetic, tmp_path):
    import json

    with pytest.raises(AssumptionViolation, match="Palace convergence"):
        pdn._run("/usr/bin/true", tmp_path, {1: 1.0}, True, [1, 0, 0], magnetic, 1)
    config = json.loads((tmp_path / "case.json").read_text())
    attrs = config["Boundaries"]["PEC" if magnetic else "Ground"]["Attributes"]
    assert attrs == ([2, 3, 4, 5] if magnetic else [2])


def _decap_coupon(centers=((3, 1), (43, 1))):
    b, k = elongated(50)
    for cid, (x, y) in enumerate(centers, 3):
        b.contract.pdn_ports[0].decap_component_ids.append(cid)
        lands = [
            c.pads[0].model_copy(
                update=dict(
                    pad_id=cid * 10 + i,
                    component_id=cid,
                    center=point(x + offset, y),
                    layer_ids=[1],
                    width_nm=300000,
                    height_nm=300000,
                )
            )
            for i, (c, offset) in enumerate(zip(b.components[:2], [-0.3, 0.3]))
        ]
        b.components.append(
            b.components[0].model_copy(
                update=dict(component_id=cid, refdes=f"C{cid}", pads=lands, center=point(x, y))
            )
        )
        for p in lands:
            b.drills.append(
                ir.DrillHole(
                    kind="via",
                    component_id=cid,
                    drill_id=p.pad_id,
                    net_id=p.net_id,
                    center=p.center,
                    drill_diameter_nm=100000,
                    pad_diameter_nm=300000,
                    plating_thickness_nm=25000,
                    start_layer_id=1,
                    end_layer_id=2,
                )
            )
    return b, k


def _coupon_resistances(distance_mm):
    # Two 35 um foils and one active return barrel. The supply is on the top foil.
    rho = 17_240e-12
    squares = (math.log1p(distance_mm / 0.15) + math.log1p(distance_mm * math.sqrt(math.pi))) / (2 * math.pi)
    sheet = 2 * rho / 35e-6 * squares
    barrel = rho * 235e-6 / (math.pi * ((50e-6) ** 2 - (25e-6) ** 2))
    return sheet, barrel


@pytest.mark.parametrize("ohms", [7.0, 10.0])
def test_plane_matrix_accepts_rank_one_at_ohm_scale(ohms):
    matrix = pdn._plane_matrix(np.ones((10, 10)), [ohms] * 10)
    np.testing.assert_array_equal(matrix, np.full((10, 10), ohms))


@pytest.mark.parametrize("bad", [np.nan, np.inf])
def test_plane_matrix_rejects_nonfinite_inputs(bad):
    with pytest.raises(AssumptionViolation, match="H-10"):
        pdn._plane_matrix(np.ones((3, 3)), [1.0, bad, 1.0])
    with pytest.raises(AssumptionViolation, match="H-10"):
        pdn._plane_matrix(np.array([[1.0, bad], [bad, 1.0]]), [1.0, 1.0])
    with pytest.raises(AssumptionViolation, match="H-10"):
        pdn._plane_matrix(np.ones((2, 2)), [1.0, 1.0], total_diagonal=[1.0, bad])


@pytest.mark.parametrize("value", [-0.1, 1.000001])
def test_plane_matrix_rejects_out_of_range_coupling(value):
    with pytest.raises(AssumptionViolation, match="H-10.*Out-of-range plane coupling"):
        pdn._plane_matrix([[1, value], [value, 1]], [1e-10, 0.0])


def test_plane_matrix_rejects_indefinite_coupling_even_on_a_zero_path():
    coupling = [[1, 0, 1], [0, 1, 1], [1, 1, 1]]
    with pytest.raises(AssumptionViolation, match="H-10.*Indefinite plane coupling"):
        pdn._plane_matrix(coupling, [1e-10, 1e-10, 0.0])


def test_plane_matrix_rejects_asymmetry():
    with pytest.raises(AssumptionViolation, match="H-10.*Asymmetric plane coupling"):
        pdn._plane_matrix([[1, 0.2], [0.3, 1]], [1, 1])


def test_plane_matrix_rejects_negative_spreading():
    with pytest.raises(AssumptionViolation, match="H-10.*Negative plane spreading diagonal"):
        pdn._plane_matrix(np.eye(2), [-1, -1], total_diagonal=[1, 1])


@pytest.mark.parametrize("coupling", [np.eye(2), np.ones((2, 2))])
def test_plane_matrix_checks_final_diagonal_at_small_scale(coupling):
    # Even a PSD result cannot justify subtracting a private barrel resistance.
    with pytest.raises(AssumptionViolation, match="H-10"):
        pdn._plane_matrix(coupling, [1e-10, 1e-10], total_diagonal=[1e-10, 1e-10 - 1e-16])


def test_decap_plane_matrices():
    # Duplicate, opposite, perpendicular, centered and unequal-length paths.
    centers = [(1.5, 1), (1.5, 1), (0.5, 1), (1, 1.5), (1, 1), (43, 1.4)]
    b, k = _decap_coupon(centers)
    b.contract.pdn_ports[0].decap_component_ids.reverse()
    row = pdn.extract_pdn_ports(*revised_coupon(b, k), fidelity_mode=TWO)[0]
    assert row.port_decap_ids == [3, 4, 5, 6, 7, 8]
    # Two half-mm paths at right angles, with 1 mm² IC contacts.
    diameter = 2 / math.sqrt(math.pi)
    perpendicular = math.log((diameter + 1) / (diameter + math.hypot(0.5, 0.5))) / math.log1p(1 / diameter)
    sheet_r, via_r = _coupon_resistances(0.5)
    assert row.decap_spreading_resistance_ohm[3] == pytest.approx(sheet_r + via_r, rel=1e-12)
    for values, estimates, private in (
        (row.plane_l_matrix_h, row.decap_spreading_inductance_h, 0),
        (row.plane_r_matrix_ohm, row.decap_spreading_resistance_ohm, via_r),
    ):
        matrix = np.asarray(values)
        assert matrix.shape == (len(centers), len(centers))
        assert np.array_equal(matrix, matrix.T)
        assert np.linalg.eigvalsh(matrix).min() >= -1e-14 * np.trace(matrix)
        assert matrix.diagonal().tolist() == [estimates[cid] for cid in row.port_decap_ids]
        shared = matrix.diagonal() - private
        assert matrix[0, 1] == pytest.approx(shared[0], rel=1e-12, abs=0)
        assert matrix[0, 2] == 0
        assert matrix[0, 3] == pytest.approx(perpendicular * min(shared[0], shared[3]), rel=1e-12, abs=0)
    assert row.plane_r_matrix_ohm[0][1] == pytest.approx(sheet_r, rel=1e-12)
    before = row.model_dump()
    b.contract.pdn_ports[0].decap_component_ids.reverse()
    assert pdn.extract_pdn_ports(*revised_coupon(b, k), fidelity_mode=TWO)[0].model_dump() == before


def test_wider_private_via_changes_only_its_own_resistance_diagonal():
    b, k = _decap_coupon([(3, 1), (6, 1), (9, 1)])

    def matrix():
        row = pdn.extract_pdn_ports(*revised_coupon(b, k), fidelity_mode=TWO)[0]
        return np.asarray(row.plane_r_matrix_ohm)

    before = matrix()
    via = b.drills[3]
    assert via.component_id == 4 and via.net_id == 2
    b.drills[3] = via.model_copy(update={"drill_diameter_nm": 200000})
    after = matrix()
    assert after[1, 1] < before[1, 1]
    assert np.argwhere(before.view(np.uint64) != after.view(np.uint64)).tolist() == [[1, 1]]


def test_coincident_direct_and_high_resistance_decap_obey_passive_bound():
    b, k = _decap_coupon([(3, 1)] * 2)
    # Land C3 directly on both planes, leaving only C4's narrow return via active.
    lands = b.components[2].pads
    lands[1] = lands[1].model_copy(update={"layer_ids": [2]})
    b.drills[:] = [b.drills[-1].model_copy(update={"drill_diameter_nm": 60000})]
    row = pdn.extract_pdn_ports(*revised_coupon(b, k), fidelity_mode=TWO)[0]
    plane_r = np.asarray(row.plane_r_matrix_ohm)
    assert plane_r[0, 0] == pytest.approx(_coupon_resistances(2)[0], rel=1e-12)
    assert plane_r[1, 1] > plane_r[0, 0]
    assert 0 < plane_r[0, 1] <= min(plane_r[0, 0], plane_r[1, 1])


def _coincident_decaps(top, bottom, *, rotate=False, via_sides=()):
    # Synthetic (pitch, pad width, pad height) in mm, centered 2 mm east of the IC.
    sizes = {
        "1206": (2.6, 1.0, 1.6),
        "0805": (1.8, 0.8, 1.2),
        "0402": (0.8, 0.4, 0.5),
        "0201": (0.5, 0.25, 0.3),
    }
    b, k = _decap_coupon([(3, 1)] * 2)
    drills = {v.drill_id: v for v in b.drills}
    b.drills.clear()
    for index, (side, package) in enumerate((("top", top), ("bottom", bottom)), 2):
        pitch, width, height = sizes[package]
        angle = 90000 if rotate and side == "bottom" else 0
        comp = b.components[index].model_copy(update=dict(side=side, part_id=package, rotation_mdeg=angle))
        b.components[index] = comp
        for i, pad in enumerate(comp.pads):
            offset = (i - 0.5) * pitch
            center = point(3, 1 + offset) if angle else point(3 + offset, 1)
            # Direct contacts land on their net's plane. A surface launch needs one barrel.
            layer = (1 if side == "top" else 2) if side in via_sides else pad.net_id
            comp.pads[i] = pad.model_copy(
                update=dict(
                    center=center,
                    layer_ids=[layer],
                    rotation_mdeg=angle,
                    width_nm=round(width * MM),
                    height_nm=round(height * MM),
                )
            )
            if layer != pad.net_id:
                b.drills.append(
                    drills[pad.pad_id].model_copy(update=dict(center=center, drill_diameter_nm=60000))
                )
    return pdn.extract_pdn_ports(*revised_coupon(b, k), fidelity_mode=TWO)[0]


@pytest.mark.parametrize("top,bottom", [("0805", "0402"), ("1206", "0201"), ("0402", "0402")])
@pytest.mark.parametrize(
    "via_sides", [(), ("bottom",), ("top", "bottom")], ids=["direct", "one-via", "two-vias"]
)
def test_coincident_decaps_with_unequal_spreading(top, bottom, via_sides):
    row = _coincident_decaps(top, bottom, rotate=top == bottom, via_sides=via_sides)
    assert row.port_decap_ids == [3, 4]
    direct = _coincident_decaps(top, bottom, rotate=top == bottom) if via_sides else row
    for side, cid in zip(("top", "bottom"), row.port_decap_ids):
        sheet = direct.decap_spreading_resistance_ohm[cid]
        total = row.decap_spreading_resistance_ohm[cid]
        assert total > 2 * sheet if side in via_sides else total == sheet
    for values, estimates, shared in (
        (row.plane_l_matrix_h, row.decap_spreading_inductance_h, direct.plane_l_matrix_h[0][0]),
        (row.plane_r_matrix_ohm, row.decap_spreading_resistance_ohm, direct.plane_r_matrix_ohm[0][0]),
    ):
        matrix = np.asarray(values)
        diag = matrix.diagonal()
        assert diag.tolist() == [estimates[cid] for cid in row.port_decap_ids]
        assert 0 < diag[0] < diag[1]
        assert np.array_equal(matrix, matrix.T)
        assert np.all((0 <= matrix) & (matrix <= np.minimum.outer(diag, diag)))
        assert matrix[0, 1] == shared
        eps = diag.min() * 1e-12
        currents = np.linalg.solve(matrix + eps * np.eye(2), np.ones(2))
        assert np.all(currents >= 0)
        equivalent = 1 / currents.sum()
        if shared < diag.min():
            # Two private barrels act in parallel above the shared sheet resistance.
            assert shared < equivalent < diag.min()
        else:
            assert equivalent >= diag.min()


def test_bunched_decaps_share_plane_but_not_mounting_inductance():
    b, k = _decap_coupon([(3, 1)] * 10)
    row = pdn.extract_pdn_ports(*revised_coupon(b, k), fidelity_mode=TWO)[0]
    mounting = [row.decap_mounting_inductance_h[cid] for cid in row.port_decap_ids]
    total = np.asarray(row.plane_l_matrix_h) + np.diag(mounting)
    equivalent = 1 / np.linalg.solve(total, np.ones(10)).sum()
    expected = row.decap_spreading_inductance_h[3] + mounting[0] / 10
    assert equivalent == pytest.approx(expected, rel=1e-12, abs=0)
    sheet_r, via_r = _coupon_resistances(2)
    plane_r = np.asarray(row.plane_r_matrix_ohm)
    equivalent_r = 1 / np.linalg.solve(plane_r, np.ones(10)).sum()
    assert equivalent_r == pytest.approx(sheet_r + via_r / 10, rel=1e-12, abs=0)


@pytest.mark.parametrize("offset", [0.8, 42])
def test_direct_plane_decap_ignores_unrelated_vcc_via(offset):
    b, k = _decap_coupon()
    b.contract.pdn_ports[0].decap_component_ids[:] = [3]
    supply, ground = b.drills[:2]
    unrelated = supply.model_copy(update={"component_id": None, "center": point(2.7 + offset, 1)})
    b.drills[:] = [ground]
    baseline = pdn.extract_pdn_ports(*revised_coupon(b, k), fidelity_mode=TWO)[0]
    b.drills.append(unrelated)
    row = pdn.extract_pdn_ports(*revised_coupon(b, k), fidelity_mode=TWO)[0]
    assert row.decap_mounting_inductance_h[3] == pytest.approx(0.22e-9, abs=0.01e-9)
    assert row.port_decap_ids == [3]
    assert row.plane_l_matrix_h == [[row.decap_spreading_inductance_h[3]]]
    assert row.plane_r_matrix_ohm == [[row.decap_spreading_resistance_ohm[3]]]
    assert row.decap_mounting_inductance_h == baseline.decap_mounting_inductance_h
    assert row.decap_spreading_resistance_ohm == baseline.decap_spreading_resistance_ohm


def test_decap_fanout_is_local_and_uses_active_span():
    b, k = _decap_coupon()
    b.contract.pdn_ports[0].decap_component_ids[:] = [3]
    b.stackup.layers[:] = _four_foil_port(tied=False)[0].stackup.layers
    # Route top-side pads to L2 supply and L3 return. Through tails on L4 are idle.
    metal = {(2, 1): sh.box(0, 0, 50 * MM, 2 * MM), (3, 2): sh.box(0, 0, 50 * MM, 2 * MM)}
    layers = {s.layer_id: s for s in b.stackup.layers if s.kind == "copper"}
    pads = k.topology.resolved_terminals

    def estimate(drills):
        b.drills[:] = drills
        return pdn._decap_paths(b, b.contract.pdn_ports[0], pads, metal, layers, [])

    supply, ground = [v.model_copy(update={"component_id": None, "end_layer_id": 4}) for v in b.drills[:2]]
    through = estimate([supply, ground])
    blind = estimate(
        [supply.model_copy(update={"end_layer_id": 2}), ground.model_copy(update={"end_layer_id": 3})]
    )
    assert through == blind
    remote = estimate([supply.model_copy(update={"center": point(44.7, 1)}), ground])
    assert remote == estimate([ground])
    assert through["decap_mounting_inductance_h"][3] > remote["decap_mounting_inductance_h"][3]


def test_decap_spreading_and_mounting_geometry():
    b, k = _decap_coupon()
    row = pdn.extract_pdn_ports(*revised_coupon(b, k), fidelity_mode=TWO)[0]
    assert row.decap_spreading_inductance_h[4] > row.decap_spreading_inductance_h[3] > 0
    assert row.decap_spreading_resistance_ohm[4] > row.decap_spreading_resistance_ohm[3] > 0
    assert row.decap_mounting_inductance_h[4] == pytest.approx(row.decap_mounting_inductance_h[3], abs=1e-18)
    b.drills[-1] = b.drills[-1].model_copy(update={"drill_diameter_nm": 200000})
    wider = pdn.extract_pdn_ports(*revised_coupon(b, k), fidelity_mode=TWO)[0]
    assert wider.decap_mounting_inductance_h[4] < row.decap_mounting_inductance_h[4]
    assert wider.decap_spreading_resistance_ohm[4] < row.decap_spreading_resistance_ohm[4]
    for i in (-2, -1):
        v = b.drills[i]
        b.drills[i] = v.model_copy(update={"center": point(v.center.x_nm / MM, 1.6)})
    offset = pdn.extract_pdn_ports(*revised_coupon(b, k), fidelity_mode=TWO)[0]
    assert offset.decap_mounting_inductance_h[4] > wider.decap_mounting_inductance_h[4]
    assert offset.l_loop_h == wider.l_loop_h


def test_diagonal_sma_shield_uses_connected_plane():
    b, k = coupon(rf=True)
    pads = k.topology.resolved_terminals
    plane = rect(1, 1, 7, 7)
    plane.holes.append(rect(3, 3, 5, 5).exterior)
    regions = k.exact_fab_view.post_drill_copper
    regions[0] = regions[0].model_copy(update={"polygons": [pads[0].polygon]})
    regions[1] = regions[1].model_copy(update={"layer_id": 1, "polygons": [plane]})
    template = pads.pop()
    for i, (x, y) in enumerate([(2, 2), (2, 6), (6, 2), (6, 6)], 2):
        pads.append(
            template.model_copy(
                update=dict(
                    pad_id=i,
                    layer_ids=[1],
                    center=point(x, y),
                    polygon=rect(x - 0.5, y - 0.5, x + 0.5, y + 0.5),
                )
            )
        )
    scene = rf._scene(b, k, b.contract.rf_ports[0], FidelityMode.FULL_3D, False)
    axis, lo, hi = scene.gaps[0]
    assert axis == 0 and hi[0] - lo[0] == MM / 2
    assert scene.metal[1, 2].covers(sh.Point(lo[:2]))
    assert scene.metal[1, 1].covers(sh.Point(hi[:2]))


@pytest.mark.parametrize("failure", [None, "shift", "io"])
def test_openems_workspace_cleanup_and_replay(monkeypatch, tmp_path, failure):
    monkeypatch.setattr(rf.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(rf.shutil, "which", lambda binary: binary)
    roots = []

    def sweep(root, binary, port, canonical, scene, axes, freqs):
        roots.append(root.parent)
        root.mkdir()
        if failure == "io":
            raise OSError(f"cannot read {root}/case.xml")
        s = np.zeros((len(freqs), 2, 2), dtype=complex)
        if failure == "shift" and root.name == "fine":
            s[:, 0, 0] = 0.5
        return s, None, (0.0, 0.0)

    monkeypatch.setattr(rf, "_sweep", sweep)
    outputs = []
    for _ in range(2):
        if failure:
            with pytest.raises(InfraViolation if failure == "io" else AssumptionViolation) as error:
                rf.extract_rf_ports(*coupon(rf=True, dual=True), fidelity_mode=FidelityMode.FULL_3D)
            outputs.append(str(error.value))
        else:
            (result,) = rf.extract_rf_ports(*coupon(rf=True, dual=True), fidelity_mode=FidelityMode.FULL_3D)
            outputs.append(result.model_dump_json())
    assert len(set(roots)) == 2 and all(not root.exists() for root in roots)
    assert outputs[0] == outputs[1]
    assert not any(part in outputs[0] for part in (str(tmp_path), "/tmp/", "openems-"))


def test_missing_solver_outputs_have_stable_names(tmp_path):
    for fn, args, name in [
        (pdn._matrix, (tmp_path / "palace-random", "M", 1), "terminal-M.csv"),
        (rf._phasor, (tmp_path / "openems-random/u0", [1e9]), "u0"),
    ]:
        with pytest.raises(AssumptionViolation, match=name) as error:
            fn(*args)
        assert str(tmp_path) not in str(error.value) and "random" not in str(error.value)


def test_projected_launch_requires_connected_unobstructed_return():
    _, k = coupon(rf=True)
    feed, ret = k.topology.resolved_terminals
    ret = ret.model_copy(update=dict(polygon=rect(1, 1, 2, 2), center=point(1.5, 1.5)))
    z = {1: 300, 2: 100, 3: 200}
    metal = {(1, 1): roi.polygon(feed.polygon), (2, 2): sh.box(MM, MM, 6 * MM, 6 * MM)}
    axis, lo, hi = rf._gap((feed, ret), z, metal)
    assert axis == 2 and lo == [4 * MM, 4 * MM, 100] and hi == [4 * MM, 4 * MM, 300]
    with pytest.raises(AssumptionViolation, match="obstructed"):
        rf._gap((feed, ret), z, metal | {(3, 3): metal[1, 1]})
    metal[2, 2] = roi.polygon(ret.polygon).union(metal[1, 1])
    with pytest.raises(AssumptionViolation, match="connected return"):
        rf._gap((feed, ret), z, metal)


@pytest.mark.parametrize("dual", [False, True])
def test_complex_s_and_in_band_far_field(monkeypatch, dual):
    b, k = coupon(rf=True, dual=dual)
    p = b.contract.rf_ports[0]
    f = np.linspace(p.freq_start_hz, p.freq_stop_hz, p.freq_points)
    b.contract.rf_ports[0] = p.model_copy(
        update=dict(eval_freq_start_hz=int(f[3]), eval_freq_stop_hz=int(f[8]))
    )
    calls = []

    def sweep(root, binary, port, canonical, scene, axes, freqs, far=None):
        s = np.zeros((len(f), len(scene.gaps), len(scene.gaps)), complex)
        s[:, 0, 0] = 0.5
        s[1, 0, 0] = 0.01
        s[6, 0, 0] = 0.15 - 0.2j
        if dual:
            s[:, 1, 0] = 0.3 + 0.4j
        if far is not None:
            calls.append(far)
        return s, np.ones(len(f)), (0.5, 0)

    monkeypatch.setattr(rf.shutil, "which", lambda binary: binary)
    monkeypatch.setattr(rf, "_sweep", sweep)
    monkeypatch.setattr(rf, "_far", lambda folder, binary, freq, *args: (calls.append(freq) or 4.0, 2.0))
    (row,) = rf.extract_rf_ports(b, k)
    assert row.f_res_ghz == pytest.approx(f[6] * 1e-9)
    assert row.s11_min_db == pytest.approx(20 * math.log10(0.25))
    assert row.s11_re[6] == 0.15 and row.s11_im[6] == -0.2
    assert row.s21_re == ([0.3] * len(f) if dual else [])
    assert row.s21_im == ([0.4] * len(f) if dual else [])
    assert calls == ([] if dual else [f[6], f[6]])


@pytest.mark.parametrize("start,stop,slope", [(2, 6, 1), (2, 6, -1), (2, 3, 1)])
def test_unbracketed_window_is_never_a_resonance(start, stop, slope):
    b, _ = coupon(rf=True)
    p = b.contract.rf_ports[0].model_copy(
        update=dict(eval_freq_start_hz=start * 10**9, eval_freq_stop_hz=stop * 10**9, freq_start_hz=10**9)
    )
    f = np.arange(1, 10) * 1e9
    with pytest.raises(AssumptionViolation, match="band edge|three samples"):
        rf._resonance_index(p, f, 10 + slope * np.arange(9))


def test_bounded_pdn_does_not_reseed_from_neighbours():
    b, k = via_coupon()
    port = b.contract.pdn_ports[0]
    template = b.drills[-1]
    b.drills.extend(
        template.model_copy(update={"drill_id": i + 3, "center": point(5.4 + 0.8 * i, 4)}) for i in range(3)
    )
    pads = k.topology.resolved_terminals
    crop, mask = roi.domain(b, pads, FidelityMode.TWO_D_PLUS_3D_ROI, "PDN", 100000, pdn_port=port)
    assert crop.max_x_nm == 5900000 and mask.covers(sh.Point(5.4 * MM, 4 * MM))
    assert crop.included_component_ids == [1, 2]
    assert not mask.covers(sh.Point(6.2 * MM, 4 * MM))


def test_mesh_only_bores_keep_spokes_and_exact_geometry():
    b, k = via_coupon()
    before = k.model_dump_json()
    exact = roi.sheets(k)
    z, _ = roi.sheet_stack(b)
    # Add a narrow spoke outside the annular land.
    spoke = sh.box(2 * MM, 4 * MM, 2.6 * MM, 4 * MM + 10000)
    exact[1, 1] = exact[1, 1].union(spoke)
    mask = sh.box(0, 0, 8 * MM, 8 * MM)
    pads = k.topology.resolved_terminals
    notes = []
    m, vias, rims = pdn._mesh_geometry(k, mask, exact, pads, (1, 2), z, notes)
    assert len(vias) == len(rims) == 2 and (1, 3) not in m
    assert m[1, 1].covers(spoke)
    for v in vias:
        rim = rims[v.drill_id]
        assert len(rim.coords) == 13
        for lid in (1, 2):
            assert m[lid, v.net_id].covers(rim)
            assert m[lid, v.net_id].area == pytest.approx(exact[lid, v.net_id].area, rel=1e-10)
    assert k.model_dump_json() == before
    # A clearance intrusion at a new polygon corner must stop extraction.
    exact[1, 4] = sh.box(3200100, 3999900, 3202000, 4000100)
    with pytest.raises(AssumptionViolation, match="clearance"):
        pdn._mesh_geometry(k, mask, exact, pads, (1, 2), z, [])


def test_pdn_closure_is_fixed_as_halo_grows():
    b, k = coupon()
    pads = k.topology.resolved_terminals
    z, _ = roi.sheet_stack(b)

    def closure(span):
        metal = {key: sh.box(-span, -span, span, span) for key in roi.sheets(k)}
        return pdn._port(pads, z, metal, anchor_nm=MM)[0]

    assert closure(4 * MM) == closure(6 * MM)


def test_pdn_window_includes_declared_decap_only():
    b, k = _decap_coupon([(3, 1), (15, 1)])
    b.contract.pdn_ports[0].decap_component_ids[:] = [3]
    crop, mask = roi.domain(
        b,
        k.topology.resolved_terminals,
        FidelityMode.TWO_D_PLUS_3D_ROI,
        "PDN",
        100000,
        pdn_port=b.contract.pdn_ports[0],
    )
    assert set(crop.included_component_ids) == {1, 2, 3}
    assert all(mask.covers(roi.pad_footprint(pad)) for pad in b.components[2].pads)
    assert not any(mask.intersects(roi.pad_footprint(pad)) for pad in b.components[3].pads)


def test_pour_drive_terminates_at_real_rail_edges():
    b, k = via_coupon()
    pads = [p.model_copy(update={"layer_ids": [1]}) for p in k.topology.resolved_terminals]
    z, _ = roi.sheet_stack(b)
    metal = {
        (1, 1): sh.box(2 * MM, 2 * MM, 3.6 * MM, 6 * MM),
        (1, 2): sh.box(3.9 * MM, 2 * MM, 5 * MM, 6 * MM),
    }
    drive, direction = pdn._drive(pads, z, metal)
    assert {x for x, y, height in drive} == {3.6 * MM, 3.9 * MM}
    assert direction == [-1, 0, 0]
    metal[1, 3] = sh.box(3.7 * MM, 2 * MM, 3.8 * MM, 6 * MM)
    with pytest.raises(AssumptionViolation, match="crosses copper"):
        pdn._drive(pads, z, metal)


def test_projected_diagonal_trace_grid_does_not_skip_the_bend():
    b, k = coupon(rf=True)
    trace = ir.CopperPrimitive(
        primitive_id=5,
        kind="track",
        layer_id=1,
        net_id=1,
        start=point(2, 3),
        end=point(4, 5),
        width_nm=185000,
    )
    b.copper.append(trace)
    axes = rf._track_lines(b, {(1, 1): 185000}, sh.box(0, 0, 8 * MM, 8 * MM))
    for knots in axes:
        assert np.max(np.diff(sorted(knots))) <= 0.55 * trace.width_nm
    assert rf._track_lines(b, {(2, 1): 185000}, sh.box(0, 0, 8 * MM, 8 * MM)) == (set(), set())


@pytest.mark.parametrize("reverse", [False, True])
def test_stacked_bores_use_only_their_own_foil_span(reverse):
    _, k = via_coupon()
    barrels = k.solver_views.dc_view.via_barrels
    upper = barrels[0]
    lower = upper.model_copy(update=dict(drill_id=3, start_layer_id=4, end_layer_id=3))
    barrels[:] = [upper, lower]
    if reverse:
        barrels.reverse()
    foil = roi.sheets(k)[1, 1]
    z = {i: i * MM for i in range(1, 5)}
    exact = {(lid, 1): foil for lid in z}
    metal, _, rims = pdn._mesh_geometry(k, sh.box(0, 0, 8 * MM, 8 * MM), exact, [], (1,), z, [])
    assert set(rims) == {1, 3}
    for v in barrels:
        for lid in (v.start_layer_id, v.end_layer_id):
            assert metal[lid, 1].covers(rims[v.drill_id])


def test_notched_bore_rejects_partial_new_rim():
    b, k = via_coupon()
    exact = roi.sheets(k)
    exact[2, 1] = exact[2, 1].difference(sh.box(3 * MM, 3990000, 4 * MM, 4010000))
    with pytest.raises(AssumptionViolation, match="barrel connectivity"):
        pdn._mesh_geometry(k, sh.box(0, 0, 8 * MM, 8 * MM), exact, [], (1, 2), roi.sheet_stack(b)[0], [])


def test_overlapping_bottom_feed_refines_driven_artwork_and_vertical_gap():
    b, k = coupon(rf=True)
    port = b.contract.rf_ports[0].model_copy(
        update=dict(feed_net_id=2, return_net_id=1, feed_terminal=2, return_terminal=1)
    )
    # Only the bottom foil has the narrow leg. The feed and return lands coincide.
    bottom = k.exact_fab_view.post_drill_copper[1]
    bottom.polygons[:] = [rect(2, 2, 3, 6), rect(3.5, 3.5, 4.5, 4.5)]
    scene = rf._scene(b, k, port, FidelityMode.FULL_3D, False)
    assert scene.z[2] < scene.z[1] and scene.launches[0].feed == (2, 2)
    x, _, z = rf._grid(scene, 0.6)
    assert {1.75 * MM, 2.125 * MM, 2.875 * MM, 3.25 * MM}.issubset(x)
    assert np.searchsorted(z, scene.z[1]) - np.searchsorted(z, scene.z[2]) >= 3


def _straight_track_coupon(axis):
    b, k = coupon(rf=True)
    width = 185000
    track = ir.CopperPrimitive(
        primitive_id=5,
        kind="track",
        layer_id=1,
        net_id=1,
        width_nm=width,
        start=point(4, 2) if axis == 0 else point(2, 4),
        end=point(4, 6) if axis == 0 else point(6, 4),
    )
    b.copper.append(track)
    return revised_coupon(b, k)


@pytest.mark.parametrize("axis", [0, 1])
def test_straight_track_yee_edges_share_width_through_launch(axis):
    b, k = _straight_track_coupon(axis)
    width = b.copper[-1].width_nm
    scene = rf._scene(b, k, b.contract.rf_ports[0], FidelityMode.FULL_3D, False)
    for scale in (0.8, 0.6):
        grid = rf._grid(scene, scale)[axis] - 4 * MM
        lines = grid[abs(grid) <= width * 0.75]
        assert np.array_equal(lines, np.arange(-2, 3) * width * 3 / 8)
        # Three longitudinal PEC lines, only the two joining transverse edges.
        midpoints = (lines[1:] + lines[:-1]) / 2
        assert (abs(midpoints) < width / 2).tolist() == [False, True, True, False]


@pytest.mark.parametrize("reverse", [False, True])
def test_return_edge_inside_overlapping_feed_has_no_transverse_pec_tine(reverse):
    b, k = coupon(rf=True)
    region = k.exact_fab_view.post_drill_copper[1]
    plane = rect(0, 0, 8, 4.2)
    if reverse:
        plane.exterior.reverse()
    region.polygons[:] = [plane]
    ret = k.topology.resolved_terminals[1]
    k.topology.resolved_terminals[1] = ret.model_copy(
        update=dict(center=point(4, 3.6), polygon=rect(3.5, 3.1, 4.5, 4.1))
    )
    scene = rf._scene(b, k, b.contract.rf_ports[0], FidelityMode.FULL_3D, False)
    _, y, _ = rf._grid(scene, 0.6)
    center = scene.gaps[0][1][1]
    adjacent = y[np.searchsorted(y, center) + 1]
    # The next transverse midpoint must lie beyond the return edge, while
    # the next parallel line must still land inside the feed pad.
    assert (center + adjacent) / 2 > 4.2 * MM
    assert adjacent < 4.5 * MM


@pytest.mark.parametrize("axis", [0, 1])
@pytest.mark.parametrize("position", [5, 6])
def test_strip_via_reuses_center_line_after_rotation(axis, position):
    def mesh(transverse):
        b, k = _straight_track_coupon(transverse)
        x, y = (4, position) if transverse == 0 else (position, 4)

        def circle(radius):
            return [
                point(x + radius * math.cos(a), y + radius * math.sin(a)) for a in np.arange(16) * math.pi / 8
            ]

        outer = circle(0.15)
        k.solver_views.dc_view.via_barrels.append(
            cb.SolverViaBarrel(
                drill_id=1,
                net_id=1,
                center=point(x, y),
                drill_diameter_nm=300000,
                pad_diameter_nm=600000,
                plating_thickness_nm=25000,
                start_layer_id=1,
                end_layer_id=2,
                polygon_sides=16,
                outer_disc_polygon=cb.IntPolygonNm(exterior=outer),
                barrel_ring_polygon=cb.IntPolygonNm(exterior=outer, holes=[circle(0.125)]),
            )
        )
        scene = rf._scene(b, k, b.contract.rf_ports[0], FidelityMode.FULL_3D, False)
        grid = rf._grid(scene, 0.6)
        return scene.via_points[0], grid

    wall, grid = mesh(axis)
    assert wall[axis] == 4 * MM
    assert wall[1 - axis] == position * MM - 137500
    assert np.diff(grid[axis]).min() >= 185000 * 3 / 8 * 0.75
    _, rotated = mesh(1 - axis)
    assert np.diff(grid[1 - axis]).min() >= 50000
    assert np.array_equal(grid[0], rotated[1])
    assert np.array_equal(grid[1], rotated[0])
    assert math.prod(len(a) - 1 for a in grid) == math.prod(len(a) - 1 for a in rotated)


def test_unequal_ports_share_one_uniform_core_grid():
    b, k = coupon(rf=True, dual=True)
    pads = k.topology.resolved_terminals
    pads[2] = pads[2].model_copy(update=dict(polygon=rect(5, 3.9075, 6, 4.0925)))
    scene = rf._scene(b, k, b.contract.rf_ports[0], FidelityMode.FULL_3D, False)
    assert [launch.width for launch in scene.launches] == [MM, 185000]
    z = rf._grid(scene, 0.6)[2]
    assert np.diff(z[(35000 <= z) & (z <= 785000)]).tolist() == [150000] * 5


def test_mixed_port_order_preserves_core_spacing():
    b, k = coupon(rf=True, dual=True)
    pads = k.topology.resolved_terminals
    pads[2] = pads[2].model_copy(update=dict(polygon=rect(5, 3.9075, 6, 4.0925)))
    scene = rf._scene(b, k, b.contract.rf_ports[0], FidelityMode.FULL_3D, False)
    lo = [2 * MM, 4 * MM, scene.z[1]]
    scene.gaps[0] = (0, lo, [lo[0] + 300002, *lo[1:]])
    scene.launches[0] = None
    z = rf._grid(scene, 0.6)[2]
    scene.gaps.reverse()
    scene.launches.reverse()
    assert np.array_equal(z, rf._grid(scene, 0.6)[2])
    assert np.diff(z).min() >= 50000


def test_overhanging_return_edge_preserves_strip_pitch():
    b, k = _straight_track_coupon(1)
    pads = k.topology.resolved_terminals
    pads[0] = pads[0].model_copy(update=dict(polygon=rect(3.5, 3.9075, 4.5, 4.0925)))
    pads[1] = pads[1].model_copy(update=dict(center=point(4, 3.52), polygon=rect(3.5, 3.02, 4.5, 4.02)))
    k.exact_fab_view.post_drill_copper[1].polygons[:] = [rect(0, 0, 8, 4.037)]
    scene = rf._scene(b, k, b.contract.rf_ports[0], FidelityMode.FULL_3D, False)
    y = rf._grid(scene, 0.6)[1] - 4 * MM
    assert np.array_equal(y[abs(y) <= 185000 * 0.75], np.arange(-2, 3) * 185000 * 3 / 8)
