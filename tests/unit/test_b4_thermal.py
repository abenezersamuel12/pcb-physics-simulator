"""Synthetic SI reference problems for H-11. No cross-subsystem fixtures."""

from collections import Counter
from itertools import combinations
import importlib.util
import hashlib
import math
import shutil

import numpy as np
import pytest
import shapely as sh
from field_extractor import thermal_elmer_3d as el
from field_extractor import thermal_2d as th
from schemas import board_ir as ir, canonical_board as cb
from schemas.errors import AssumptionViolation, FidelityMode, InfraViolation, CandidateViolation
from schemas.field_model import CropBoxNm, SpatialHeatCell

MM = 1_000_000


def pt(x, y):
    return ir.PointNm(x_nm=round(x * MM), y_nm=round(y * MM))


def rect(x, y, u, v):
    return cb.IntPolygonNm(exterior=[pt(x, y), pt(u, y), pt(u, v), pt(x, v)])


def cold(**kwargs):
    return ir.ThermalBoundarySpec(
        top_convection_mode="fixed_h",
        top_h_mw_per_m2k=0,
        bottom_convection_mode="cold_plate",
        cold_plate_temp_mk=298150,
        radiation_enabled=False,
        **kwargs,
    )


def case(
    bc=None,
    *,
    pads=((0, 0, 10, 10),),
    copper=None,
    size=10,
    power=1,
    via=None,
    drill_nm=300000,
    opening=False,
    fab=None,
    single=False,
):
    outline = rect(0, 0, size, size)
    specs = [("copper", 35000, 0), ("dielectric", 1000000, 35000), ("copper", 35000, 1035000)]
    if single:
        specs = [("dielectric", 1000000, 0), ("copper", 35000, 1000000)]
    top = len(specs)
    stack = ir.StackupSpec(
        layers=[
            ir.LayerSpec(layer_id=i, name=str(i), kind=k, thickness_nm=t, z_bottom_nm=z)
            for i, (k, t, z) in enumerate(specs, 1)
        ]
    )
    contacts = [
        ir.PadSpec(
            pad_id=i,
            component_id=1,
            pin_id=i,
            logical_pin_group_id=1,
            pin_number=str(i),
            net_id=1,
            layer_ids=[top],
            center=pt((x + u) / 2, (y + v) / 2),
            shape="rect",
            width_nm=round((u - x) * MM),
            height_nm=round((v - y) * MM),
        )
        for i, (x, y, u, v) in enumerate(pads, 1)
    ]
    comp = ir.ComponentInstance(
        component_id=1,
        refdes="U1",
        part_id="heater",
        side="top",
        center=pt(5, 5),
        pads=contacts,
        dissipation_uw=round(power * 1e6),
        has_soldermask_opening=opening,
    )
    via_data = dict(
        via_template_id=1,
        drill_diameter_nm=drill_nm,
        pad_diameter_nm=drill_nm + 300000,
        plating_thickness_nm=25000,
        start_layer_id=1,
        end_layer_id=3,
    )
    board = ir.BoardIR(
        board_id="slab",
        source_format="synthetic",
        stackup=stack,
        outline=ir.BoardOutline(outer_ring=outline.exterior),
        components=[comp],
        thermal_boundary=bc,
        nets=[ir.NetSpec(net_id=1, name="heat")],
        voltage_domains=ir.VoltageDomainMap(
            domains=[
                ir.VoltageDomainSpec(
                    domain_id=1,
                    name="heat",
                    net_ids=[1],
                    min_voltage_mv=0,
                    max_voltage_mv=0,
                    nominal_voltage_mv=0,
                )
            ]
        ),
        fab_process_calibration=fab,
        via_templates=[] if via is None else [ir.ViaTemplateSpec(**via_data, is_filled=via)],
        drills=[]
        if via is None
        else [ir.DrillHole(**via_data, drill_id=1, kind="via", center=pt(5, 5), net_id=1)],
    )
    raw = ir.dumps_canonical_board_ir(board)
    sha = hashlib.sha256(raw).hexdigest()
    sheets = [
        cb.LayerNetCopperRegion(
            region_id=i,
            layer_id=i,
            net_id=1,
            polygons=polys,
            total_area_nm2=sum(round(th._poly(p).area * 1e12) for p in polys),
        )
        for i, polys in [(1, [outline]), (top, [outline] if copper is None else copper)]
        if not single or i == top
    ]
    witness = cb.CwComplexH1Witness(
        num_vertices=0,
        num_edges=0,
        num_faces=0,
        betti_0_components=0,
        betti_1_loops=0,
        euler_characteristic=0,
        independent_graph_matches=True,
    )
    dc = cb.DcSolverView(
        copper_sheets=sheets,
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
    canonical = cb.CanonicalBoard(
        board_id=board.board_id,
        board_ir_sha256=sha,
        stackup=stack,
        exact_fab_view=cb.ExactFabView(outline=board.outline, post_drill_copper=sheets),
        topology=cb.PhysicalTopologyGraph(cw_h1_witness=witness),
        solver_views=cb.SolverGeometryViews(dc_view=dc),
    )
    return board, canonical


@pytest.mark.parametrize("scale,h", [(1000000, None), (1500000, 30000000)])
def test_analytical_slab(scale, h):
    board, canonical = case(
        cold(bottom_h_mw_per_m2k=h), fab=ir.FabProcessCalibration(copper_thickness_scale_ppm=scale)
    )
    r = th.extract_thermal_2d(board, canonical)
    expected = (0.001 / 0.30 + 70e-6 * scale / 1e6 / 385 + (1000 / h if h else 0)) / 1e-4
    assert r.r_theta_board_k_per_w["U1"] == pytest.approx(expected, rel=1e-5)
    assert r.pad_temperatures_k["comp:1"] == r.pad_temperatures_k["U1"]
    assert r.energy_balance_residual <= 1e-6


def test_split_trace():
    # Integrated conductance across a transverse cut in top foil. A solid
    # control with identical grid must conduct over 100 times as much.
    d = th._domain(*case(cold(), pads=((4, 1, 4.8, 2),), copper=[rect(0, 0, 4.9, 10), rect(5.1, 0, 10, 10)]))
    x, y, _ = th._grid(d, True)
    net = th._network(d)
    nx = len(x) - 1
    i = np.searchsorted(x, 4.9) - 1
    a = np.arange(len(y) - 1) * nx + i + 2 * len(net.area)
    dx = (x[i + 2] - x[i]) / 2
    measured = -np.asarray(net.matrix[a, a + 1]).sum()
    expected = 2 / ((x[i + 1] - x[i]) / 385 + (x[i + 2] - x[i + 1]) / 0.8) * 10 * 35e-6
    assert measured == pytest.approx(expected)
    assert measured < 385 * 10 * 35e-6 / dx / 100
    assert (
        th.extract_thermal_2d(
            *case(cold(), pads=((4, 1, 4.8, 2),), copper=[rect(0, 0, 4.9, 10), rect(5.1, 0, 10, 10)])
        ).energy_balance_residual
        <= 1e-6
    )


def test_territories_and_group():
    inputs = case(cold(), pads=((1, 1, 1.1, 1.2), (18, 18, 18.2, 18.2)), size=20)
    d = th._domain(*inputs, {"U1": 0.6})
    net = th._network(d)
    assert len(net.weights) == 2
    assert [net.surface[1, idx[w > 0]].sum() for idx, w in net.weights] == pytest.approx([0.2, 0.4])
    result = th.extract_thermal_2d(*inputs, device_power_map_w={1: 0.6})
    assert result.territory_fine_cells > 0 and result.coarse_cells > 0
    assert result.total_input_power_w == pytest.approx(0.6)
    assert result.temp_error_bounds.e_numerical > 0
    assert (
        result.model_dump_json()
        == th.extract_thermal_2d(*inputs, device_power_map_w={"comp:1": 0.6}).model_dump_json()
    )


def test_via_and_vippo():
    temps = []
    for filled, plating in [(False, 25000), (False, 50000), (True, 25000)]:
        inputs = case(cold(), via=filled, fab=ir.FabProcessCalibration(via_plating_thickness_nm=plating))
        d = th._domain(*inputs)
        via = d.vias[0]
        expected = math.pi * (0.15**2 - (0 if filled else 0.15 - plating / MM) ** 2)
        assert via.area == pytest.approx(expected)
        net = th._network(d)
        n = len(net.area)
        g = -net.matrix[:n, n : 2 * n].sum()
        assert g == pytest.approx(
            (1e-4 - math.pi * 0.00015**2) / (0.0005 / 0.3 + 0.0000175 / 385)
            + 385 * expected * 1e-6 / 0.0005175
        )
        temps.append(th.extract_thermal_2d(*inputs).max_board_temp_k)
    assert temps[0] > temps[1] > temps[2]


def packaged_heater(bc, **kwargs):
    b, c = case(bc, pads=((2, 2, 8, 8),), **kwargs)
    b.components[0] = b.components[0].model_copy(
        update=dict(
            body_outline=rect(2, 2, 8, 8).exterior,
            height_nm=MM,
            r_theta_jb_mk_per_w=20000,
            r_theta_jc_top_mk_per_w=18000,
        )
    )
    return b, c


def test_coupled_plate_excludes_open_via_nodes():
    bc = ir.ThermalBoundarySpec(
        ambient_temp_mk=298150, bottom_convection_mode="cold_plate", cold_plate_temp_mk=310150
    )
    field = th.extract_thermal_2d(*packaged_heater(bc, via=False, drill_nm=2 * MM))
    assert any(n.startswith("package.v1 ") for n in field.notes)
    assert field.energy_balance_residual <= 1e-6


@pytest.mark.parametrize("top", ["fixed_h", "cold_plate"])
def test_coupled_edges_follow_forced_bottom(monkeypatch, top):
    bc = ir.ThermalBoundarySpec(
        top_convection_mode=top,
        top_h_mw_per_m2k=5000 if top == "fixed_h" else None,
        cold_plate_temp_mk=298150 if top == "cold_plate" else None,
        bottom_convection_mode="forced_flat_plate",
        air_velocity_mm_per_s=1000,
    )
    d = th._domain(*packaged_heater(bc), package_escape=True)
    m = th._network(d)
    film = th._film_h
    sizes = set()

    def record(domain, side, delta):
        assert th.SIDES[side] == "bottom"
        sizes.add(np.size(delta))
        return film(domain, side, delta)

    monkeypatch.setattr(th, "_film_h", record)
    th._coupled(d, m)
    assert np.count_nonzero(m.edge_area) in sizes
    # The plate replaces the exposed package, leaving no package side film.
    assert (1 in sizes) == (top == "fixed_h")


def test_emissivity():
    bc = ir.ThermalBoundarySpec(
        top_convection_mode="fixed_h",
        bottom_convection_mode="fixed_h",
        top_h_mw_per_m2k=10000,
        bottom_h_mw_per_m2k=10000,
    )
    mask = case(bc, power=0.1)
    bare = case(bc, power=0.1, opening=True)
    assert np.allclose(th._network(th._domain(*bare)).eps[:, 0], [0.88, 0.15])
    assert th.extract_thermal_2d(*bare).max_board_temp_k > th.extract_thermal_2d(*mask).max_board_temp_k
    assert th.extract_thermal_2d(*bare) == th.extract_thermal_2d(
        *case(bc.model_copy(update={"bare_copper_top": True}), power=0.1)
    )
    d = th._domain(*mask)
    q, t = th._flux(d, 1, 10.0, 0.88, th._law(d, 1))
    assert t == pytest.approx(10 + 4 * 0.88 * th.SIGMA * 308.15**3)
    assert q == pytest.approx(100 + 0.88 * th.SIGMA * (308.15**4 - 298.15**4))


@pytest.mark.parametrize(
    "bc",
    [
        None,
        ir.ThermalBoundarySpec(board_orientation="vertical", radiation_enabled=False),
        ir.ThermalBoundarySpec(top_convection_mode="forced_flat_plate", air_velocity_mm_per_s=2000),
        ir.ThermalBoundarySpec(bottom_convection_mode="fixed_h", bottom_h_mw_per_m2k=7000),
        cold(),
    ],
)
def test_convection(bc):
    result = th.extract_thermal_2d(*case(bc, power=0.1))
    assert result.energy_balance_residual <= 1e-6 and result.max_board_temp_k > 298.15


def test_joule_layer_and_xy():
    inputs = case(cold(), power=0)

    def cell(layer, x=1):
        return SpatialHeatCell(layer_id=layer, x_nm=x * MM, y_nm=MM, power_w=0.01)

    low, high = [th.extract_thermal_2d(*inputs, spatial_joule_heat_map=[cell(i)]) for i in (1, 3)]
    assert low.max_board_temp_k < high.max_board_temp_k
    assert high.total_input_power_w == 0.01 and not high.r_theta_board_k_per_w
    d = th._domain(*inputs, None, [cell(3), cell(3, 9)])
    m = th._network(d)
    assert np.count_nonzero(m.source) == 2 and m.source[: 2 * len(m.area)].sum() == 0
    with pytest.raises(AssumptionViolation):
        th.extract_thermal_2d(*inputs, spatial_joule_heat_map=[cell(4)])


def test_transient_thermal_mass():
    results = [
        th.extract_thermal_2d(*case(cold(transient_duration_ms=ms), pads=((0, 0, 2, 2),), size=2, power=0.01))
        for ms in (1, 1000, 60000)
    ]
    a, b, c = [r.transient_peak_temp_k for r in results]
    assert 298.15 < a < b < c
    assert c == pytest.approx(results[-1].max_board_temp_k, abs=1e-4)
    assert a - 298.15 == pytest.approx(0.01 * 0.001 / (3.45e6 * 35e-6 * 4e-6), rel=0.02)


def test_fail_loud_and_noop():
    with pytest.raises(AssumptionViolation, match="imbalance"):
        th._balance(1, 0.99999)
    with pytest.raises(AssumptionViolation, match="sink"):
        th.extract_thermal_2d(
            *case(
                ir.ThermalBoundarySpec(
                    top_convection_mode="fixed_h",
                    top_h_mw_per_m2k=0,
                    bottom_convection_mode="fixed_h",
                    bottom_h_mw_per_m2k=0,
                    radiation_enabled=False,
                )
            )
        )
    assert th.extract_thermal_2d(*case(None, power=0)).max_board_temp_k == 298.15
    box = CropBoxNm(min_x_nm=0, min_y_nm=0, max_x_nm=MM, max_y_nm=MM, halo_nm=0, trigger_reason="test")
    with pytest.raises(AssumptionViolation, match="Clipped"):
        th.extract_thermal_2d(*case(cold()), crop_box=box)


def reference_triangles(d):
    """Independent triangulation fixture for the extrusion unit only."""
    vertices = {}
    triangles = []
    for face in el._fragments(d):
        for triangle in sh.get_parts(sh.constrained_delaunay_triangles(face)):
            triangles.append(
                [vertices.setdefault(xy, len(vertices)) for xy in list(triangle.exterior.coords)[:-1]]
            )
    return np.array(list(vertices)), np.array(triangles)


def check_tets(mesh, d):
    p = mesh.nodes[mesh.tets - 1]
    volumes = np.linalg.det(p[:, 1:] - p[:, :1]) / 6
    assert (volumes > 0).all()
    powers = np.array([power for _, power in mesh.bodies])
    assert (volumes * powers[mesh.body_ids - 1]).sum() == pytest.approx(d.power)
    for _, parent, face in mesh.boundary:
        assert set(face) <= set(mesh.tets[parent - 1])
    counts = Counter(tuple(sorted(f)) for tet in mesh.tets for f in combinations(tet, 3))
    assert set(counts.values()) == {1, 2}
    # Exterior faces can only be on an exterior plane or a vertical side wall.
    for face, count in counts.items():
        if count == 1:
            xyz = mesh.nodes[np.array(face) - 1]
            if np.ptp(xyz[:, 2]) == 0:
                assert xyz[0, 2] in (0, mesh.nodes[:, 2].max())
            else:
                assert len(np.unique(xyz[:, :2], axis=0)) == 2


@pytest.mark.parametrize("via", [None, False, True])
def test_fragmented_volume_and_sif(tmp_path, via):
    d = th._domain(
        *case(cold(), via=via),
        spatial_joule_heat_map=[SpatialHeatCell(layer_id=1, x_nm=MM, y_nm=MM, power_w=0.05)],
    )
    mesh = el._extrude(d, *reference_triangles(d), [1, 2, 1])
    check_tets(mesh, d)
    el._write_mesh(tmp_path, mesh)
    assert len((tmp_path / "mesh.elements").read_text().splitlines()) == len(mesh.tets)
    sif = el._sif(d, mesh, [5.0] * len(mesh.patches))
    assert "Linear System Direct Method = Umfpack" in sif
    assert "Temperature = 298.15" in sif
    assert "Temperature Loads" in sif and "boundary int mean" in sif
    assert "SaveScalars" in sif and "Mortar" not in sif
    assert "Volumetric Heat Source" in sif and "Radiation =" not in sif
    assert sif == el._sif(d, mesh, [5.0] * len(mesh.patches))


def test_elmer_scalar_gate(tmp_path):
    d = th._domain(*case(None, opening=True))
    mesh = el._extrude(d, *reference_triangles(d), [1, 1, 1])
    sif = el._sif(d, mesh, [4.0, 6.0])
    assert sif.count("Radiation = Idealized") == 2 and "Heat Transfer Coefficient = 6" in sif
    path = tmp_path / "thermal.dat"
    for bad in (
        "",
        "298.15 298.15 -1 298.15 298.15 -0.5",
        "NaN 300 -1 300 300 -0.5",
        "325 315 -0.999 310 320 -0.5",
        "325 315 -1 320",
    ):
        path.write_text(bad)
        with pytest.raises(AssumptionViolation):
            el._read(path, mesh, d)
    path.write_text("325 315 -1 310 320 -0.5")
    assert el._read(path, mesh, d)[3] == pytest.approx([320.0])
    with pytest.raises(AssumptionViolation, match="Missing"):
        el._solve(d, mesh, "/usr/bin/true")


def test_elmer_outage_and_complexity():
    with pytest.raises(InfraViolation, match="IV-OUTAGE.*ElmerSolver binary unavailable"):
        el.extract_thermal_elmer_3d(*case(cold()), elmer_bin="__absent_thermal_binary__")
    el._cap(1200000)
    with pytest.raises(CandidateViolation, match="CV-COMPLEXITY"):
        el._cap(1200001)


@pytest.mark.skipif(importlib.util.find_spec("gmsh") is None, reason="Gmsh unavailable")
def test_gmsh_live():
    d = th._domain(*case(cold(), via=False))
    mesh = el._mesh(d, 1.0)
    check_tets(mesh, d)
    repeat = el._mesh(d, 1.0)
    np.testing.assert_array_equal(mesh.nodes, repeat.nodes)
    np.testing.assert_array_equal(mesh.tets, repeat.tets)


@pytest.mark.skipif(not shutil.which("ElmerSolver"), reason="ElmerSolver unavailable")
def test_elmer_live():
    result = el.extract_thermal_elmer_3d(*case(cold()), fidelity_mode=FidelityMode.FULL_3D)
    assert result.energy_balance_residual <= 1e-6
    assert result.solver_backend == "elmer_3d_conformal"
    assert result.r_theta_board_k_per_w["U1"] == pytest.approx(0.001 / 0.3 / 1e-4, rel=0.01)


def test_dc_barrel_heat():
    inputs = case(cold(), power=0, via=False)
    cells = [SpatialHeatCell(layer_id=3, x_nm=5 * MM, y_nm=5 * MM, power_w=0.1)]
    d = th._domain(*inputs, spatial_joule_heat_map=cells)
    net = th._network(d)
    assert net.source[-len(net.area) :].sum() == pytest.approx(0.1)
    assert np.count_nonzero(net.source) > 1
    result = th.extract_thermal_2d(*inputs, spatial_joule_heat_map=cells)
    assert result.energy_balance_residual <= 1e-6
    mesh = el._extrude(d, *reference_triangles(d), [1, 1, 1])
    check_tets(mesh, d)
    assert all(metal for metal, q in mesh.bodies if q)


def test_single_layer_roi_and_fixed_film():
    box = CropBoxNm(
        min_x_nm=2 * MM, min_y_nm=2 * MM, max_x_nm=8 * MM, max_y_nm=8 * MM, halo_nm=0, trigger_reason="heater"
    )
    bc = ir.ThermalBoundarySpec(
        top_convection_mode="fixed_h",
        bottom_convection_mode="fixed_h",
        top_h_mw_per_m2k=0,
        bottom_h_mw_per_m2k=20000,
        radiation_enabled=False,
    )
    inputs = case(bc, pads=((2, 2, 8, 8),), single=True, power=0.01)
    result = th.extract_thermal_2d(*inputs, crop_box=box)
    assert result.crop_box == box
    assert result.r_theta_board_k_per_w["U1"] == pytest.approx(
        (35e-6 / 385 + 0.001 / 0.3 + 1 / 20) / 36e-6, rel=1e-7
    )
    d = th._domain(*inputs, crop_box=box)
    m = th._network(d)
    assert np.allclose(m.eps[:, 0], [0.90, 0.88])
    check_tets(el._extrude(d, *reference_triangles(d), [2, 1]), d)
    _, diagonal, _, _, _ = th._boundary(d, m, np.zeros_like(m.source))
    matrix = m.matrix + th.sparse.diags(diagonal)
    rhs = np.zeros_like(m.source)
    rhs[-1] = 0.01
    np.testing.assert_allclose(th._jacobi_cg(matrix, rhs), th._factor(matrix).solve(rhs), rtol=1e-8)


def test_far_via_area_conserved():
    d = th._domain(*case(cold(), pads=((0, 0, 1, 1),), via=False))
    x, y, territory = th._grid(d, True)
    assert not territory.covers(d.vias[0].point)
    assert np.diff(x).max() >= 1.5 and np.diff(y).max() <= 2.5
    m = th._network(d)
    n = len(m.area)
    measured = -m.matrix[:n, n : 2 * n].sum()
    expected = (1e-4 - math.pi * 0.00015**2) / (0.0005 / 0.3 + 0.0000175 / 385)
    assert measured - expected == pytest.approx(385 * math.pi * (0.00015**2 - 0.000125**2) / 0.0005175)


def compiled_case(planes=2, *, blind=False, hole=None, bc=None, power=0.1, antipad=False):
    """Exercise B2 with physical drill cuts, two ICs and a single-net DC path."""
    from geometry_compiler.compiler import compile_board_bytes

    board, _ = case(bc or cold(), pads=((1, 4, 2, 6),), power=power)
    top = 2 * planes - 1
    z = 0
    layers = []
    pours = []
    for lid in range(1, top + 1):
        cu = lid % 2 == 1
        thickness = 35000 if cu else 350000
        layers.append(
            ir.LayerSpec(
                layer_id=lid,
                name=f"L{lid}",
                kind="copper" if cu else "dielectric",
                thickness_nm=thickness,
                z_bottom_nm=z,
            )
        )
        z += thickness
        if cu:
            pours.append(
                ir.CopperPrimitive(
                    primitive_id=lid,
                    layer_id=lid,
                    kind="pour",
                    net_id=1,
                    polygon=board.outline.outer_ring,
                    holes=[rect(5, 5, 6.1, 6).exterior] if antipad and lid == 3 else [],
                )
            )
    components = []
    terminals = []
    for cid, x, lid in [(1, 1.5, top), (2, 8.5, 1)]:
        p = (
            board.components[0]
            .pads[0]
            .model_copy(update=dict(pad_id=cid, component_id=cid, layer_ids=[lid], center=pt(x, 5)))
        )
        components.append(
            board.components[0].model_copy(
                update=dict(
                    component_id=cid,
                    refdes=f"U{cid}",
                    side="top" if cid == 1 else "bottom",
                    center=p.center,
                    pads=[p],
                )
            )
        )
        terminals.append(
            ir.TerminalGroupSpec(
                terminal_group_id=cid,
                name=f"J{cid}",
                component_id=cid,
                logical_pin_group_id=1,
                net_id=1,
                role="source" if cid == 1 else "load",
            )
        )
    rail = ir.DcRailContract(
        rail_id="test",
        supply_net_id=1,
        return_net_id=1,
        source_terminals=[1],
        load_terminals=[2],
        return_terminals=[2],
        load_current_ua=1000000,
        source_voltage_mv=5000,
    )
    drills = [
        ir.DrillHole(
            drill_id=1,
            kind="via",
            net_id=1,
            center=pt(5.55, 5.5),
            drill_diameter_nm=1000000 if blind else 300000,
            pad_diameter_nm=1400000 if blind else 600000,
            plating_thickness_nm=25000,
            start_layer_id=3 if blind else 1,
            end_layer_id=top,
        )
    ]
    if hole:
        drills.append(
            ir.DrillHole(
                drill_id=2,
                kind=hole,
                net_id=0,
                center=pt(3.55, 5.5),
                drill_diameter_nm=300000,
                pad_diameter_nm=0,
                plating_thickness_nm=0,
                start_layer_id=1,
                end_layer_id=top,
                slot_outline=rect(3.35, 5.35, 3.75, 5.65).exterior if hole == "slot_npth" else [],
            )
        )
    board = board.model_copy(
        update=dict(
            stackup=ir.StackupSpec(layers=layers),
            components=components,
            copper=pours,
            drills=drills,
            contract=ir.SchematicAndTerminalContract(terminals=terminals, dc_rails=[rail]),
        )
    )
    return compile_board_bytes(ir.dumps_canonical_board_ir(board))


@pytest.mark.parametrize("planes", [2, 4])
def test_real_via_planes(planes):
    b, c = compiled_case(planes)
    d = th._domain(b, c)
    for k in range(0, 2 * planes - 1, 2):
        assert d.layers[k].metal.covers(sh.box(5.35, 5.3, 5.75, 5.7))
    # The punched-only input must recover the same in-plane continuity.
    punched = c.model_copy(
        update={"exact_fab_view": c.exact_fab_view.model_copy(update={"pre_drill_copper": []})}
    )
    cells = [heat(5.55, 5.5, 2 * planes - 1)]
    result = th.extract_thermal_2d(b, c, spatial_joule_heat_map=cells)
    other = th.extract_thermal_2d(b, punched, spatial_joule_heat_map=cells)
    assert result.pad_temperatures_k == pytest.approx(other.pad_temperatures_k, abs=1e-7)
    assert result.max_board_temp_k == pytest.approx(other.max_board_temp_k, abs=1e-7)


def heat(x, y, layer=3, p=0.01):
    return SpatialHeatCell(layer_id=layer, x_nm=round(x * MM), y_nm=round(y * MM), power_w=p)


def test_blind_end_cap():
    b, c = compiled_case(4, blind=True)
    cells = [heat(5.55, 5.5, 7)]
    net = th._network(th._domain(b, c, None, cells))
    void = net.volume == 0
    assert void.any()
    assert net.matrix[void, :][:, ~void].nnz == 0
    n = len(net.area)
    g = -net.matrix[n : 2 * n, 2 * n : 3 * n].sum()
    assert g == pytest.approx((1e-4 - math.pi * 0.0005**2) / (0.000175 / 0.3 + 0.0000175 / 385), rel=1e-4)
    assert th.extract_thermal_2d(b, c, spatial_joule_heat_map=cells).energy_balance_residual <= 1e-6


def dc_map(b, c):
    from field_extractor.dc_2d import solve_rail

    rail = b.contract.dc_rails[0]
    result = solve_rail(
        b,
        c,
        rail,
        passes=1,
        tol=0.01,
        base=dict(
            rail_id="test",
            observable_key="dc:test",
            supply_net_id=1,
            return_net_id=1,
            load_current_a=1.0,
            barrel_only=True,
            via_polygon_sides=12,
        ),
    )
    cells = result.spatial_joule_heat_map
    assert any((j.x_nm, j.y_nm) == (5500000, 5500000) and j.power_w > 0 for j in cells)
    assert any((j.x_nm, j.y_nm) == (5550000, 5500000) and j.power_w > 0 for j in cells)
    assert math.fsum(j.power_w for j in cells) == pytest.approx(result.copper_loss_w)
    return cells


def test_real_dc_handoff():
    b, c = compiled_case(power=0)
    cells = dc_map(b, c)
    d = th._domain(b, c, None, cells)
    assert th.extract_thermal_2d(b, c, spatial_joule_heat_map=cells).total_input_power_w == pytest.approx(
        d.power
    )
    check_tets(el._extrude(d, *reference_triangles(d), [1, 1, 1]), d)


@pytest.mark.parametrize("hole", ["npth", "slot_npth"])
def test_drill_cutouts(hole):
    b, c = compiled_case(hole=hole)
    d = th._domain(b, c, None, [heat(3.5, 5.5)])
    assert all(layer.metal.difference(d.outline).area < 1e-10 for layer in d.layers)
    assert th._network(d).source.sum() == pytest.approx(0.01)
    check_tets(el._extrude(d, *reference_triangles(d), [1, 1, 1]), d)


def roi(xmax=4, ids=()):
    return CropBoxNm(
        min_x_nm=0,
        min_y_nm=0,
        max_x_nm=round(xmax * MM),
        max_y_nm=10 * MM,
        halo_nm=0,
        included_component_ids=list(ids),
        trigger_reason="U1",
    )


def test_two_ic_crop():
    b, c = compiled_case()
    cells = [heat(2.5, 5.5), heat(8.5, 5.5, 1)]
    for box in [roi(), roi(ids=[1]), roi(10, [1])]:
        result = th.extract_thermal_2d(b, c, crop_box=box, spatial_joule_heat_map=cells)
        assert set(result.pad_temperatures_k) == {"comp:1", "U1"}
        assert result.total_input_power_w == pytest.approx(0.12 if box.max_x_nm == 10 * MM else 0.11)
    for box in [roi(1.5), roi(ids=[2]), roi(ids=[99])]:
        with pytest.raises(AssumptionViolation):
            th.extract_thermal_2d(b, c, crop_box=box)


def test_unpowered_throughput():
    bc = ir.ThermalBoundarySpec(
        bottom_convection_mode="cold_plate",
        cold_plate_temp_mk=278150,
        top_convection_mode="fixed_h",
        top_h_mw_per_m2k=10000,
    )
    b, c = compiled_case(4, blind=True, bc=bc, power=0)
    result = th.extract_thermal_2d(b, c)
    assert 278.15 < result.mean_board_temp_k <= result.max_board_temp_k < 298.15
    assert result.energy_balance_residual <= 1e-6 and result.total_input_power_w == 0
    assert th._balance(0, -1e-16) == 0
    with pytest.raises(AssumptionViolation):
        th._balance(0, -1e-8, 0.001)
    with pytest.raises(AssumptionViolation):
        th._balance(0, 1e-4, 0.1)
    # The offset sheet bin lies inside a hollow blind via. The small heat
    # load forces refinement so some grid cells have exactly zero volume.
    cells = [heat(5.5, 5.5, 7, 1e-7)]
    net = th._network(th._domain(b, c, None, cells))
    assert np.any(net.volume == 0)
    assert net.source[net.volume == 0].sum() == 0
    assert net.source.sum() == pytest.approx(1e-7)
    assert th.extract_thermal_2d(b, c, spatial_joule_heat_map=cells).max_board_temp_k < 298.15


@pytest.mark.skipif(not shutil.which("ElmerSolver"), reason="ElmerSolver unavailable")
@pytest.mark.parametrize("mode", ["roi", "dc", "cold", "blind"])
def test_elmer_compiled_live(mode):
    bc = ir.ThermalBoundarySpec(
        bottom_convection_mode="cold_plate",
        cold_plate_temp_mk=278150,
        top_convection_mode="fixed_h",
        top_h_mw_per_m2k=10000,
        radiation_enabled=False,
    )
    b, c = compiled_case(bc=bc if mode == "cold" else cold(), power=0.1 if mode == "roi" else 0.0)
    cells = dc_map(b, c) if mode in ("roi", "dc") else []
    if mode == "blind":
        b, c = compiled_case(4, blind=True, power=0)
        cells = [heat(5.5, 5.5, 7)]
    box = roi(ids=[1]) if mode == "roi" else None
    result = el.extract_thermal_elmer_3d(
        b,
        c,
        crop_box=box,
        spatial_joule_heat_map=cells,
        fidelity_mode=FidelityMode.TWO_D_PLUS_3D_ROI if box else FidelityMode.FULL_3D,
    )
    assert result.energy_balance_residual <= 1e-6
    if mode == "roi":
        local = math.fsum(j.power_w for j in cells if j.x_nm < 4 * MM)
        assert 0 < local < math.fsum(j.power_w for j in cells)
        assert result.total_input_power_w == pytest.approx(0.1 + local)
        assert "U2" not in result.pad_temperatures_k
    elif mode in ("dc", "blind"):
        assert result.total_input_power_w == pytest.approx(math.fsum(j.power_w for j in cells))
    else:
        assert result.max_board_temp_k < 298.15


def test_real_inner_antipad_preserved():
    d = th._domain(*compiled_case(4, antipad=True))
    inner = d.layers[2].metal
    assert inner.covers(sh.Point(5.55, 5.5))
    assert not inner.intersects(sh.Point(5.95, 5.5))
    assert not inner.covers(sh.LineString([(5.55, 5.5), (6.5, 5.5)]))


def test_merged_grid_and_off_center_trace():
    cuts = th._axis(0.0, 10.0, [(1.0, 2.0)], [0.0002, 1.0003, 2.0004, 3.0, 3.0001, 9.9998], True)
    assert np.diff(cuts).min() >= 0.001 and cuts[0] == 0 and cuts[-1] == 10
    # 20 um by 800 um, 30 um from the nearest horizontal grid line.
    # Neither of the two adjacent .25 mm centres is copper.
    trace = rect(4.6, 5.03, 5.4, 5.05)
    inputs = case(cold(), pads=(), copper=[trace], power=0)
    d = th._domain(*inputs, spatial_joule_heat_map=[heat(5, 5)])
    x, y, _ = th._grid(d, True)
    i = np.searchsorted(x, 5.0)
    j = np.searchsorted(y, 5.0)
    m = th._network(d)
    index = 2 * len(m.area) + j * (len(x) - 1) + i
    assert not d.layers[-1].metal.intersects(sh.Point(x[i] + 0.125, y[j] + 0.125))
    k = 0.8 + (385 - 0.8) * 0.02 / 0.25
    assert -m.matrix[index, index - 1] == pytest.approx(k * 35e-6)
    assert -m.matrix[index, index + len(x) - 1] <= 2 * 0.8 * 35e-6


def test_bin_without_solid_fails():
    d = th._domain(*case(cold()), spatial_joule_heat_map=[heat(15.5, 15.5)])
    with pytest.raises(AssumptionViolation, match="no solid"):
        th._network(d)
    with pytest.raises(AssumptionViolation, match="no solid"):
        el._extrude(d, *reference_triangles(d), [1, 1, 1])


def test_sheet_bin_empty_bore_piece_and_mixed_metal():
    # L2-44: an entire cell disappears during bore subtraction. GEOS cannot
    # intersect POLYGON EMPTY with mixed-dimensional copper.
    d = th._domain(*case(cold()))
    d.layers[0].metal = sh.GeometryCollection([sh.box(0, 0, 0.875, 1), sh.LineString([(2, 2), (3, 3)])])
    d.bores[0] = sh.box(0, 0, 0.25, 1)
    cells = sh.STRtree([sh.box(i / 4, 0, (i + 1) / 4, 1) for i in range(4)])
    ids, weights = th._sheet_weights(d, cells, 0, 0.5, 0.5, np.ones(4, bool))
    np.testing.assert_array_equal(ids, [1, 2, 3])
    np.testing.assert_allclose(weights, [0.4, 0.4, 0.2])
    d.bores[0] = sh.box(0, 0, 1, 1)
    with pytest.raises(AssumptionViolation, match="no solid"):
        th._sheet_weights(d, cells, 0, 0.5, 0.5, np.ones(4, bool))


def test_empty_copper_layer_on_mixed_cropped_outline():
    b, c = case(cold(), single=True, pads=(), power=0)
    ring = [pt(0, 0), pt(10, 0), pt(10, 10), pt(4, 10), pt(4, 5), pt(0, 5)]
    b.outline.outer_ring[:] = ring
    c.exact_fab_view.outline.outer_ring[:] = ring
    c.exact_fab_view.post_drill_copper.clear()
    c.solver_views.dc_view.copper_sheets.clear()
    d = th._domain(b, c, crop_box=roi(4))
    assert isinstance(d.outline, sh.GeometryCollection)
    assert d.layers[-1].metal.is_empty


def test_sheet_bin_mixed_outline_and_empty_local_copper():
    circle = sh.Point(2, 2).buffer(1, quad_segs=256)
    remote = cb.IntPolygonNm(exterior=[pt(x, y) for x, y in circle.exterior.coords[:-1]])
    b, c = case(cold(), single=True, pads=(), power=0, copper=[remote])
    ring = [pt(0, 0), pt(10, 0), pt(10, 4.5), pt(4.625, 4.5), pt(4.625, 10), pt(0, 10)]
    b.outline.outer_ring[:] = ring
    c.exact_fab_view.outline.outer_ring[:] = ring
    heat_map = [heat(4.5, 4.5, layer=2)]
    d = th._domain(b, c, spatial_joule_heat_map=heat_map)
    metal = d.layers[-1].metal
    assert sh.get_num_coordinates(metal) >= 1000
    local = th._nearby(metal, (4, 4, 5, 5))
    assert isinstance(local, sh.GeometryCollection) and local.is_empty
    # The notch bisects a fine cell and leaves a line along its lower edge.
    cell = sh.box(4.5, 4.5, 4.75, 4.75).intersection(d.outline)
    assert {part.geom_type for part in cell.geoms} == {"Polygon", "LineString"}

    result = th.extract_thermal_2d(b, c, spatial_joule_heat_map=heat_map)
    assert result.energy_balance_residual <= 1e-6
    source = th._network(d).source
    # Twelve full squares and two half squares share the 10 mW bin.
    np.testing.assert_allclose(np.sort(source[source > 0]), np.array([1, 1] + [2] * 12) * 0.01 / 26)

    with pytest.raises(AssumptionViolation, match="no solid") as exc:
        th.extract_thermal_2d(b, c, spatial_joule_heat_map=[heat(6.5, 6.5, layer=2)])
    assert exc.value.hypothesis_id == th.HypothesisId.H11


def test_sheet_bin_overlays_exclude_remote_copper_and_bores(monkeypatch):
    # L4-116 / L5-131: count the vertices reaching GEOS instead of timing a host.
    d = th._domain(*case(cold()))
    remote = [sh.box(i, 0, i + 0.5, 1) for i in range(2, 252)]
    d.layers[0].metal = sh.MultiPolygon([sh.box(-1, -1, 0.75, 2), *remote])
    d.bores[0] = sh.MultiPolygon([sh.box(0, 0, 0.125, 1), *remote])
    cells = sh.STRtree([sh.box(0, 0, 0.5, 1), sh.box(0.5, 0, 1, 1)])
    sizes = []

    def record(op):
        def overlay(a, b, **kwargs):
            sizes.append(sh.get_num_coordinates(b))
            return op(a, b, **kwargs)

        return overlay

    monkeypatch.setattr(sh, "intersection", record(sh.intersection))
    monkeypatch.setattr(sh, "difference", record(sh.difference))
    ids, weights = th._sheet_weights(d, cells, 0, 0.5, 0.5, np.ones(2, bool))
    assert max(sizes) == 5
    np.testing.assert_array_equal(ids, [0, 1])
    np.testing.assert_allclose(weights, [0.6, 0.4])


def test_large_unpowered_tim_plate():
    bc = ir.ThermalBoundarySpec(
        top_convection_mode="fixed_h",
        top_h_mw_per_m2k=10000,
        bottom_convection_mode="cold_plate",
        cold_plate_temp_mk=278150,
        bottom_h_mw_per_m2k=30000000,
        radiation_enabled=False,
    )
    b, c = case(bc, size=100, pads=(), power=0)
    result = th.extract_thermal_2d(b, c)
    # Series resistance of the top film, foil, core, foil, and TIM per unit area.
    flux = 20 / (1 / 10 + 70e-6 / 385 + 0.001 / 0.30 + 1 / 30000)
    assert result.max_board_temp_k == pytest.approx(298.15 - flux / 10, abs=1e-7)
    assert result.total_input_power_w == 0
    assert 0 <= result.total_dissipated_power_w < 1e-9
    assert result.energy_balance_residual <= 1e-6
    for sign in (-1, 1):
        assert th._balance(0, sign * 1e-16, 0) == 0
        with pytest.raises(AssumptionViolation, match="imbalance"):
            th._balance(0, sign * 1e-12, 0)


@pytest.mark.parametrize("single", [False, True])
def test_single_face_matches_fixed_contact_control(monkeypatch, single):
    args = case(cold(), pads=((1, 1, 2, 2), (6, 6, 9, 7)), single=single)
    actual = th.extract_thermal_2d(*args)
    control = th._domain(*args, package_escape=True)
    # Original top-only injection for two solid lands of 1 and 3 mm².
    control.contacts = [
        th.Contact(1, "U1", 1, sh.box(1, 1, 2, 2), 0.25),
        th.Contact(1, "U1", 1, sh.box(6, 6, 9, 7), 0.75),
    ]
    monkeypatch.setattr(th, "_domain", lambda *args, **kwargs: control)
    assert actual.model_dump_json() == th.extract_thermal_2d(*args).model_dump_json()


def test_dual_face_pad_power():
    # Synthetic U1 with 13 top lands of 1 mm² and 12 bottom lands of 2 mm².
    pads = []
    for i in range(25):
        x, y = 3 * (i % 5), 3 * (i // 5)
        pads.append((x, y, x + (1 if i < 13 else 2), y + 1))
    board, canonical = case(cold(), pads=pads, size=15)
    lands = board.components[0].pads
    for i in range(13, 25):
        lands[i] = lands[i].model_copy(update={"layer_ids": [1]})
    domain = th._domain(board, canonical)
    assert [(c.side, c.watts) for c in domain.contacts] == [(1, 1 / 37)] * 13 + [(0, 2 / 37)] * 12
    assert th._network(domain).surface.sum(axis=1) == pytest.approx([24 / 37, 13 / 37])
    result = th.extract_thermal_2d(board, canonical)
    assert result.total_input_power_w == pytest.approx(1)
    assert result.energy_balance_residual <= 1e-6


@pytest.mark.parametrize("layers", [[2], [3]])
def test_required_pad_without_outer_contact(layers):
    board, canonical = case(cold(), pads=((1, 1, 2, 2), (6, 6, 7, 7)), copper=[rect(0, 0, 4, 4)])
    lands = board.components[0].pads
    lands[1] = lands[1].model_copy(update={"layer_ids": layers})
    with pytest.raises(AssumptionViolation, match="H-11.*Unattached pad U1:2"):
        th._domain(board, canonical)


def test_package_escape_requires_jc_bot_for_opposite_face():
    board, canonical = packaged_heater(cold())
    lands = board.components[0].pads
    lands[0] = lands[0].model_copy(update={"layer_ids": [1], "is_thermal_pad": True})
    with pytest.raises(AssumptionViolation, match="missing JC_bot"):
        th._domain(board, canonical, package_escape=True)


def test_compiled_pth_rim_contact():
    from geometry_compiler.compiler import compile_board_bytes

    board, _ = case(cold(), pads=((3.5, 3.5, 6.5, 6.5),))
    component = board.components[0]
    pad = component.pads[0].model_copy(update=dict(shape="circle", layer_ids=[1, 3], drill_id=1))
    drill = ir.DrillHole(
        drill_id=1,
        kind="pth_pad",
        net_id=1,
        center=pad.center,
        component_id=1,
        pad_id=1,
        drill_diameter_nm=2 * MM,
        pad_diameter_nm=3 * MM,
        plating_thickness_nm=25000,
        start_layer_id=1,
        end_layer_id=3,
    )
    # Remote copper edges project grid lines through the hollow pad at
    # (5.972, 5.064), between the 48- and 96-sided bore approximations.
    cuts = [
        ir.CopperPrimitive(primitive_id=i, layer_id=3, kind="pour", net_id=1, polygon=p.exterior)
        for i, p in enumerate([rect(4, 0.5, 5.972, 2), rect(0.5, 4, 2, 5.064)], 1)
    ]
    board = board.model_copy(
        update=dict(
            components=[component.model_copy(update=dict(pads=[pad], is_tht=True))],
            drills=[drill],
            copper=cuts,
        )
    )
    board, canonical = compile_board_bytes(ir.dumps_canonical_board_ir(board))
    d = th._domain(board, canonical)
    corner = sh.Point(5.972, 5.064)
    assert d.contacts[0].shape.covers(corner)
    assert d.vias[0].point.buffer(d.vias[0].inner, quad_segs=24).covers(corner)
    m = th._network(d)
    idx, weights = m.weights[0]
    assert np.all(m.face_area[1, idx] > 0)
    assert weights.sum() == pytest.approx(1)
    assert [c.side for c in d.contacts] == [1, 0]
    assert all(not c.shape.covers(sh.Point(5, 5)) for c in d.contacts)
    assert m.surface.sum(axis=1) == pytest.approx([0.5, 0.5])
    assert th.extract_thermal_2d(board, canonical).energy_balance_residual <= 1e-6


def test_fractional_sheet_bin_crop():
    b, c = case(cold(), pads=(), power=0)
    cells = [heat(x + 0.5, y + 0.5) for y in range(10) for x in range(10)]
    box = roi(4.001)
    result = th.extract_thermal_2d(b, c, crop_box=box, spatial_joule_heat_map=cells)
    assert result.total_input_power_w == pytest.approx(0.4001, abs=1e-12)
    assert result.max_board_temp_k == pytest.approx(331.485, abs=0.0005)
    assert result.energy_balance_residual <= 1e-6
    # A centre inside the crop can also be partially clipped. The original
    # bin spans only 0.75 mm of board, of which the crop retains 0.6 mm.
    edge = case(cold(), size=4.75, pads=(), power=0)
    partial = th._domain(*edge, crop_box=roi(4.6), spatial_joule_heat_map=[heat(4.5, 2.5)])
    assert partial.power == pytest.approx(0.01 * 0.6 / 0.75)
    with pytest.raises(AssumptionViolation, match="Unknown Joule layer"):
        th.extract_thermal_2d(b, c, crop_box=box, spatial_joule_heat_map=[heat(9.5, 5.5, 99)])


def test_stackup_ambient_and_spatial_feedback():
    b, k = case(power=0.02, pads=[(1, 1, 2, 2)])
    b = b.model_copy(update={"stackup": b.stackup.model_copy(update={"ambient_temp_mk": 358150})})
    result = th.extract_thermal_2d(b, k)
    assert result.ambient_temp_k == 358.15 and result.max_board_temp_k > 358.15
    cells = result.spatial_temp_map_k
    assert {c.layer_id for c in cells} == {1, 3}
    assert len({(c.layer_id, c.x_nm, c.y_nm) for c in cells}) == len(cells)
    near = [c.temp_k for c in cells if c.layer_id == 3 and c.x_nm < 2 * MM and c.y_nm < 2 * MM]
    far = [c.temp_k for c in cells if c.layer_id == 3 and c.x_nm > 7 * MM and c.y_nm > 7 * MM]
    assert min(near) > max(far) > 358.15


def test_anisotropic_substrate_and_heat_capacity():
    b, k = case(cold(), pads=[(4, 4, 6, 6)])
    base = th.extract_thermal_2d(b, k)
    mass = th._network(th._domain(b, k)).capacity.sum()
    layers = b.stackup.layers
    layers[1] = layers[1].model_copy(
        update=dict(k_xy_mw_per_mk=140000, volumetric_heat_capacity_j_per_m3k=2400000)
    )
    ims = th.extract_thermal_2d(b, k)
    assert ims.max_board_temp_k < base.max_board_temp_k
    layers[1] = layers[1].model_copy(update=dict(k_z_mw_per_mk=10000))
    assert th.extract_thermal_2d(b, k).max_board_temp_k < ims.max_board_temp_k
    d = th._domain(b, k)
    assert th._network(d).capacity.sum() - mass == pytest.approx(600000 * 1e-7)
    mesh = el._extrude(d, *reference_triangles(d), [1, 1, 1])
    deck = el._sif(d, mesh, [5] * len(mesh.patches))
    assert "Real 140.0 0 0 0 140.0 0 0 0 10.0" in deck
    assert f"Heat Capacity = {2400000 / 1800:.17g}" in deck


def test_pad_corner_radius():
    pad = case()[0].components[0].pads[0]
    for radius in (0, 1, 3):
        rounded = pad.model_copy(update=dict(shape="roundrect", corner_radius_nm=radius * MM))
        # Four 10-segment corners form a regular 40-gon. Allow 1 nm of
        # coordinate rounding along the original 40 mm perimeter.
        corner_area = 20 * math.sin(math.tau / 40) * radius**2
        assert th._pad(rounded).area == pytest.approx(100 - 4 * radius**2 + corner_area, abs=40 / MM)


def test_rounded_land_nested_mixed_boundary():
    pad = case()[0].components[0].pads[0].model_copy(update=dict(shape="roundrect", corner_radius_nm=MM))
    metal = sh.GeometryCollection(
        [
            sh.Point(0, 0),
            sh.Polygon(),
            sh.MultiLineString([[(0, 1), (0, 9)]]),
            sh.GeometryCollection([sh.MultiPolygon([sh.box(1, 0, 9, 2)])]),
        ]
    )
    anchors = (set(), set())
    th._rounded_land_anchors(pad, metal, anchors)
    # The line's boundary consists only of its endpoints.
    assert anchors == ({1, 9}, set())
    th._rounded_land_anchors(pad, sh.GeometryCollection([sh.Point(0, 0)]), anchors)
    assert anchors == ({1, 9}, set())


@pytest.mark.parametrize("mode", ["natural_churchill_chu", "forced_flat_plate"])
def test_film_temp_air_properties(mode, monkeypatch):
    d = th._domain(*case(ir.ThermalBoundarySpec(top_convection_mode=mode, air_velocity_mm_per_s=1000)))
    air = th._air_properties
    cool, hot = air(300.0), air(400.0)
    assert all(hot[i] > cool[i] for i in range(3))
    assert cool[3] == pytest.approx(cool[0] / cool[1]) and cool[3] != hot[3]
    seen = []

    def properties(t):
        seen.append(t)
        return air(t)

    monkeypatch.setattr(th, "_air_properties", properties)
    q, tangent = th._flux(d, 1, 100.0, 0.0, th._law(d, 1))
    assert seen[0] == pytest.approx(348.15)
    assert q > 0 and tangent > 0


def test_healing_length_and_limits():
    def halo(h):
        bc = ir.ThermalBoundarySpec(
            top_convection_mode="fixed_h",
            bottom_convection_mode="fixed_h",
            top_h_mw_per_m2k=h,
            bottom_h_mw_per_m2k=h,
            radiation_enabled=False,
        )
        return th.healing_halo_nm(th._domain(*case(bc, size=100, power=0)))

    assert halo(10000) == math.ceil(math.sqrt((385 * 70e-6 + 0.8 * 0.001) / 20) * 1e9)
    assert halo(500000) == 10 * MM
    assert halo(100) == 100 * MM


def test_elmer_spatial_output_reorders_nodes_and_checks_peak(tmp_path):
    d = th._domain(*case(cold()))
    mesh = el._extrude(d, *reference_triangles(d), [1, 1, 1])
    coords = mesh.nodes[::-1]
    temps = 300 + coords[:, 2] * 1000

    def data(a):
        return " ".join(map(str, a.ravel()))

    (tmp_path / "copper_t0001.vtu").write_text(f"""<VTKFile><UnstructuredGrid><Piece>
    <Points><DataArray>{data(coords)}</DataArray></Points>
    <PointData><DataArray Name="temperature">{data(temps)}</DataArray></PointData>
    </Piece></UnstructuredGrid></VTKFile>""")
    cells = el._spatial(tmp_path, mesh, d, max(temps))
    assert {c.layer_id for c in cells} == {1, 3}
    assert min(c.temp_k for c in cells if c.layer_id == 3) > max(c.temp_k for c in cells if c.layer_id == 1)
    with pytest.raises(AssumptionViolation, match="nodal temperatures"):
        el._spatial(tmp_path, mesh, d, 350.0)


@pytest.mark.parametrize("solver", [th.extract_thermal_2d, el.extract_thermal_elmer_3d])
@pytest.mark.parametrize("field", ["thermal_capacitance_uj_per_k", "ambient_max_temp_mk"])
def test_unsupported_thermal_inputs_fail_before_solver_discovery(solver, field):
    board, canonical = case(cold())
    if field == "ambient_max_temp_mk":
        board = board.model_copy(update={"thermal_boundary": cold(ambient_max_temp_mk=320000)})
    else:
        board.components[0] = board.components[0].model_copy(update={field: 1000})
    with pytest.raises(AssumptionViolation, match=f"H-11.*{field}"):
        solver(board, canonical)


def test_nc_pad_excluded_from_thermal_flags_fallback_and_explicit_group():
    board, canonical = case(cold(), pads=((1, 1, 2, 2), (5, 5, 6, 6)))
    comp = board.components[0]
    live, nc = comp.pads
    comp.pads[1] = nc.model_copy(update=dict(is_nc=True, is_thermal_pad=True, logical_pin_group_id=2))
    assert th.resolve_pad_group(board, comp) == [live]
    (contact,) = th._domain(board, canonical).contacts
    assert contact.shape.equals(th._pad(live))
    with pytest.raises(AssumptionViolation, match="H-11.*unresolved thermal pad group"):
        th.resolve_pad_group(board, comp.model_copy(update=dict(thermal_pad_group_id=2)))


def cavity(vent=0, fan=0, **updates):
    enclosure = ir.EnclosureSpec(
        **(
            dict(
                length_nm=18 * MM,
                width_nm=18 * MM,
                height_nm=11070000,
                top_clearance_nm=5 * MM,
                bottom_clearance_nm=5 * MM,
                side_clearance_nm=4 * MM,
                vent_open_area_ppm=vent,
                fan_velocity_mm_per_s=fan,
            )
            | updates
        )
    )
    return case(ir.ThermalBoundarySpec(enclosure=enclosure), power=0.04, pads=((3, 3, 7, 7),))


@pytest.mark.parametrize("solver", [th.extract_thermal_2d, el.extract_thermal_elmer_3d])
def test_adiabatic_before_meshing_or_solver_discovery(solver):
    b, c = cavity(wall_h_ext_mw_per_m2k=0)
    with pytest.raises(AssumptionViolation, match="H-11.*Adiabatic sealed enclosure has no thermal sink"):
        solver(b, c)
    with pytest.raises(AssumptionViolation, match="Adiabatic"):
        solver(b, c, device_power_map_w={"U1": 0}, spatial_joule_heat_map=[heat(3, 3)])


def test_exterior_perimeter_and_adiabatic_cut():
    b, c = case(pads=(), power=0)
    full = th._network(th._domain(b, c))
    partial = th._network(th._domain(b, c, crop_box=roi()))
    assert full.edge_area.sum() == pytest.approx(40 * 1.07e-6)
    assert partial.edge_area.sum() == pytest.approx((10 + 4 + 4) * 1.07e-6)


def test_enclosure_regime_and_mesh_bounds():
    el._cavity_cap(350000)
    with pytest.raises(CandidateViolation, match="CV-COMPLEXITY"):
        el._cavity_cap(350001)
    with pytest.raises(AssumptionViolation, match="Re="):
        el.extract_thermal_elmer_3d(*cavity(250000, 4000))
    with pytest.raises(AssumptionViolation, match="Ra="):
        el._regime(th._domain(*cavity(height_nm=200 * MM)), 10)


@pytest.mark.parametrize(
    "solver",
    [
        th.extract_thermal_2d,
        pytest.param(
            el.extract_thermal_elmer_3d,
            marks=pytest.mark.skipif(not shutil.which("ElmerSolver"), reason="ElmerSolver unavailable"),
        ),
    ],
)
def test_cavity_monotonic(solver):
    peaks = []
    for vent, fan in [(0, 0), (250000, 0), (250000, 100)]:
        result = solver(*cavity(vent, fan))
        assert result.ambient_temp_k < result.enclosure_internal_air_temp_k < result.max_board_temp_k
        assert result.energy_balance_residual <= 1e-6
        if solver == el.extract_thermal_elmer_3d:
            assert result.air_mass_balance_residual <= 1e-3
            assert result.air_enthalpy_residual <= 0.05
            assert "ViewFactors" in " ".join(result.notes)
            assert result.executed_fidelity_mode == FidelityMode.FULL_3D
            assert any(n.startswith("min_temp_undershoot_k=") for n in result.notes)
        assert "/tmp/" not in result.model_dump_json()
        peaks.append(result.max_board_temp_k)
    assert peaks[0] > peaks[1] > peaks[2]


@pytest.mark.parametrize(
    "vent,fan,axis", [(0, 0, "-z"), (250000, 0, "-y"), (250000, 100, "-x"), (250000, 100, "+z")]
)
def test_cavity_conformal_mesh_and_sif(monkeypatch, tmp_path, vent, fan, axis):
    d = th._domain(*cavity(vent, fan, fan_axis=axis, gravity_axis=axis))
    monkeypatch.setattr(el, "_triangulate", lambda domain, *args: reference_triangles(domain))
    mesh = el._cavity_mesh(d, 3.0)
    el._write_cavity(tmp_path, mesh)
    m = mesh.mesh
    assert len(m.tets) <= 350000
    xyz = m.nodes[m.tets - 1]
    volumes = np.linalg.det(xyz[:, 1:] - xyz[:, :1]) / 6
    assert (volumes > 0).all()
    assert volumes[m.body_ids == mesh.air_id].sum() == pytest.approx(
        (18 * 18 * 11.07 - 10 * 10 * 1.07) * 1e-9
    )
    assert set(mesh.board_nodes).issubset(set(m.tets.ravel()))
    counts = Counter(tuple(sorted(f)) for tet in m.tets for f in combinations(tet, 3))
    assert max(counts.values()) == 2
    for tag, parent, face in m.boundary:
        assert set(face) <= set(m.tets[parent - 1])
        assert counts[tuple(sorted(face))] == (2 if tag in mesh.emissivities.values() else 1)
    sif = el._conjugate_sif(d, mesh)
    heat = sif.split('Equation = "Heat Equation"', 1)[1].split("\nEnd", 1)[0]
    assert "Stabilize = Logical True" in heat
    assert "FlowSolve" in sif and "HeatSolve" in sif and "Umfpack" not in sif
    assert "BiCGStabl" in sif and "ILU1" in sif and "Radiation = Diffuse Gray" in sif
    assert ("Boussinesq = Logical True" in sif) == (not fan)
    assert (mesh.reference is None) == bool(vent)
    if vent:
        assert "External Pressure = 0" in sif
    else:
        assert "Pressure = 0" in sif and " 101 " in (tmp_path / "mesh.boundary").read_text()


def test_zero_load_sealed_control_and_wall_emissivity():
    b, c = cavity(wall_h_ext_mw_per_m2k=0)
    r = th.extract_thermal_2d(b, c, device_power_map_w={"U1": 0})
    assert r.max_board_temp_k == r.enclosure_internal_air_temp_k == r.ambient_temp_k
    assert r.energy_balance_residual == 0
    reflective = th.extract_thermal_2d(*cavity(wall_emissivity_ppm=0))
    black = th.extract_thermal_2d(*cavity(wall_emissivity_ppm=1000000))
    assert reflective.max_board_temp_k > black.max_board_temp_k


def test_conjugate_undershoot_bound_and_rejection(monkeypatch):
    from types import SimpleNamespace

    b, c = cavity()
    b = b.model_copy(
        update={"thermal_boundary": b.thermal_boundary.model_copy(update={"radiation_enabled": False})}
    )
    mesh = SimpleNamespace(mesh=SimpleNamespace(tets=[1]))
    monkeypatch.setattr(el.shutil, "which", lambda name: name)
    monkeypatch.setattr(el, "_cavity_mesh", lambda *args: mesh)
    monkeypatch.setattr(el, "_write_cavity", lambda *args: None)
    monkeypatch.setattr(el, "_conjugate_sif", lambda *args: "")
    proc = SimpleNamespace(returncode=0, stdout="FlowSolve: HeatSolve: All done")
    monkeypatch.setattr(el.subprocess, "run", lambda *args, **kwargs: proc)
    temp = np.array([297.9, 308.15])
    monkeypatch.setattr(el, "_nodal", lambda *args: (temp, None, None))
    board = (308.15, 307.0, 0.04, [307.0], [])
    air = (302.0, 0, 0.02, 0, 0, 0.04, 0, (0, 0), 0.04)
    monkeypatch.setattr(el, "_board_balance", lambda *args: board)
    monkeypatch.setattr(el, "_air_balance", lambda *args: air)
    result = el.extract_thermal_elmer_3d(b, c)
    assert result.executed_fidelity_mode == FidelityMode.FULL_3D
    assert "min_temp_undershoot_k=0.2500" in result.notes
    assert result.temp_error_bounds.e_numerical == pytest.approx(math.hypot(0.2, 0.25))
    temp[0] = 297.14
    with pytest.raises(AssumptionViolation, match="undershoot"):
        el.extract_thermal_elmer_3d(b, c)


@pytest.mark.parametrize("filled", [False, True])
def test_slot_axial_conductance_and_dc_heat(filled):
    b, c = case(cold(), via=filled, power=0, pads=())
    outline = [pt(x, y) for x, y in [(3.5, 5), (4, 4.5), (7.5, 4.5), (7.5, 6), (7, 6.5), (3.5, 6.5)]]
    b.drills[0] = b.drills[0].model_copy(
        update=dict(kind="slot_pth", center=pt(5.5, 5.5), slot_outline=outline, drill_diameter_nm=2 * MM)
    )
    # The DC barrel centre coincides with a 1 mm sheet-bin centre in the bore.
    cells = [heat(5.5, 5.5)]
    d = th._domain(b, c, spatial_joule_heat_map=cells)
    outer = sh.Polygon(list(map(th._xy, outline)))
    bore = sh.Polygon() if filled else outer.buffer(-0.025, join_style="round")
    assert all(sh.equals(d.bores[k], bore) for k in range(3))
    net = th._network(d)
    n = len(net.area)
    wall = (outer.area - bore.area) * 1e-6
    background = (100 - outer.area) * 1e-6 / (0.0005 / th.Z + 0.0000175 / th.CU)
    for z in (0, 1):
        g = -net.matrix[z * n : (z + 1) * n, (z + 1) * n : (z + 2) * n].sum()
        assert g - background == pytest.approx(th.CU * wall / 0.0005175, rel=1e-11)
    assert net.face_area[1].sum() == pytest.approx((100 - bore.area) * 1e-6, rel=1e-12)
    assert np.any(net.volume == 0) == (not filled)
    assert not np.any(net.source[net.volume == 0])
    assert sum(net.source[-n:]) == pytest.approx(0.01)
    result = th.extract_thermal_2d(b, c, spatial_joule_heat_map=cells)
    assert result.energy_balance_residual <= 1e-6


def test_invalid_and_clipped_slots():
    b, c = case(cold(), via=False)
    for points in ([], rect(4, 4, 11, 5).exterior, rect(4, 4, 6, 4.01).exterior):
        b.drills[0] = b.drills[0].model_copy(update=dict(kind="slot_pth", slot_outline=points))
        with pytest.raises(AssumptionViolation, match="slot|Clipped barrel|Slot"):
            th._domain(b, c)


def test_single_layer_grid_preserves_short_necks_on_both_faces():
    d = th._domain(*case(cold()))
    d.layers = d.layers[:1]
    d.contacts = [
        th.Contact(1, "U1", 0, sh.box(1, 1, 2, 2), 1),
        th.Contact(2, "U2", 1, sh.box(6, 6, 7, 7), 1),
    ]
    d.layers[0].metal = sh.union_all([sh.box(1.123, 2, 1.523, 2.4), sh.box(6.123, 7, 6.523, 7.4)])
    x, _, _ = th._grid(d, True)
    assert {1.123, 1.523, 6.123, 6.523} <= set(x)


def test_dense_via_projections_preserve_heat_contacts_and_grid_cap(monkeypatch):
    # L6-150: the via rim projects just inside the land on both axes.
    inputs = case(cold(), pads=((4.84, 4.84, 5.16, 5.16),), via=False)
    heat_map = [heat(5, 5)]
    d = th._domain(*inputs, spatial_joule_heat_map=heat_map)
    assert {4.85, 5.15} <= set(th._grid(d, True)[0])
    monkeypatch.setattr(th, "_MAX_GRID_CELLS", 600)
    x, y, _ = th._grid(d, True)
    assert {4.84, 5, 5.16} <= set(x) & set(y)
    assert (len(x) - 1) * (len(y) - 1) * len(d.layers) <= 600
    m = th._network(d)
    assert m.source.sum() == pytest.approx(0.01)
    assert m.surface.sum() == pytest.approx(1)
    result = th.extract_thermal_2d(*inputs, spatial_joule_heat_map=heat_map)
    assert any("Via rim projections (fine)" in note for note in result.notes)
    assert result.energy_balance_residual <= 1e-6
    monkeypatch.setattr(th, "_MAX_GRID_CELLS", 10)
    with pytest.raises(CandidateViolation, match="Thermal grid"):
        th._grid(d, True)


def test_routed_grid_projects_only_normals_and_preserves_anchors():
    # Two narrow strips. The short end caps do not warrant grid lines.
    d = th._domain(*case(cold(), pads=((4, 4, 4.002, 5),)))
    d.layers[-1].metal = sh.union_all([sh.box(4.72, 3.135, 4.83, 5.911), sh.box(2.138, 5.34, 4.29, 5.45)])
    x, y, _ = th._grid(d, True)
    assert {4.72, 4.83, 4, 4.002} <= set(x)
    assert {5.34, 5.45} <= set(y)
    assert not {2.138, 4.29}.intersection(x)
    assert not {3.135, 5.911}.intersection(y)
    # Staggered layers put many different parallel edges 1 um apart.
    for layer, offset in zip(d.layers, (0, 0.001, 0.002)):
        layer.metal = sh.union_all(
            [sh.box(v + offset, 0, v + offset + 0.1, 10) for v in np.arange(0.1, 10, 0.2)]
        )
    coarse, fine = (th._grid(d, flag)[0] for flag in (False, True))
    assert len(coarse) < len(fine) < 30
    for axis in (coarse, fine):
        assert {4, 4.002} <= set(axis)
        assert np.diff(axis)[axis[:-1] != 4].min() >= 0.25 - 1e-12


def test_sealed_schur_matches_direct_lu(monkeypatch):
    from time import perf_counter
    from scipy.sparse.linalg import splu

    d = th._domain(*cavity())
    m = th._network(d)
    sizes = []
    factor = th._factor

    def record(a):
        sizes.append(a.shape[0])
        return factor(a)

    monkeypatch.setattr(th, "_factor", record)
    start = perf_counter()
    schur = th._coupled(d, m)
    assert perf_counter() - start < 5
    assert set(sizes) == {len(m.source) + 2 * len(m.area)}
    assert th._balance(d.power, schur[2], schur[3]) <= 1e-6

    def direct(matrix, rhs, free, box_start):
        return splu(matrix[free][:, free]).solve(rhs[free])

    monkeypatch.setattr(th, "_solve_free", direct)
    reference = th._coupled(d, m)
    for index in (0, 1, 4):
        np.testing.assert_allclose(schur[index], reference[index], rtol=1e-12, atol=0)


@pytest.mark.parametrize("fixed", [[], [3], [4], [3, 4]])
def test_schur_fixed_nodes(fixed):
    matrix = th.sparse.csc_matrix(
        [
            [5, -1, 0, -1, -1],
            [-1, 5, -1, -1, -1],
            [0, -1, 5, -1, -1],
            [-1, -1, -1, 6, -1],
            [-1, -1, -1, -1, 6],
        ],
        dtype=float,
    )
    rhs = np.arange(5, dtype=float)
    free = np.ones(5, bool)
    free[[1, *fixed]] = False
    expected = th._factor(matrix[free][:, free]).solve(rhs[free])
    np.testing.assert_allclose(th._solve_free(matrix, rhs, free, 3), expected, rtol=1e-12, atol=0)


def test_multigrid_rejects_unanchored_intermediate_pair():
    # Fine diagonal is positive, but the first pair has no link to ground.
    pair = th.sparse.csr_matrix([[1.0, -1.0], [-1.0, 1.0]])
    matrix = th.sparse.block_diag([pair, th.sparse.eye(45000)], format="csr")
    with (
        np.errstate(divide="raise", invalid="raise"),
        pytest.raises(AssumptionViolation, match="Unanchored coarse thermal cell"),
    ):
        th._v_cycle(matrix)


def test_multigrid_on_stiff_conductance_chain():
    # Alternating slivers, isolated bore placeholders and a known temperature field.
    n = 50000
    g = np.resize([1.0, 1e3, 1.0, 0.0, 0.0], n - 1)
    matrix = th.sparse.diags([-g, np.r_[0, g] + np.r_[g, 0] + 0.1, -g], [-1, 0, 1], format="csr")
    expected = np.linspace(1, 2, n)
    pre = th.LinearOperator(matrix.shape, matvec=th._v_cycle(matrix), dtype=float)
    actual, info = th.cg(matrix, matrix @ expected, M=pre, rtol=1e-10, maxiter=100)
    assert info == 0
    np.testing.assert_allclose(actual, expected, rtol=1e-8)


def test_tiled_copper_preserves_coverage_and_face_apertures():
    x = np.linspace(0, 10, 101)
    iy, ix = np.indices((100, 100)).reshape(2, -1)
    metal = sh.Point(5, 5).buffer(4.27, quad_segs=256)
    pieces = th._local_copper(metal, x, x, ix, iy)
    cells = sh.box(x[ix], x[iy], x[ix + 1], x[iy + 1])
    area = sh.area(cells) * 1e-6
    np.testing.assert_allclose(
        th._coverage(pieces, cells, area), th._coverage(metal, cells, area), atol=1e-12
    )
    boundary = (ix % 16 == 15) & (ix < 99)
    edges = sh.linestrings(np.stack([np.c_[x[ix + 1], x[iy]], np.c_[x[ix + 1], x[iy + 1]]], axis=1)[boundary])
    np.testing.assert_allclose(
        sh.length(sh.intersection(pieces[boundary], edges)),
        sh.length(sh.intersection(metal, edges)),
        atol=1e-12,
    )
