"""Analytic and metamorphic B4 checks through the frozen BoardIR/B2/B3 contracts."""

import hashlib
import math
import os
from pathlib import Path
import subprocess
import sys
import time

import numpy as np
import pytest
from shapely.affinity import rotate, translate
import shapely as sh

from field_extractor.extractor import extract_fields
from field_extractor import dc_2d, gmsh_mesher
from schemas import board_ir as ir, canonical_board as cb, build_facts as bf
from schemas.coupled_state import CoupledIterationState
from schemas.errors import AssumptionViolation, FidelityMode, SkipReason, Verdict

MM = 1_000_000
RHO = 1.724e-8
SQUARE = RHO / 35e-6


def point(x, y):
    return ir.PointNm(x_nm=round(x * MM), y_nm=round(y * MM))


def rect(x, y, X, Y):
    return cb.IntPolygonNm(exterior=[point(x, y), point(X, y), point(X, Y), point(x, Y)])


def disc(x, y, r):
    return [point(x + r * math.cos(i * math.pi / 6), y + r * math.sin(i * math.pi / 6)) for i in range(12)]


def fixture(kind="bar", failed=False):
    dense = kind == "dense"
    shared = kind in ("shared", "three_returns")
    dual = kind == "return" or shared
    via = kind in ("bridge", "array", "dense", "stadium")
    length, width = (42, 27) if dense else (82, 0.6) if kind == "bridge" else (12, 4)
    outline = rect(0, 0, length, width)
    stack = ir.StackupSpec(
        layers=[
            ir.LayerSpec(layer_id=1, name="top", kind="copper", z_bottom_nm=1_600_000, thickness_nm=35000),
            ir.LayerSpec(layer_id=2, name="bottom", kind="copper", z_bottom_nm=0, thickness_nm=35000),
        ]
    )
    shapes = [(1, 1, outline)]
    if kind == "bridge":
        shapes = [(1, 1, rect(0, 0, 41.3, width)), (2, 1, rect(40.7, 0, length, width))]
    elif via or dual:
        shapes.append((2, 2 if dual else 1, outline))
    if shared:
        shapes[0] = (1, 1, rect(0, 0, 12, 1.5))
        shapes.append((1, 3, rect(0, 2.5, 12, 4)))
    if kind == "neck":
        shapes[0] = (
            1,
            1,
            cb.IntPolygonNm(
                exterior=[
                    point(x, y)
                    for x, y in [
                        (0, 0),
                        (5, 0),
                        (5, 1),
                        (7, 1),
                        (7, 0),
                        (12, 0),
                        (12, 4),
                        (7, 4),
                        (7, 3),
                        (5, 3),
                        (5, 4),
                        (0, 4),
                    ]
                ]
            ),
        )
    copper = []
    regions = []
    for region_id, (lid, n, p) in enumerate(shapes, 1):
        copper.append(
            ir.CopperPrimitive(
                primitive_id=region_id, layer_id=lid, net_id=n, kind="pour", polygon=p.exterior
            )
        )
        xy = [(a.x_nm, a.y_nm) for a in p.exterior]
        regions.append(
            cb.LayerNetCopperRegion(
                region_id=region_id,
                layer_id=lid,
                net_id=n,
                polygons=[p],
                total_area_nm2=int(sh.Polygon(xy).area),
            )
        )
    positions = []
    if dense:
        positions = [(x + 1.5, y + 1.5) for x in range(40) for y in range(25)]
    elif kind == "bridge":
        positions = [(41, 0.3)]
    elif kind == "array":
        positions = [(6, y) for y in [0.5, 1.25, 2, 2.75, 3.5]]
    elif kind == "stadium":
        positions = [(6, 2)]
    drills, barrels = [], []
    for i, (x, y) in enumerate(positions, 1):
        args = dict(
            drill_id=i,
            center=point(x, y),
            net_id=1,
            drill_diameter_nm=400000,
            pad_diameter_nm=560000,
            plating_thickness_nm=25000,
            start_layer_id=1,
            end_layer_id=2,
        )
        drills.append(ir.DrillHole(**args, kind="via"))
        outer = disc(x, y, 0.2)
        barrels.append(
            cb.SolverViaBarrel(
                **args,
                polygon_sides=12,
                outer_disc_polygon=cb.IntPolygonNm(exterior=outer),
                barrel_ring_polygon=cb.IntPolygonNm(exterior=outer, holes=[disc(x, y, 0.175)]),
            )
        )
    groups = [
        (1, 1, 1, 1, "source", rect(0, 0, 1, width)),
        (2, 2, 2 if via else 1, 1, "load", rect(length - 1, 0, length, width)),
    ]
    if kind == "split":
        groups[0] = (1, 1, 1, 1, "source", rect(0, 0, 1, width / 2))
        groups.append((1, 1, 1, 1, "source", rect(0, width / 2, 1, width)))
    if dual:
        groups.extend(
            [
                (3, 1, 2, 2, "return", rect(0, 0, 1, width)),
                (4, 2, 2, 2, "return", rect(length - 1, 0, length, width)),
            ]
        )
    if shared:
        groups[:2] = [
            (1, 1, 1, 1, "source", rect(0, 0, 1, 1.5)),
            (2, 2, 1, 1, "load", rect(11, 0, 12, 1.5)),
        ]
        groups.extend(
            [
                (5, 1, 1, 3, "source", rect(0, 2.5, 1, 4)),
                (6, 2, 1, 3, "load", rect(11, 2.5, 12, 4)),
            ]
        )
    if kind == "three_returns":
        groups.append((7, 7, 2, 2, "return", rect(5, 0, 6, 4)))
    pairs = []
    if kind in ("bar", "transverse"):
        probes = [(6, 1), (6, 3)] if kind == "transverse" else [(3.125, 1.2), (8.875, 1.2)]
        for i, (x, y) in enumerate(probes, 3):
            groups.append(
                (i, i, 1, 1, "sense_pos" if i == 3 else "sense_neg", rect(x - 0.1, y - 0.1, x + 0.1, y + 0.1))
            )
        pairs.append(ir.SensePairSpec(label="Kelvin", pos_terminal_group_id=3, neg_terminal_group_id=4))
    resolved, terms, components = [], {}, {}
    for pid, (gid, cid, lid, n, role, p) in enumerate(groups, 1):
        a, b = p.exterior[0], p.exterior[2]
        center = ir.PointNm(x_nm=(a.x_nm + b.x_nm) // 2, y_nm=(a.y_nm + b.y_nm) // 2)
        common = dict(component_id=cid, logical_pin_group_id=gid, net_id=n)
        terms[gid] = ir.TerminalGroupSpec(**common, terminal_group_id=gid, name=str(gid), role=role)
        data = dict(**common, pad_id=pid, layer_ids=[lid], center=center)
        resolved.append(cb.ResolvedTerminalPad(**data, terminal_group_id=gid, polygon=p))
        components.setdefault(cid, []).append(
            ir.PadSpec(
                **data,
                pin_id=pid,
                pin_number=str(pid),
                shape="rect",
                width_nm=b.x_nm - a.x_nm,
                height_nm=b.y_nm - a.y_nm,
            )
        )
    rail = ir.DcRailContract(
        rail_id=kind,
        supply_net_id=1,
        return_net_id=2 if dual else 1,
        source_terminals=[1],
        load_terminals=[2],
        return_terminals=[4, 3] if dual else [2],
        sense_pairs=pairs,
        load_current_ua=1000000,
        source_voltage_mv=5000,
    )
    nets = sorted({n for _, n, _ in shapes})
    board = ir.BoardIR(
        board_id=kind,
        source_format="synthetic",
        stackup=stack,
        outline=ir.BoardOutline(outer_ring=outline.exterior),
        nets=[ir.NetSpec(net_id=i, name=str(i)) for i in nets],
        voltage_domains=ir.VoltageDomainMap(
            domains=[
                ir.VoltageDomainSpec(
                    domain_id=1,
                    name="DC",
                    net_ids=nets,
                    min_voltage_mv=0,
                    max_voltage_mv=5000,
                    nominal_voltage_mv=5000,
                )
            ]
        ),
        components=[
            ir.ComponentInstance(
                component_id=k, refdes=str(k), part_id="test", side="top", center=v[0].center, pads=v
            )
            for k, v in components.items()
        ],
        drills=drills,
        copper=copper,
        contract=ir.SchematicAndTerminalContract(terminals=list(terms.values()), dc_rails=[rail]),
    )
    raw = ir.dumps_canonical_board_ir(board)
    sha = hashlib.sha256(raw).hexdigest()
    meta = dict(board_id=kind, board_ir_sha256=sha)
    canonical = cb.CanonicalBoard(
        **meta,
        stackup=stack,
        exact_fab_view=cb.ExactFabView(outline=board.outline, pre_drill_copper=regions),
        topology=cb.PhysicalTopologyGraph(
            resolved_terminals=resolved,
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
                copper_sheets=regions,
                via_barrels=barrels,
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
    ok = Verdict.VERIFIED
    status = Verdict.FAILED if failed else ok
    facts = bf.BuildFacts(
        **meta,
        overall_verdict=status,
        connectivity=bf.ConnectivityFact(
            total_expected_links=0,
            connected_links=0,
            verdict=status,
            rail_statuses=[
                bf.RailConnectivityStatus(
                    rail_id=kind,
                    supply_net_id=1,
                    return_net_id=rail.return_net_id,
                    source_to_load_connected=not failed,
                    return_connected=True,
                    sense_terminals_connected=True,
                    verdict=status,
                )
            ],
        ),
        insulation=bf.InsulationFact(verdict=ok),
        dfm=bf.DfmFact(deck_id="test", verdict=ok),
        rf_keepouts=bf.RfKeepoutFact(checked_keepouts=0, verdict=ok),
    )
    return board, canonical, facts


def run(kind, **options):
    args = fixture(kind)
    t0 = time.perf_counter()
    model = extract_fields(*args, **options)
    elapsed = time.perf_counter() - t0
    row = model.dc_rails[0]
    print(
        kind,
        model.board_ir_sha256,
        options,
        model.diagnostics.mesher_backend,
        elapsed,
        row.adaptive_passes,
        row.mesh_element_count,
        row.loop_resistance_ohm,
        row.kcl_residual,
        row.joule_residual,
        len(row.via_currents),
        hashlib.sha256(model.model_dump_json().encode()).hexdigest(),
    )
    assert row.observable_key == "dc:" + kind
    assert model.diagnostics.mesher_backend == (
        "gmsh_2d" if gmsh_mesher.gmsh is not None else "scipy_constrained_2d_host"
    )
    expected = 1 if gmsh_mesher.gmsh is not None else None
    assert model.diagnostics.gmsh_random_seed == model.diagnostics.gmsh_num_threads == expected
    assert row.kcl_residual <= 1e-7 and row.joule_residual <= 1e-7
    assert sum(c.power_w for c in row.spatial_joule_heat_map) == pytest.approx(
        row.copper_loss_w, rel=1e-9, abs=1e-15
    )
    assert row.copper_loss_w == pytest.approx(row.voltage_drop_v * row.load_current_a, rel=1e-7)
    if options.get("adaptive_max_passes") != 1:
        assert row.verdict == model.overall_verdict == Verdict.VERIFIED
    return row, elapsed


@pytest.mark.parametrize("kind", ["bar", "split", "return"])
def test_bar_and_terminals(kind):
    row, _ = run(kind)
    expected = SQUARE * 10 / 4
    assert row.supply_resistance_ohm == pytest.approx(expected, rel=0.005)
    assert row.return_resistance_ohm == pytest.approx(expected if kind == "return" else 0.0, rel=0.005)
    assert row.loop_resistance_ohm == pytest.approx(expected * (2 if kind == "return" else 1), rel=0.005)
    if kind == "bar":
        print("Kelvin V", row.sense_voltages[0].voltage_diff_v)
        assert row.sense_voltages[0].voltage_diff_v == pytest.approx(SQUARE * 5.75 / 4, rel=1e-8)


def test_bridge():
    hollow, _ = run("bridge")
    solid, _ = run("bridge", barrel_only=False)
    barrel = RHO * 0.0016 / (math.pi * 25e-6 * 375e-6)
    filled = RHO * 0.0016 / (math.pi * (0.0002**2))
    assert hollow.loop_resistance_ohm == pytest.approx(80 / 0.6 * SQUARE + barrel, rel=0.01)
    assert hollow.loop_resistance_ohm - solid.loop_resistance_ohm == pytest.approx(barrel - filled, rel=1e-7)
    assert hollow.via_currents[0].current_a == pytest.approx(1, rel=1e-7)
    assert hollow.via_currents[0].barrel_resistance_ohm == pytest.approx(barrel, rel=1e-12)


def test_parallel_edge_hogging():
    row, _ = run("array", adaptive_max_passes=5)
    amps = [v.current_a for v in row.via_currents]
    print(amps)
    assert sum(amps) == pytest.approx(1.0, rel=1e-7)
    assert min(amps[0], amps[-1]) > amps[2]
    assert row.max_via_current_density_a_per_mm2 == pytest.approx(max(amps) / (math.pi * 0.025 * 0.375))


def test_refinement():
    early, _ = run("neck", adaptive_max_passes=2, convergence_tol=0.1)
    late, _ = run("neck", adaptive_max_passes=5)
    assert late.mesh_element_count > early.mesh_element_count
    assert late.resistance_error_bounds.e_numerical < early.resistance_error_bounds.e_numerical
    with pytest.raises(AssumptionViolation, match="H-09"):
        extract_fields(*fixture("neck"), adaptive_max_passes=2, convergence_tol=1e-12)


def test_open_rail_and_fidelity(monkeypatch):
    args = fixture(failed=True)
    monkeypatch.setattr(
        "field_extractor.extractor.solve_rail", lambda *a, **kw: pytest.fail("open rail solved")
    )
    model = extract_fields(*args)
    assert model.dc_rails[0].verdict == Verdict.SKIPPED
    assert model.dc_rails[0].skip_reason == SkipReason.SKIPPED_BY_CONNECTIVITY_FAILURE
    assert model.diagnostics.skipped_rails == 1
    assert model.diagnostics.mesher_backend == "unused"
    for mode in [FidelityMode.FULL_3D, FidelityMode.TWO_D_PLUS_3D_ROI]:
        skipped = extract_fields(*args, fidelity_mode=mode)
        assert skipped.requested_fidelity_mode == mode
        row = skipped.dc_rails[0]
        assert row.fidelity_mode == row.executed_fidelity_mode == FidelityMode.TWO_D_ONLY
        assert skipped.dc_rails[0].skip_reason == SkipReason.SKIPPED_BY_CONNECTIVITY_FAILURE
        assert skipped.overall_verdict == Verdict.SKIPPED


def test_three_cold_runs():
    test_file = Path(__file__).resolve()
    root = test_file.parents[2]
    env = os.environ.copy()
    paths = [str(root), str(root / "src")]
    if env.get("PYTHONPATH"):
        paths.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(paths)
    code = f"""import runpy
f=runpy.run_path({str(test_file)!r})
print(f['extract_fields'](*f['fixture']('array'),adaptive_max_passes=5).model_dump_json())"""
    # Exercise the absolute paths even when pytest was invoked from the repository root.
    outputs = [
        subprocess.check_output([sys.executable, "-c", code], env=env, cwd=test_file.parent) for _ in range(3)
    ]
    assert outputs[0] == outputs[1] == outputs[2]


def test_dense(monkeypatch):
    original = dc_2d._bounded_group
    reference = []

    def record(net, assembly, solution, current, terminals):
        reference.append(solution.v[0] / current)
        return original(net, assembly, solution, current, terminals)

    monkeypatch.setattr(dc_2d, "_bounded_group", record)
    row, elapsed = run("dense")
    assert sum(v.grouped_via_count for v in row.via_currents) == 1000
    assert sum(v.current_a for v in row.via_currents) == pytest.approx(1.0, rel=1e-7)
    (explicit,) = reference
    delta = abs(row.loop_resistance_ohm / explicit - 1)
    print("Explicit R", explicit, "grouping relative error", delta)
    assert delta < 0.002
    assert all(v.grouped_via_count == 1 for v in row.via_currents if v.x_nm <= 6 * MM or v.x_nm >= 36 * MM)
    assert elapsed < 10


def test_hole_and_concavity():
    sheet = sh.Polygon(
        [(0, 0), (900, 0), (900, 500), (500, 500), (500, 900), (0, 900)],
        [[(100, 100), (200, 100), (200, 200), (100, 200)]],
    )
    m = gmsh_mesher.triangulate(sheet, [])
    assert all(sh.covered_by(sh.polygons(m.p.T[m.t.T] * 1e9), sheet.buffer(1e-6)))


@pytest.mark.parametrize("right_edge", [1, 1.5])
def test_distinct_pad_seams(right_edge):
    sheet = sh.box(0, 0, 12 * MM, 4 * MM)
    pads = [sh.box(0, 0, right_edge * MM, 4 * MM), sh.box(MM, 0, 2 * MM, 4 * MM)]
    mesh = gmsh_mesher.triangulate(sheet, pads)
    x = mesh.p[0, mesh.t] * 1000
    for seam in {1, right_edge}:
        assert not np.any((x.min(axis=0) < seam - 1e-12) & (x.max(axis=0) > seam + 1e-12))


def test_post_drill_projection():
    args = fixture("bridge")
    view = args[1].solver_views.dc_view
    for layer in view.copper_sheets:
        layer.polygons[0].holes.append(
            [
                point(41 + 0.2 * math.cos(i * math.pi / 96), 0.3 + 0.2 * math.sin(i * math.pi / 96))
                for i in range(192)
            ]
        )
    result = extract_fields(*args).dc_rails[0]
    assert result.via_currents[0].current_a == pytest.approx(1.0, rel=1e-7)
    assert result.loop_resistance_ohm == pytest.approx(run("bridge")[0].loop_resistance_ohm, rel=1e-10)


def test_reject_current_distorting_group(monkeypatch):
    # Deliberately propose an edge and center via as a single parallel cell.
    monkeypatch.setattr("field_extractor.dc_2d._groups", lambda *args: [[0, 2]])
    row, _ = run("array", adaptive_max_passes=5)
    assert [v.grouped_via_count for v in row.via_currents] == [1] * 5


def test_wrong_solution_fails_conservation(monkeypatch):
    solve = dc_2d.spsolve

    def wrong(*a, **kw):
        u = solve(*a, **kw)
        u[len(u) // 2] += 0.01
        return u

    monkeypatch.setattr(dc_2d, "spsolve", wrong)
    with pytest.raises(AssumptionViolation, match="KCL"):
        extract_fields(*fixture("bar"))


def test_single_pass_and_converged_bounds():
    row, _ = run("bar", adaptive_max_passes=1)
    assert row.verdict == Verdict.INCONCLUSIVE
    assert row.resistance_error_bounds.e_numerical == pytest.approx(0.05 * row.loop_resistance_ohm)
    assert row.resistance_error_bounds.e_total == pytest.approx(
        math.hypot(0.05, 0.03, 0.02, 0.02) * row.loop_resistance_ohm
    )
    converged, _ = run("bar")
    assert converged.resistance_error_bounds.e_numerical == pytest.approx(
        0.0001 * converged.loop_resistance_ohm
    )
    assert dc_2d._errors(1.0, 0.98, "ohm").e_numerical == pytest.approx(0.02)


def test_spatial_returns_and_component_precedence():
    args = fixture("return")
    rail = args[0].contract.dc_rails[0]
    pads = args[1].topology.resolved_terminals
    for j in (2, 3):
        pads[j] = pads[j].model_copy(update={"component_id": j + 30})
    for order in ([3, 4], [4, 3]):
        rail.return_terminals[:] = order
        drive, ground = dc_2d._ports(rail, args[1])[0][2]
        assert (drive[0].pad_id, ground[0].pad_id) == (4, 3)
        assert extract_fields(*args).dc_rails[0].return_resistance_ohm == pytest.approx(SQUARE * 2.5)
    pads[2] = pads[2].model_copy(update={"component_id": 2})
    drive, ground = dc_2d._ports(rail, args[1])[0][2]
    assert (drive[0].pad_id, ground[0].pad_id) == (3, 4)
    rail.return_terminals[:] = [4, 4]
    with pytest.raises(AssumptionViolation, match="distinct return"):
        extract_fields(*args)


def test_wrong_sheet_power_fails_joule(monkeypatch):
    assemble = dc_2d.asm
    monkeypatch.setattr(dc_2d, "asm", lambda *a, **kw: 0.99 * assemble(*a, **kw))
    with pytest.raises(AssumptionViolation, match="Conservation failed"):
        extract_fields(*fixture("bar"))


def add_sense(args, layers, shape, gid=3, pad_id=3):
    board, canonical, _ = args
    xmin, ymin, xmax, ymax = dc_2d._polygon(shape).bounds
    center = ir.PointNm(x_nm=round((xmin + xmax) / 2), y_nm=round((ymin + ymax) / 2))
    common = dict(component_id=gid, logical_pin_group_id=gid, net_id=1)
    data = dict(**common, pad_id=pad_id, layer_ids=layers, center=center)
    canonical.topology.resolved_terminals.append(
        cb.ResolvedTerminalPad(**data, terminal_group_id=gid, polygon=shape)
    )
    if gid == pad_id:
        board.components.append(
            ir.ComponentInstance(
                component_id=gid,
                refdes=f"TP{gid}",
                part_id="probe",
                side="top",
                center=center,
                is_tht=bool(shape.holes),
            )
        )
        board.contract.terminals.append(
            ir.TerminalGroupSpec(**common, terminal_group_id=gid, name=f"TP{gid}", role="sense_pos")
        )
        board.contract.dc_rails[0].sense_pairs.append(
            ir.SensePairSpec(label=str(gid), pos_terminal_group_id=gid, neg_terminal_group_id=2)
        )
    comp = next(c for c in board.components if c.component_id == gid)
    comp.pads.append(
        ir.PadSpec(
            **data,
            pin_id=pad_id,
            pin_number=str(pad_id),
            shape="polygon",
            polygon=shape.exterior,
            drill_id=1 if shape.holes else None,
            width_nm=round(xmax - xmin),
            height_nm=round(ymax - ymin),
        )
    )


def rebound(args):
    """Rebind synthetic B2 and B3 fixtures after modifying a BoardIR variant."""
    board, canonical, facts = args
    raw = ir.dumps_canonical_board_ir(board)
    sha = hashlib.sha256(raw).hexdigest()
    canonical = canonical.model_copy(update={"board_ir_sha256": sha})
    facts = facts.model_copy(update={"board_ir_sha256": sha})
    return board, canonical, facts


def variant(args, **options):
    board, canonical, facts = rebound(args)
    sha = canonical.board_ir_sha256
    model = extract_fields(board, canonical, facts, **options)
    row = model.dc_rails[0]
    print(
        "variant",
        sha,
        options,
        "sense_v",
        [v.voltage_diff_v for v in row.sense_voltages],
        "via_a",
        [v.current_a for v in row.via_currents],
        "residuals",
        row.kcl_residual,
        row.joule_residual,
        hashlib.sha256(model.model_dump_json().encode()).hexdigest(),
    )
    assert row.verdict == Verdict.VERIFIED
    return row


def test_annular_pth_kelvin():
    args = fixture("bridge")
    view = args[1].solver_views.dc_view
    args[0].drills[0] = (
        args[0].drills[0].model_copy(update={"kind": "pth_pad", "component_id": 3, "pad_id": 3})
    )
    annulus = cb.IntPolygonNm(exterior=disc(41, 0.3, 0.28), holes=[disc(41, 0.3, 0.2)])
    for layer in view.copper_sheets:
        layer.polygons[0].holes.append(disc(41, 0.3, 0.2))
    add_sense(args, [1, 2], annulus)
    row = variant(args)
    assert row.sense_voltages[0].voltage_diff_v == pytest.approx(row.voltage_drop_v / 2, rel=0.001)


def test_multilayer_sense_with_vertical_current():
    args = fixture("bridge")
    for i, layers in enumerate(([1], [2], [1, 2]), 3):
        add_sense(args, layers, rect(40.925, 0.515, 41.075, 0.58), gid=i, pad_id=i)
    row = variant(args)
    top, bottom, both = [s.voltage_diff_v for s in row.sense_voltages]
    assert top - bottom > 0.0008
    assert both == pytest.approx((top + bottom) / 2, rel=1e-9)


def test_multipad_sense_across_layers():
    args = fixture("bridge")
    add_sense(args, [1], rect(30, 0.1, 30.1, 0.3))
    add_sense(args, [2], rect(50, 0.1, 50.2, 0.3), pad_id=4)
    row = variant(args)
    expected = (row.voltage_drop_v - SQUARE * 29.05 / 0.6 + 2 * SQUARE * 30.9 / 0.6) / 3
    assert row.sense_voltages[0].voltage_diff_v == pytest.approx(expected, rel=1e-7)


@pytest.mark.parametrize("y,end", [(2, 2), (2, 1), (10, 2)])
def test_stub_barrel(y, end):
    args = fixture("bar")
    template = fixture("bridge")
    v = template[1].solver_views.dc_view.via_barrels[0]
    args[1].solver_views.dc_view.via_barrels.append(
        v.model_copy(
            update={
                "center": point(6, y),
                "end_layer_id": end,
                "outer_disc_polygon": cb.IntPolygonNm(exterior=disc(6, y, 0.2)),
                "barrel_ring_polygon": cb.IntPolygonNm(exterior=disc(6, y, 0.2), holes=[disc(6, y, 0.175)]),
            }
        )
    )
    args[0].drills.append(
        template[0].drills[0].model_copy(update={"center": point(6, y), "end_layer_id": end})
    )
    row = variant(args, adaptive_max_passes=5)
    (entry,) = row.via_currents
    assert entry.current_a == entry.power_w == entry.current_density_a_per_mm2 == 0.0
    dz = 0.0016 if end == 2 else 0.000035
    assert entry.barrel_resistance_ohm == pytest.approx(RHO * dz / (math.pi * 25e-6 * 375e-6))


def test_unrelated_open_ground():
    args = fixture("return")
    args[2].connectivity.open_nets.append(2)
    assert extract_fields(*args).dc_rails[0].verdict == Verdict.VERIFIED


def test_bad_kelvin_return():
    args = fixture("bar")
    args[0].contract.dc_rails[0].return_terminals[:] = [1]
    with pytest.raises(AssumptionViolation, match="H-09"):
        extract_fields(*args)


def test_invalid_span():
    args = fixture("bridge")
    vias = args[1].solver_views.dc_view.via_barrels
    vias[0] = vias[0].model_copy(update={"start_layer_id": 999})
    with pytest.raises(AssumptionViolation, match="H-09"):
        extract_fields(*args)


@pytest.mark.parametrize("kind", ["missing", "npth"])
def test_unlisted_barrel(kind):
    args = fixture("bridge")
    drills = args[0].drills
    if kind == "missing":
        drills.clear()
    else:
        drills[0] = drills[0].model_copy(update={"kind": kind, "plating_thickness_nm": 0})
    with pytest.raises(AssumptionViolation, match="unexpected"):
        variant(args)


@pytest.mark.parametrize("dielectric", [True, False])
def test_invalid_sheet_layer(dielectric):
    args = fixture()
    board, canonical, _ = args
    if dielectric:
        board.stackup.layers.append(
            ir.LayerSpec(layer_id=3, name="core", kind="dielectric", z_bottom_nm=35000, thickness_nm=1565000)
        )
    sheets = canonical.solver_views.dc_view.copper_sheets
    sheets.append(sheets[0].model_copy(update={"layer_id": 3, "region_id": 3}))
    with pytest.raises(AssumptionViolation, match="Invalid copper layer 3"):
        variant(args)


@pytest.mark.parametrize(
    "key,value",
    [
        ("adaptive_max_passes", True),
        ("adaptive_max_passes", 2.0),
        ("adaptive_max_passes", 2.5),
        ("via_polygon_sides", False),
        ("via_polygon_sides", 12.0),
        ("via_polygon_sides", 12.5),
    ],
)
def test_integer_options(key, value):
    with pytest.raises(AssumptionViolation, match="Invalid adaptive"):
        extract_fields(*fixture(), **{key: value})


def test_invalid_tolerance_and_barrel_types():
    for options in ({"convergence_tol": True}, {"convergence_tol": "1e-3"}, {"barrel_only": 1}):
        with pytest.raises(AssumptionViolation, match="H-09"):
            extract_fields(*fixture(), **options)


@pytest.mark.parametrize("mv", [-12000, 0, 5000])
def test_signed_load_voltage(mv):
    args = fixture("return")
    rails = args[0].contract.dc_rails
    probes = [
        ir.SensePairSpec(label="source", pos_terminal_group_id=1, neg_terminal_group_id=3),
        ir.SensePairSpec(label="load", pos_terminal_group_id=2, neg_terminal_group_id=4),
    ]
    rails[0] = rails[0].model_copy(update={"source_voltage_mv": mv, "sense_pairs": probes})
    row = variant(args)
    source, load = (pair.voltage_diff_v for pair in row.sense_voltages)
    drop = 2 * SQUARE * 10 / 4
    assert source == pytest.approx(mv / 1000, abs=1e-12)
    assert load == pytest.approx(mv / 1000 + (drop if mv < 0 else -drop), abs=1e-10)
    assert row.voltage_drop_v == pytest.approx(drop)


def test_negative_barrel_current():
    args = fixture("bridge")
    rails = args[0].contract.dc_rails
    rails[0] = rails[0].model_copy(update={"source_voltage_mv": -12000})
    row = variant(args)
    (via,) = row.via_currents
    assert via.current_a == pytest.approx(-1.0)
    assert via.power_w == pytest.approx(via.barrel_resistance_ohm)
    assert row.copper_loss_w == pytest.approx(row.loop_resistance_ohm)


@pytest.mark.parametrize("sides", [8, 12, 16])
def test_precut_conformal_and_integer_truncated_bores(sides):
    args = fixture("bridge")
    view = args[1].solver_views.dc_view

    def circle(r):
        return [
            point(41 + r * math.cos(i * math.tau / sides), 0.3 + r * math.sin(i * math.tau / sides))
            for i in range(sides)
        ]

    outer = circle(0.2)
    via = view.via_barrels[0].model_copy(
        update={
            "polygon_sides": sides,
            "outer_disc_polygon": cb.IntPolygonNm(exterior=outer),
            "barrel_ring_polygon": cb.IntPolygonNm(exterior=outer, holes=[circle(0.175)]),
        }
    )
    view.via_barrels[0] = via
    view = view.model_copy(update={"via_polygon_sides": sides})
    canon = args[1].model_copy(update={"solver_views": cb.SolverGeometryViews(dc_view=view)})
    for i, layer in enumerate(view.copper_sheets):
        layer.polygons[0].holes.append([ir.PointNm(x_nm=p.x_nm + 2 * i, y_nm=p.y_nm - i) for p in outer])
    row = extract_fields(args[0], canon, args[2], via_polygon_sides=sides).dc_rails[0]
    assert row.via_currents[0].current_a == pytest.approx(1, rel=1e-7)


@pytest.mark.parametrize("precut", [None, 0, 1, 2])
def test_plated_slot(precut):
    args = fixture("bridge")
    view = args[1].solver_views.dc_view
    outside = rect(40.8, 0.18, 41.2, 0.42)
    inside = rect(40.825, 0.205, 41.175, 0.395)
    wall = outside.model_copy(update={"holes": [inside.exterior]})
    args[0].drills[0] = (
        args[0].drills[0].model_copy(update={"kind": "slot_pth", "slot_outline": outside.exterior})
    )
    view.via_barrels[0] = view.via_barrels[0].model_copy(
        update={"outer_disc_polygon": outside, "barrel_ring_polygon": wall}
    )
    if precut is not None:
        for layer in view.copper_sheets:
            layer.polygons[0].holes.append(
                [ir.PointNm(x_nm=p.x_nm + precut, y_nm=p.y_nm - precut) for p in outside.exterior]
            )
    row = variant(args)
    (entry,) = row.via_currents
    assert entry.current_a == pytest.approx(1.0, rel=1e-7)
    assert entry.barrel_resistance_ohm == pytest.approx(
        RHO * 0.0016 / ((0.4 * 0.24 - 0.35 * 0.19) * 1e-6), rel=1e-10
    )


def test_rounded_slot_fine_fab_caps():
    args = fixture("stadium")
    board, canonical, _ = args
    view = canonical.solver_views.dc_view

    def stadium(radius, fine=False):
        # Cap centers 1.4 mm apart give a 2.0 x 0.6 mm bore. Subdivide the
        # 12 curved facets into 32, retaining the DC vertices on the fab caps.
        angles = np.linspace(-math.pi / 2, math.pi / 2, 7)
        if fine:
            angles = np.concatenate(
                [
                    np.linspace(a, b, n, endpoint=False)
                    for a, b, n in zip(angles, angles[1:], [3, 2, 3, 3, 2, 3])
                ]
                + [angles[-1:]]
            )
        return cb.IntPolygonNm(
            exterior=[
                point(6 + sign * (0.7 + radius * math.cos(t)), 2 + sign * radius * math.sin(t))
                for sign in (1, -1)
                for t in angles
            ]
        )

    fab = stadium(0.3, fine=True)
    outside = stadium(0.3)
    wall = outside.model_copy(update={"holes": [stadium(0.275).exterior]})
    sizes = dict(drill_diameter_nm=600_000, pad_diameter_nm=800_000)
    board.drills[0] = board.drills[0].model_copy(
        update=dict(**sizes, kind="slot_pth", slot_outline=fab.exterior)
    )
    via = view.via_barrels[0].model_copy(
        update=dict(**sizes, outer_disc_polygon=outside, barrel_ring_polygon=wall)
    )
    view.via_barrels[0] = via
    hole, disc_shape = dc_2d._polygon(fab), dc_2d._polygon(outside)
    assert hole.covers(disc_shape)
    # High overlap alone must not pass the 10.23 µm facet-error limit.
    oversized = disc_shape.buffer(11_000)
    assert disc_shape.area / oversized.area > 0.90
    assert not dc_2d._matches_bore(oversized, disc_shape, via)
    assert not dc_2d._matches_bore(hole.buffer(50_000), disc_shape, via)
    for layer in view.copper_sheets:
        layer.polygons[0].holes.append(fab.exterior)
    row = variant(args)
    (entry,) = row.via_currents
    assert entry.current_a == pytest.approx(1.0, rel=1e-7)
    assert entry.barrel_resistance_ohm == pytest.approx(
        RHO * 0.0016 / (dc_2d._polygon(wall).area * 1e-18), rel=1e-10
    )


def _stadium(radius_nm, quad_segs, angle=0, *, half=0.7, y=2):
    axis = sh.LineString([(6 - half, y), (6 + half, y)])
    wall = rotate(axis.buffer(radius_nm / MM, quad_segs=quad_segs), angle, origin=(6, y))
    return cb.IntPolygonNm(exterior=[point(x, y) for x, y in wall.exterior.coords[:-1]])


def _slot_board(angle=0, ys=(2,), radius=300_000, sides=12):
    args = fixture("stadium")
    board, canonical, _ = args
    view = canonical.solver_views.dc_view.model_copy(update={"via_polygon_sides": sides})
    canonical = canonical.model_copy(update={"solver_views": cb.SolverGeometryViews(dc_view=view)})
    drill, via = board.drills.pop(), view.via_barrels.pop()
    for i, y in enumerate(ys, 1):
        outer = _stadium(radius, sides // 4, angle, y=y)
        inner = _stadium(radius - 25_000, sides // 4, angle, y=y)
        sizes = dict(
            drill_id=i, center=point(6, y), drill_diameter_nm=2 * radius, pad_diameter_nm=2 * radius + 200_000
        )
        board.drills.append(
            drill.model_copy(update=dict(**sizes, kind="slot_pth", slot_outline=outer.exterior))
        )
        wall = outer.model_copy(update={"holes": [inner.exterior]})
        view.via_barrels.append(
            via.model_copy(
                update=dict(**sizes, polygon_sides=sides, outer_disc_polygon=outer, barrel_ring_polygon=wall)
            )
        )
    return board, canonical, args[2]


@pytest.mark.parametrize("angle", [0, 17.3, 45])
@pytest.mark.parametrize("quad_segs", [8, 12, 16, 24, 32, 48])
def test_standard_stadium_fab_caps(angle, quad_segs):
    args = _slot_board(angle)
    board, canonical, _ = args
    view = canonical.solver_views.dc_view
    via = view.via_barrels[0]
    fab = _stadium(300_000, quad_segs, angle)
    if quad_segs == 16:
        # The 64 cap facets cross the 12 barrel facets between common vertices.
        assert not dc_2d._polygon(fab).covers(dc_2d._polygon(via.outer_disc_polygon))
    board.drills[0] = board.drills[0].model_copy(update={"slot_outline": fab.exterior})
    for layer in view.copper_sheets:
        layer.polygons[0].holes.append(fab.exterior)
    row = variant(args)
    (entry,) = row.via_currents
    assert entry.current_a == pytest.approx(1.0, rel=1e-7)
    assert entry.barrel_resistance_ohm == pytest.approx(
        RHO * 0.0016 / (dc_2d._polygon(via.barrel_ring_polygon).area * 1e-18), rel=1e-10
    )


def test_parallel_lattice_rounded_slots():
    args = _slot_board(ys=(1, 3))
    view = args[1].solver_views.dc_view
    rounded = _stadium(300_002, 3, y=3)
    assert len(rounded.exterior) == len(view.via_barrels[1].outer_disc_polygon.exterior) == 14
    for layer in view.copper_sheets:
        layer.polygons[0].holes.extend([view.via_barrels[0].outer_disc_polygon.exterior, rounded.exterior])
    row = variant(args)
    assert [v.current_a for v in row.via_currents] == pytest.approx([0.5, 0.5], abs=0.002)


@pytest.mark.parametrize("angle", [0, 17.3, 73])
@pytest.mark.parametrize("shift", [1, 2])
def test_shifted_slot(angle, shift):
    args = _slot_board(angle)
    view = args[1].solver_views.dc_view
    shifted = [
        ir.PointNm(x_nm=p.x_nm + shift, y_nm=p.y_nm - shift)
        for p in view.via_barrels[0].outer_disc_polygon.exterior
    ]
    for layer in view.copper_sheets:
        layer.polygons[0].holes.append(shifted)
    assert variant(args).via_currents[0].current_a == pytest.approx(1.0, rel=1e-7)


def _check_bore(outer, hole, diameter, sides=12, *, isolated=False):
    via = (
        fixture("stadium")[1]
        .solver_views.dc_view.via_barrels[0]
        .model_copy(update=dict(drill_diameter_nm=diameter, polygon_sides=sides, outer_disc_polygon=outer))
    )
    bore = dc_2d._polygon(outer)
    plane = sh.box(0, 0, 12 * MM, 4 * MM)
    copper = plane - hole
    assert dc_2d._matches_bore(hole, bore, via) == (not isolated)
    result, contacts = dc_2d._drill_geometry([copper], [(0, bore)], [via])
    if isolated:
        assert copper.disjoint(bore)
        assert contacts == []
        assert result.equals(copper)
    else:
        assert len(contacts) == 1
        assert result.equals(plane - bore)


@pytest.mark.parametrize("extra", [5000, 6000])
def test_eccentric_stadium_clearance(extra):
    args = _slot_board(radius=1_500_000, sides=8)
    view = args[1].solver_views.dc_view
    outer = view.via_barrels[0].outer_disc_polygon
    hole = translate(dc_2d._polygon(_stadium(1_500_000 + extra, 6)), yoff=extra - 2)
    _check_bore(outer, hole, 3_000_000, 8, isolated=True)
    view.copper_sheets[1].polygons[0].holes.append(
        [ir.PointNm(x_nm=int(x), y_nm=int(y)) for x, y in hole.exterior.coords[:-1]]
    )
    with pytest.raises(AssumptionViolation, match="Open circuit"):
        variant(args, via_polygon_sides=8)


@pytest.mark.parametrize("diameter,sides", [(3_000_000, 8), (3_000_000, 12), (1_500_000, 8)])
@pytest.mark.parametrize("offset", [2000, 3000, 4000, 5000, 6000])
def test_buffered_eccentric_clearance(diameter, sides, offset):
    outer = _stadium(diameter / 2, sides // 4)
    hole = translate(dc_2d._polygon(outer).buffer(offset + 2), yoff=offset)
    _check_bore(outer, hole, diameter, sides, isolated=True)


@pytest.mark.parametrize("angle", [0, 17.3, 45, 73])
@pytest.mark.parametrize("sides,q", [(8, 3), (12, 4), (12, 5), (16, 5), (16, 6), (16, 7)])
def test_intermediate_stadium_caps(angle, sides, q):
    outer = _stadium(300_000, sides // 4, angle)
    _check_bore(outer, dc_2d._polygon(_stadium(300_000, q, angle)), 600_000, sides)


@pytest.mark.parametrize("angle", [22.5, 45, 73])
def test_short_rotated_slots(angle):
    outer = _stadium(500_000, 3, angle, half=0.02)
    fab = _stadium(500_000, 16, angle, half=0.02)
    _check_bore(outer, dc_2d._polygon(fab), 1_000_000)


def _circle(sides, angle=0):
    wall = rotate(sh.Point(6, 2).buffer(0.15, quad_segs=sides // 4), angle)
    return cb.IntPolygonNm(exterior=[point(x, y) for x, y in wall.exterior.coords[:-1]])


def test_oblique_chord_rounding():
    # The rounded midpoint is sqrt(2) nm from the diagonal.
    wall = sh.Polygon([(0, 0), (499, 501), (1000, 1000), (0, 1000)])
    np.testing.assert_array_equal(dc_2d._wall_vertices(wall), [(0, 0), (1000, 1000), (0, 1000)])


def test_rectangular_slot_has_no_spine():
    vertices = sh.get_coordinates(sh.box(-200_000, -120_000, 200_000, 120_000))[:-1]
    # Even a radius passing through all four corners must not imply a circular bore.
    assert dc_2d._bore_spine(vertices, math.hypot(200_000, 120_000)) is None


def _split_chords(poly):
    xy = sh.get_coordinates(dc_2d._polygon(poly))[:-1]
    mids = np.rint((xy + np.roll(xy, -1, axis=0)) / 2)
    split = np.stack([xy, mids], axis=1).reshape(-1, 2)
    return cb.IntPolygonNm(exterior=[ir.PointNm(x_nm=int(x), y_nm=int(y)) for x, y in split])


@pytest.mark.parametrize("sides", [16, 64])
@pytest.mark.parametrize("slot", [False, True])
def test_split_chords(sides, slot):
    shape = (lambda n: _stadium(150_000, n // 4)) if slot else _circle
    outer, fab = _split_chords(shape(12)), _split_chords(shape(sides))
    hole = dc_2d._polygon(fab)
    expected = sh.get_coordinates(dc_2d._polygon(shape(sides)))[:-1]
    np.testing.assert_array_equal(dc_2d._wall_vertices(hole), expected)
    _check_bore(outer, hole, 300_000)


@pytest.mark.parametrize("angle", [0, 17.3, 45, 73])
@pytest.mark.parametrize("slot", [False, True])
def test_clipped_finer_bores(angle, slot):
    if slot:
        outer, fab = _stadium(300_000, 3, angle), _stadium(300_000, 16, angle)
        diameter = 600_000
    else:
        outer, fab = _circle(12, angle), _circle(64, angle)
        diameter = 300_000
    hole = dc_2d._polygon(fab)
    clipped = hole.intersection(sh.box(0, 0, hole.bounds[2] - 5000, 4 * MM))
    _check_bore(outer, clipped, diameter)


@pytest.mark.parametrize(
    "diameter,sides,gap",
    [
        (3_000_000, 12, 50_000),
        (3_000_000, 8, 50_000),
        (1_500_000, 8, 50_000),
        (600_000, 12, 10_000),
    ],
)
def test_stadium_antipad_keeps_plane_isolated(diameter, sides, gap):
    outside = _stadium(diameter / 2, sides // 4)
    via = (
        fixture("stadium")[1]
        .solver_views.dc_view.via_barrels[0]
        .model_copy(update=dict(drill_diameter_nm=diameter, polygon_sides=sides, outer_disc_polygon=outside))
    )
    bore = dc_2d._polygon(outside)
    plane = sh.box(0, 0, 12 * MM, 4 * MM)
    for clearance in (bore.buffer(gap), dc_2d._polygon(_stadium(diameter / 2 + gap, 16))):
        copper = plane - clearance
        result, contacts = dc_2d._drill_geometry([copper], [(0, bore)], [via])
        assert contacts == []
        assert result.equals(copper)

    # A single tangency can satisfy both the distance and Hausdorff checks.
    offset = gap / 4
    tangent = translate(bore.buffer(offset), yoff=offset)
    assert tangent.boundary.distance(bore.boundary) <= 3
    assert not dc_2d._matches_bore(tangent, bore, via)


def test_antipad_kept_and_missing_contact_rejected(monkeypatch):
    args = fixture("bridge")
    v = args[1].solver_views.dc_view.via_barrels[0]
    disc_shape = dc_2d._polygon(v.outer_disc_polygon)
    part = sh.Polygon(sh.box(40 * MM, 0, 42 * MM, MM).exterior, [disc_shape.buffer(10000).exterior])
    geometry, contacts = dc_2d._drill_geometry([part], [(0, disc_shape)], [v])
    assert not contacts and geometry.equals(part)
    triangulate = dc_2d.triangulate
    # Drop a hole after the pre-mesh contact audit. It must not become a stub.
    monkeypatch.setattr(
        dc_2d, "triangulate", lambda region, pads: triangulate(sh.Polygon(region.exterior), pads)
    )
    with pytest.raises(AssumptionViolation, match="Incomplete ring"):
        extract_fields(*args)


def test_nested_polygons_and_integer_cuts():
    a, b = sh.box(0, 0, 10, 10), sh.box(20, 20, 30, 30)
    nested = sh.GeometryCollection([sh.GeometryCollection([sh.MultiPolygon([a, b])]), sh.Point(0, 0)])
    assert list(gmsh_mesher.polygons(nested)) == [a, b]
    vertices = np.array([1000.25, 1099.9, 1999.999, 3000.01])
    cuts = gmsh_mesher._cuts(0.1, 4000.3, 1000, vertices)
    assert len(cuts) == 5
    assert all(isinstance(c, int) and min(abs(vertices - c)) >= 100 for c in cuts)
    assert min(np.diff(cuts)) >= 200


def test_rotated_fractional_tile_seams():
    holes = [
        sh.Point((i + 0.5) * MM, (j + 0.5) * MM).buffer(0.17 * MM, quad_segs=3).exterior
        for i in range(11)
        for j in range(10)
    ]
    sheet = rotate(sh.Polygon(sh.box(0, 0, 11 * MM, 10 * MM).exterior, holes), 13.271)
    assert not sheet.bounds[0].is_integer()
    tiles = gmsh_mesher._tiles([sheet], sheet.bounds, 3 * MM)
    assert sh.union_all(tiles).covers(sheet)
    assert sum(t.area for t in tiles) == sh.union_all(tiles).area
    m = gmsh_mesher.triangulate(sheet, [])
    assert m.nelements > 110 * 12
    assert len(m.boundary_nodes()) >= 110 * 12


def test_host_filters_collinear_cells(monkeypatch):
    # Include a spurious simplex with three distinct collinear interior points.
    original = gmsh_mesher.Delaunay

    def augmented(nodes):
        result = original(nodes)
        collinear = np.flatnonzero(nodes[:, 0] == 150.0)[:3]
        assert len(collinear) == 3
        result.simplices = np.vstack([result.simplices, collinear])
        return result

    monkeypatch.setattr(gmsh_mesher, "Delaunay", augmented)
    sheet = sh.box(0, 0, 1000, 1000)
    nodes, t = gmsh_mesher._scipy(sheet, [sheet], 100.0)
    assert np.all(sh.area(sh.polygons(nodes[t])) > 0)


def test_gmsh_finalized_after_model_setup_failure(monkeypatch):
    from unittest.mock import Mock

    api = Mock()
    api.isInitialized.return_value = False
    api.model.add.side_effect = RuntimeError("setup failed")
    monkeypatch.setattr(gmsh_mesher, "gmsh", api)
    with pytest.raises(RuntimeError, match="setup failed"):
        gmsh_mesher._gmsh([], 100)
    api.model.getCurrent.assert_not_called()
    api.finalize.assert_called_once()


def test_bulk_marking_scales():
    from unittest.mock import Mock

    mesh = Mock()
    for n in (35000, 90000):
        indicator = np.linspace(0.5, 1.0, n)
        gmsh_mesher.refine(mesh, indicator)
        marked = mesh.refined.call_args.args[0]
        assert 256 < len(marked) <= 0.05 * n
        assert marked[0] == n - 1


def test_symmetric_kelvin_convergence(monkeypatch):
    # Both probes sit at the same x on a uniform bar. Retain the real FEM
    # solution and inject a controlled first-pass error around zero.
    measure = dc_2d._measure
    floor = 1e-6 * SQUARE * 10 / 4
    offsets = iter([0.9 * floor, 0.0])

    def transverse(*args):
        (actual,) = measure(*args)
        assert abs(actual) < 1e-12
        return [actual + next(offsets)]

    monkeypatch.setattr(dc_2d, "_measure", transverse)
    row, _ = run("transverse", adaptive_max_passes=2)
    assert abs(row.sense_voltages[0].voltage_diff_v) < 1e-12
    offsets = iter([1.1 * floor, 0.0])
    with pytest.raises(AssumptionViolation, match="Adaptive non-convergence"):
        extract_fields(*fixture("transverse"), adaptive_max_passes=2)


def test_sense_convergence_required(monkeypatch):
    original = dc_2d._measure
    drift = iter([0.0, 0.0001, 0.0001])

    def unstable(*args):
        return [original(*args)[0] + next(drift)]

    monkeypatch.setattr(dc_2d, "_measure", unstable)
    assert extract_fields(*fixture(), adaptive_max_passes=3).dc_rails[0].adaptive_passes == 3
    drift = iter([0.0, 0.0001])
    with pytest.raises(AssumptionViolation, match="Adaptive non-convergence") as failure:
        extract_fields(*fixture(), adaptive_max_passes=2)
    assert len(failure.value.context["sense_v"]) == 2


def test_reports_interior_kcl_residual(monkeypatch):
    solve = dc_2d.spsolve

    def perturb(matrix, *a, **kw):
        u = solve(matrix, *a, **kw)
        # Inject a tiny interior perturbation where neither terminal reacts.
        i = np.argmin(abs(u - 0.5))
        u[i] += 1e-10
        return u

    monkeypatch.setattr(dc_2d, "spsolve", perturb)
    row = extract_fields(*fixture(), adaptive_max_passes=1).dc_rails[0]
    assert 1e-10 < row.kcl_residual < 1e-7


def test_broken_and_disconnected_ring_cycles():
    for edges in ([(1, 2), (2, 3)], [(1, 2), (2, 3), (3, 1), (4, 5), (5, 6), (6, 4)]):
        with pytest.raises(AssumptionViolation, match="Broken ring"):
            dc_2d._ring_nodes(edges, 1, 1)


def test_truncated_wall_is_recut():
    via = fixture("bridge")[1].solver_views.dc_view.via_barrels[0]
    outer = dc_2d._polygon(via.outer_disc_polygon)
    clipped = outer.intersection(sh.box(40 * MM, 0, 41.195 * MM, MM))
    copper = sh.Polygon(sh.box(40 * MM, 0, 42 * MM, MM).exterior, [clipped.exterior])
    result, contacts = dc_2d._drill_geometry([copper], [(0, outer)], [via])
    assert len(contacts) == 1
    assert sh.Polygon(result.interiors[0]).equals(outer)


def test_no_rails_unused_mesher():
    board, canonical, facts = fixture("bar")
    board.contract.dc_rails.clear()
    facts.connectivity.rail_statuses.clear()
    model = extract_fields(board, canonical, facts)
    assert not model.dc_rails
    assert model.diagnostics.mesher_backend == "unused"


def test_mismatched_kelvin_return_net():
    args = fixture("bar")
    pads = args[1].topology.resolved_terminals
    pads.append(pads[1].model_copy(update={"net_id": 2, "terminal_group_id": 5}))
    args[0].contract.dc_rails[0].return_terminals[:] = [5]
    with pytest.raises(AssumptionViolation, match="Invalid terminal group"):
        extract_fields(*args)


def test_jacobi_scaled_spsolve_handles_ill_conditioned_spd_and_fail_loud():
    from scipy import sparse

    # 1. Tiny positive diagonal (< 1e-30) solved cleanly without clamping distortion + bit-exact determinism.
    n = 64
    weights = np.geomspace(1e-40, 1e-34, n - 1)
    diag = np.zeros(n)
    diag[:-1] += weights
    diag[1:] += weights
    diag[0] += 1e-40
    diag[-1] += 1e-34
    mat = sparse.diags([-weights, diag, -weights], [-1, 0, 1], format="csc")
    rhs = np.zeros(n)
    rhs[0] = 1e-40
    x1 = dc_2d.spsolve(mat, rhs)
    x2 = dc_2d.spsolve(mat, rhs)
    np.testing.assert_array_equal(x1, x2)
    assert np.linalg.norm(mat @ x1 - rhs) / np.linalg.norm(rhs) < 1e-12

    # 2. Monotone refinement never degrades accuracy on Hilbert 13x13.
    idx = np.arange(1, 14, dtype=np.float64)
    hilb = sparse.csc_matrix(1.0 / (idx[:, None] + idx[None, :] - 1.0))
    rhs_h = np.ones(13)
    xh = dc_2d.spsolve(hilb, rhs_h)
    inv_sqrt = 1.0 / np.sqrt(hilb.diagonal())
    dmat = sparse.diags(inv_sqrt, format="csc")
    x0 = inv_sqrt * dc_2d.splu((dmat @ hilb @ dmat).tocsc(), permc_spec="COLAMD").solve(inv_sqrt * rhs_h)
    assert np.linalg.norm(rhs_h - hilb @ xh, ord=np.inf) <= np.linalg.norm(rhs_h - hilb @ x0, ord=np.inf)

    # 3. Fail-loud AssumptionViolation(H-09) on singular, zero/negative diag, NaN/Inf, and 2D RHS.
    bad_cases = [
        (sparse.csc_matrix([[1.0, -1.0], [-1.0, 1.0]]), np.array([1.0, -1.0])),
        (sparse.csc_matrix([[0.0, 0.0], [0.0, 1.0]]), np.array([1.0, 1.0])),
        (sparse.csc_matrix([[-4.0, 0.0], [0.0, 1.0]]), np.array([1.0, 1.0])),
        (sparse.csc_matrix([[np.nan, 0.0], [0.0, 1.0]]), np.array([1.0, 1.0])),
        (sparse.csc_matrix([[np.inf, 0.0], [0.0, 1.0]]), np.array([1.0, 1.0])),
        (sparse.csc_matrix([[2.0, 0.0], [0.0, 2.0]]), np.array([np.nan, 1.0])),
        (sparse.csc_matrix([[2.0, 0.0], [0.0, 2.0]]), np.array([np.inf, 1.0])),
        (sparse.csc_matrix([[2.0, 0.0], [0.0, 2.0]]), np.array([[1.0], [1.0]])),
    ]
    for bad_mat, bad_rhs in bad_cases:
        with pytest.raises(AssumptionViolation):
            dc_2d.spsolve(bad_mat, bad_rhs)


def state(board, **updates):
    return CoupledIterationState(
        board_id=board.board_id,
        iteration_idx=1,
        max_iterations=12,
        damping_alpha=0.6,
        residual_k=0.0,
        energy_balance_residual=0.0,
        **updates,
    )


def calibrated(args, **kwargs):
    board, canonical, facts = args
    return (
        board.model_copy(update={"fab_process_calibration": ir.FabProcessCalibration(**kwargs)}),
        canonical,
        facts,
    )


def conserved(row):
    assert row.kcl_residual <= 1e-7 and row.joule_residual <= 1e-7
    assert sum(c.power_w for c in row.spatial_joule_heat_map) == pytest.approx(row.copper_loss_w, rel=1e-9)


@pytest.mark.parametrize("kind", ["bar", "bridge"])
def test_neutral_dc_calibration_is_bit_exact(kind):
    args = fixture(kind)
    assert args[0].fab_process_calibration is None
    baseline = variant(args).model_dump_json()
    assert variant(calibrated(args)).model_dump_json() == baseline
    assert variant(args, coupled_state=state(args[0])).model_dump_json() == baseline


@pytest.mark.parametrize(
    ("params", "factor"),
    [
        ({"copper_thickness_scale_ppm": 800_000}, 1 / 0.8),
        ({"trace_overetch_per_edge_nm": 250_000}, 4 / 3.5),
        ({"trace_overetch_per_edge_nm": 250_000, "copper_thickness_scale_ppm": 800_000}, 4 / 3.5 / 0.8),
    ],
)
def test_fab_kelvin_strip(params, factor):
    args = fixture()
    # A union seam across the bar must not become an etched slot.
    args[1].solver_views.dc_view.copper_sheets[0].polygons[:] = [rect(0, 0, 6, 4), rect(6, 0, 12, 4)]
    row = variant(calibrated(args, **params))
    assert row.loop_resistance_ohm == pytest.approx(SQUARE * 10 / 4 * factor, rel=1e-8)
    assert row.sense_voltages[0].voltage_diff_v == pytest.approx(SQUARE * 5.75 / 4 * factor, rel=1e-8)
    conserved(row)


@pytest.mark.parametrize(
    ("kind", "amount", "failure"),
    [
        ("bar", 2_000_000, "erased copper"),
        ("bar", 1_000_000, "pad has no mesh contact"),
        ("bridge", 120_000, "broke ring"),
    ],
)
def test_destructive_overetch_rejected(kind, amount, failure):
    args = calibrated(fixture(kind), trace_overetch_per_edge_nm=amount)
    with pytest.raises(AssumptionViolation, match=f"H-09.*{failure}"):
        extract_fields(*args)


def test_etch_severs_neck_with_both_pads_intact():
    board, canonical, facts = fixture("neck")
    # Narrow the waist to 1 mm. A 0.55 mm etch still leaves 0.45 mm on each electrode.
    shape = canonical.solver_views.dc_view.copper_sheets[0].polygons[0]
    shape.exterior[:] = [
        point(p.x_nm / MM, {MM: 1.5, 3 * MM: 2.5}.get(p.y_nm, p.y_nm / MM)) for p in shape.exterior
    ]
    board.copper[0].polygon[:] = shape.exterior
    with pytest.raises(AssumptionViolation, match="H-09.*Open circuit"):
        variant(calibrated((board, canonical, facts), trace_overetch_per_edge_nm=550_000))


@pytest.mark.parametrize("kind", ["via", "pth_pad", "slot_pth"])
def test_calibrated_plating_after_etch(kind):
    args = _slot_board() if kind == "slot_pth" else fixture("bridge")
    board, canonical, _ = args
    if kind == "pth_pad":
        board.drills[0] = board.drills[0].model_copy(update={"kind": kind})
    view = canonical.solver_views.dc_view
    outer = view.via_barrels[0].outer_disc_polygon
    for sheet in view.copper_sheets:
        sheet.polygons[0].holes.append(outer.exterior)
    row = variant(
        calibrated(args, via_plating_thickness_nm=40_000, trace_overetch_per_edge_nm=20_000),
        adaptive_max_passes=5,
    )
    area = math.pi * (200_000**2 - 160_000**2)
    if kind == "slot_pth":
        wall = dc_2d._polygon(outer)
        area = wall.area - wall.buffer(-40_000).area
    (via,) = row.via_currents
    assert via.barrel_resistance_ohm == pytest.approx(RHO * 0.0016 / (area * 1e-18), rel=1e-12)
    assert via.current_a == pytest.approx(1.0, rel=1e-7)
    conserved(row)


def test_single_foil_thickness_and_temperature():
    args = fixture("bar")
    board, canonical, _ = fixture("stadium")
    args[0].drills.append(board.drills[0].model_copy(update={"end_layer_id": 1}))
    barrel = canonical.solver_views.dc_view.via_barrels[0]
    args[1].solver_views.dc_view.via_barrels.append(barrel.model_copy(update={"end_layer_id": 1}))
    args = calibrated(args, copper_thickness_scale_ppm=500_000)
    row = variant(args, coupled_state=state(args[0], temperature_field_k={"layer:1": 398.15}))
    (via,) = row.via_currents
    assert via.current_a == 0
    assert via.barrel_resistance_ohm == pytest.approx(1.41265 * RHO * 17.5e-6 / (math.pi * 25e-6 * 375e-6))
    conserved(row)


@pytest.mark.parametrize(
    ("field", "factor"),
    [
        ({"layer:1": 398.15, "board:mean": 298.15}, 1.41265),
        ({"board:mean": 398.15, "copper:mean": 298.15}, 1.41265),
        ({"copper:mean": 398.15, "sensor": 298.15}, 1.41265),
        ({"a": 398.15, "b": 298.15}, 1.21615),
    ],
)
def test_copper_temperature_precedence(field, factor):
    args = fixture("bar")
    ref = variant(args, coupled_state=state(args[0], temperature_field_k={"board:mean": 293.15}))
    row = variant(args, coupled_state=state(args[0], temperature_field_k=field))
    assert row.loop_resistance_ohm / ref.loop_resistance_ohm == pytest.approx(factor, rel=1e-9)
    assert row.sense_voltages[0].voltage_diff_v == pytest.approx(
        ref.sense_voltages[0].voltage_diff_v * factor
    )
    assert any(f"layer:1={factor}" in note for note in row.notes)
    conserved(row)


def test_barrel_uses_spanned_layer_mean():
    args = fixture("bridge")
    ref = variant(args)
    field = {"board:mean": 298.15, "layer:1": 398.15}
    row = variant(args, coupled_state=state(args[0], temperature_field_k=field))
    assert row.via_currents[0].barrel_resistance_ohm == pytest.approx(
        ref.via_currents[0].barrel_resistance_ohm * 1.21615, rel=1e-12
    )
    conserved(row)


@pytest.mark.parametrize("bad", [float("inf"), float("nan"), -1.0, 0.0, 50.0])
def test_invalid_copper_temperature(bad):
    args = fixture()
    invalid = state(args[0]).model_copy(update={"temperature_field_k": {"board:mean": bad}})
    with pytest.raises(AssumptionViolation, match="H-09.*Invalid copper"):
        extract_fields(*args, coupled_state=invalid)


@pytest.mark.parametrize("kind", ["bar", "return"])
def test_oblique_etch_uses_original_masks(kind, monkeypatch):
    # Rotate and scale by sqrt(2) to keep all original vertices on the integer grid.
    board, canonical, facts = fixture(kind)

    def diagonal(pt):
        return ir.PointNm(x_nm=pt.x_nm - pt.y_nm + 4 * MM, y_nm=pt.x_nm + pt.y_nm)

    def transform(poly):
        return cb.IntPolygonNm(exterior=list(map(diagonal, poly.exterior)))

    board.outline.outer_ring[:] = list(map(diagonal, board.outline.outer_ring))
    for primitive in board.copper:
        primitive.polygon[:] = list(map(diagonal, primitive.polygon))
    for comp in board.components:
        for i, pad in enumerate(comp.pads):
            comp.pads[i] = pad.model_copy(
                update={
                    "center": diagonal(pad.center),
                    "rotation_mdeg": 45_000,
                    "width_nm": round(math.sqrt(2) * pad.width_nm),
                    "height_nm": round(math.sqrt(2) * pad.height_nm),
                }
            )
    for sheet in canonical.solver_views.dc_view.copper_sheets:
        sheet.polygons[:] = list(map(transform, sheet.polygons))
    terminals = canonical.topology.resolved_terminals
    for i, pad in enumerate(terminals):
        terminals[i] = pad.model_copy(
            update={"polygon": transform(pad.polygon), "center": diagonal(pad.center)}
        )

    triangulate = dc_2d.triangulate

    def check_masks(region, masks):
        # Both shared and per-layer meshing must clip exactly once.
        assert len(masks) == 2 and all(mask.area > mask.intersection(region).area > 0 for mask in masks)
        return triangulate(region, masks)

    monkeypatch.setattr(dc_2d, "triangulate", check_masks)
    row = variant(calibrated((board, canonical, facts), trace_overetch_per_edge_nm=100_000))
    squares = 10 * math.sqrt(2) / (4 * math.sqrt(2) - 0.2)
    assert row.loop_resistance_ohm == pytest.approx(
        SQUARE * squares * (2 if kind == "return" else 1), rel=1e-8
    )
    conserved(row)


def test_obtuse_high_ar_sliver_mesh_preserves_kcl_and_catches_perturbation():
    """Explicit AR > 1e7 obtuse 1 nm cap triangle at large offset keeps KCL <= 1e-7 & still catches bad v."""
    from scipy import sparse
    from skfem import MeshTri

    ox, oy = 0.190, -0.060  # large board offset (190 mm, -60 mm)
    length, width = 0.020, 0.0002  # 20 mm x 0.2 mm skinny trace (100 squares)
    # Vertex 4 sits 1 nm outside bottom edge (y = oy - 1e-9), forming an obtuse AR > 1e7 cap triangle (0, 1, 4).
    p = np.array(
        [
            [ox, ox + length, ox + length, ox, ox + 0.5 * length],
            [oy, oy, oy + width, oy + width, oy - 1e-9],
        ],
        dtype=np.float64,
    )
    t = np.array([[0, 0, 0], [1, 2, 4], [2, 3, 1]], dtype=np.int32)
    mesh = MeshTri(p, t)

    # Confirm the obtuse cap genuinely has AR > 1e6!
    a = np.linalg.norm(p[:, t[1]] - p[:, t[0]], axis=0)
    b = np.linalg.norm(p[:, t[2]] - p[:, t[1]], axis=0)
    c = np.linalg.norm(p[:, t[0]] - p[:, t[2]], axis=0)
    s = 0.5 * (a + b + c)
    area = np.sqrt(np.maximum(s * (s - a) * (s - b) * (s - c), 0.0))
    ar = np.maximum(a, np.maximum(b, c)) ** 2 / area
    assert float(ar.max()) > 1e7

    g_sheet = 1.0 / SQUARE  # 1 oz copper sheet conductance (~2030 S)
    src_pad = sh.box((ox - 1e-6) * 1e9, (oy - 1e-6) * 1e9, (ox + 1e-6) * 1e9, (oy + width + 1e-6) * 1e9)
    dst_pad = sh.box(
        (ox + length - 1e-6) * 1e9, (oy - 1e-6) * 1e9, (ox + length + 1e-6) * 1e9, (oy + width + 1e-6) * 1e9
    )
    net = dc_2d.Network(
        sheets=[dc_2d.Sheet(layer=1, g=g_sheet, mesh=mesh, electrodes=[(0, 0, src_pad), (1, 1, dst_pad)])],
        pad_count=2,
        vias=[],
        rings={1: []},
        z={1: 0.0},
        barrel_rho=[],
        areas=np.array([]),
        span_resistances=[],
    )
    K, ties, links = dc_2d._assemble(net)
    # Confirm positive off-diagonal (obtuse angle cot < 0 -> K_ij > 0) is preserved!
    off_k = K - sparse.diags(K.diagonal(), format="csr")
    assert float(off_k.data.max()) > 1e7

    sol = dc_2d._solve(net, K, ties, links, current=1.0)
    assert sol.kcl <= 1e-7 and sol.joule <= 1e-7
    assert sol.v[0] == pytest.approx(SQUARE * (length / width), rel=1e-4)

    # Confirm edge-flux KCL STILL catches a perturbed potential on the obtuse-triangle mesh!
    bad_v = sol.v.copy()
    bad_v[2 + 4] += 1e-9  # tiny perturbation on the obtuse cap vertex
    rx_bad = dc_2d._edge_flux(sparse.triu(K, k=1, format="coo"), bad_v)
    assert float(np.max(np.abs(rx_bad[2 + 4]))) > 1e-3


def test_symmetrize_zero_row_sum_and_spsolve_fail_loud():
    """Fail loud on diagonal NaN/Inf, diagonal leakage, asymmetry, and non-finite residuals."""
    from scipy import sparse

    for bad_mat, pattern in (
        (sparse.csr_matrix([[float("nan"), -1.0], [-1.0, 1.0]]), "Non-finite"),
        (sparse.csr_matrix([[float("inf"), -1.0], [-1.0, 1.0]]), "Non-finite"),
        (sparse.csr_matrix([[51.0, -1.0], [-1.0, 1.0]]), "Non-conservative"),
        (sparse.csr_matrix([[1.0, -1.0], [1.0, -1.0]]), "Asymmetric"),
    ):
        with pytest.raises(AssumptionViolation, match=f"H-09.*{pattern}"):
            dc_2d._symmetrize_zero_row_sum(bad_mat)

    spd = sparse.csc_matrix([[2.0, -1.0], [-1.0, 2.0]])
    rhs = np.array([1.0, 0.0])
    with pytest.raises(AssumptionViolation, match="H-09.*Non-finite DC residual"):
        dc_2d.spsolve(spd, rhs, residual_fn=lambda _: np.array([float("nan"), 0.0]))


def test_tied_pad_sliver_triangle_does_not_trip_row_sum_check():
    """Sliver triangle whose vertices share a tied electrode class contracts cleanly without cancellation."""
    from skfem import MeshTri

    ox, oy = 0.190, -0.060
    length, width = 0.020, 0.0002
    # Vertex 4 sits 1 nm outside left electrode edge (x = ox - 1e-9), tied with vertices 0 & 3 in src_pad!
    p = np.array(
        [
            [ox, ox + length, ox + length, ox, ox - 1e-9],
            [oy, oy, oy + width, oy + width, oy + 0.5 * width],
        ],
        dtype=np.float64,
    )
    t = np.array([[0, 0, 0], [1, 2, 3], [2, 3, 4]], dtype=np.int32)
    mesh = MeshTri(p, t)
    g_sheet = 1.0 / SQUARE
    src_pad = sh.box((ox - 1e-6) * 1e9, (oy - 1e-6) * 1e9, (ox + 1e-6) * 1e9, (oy + width + 1e-6) * 1e9)
    dst_pad = sh.box(
        (ox + length - 1e-6) * 1e9, (oy - 1e-6) * 1e9, (ox + length + 1e-6) * 1e9, (oy + width + 1e-6) * 1e9
    )
    net = dc_2d.Network(
        sheets=[dc_2d.Sheet(layer=1, g=g_sheet, mesh=mesh, electrodes=[(0, 0, src_pad), (1, 1, dst_pad)])],
        pad_count=2,
        vias=[],
        rings={1: []},
        z={1: 0.0},
        barrel_rho=[],
        areas=np.array([]),
        span_resistances=[],
    )
    K, ties, links = dc_2d._assemble(net)
    sol = dc_2d._solve(net, K, ties, links, current=1.0)
    assert sol.kcl <= 1e-7 and sol.joule <= 1e-7
    assert sol.v[0] == pytest.approx(SQUARE * (length / width), rel=1e-4)


def with_rails(args, rails):
    board, canonical, facts = args
    status = facts.connectivity.rail_statuses[0]
    facts.connectivity.rail_statuses[:] = [
        status.model_copy(
            update=dict(rail_id=r.rail_id, supply_net_id=r.supply_net_id, return_net_id=r.return_net_id)
        )
        for r in rails
    ]
    board.contract.dc_rails[:] = rails
    return rebound((board, canonical, facts))


def shared_strip(*, reverse=False, disjoint=False):
    """Two independent top feeds, with optional full-width common bottom return."""
    args = fixture("shared")
    a = args[0].contract.dc_rails[0].model_copy(update=dict(load_current_ua=5_000_000))
    source, load = (6, 5) if reverse else (5, 6)
    b = a.model_copy(
        update=dict(rail_id="second", supply_net_id=3, source_terminals=[source], load_terminals=[load])
    )
    rails = [a, b]
    if disjoint:
        rails = [
            r.model_copy(update=dict(return_net_id=r.supply_net_id, return_terminals=r.load_terminals))
            for r in rails
        ]
    return with_rails(args, rails)


@pytest.mark.parametrize("reverse", [False, True])
def test_shared_return_strip(reverse):
    args = shared_strip(reverse=reverse)
    model = extract_fields(*args)
    assert model.overall_verdict == Verdict.VERIFIED
    single = 5**2 * SQUARE * 10 / 4
    for row in model.dc_rails:
        conserved(row)
        assert row.return_resistance_ohm * 5**2 == pytest.approx(single, rel=1e-7)
    cells = model.multi_rail_superposed_heat_map
    keys = [(c.layer_id, c.x_nm, c.y_nm) for c in cells]
    assert keys == sorted(set(keys))
    for row in model.dc_rails:
        expected = row.supply_resistance_ohm + (0 if reverse else 2 * row.return_resistance_ohm)
        assert model.superposed_rail_voltage_drops_v[row.rail_id] == pytest.approx(5 * expected)
    ground = math.fsum(c.power_w for c in cells if c.layer_id == 2)
    assert ground == pytest.approx(0 if reverse else 4 * single, rel=1e-4, abs=1e-14)
    assert model.multi_rail_cross_term_power_w == pytest.approx((-2 if reverse else 2) * single, rel=1e-4)
    assert math.fsum(c.power_w for c in cells if c.layer_id == 1) == pytest.approx(2 * 25 * SQUARE * 10 / 1.5)
    assert math.fsum(c.power_w for c in cells) == pytest.approx(
        sum(r.copper_loss_w for r in model.dc_rails) + model.multi_rail_cross_term_power_w
    )
    assert model.model_dump_json() == extract_fields(*args).model_dump_json()
    args[0].contract.dc_rails.reverse()
    reordered = extract_fields(*rebound(args))
    assert reordered.multi_rail_superposed_heat_map == cells
    assert reordered.multi_rail_cross_term_power_w == model.multi_rail_cross_term_power_w


def test_distinct_electrodes_partial_overlap():
    # The outer current traverses both inner pads. Only the intervening
    # 2 mm sees both 1 A basis currents.
    args = fixture("tapped")
    add_sense(args, [1], rect(4, 0, 5, 4), 3, 3)
    add_sense(args, [1], rect(7, 0, 8, 4), 4, 4)
    outer = args[0].contract.dc_rails[0].model_copy(update=dict(sense_pairs=[]))
    inner = outer.model_copy(
        update=dict(rail_id="inner", source_terminals=[3], load_terminals=[4], return_terminals=[4])
    )
    model = extract_fields(*with_rails(args, [outer, inner]))
    for row, length in zip(model.dc_rails, [10, 2], strict=True):
        conserved(row)
        assert row.copper_loss_w == pytest.approx(SQUARE * length / 4, rel=1e-7)
    assert model.multi_rail_cross_term_power_w == pytest.approx(4 * SQUARE / 4, rel=1e-7)
    cells = model.multi_rail_superposed_heat_map
    assert math.fsum(c.power_w for c in cells) == pytest.approx(16 * SQUARE / 4, rel=1e-7)
    assert math.fsum(c.power_w for c in cells if 5 * MM < c.x_nm < 7 * MM) == pytest.approx(
        4 * SQUARE * 2 / 4, rel=0.03
    )


def test_microamp_peer_preserves_resistance_and_kelvin_voltage():
    args = fixture("bar")
    baseline = extract_fields(*args).dc_rails[0]
    outer = args[0].contract.dc_rails[0].model_copy(deep=True)
    add_sense(args, [1], rect(4, 0, 5, 4), 5, 5)
    add_sense(args, [1], rect(7, 0, 8, 4), 6, 6)
    inner = outer.model_copy(
        update=dict(
            rail_id="inner",
            source_terminals=[5],
            load_terminals=[6],
            return_terminals=[6],
            sense_pairs=[],
            load_current_ua=1,
        )
    )
    row, peer = extract_fields(*with_rails(args, [outer, inner])).dc_rails
    assert peer.load_current_a == 1e-6
    assert row.loop_resistance_ohm == pytest.approx(baseline.loop_resistance_ohm, rel=1e-8)
    assert row.sense_voltages[0].voltage_diff_v == pytest.approx(SQUARE * 5.75 / 4, rel=1e-8)


def test_inactive_multipad_group_does_not_bridge_copper():
    args = fixture("tapped")
    add_sense(args, [1], rect(2, 0, 3, 4), 3, 3)
    add_sense(args, [1], rect(9, 0, 10, 4), 3, 4)
    outer = args[0].contract.dc_rails[0].model_copy(update=dict(sense_pairs=[]))
    inner = outer.model_copy(update=dict(rail_id="inner", source_terminals=[3]))
    row, peer = extract_fields(*with_rails(args, [outer, inner])).dc_rails
    assert row.loop_resistance_ohm == pytest.approx(10 * SQUARE / 4, rel=1e-8)
    assert peer.loop_resistance_ohm == pytest.approx(SQUARE / 4, rel=1e-8)


def test_overlapping_return_groups_do_not_short_three_pad_ground():
    args = fixture("three_returns")
    # The first rail drives between 3 and 7. Only the second ties 3 and 7
    # together at its source, with 4 at its load.
    a = args[0].contract.dc_rails[0].model_copy(update=dict(return_terminals=[3, 7]))
    b = a.model_copy(
        update=dict(
            rail_id="second",
            supply_net_id=3,
            source_terminals=[5],
            load_terminals=[6],
            return_terminals=[3, 7, 4],
        )
    )
    model = extract_fields(*with_rails(args, [a, b]))
    assert model.overall_verdict == Verdict.VERIFIED
    for row, length in zip(model.dc_rails, [4, 5], strict=True):
        conserved(row)
        assert row.return_resistance_ohm == pytest.approx(length * SQUARE / 4, rel=1e-8)


def test_opposite_supply_polarities_cancel_shared_ground():
    args = shared_strip()
    a, b = args[0].contract.dc_rails
    b = b.model_copy(update=dict(source_voltage_mv=-5000))
    model = extract_fields(*with_rails(args, [a, b]))
    assert model.overall_verdict == Verdict.VERIFIED
    cells = model.multi_rail_superposed_heat_map
    assert {c.layer_id for c in cells} == {1}
    assert math.fsum(c.power_w for c in cells) == pytest.approx(2 * 25 * SQUARE * 10 / 1.5)
    assert model.multi_rail_cross_term_power_w == pytest.approx(-2 * 25 * SQUARE * 10 / 4)


def test_exact_barrel_cancellation_emits_no_heat_cells():
    args = fixture("bridge")
    a = args[0].contract.dc_rails[0]
    b = a.model_copy(update=dict(rail_id="negative", source_voltage_mv=-5000))
    model = extract_fields(*with_rails(args, [a, b]))
    assert model.overall_verdict == Verdict.VERIFIED
    assert [r.via_currents[0].current_a for r in model.dc_rails] == pytest.approx([1, -1])
    assert model.multi_rail_superposed_heat_map == []


def test_shared_barrel_rings_stay_tied_with_inactive_virtual_nodes():
    board, canonical, _ = fixture("bridge")
    view = canonical.solver_views.dc_view
    source, load = canonical.topology.resolved_terminals
    net = dc_2d._network(board, view, 1, [[source], [load]] * 2, True, {})
    assembly = dc_2d._assemble(net)
    wall = dc_2d._polygon(view.via_barrels[0].outer_disc_polygon).exterior
    for port, inactive in [(0, [2, 3]), (2, [0, 1])]:
        sol = dc_2d._solve(net, *assembly, current=1.0, port=port)
        assert not sol.active[inactive].any()
        assert np.all(sol.v[inactive] == 0)
        for sheet, (values, _, _) in zip(net.sheets, sol.elements, strict=True):
            ring = sh.dwithin(sh.points(sheet.mesh.p.T * 1e9), wall, 1e-3)
            assert ring.sum() >= view.via_polygon_sides
            assert np.ptp(values[ring]) == 0


@pytest.mark.parametrize("sign", [1, -1])
def test_shared_barrel_signed_currents(sign):
    args = calibrated(fixture("bridge"), via_plating_thickness_nm=20_000)
    a = args[0].contract.dc_rails[0]
    b = a.model_copy(update=dict(rail_id="second", load_current_ua=2_000_000, source_voltage_mv=sign * 5000))
    prior = state(args[0], temperature_field_k={"layer:1": 298.15, "layer:2": 398.15})
    model = extract_fields(*with_rails(args, [a, b]), coupled_state=prior)
    resistance = RHO * 1.21615 * 0.0016 / (math.pi * 20e-6 * 380e-6)
    for row, amps in zip(model.dc_rails, [1, 2 * sign], strict=True):
        conserved(row)
        assert row.via_currents[0].current_a == pytest.approx(amps, rel=1e-7)
    (via,) = model.superposed_via_currents
    assert via.current_a == pytest.approx(1 + 2 * sign)
    assert via.power_w == pytest.approx((1 + 2 * sign) ** 2 * resistance)
    ends = [c for c in model.multi_rail_superposed_heat_map if (c.x_nm, c.y_nm) == (41 * MM, 300_000)]
    assert [c.layer_id for c in ends] == [1, 2]
    for cell in ends:
        assert cell.power_w == pytest.approx((1 + 2 * sign) ** 2 * resistance / 2, rel=1e-7)


def test_disjoint_rails_and_mixed_board():
    args = shared_strip(disjoint=True)
    rails = list(args[0].contract.dc_rails)
    disjoint = extract_fields(*args)
    assert disjoint.multi_rail_cross_term_power_w == 0.0
    assert disjoint.multi_rail_superposed_heat_map == []
    for rail, row in zip(rails, disjoint.dc_rails, strict=True):
        assert row == extract_fields(*with_rails(args, [rail])).dc_rails[0]
    third = rails[0].model_copy(update=dict(rail_id="third"))
    mixed = extract_fields(*with_rails(args, [*rails, third]))
    single = 25 * SQUARE * 10 / 1.5
    assert mixed.multi_rail_cross_term_power_w == pytest.approx(2 * single)
    assert math.fsum(c.power_w for c in mixed.multi_rail_superposed_heat_map) == pytest.approx(5 * single)


def test_only_verified_rails_superpose():
    args = shared_strip()
    one_pass = extract_fields(*args, adaptive_max_passes=1)
    assert all(r.verdict == Verdict.INCONCLUSIVE for r in one_pass.dc_rails)
    assert one_pass.multi_rail_superposed_heat_map == []
    statuses = args[2].connectivity.rail_statuses
    statuses[1] = statuses[1].model_copy(update=dict(verdict=Verdict.FAILED))
    model = extract_fields(*args)
    assert [r.verdict for r in model.dc_rails] == [Verdict.VERIFIED, Verdict.SKIPPED]
    assert model.multi_rail_superposed_heat_map == []
    assert model.multi_rail_cross_term_power_w == 0.0


def test_three_rails_reversing_supply_and_return_roles():
    # Each sheet carries 1 A + 2 A - 3 A. Both sheets must contribute to
    # the cross term, and each mesh should be counted only once.
    args = fixture("return")
    a = args[0].contract.dc_rails[0]
    b = a.model_copy(update=dict(rail_id="second", load_current_ua=2_000_000))
    c = a.model_copy(
        update=dict(
            rail_id="swapped",
            load_current_ua=3_000_000,
            supply_net_id=2,
            return_net_id=1,
            source_terminals=[3],
            load_terminals=[4],
            return_terminals=[1, 2],
        )
    )
    model = extract_fields(*with_rails(args, [a, b, c]))
    assert model.overall_verdict == Verdict.VERIFIED
    assert model.multi_rail_cross_term_power_w == pytest.approx(-2 * (1 + 4 + 9) * SQUARE * 10 / 4)
    assert math.fsum(cell.power_w for cell in model.multi_rail_superposed_heat_map) < 1e-14
    for row in model.dc_rails:
        conserved(row)
        assert row.mesh_element_count == model.diagnostics.total_mesh_elements


def test_explicit_return_partition_precedes_component_identity():
    b, c, _ = fixture("return")
    rail = b.contract.dc_rails[0].model_copy(
        update=dict(return_source_terminals=[4], return_load_terminals=[3])
    )
    drive, ground = dc_2d._ports(rail, c)[0][2]
    assert (drive[0].pad_id, ground[0].pad_id) == (3, 4)
    with pytest.raises(AssumptionViolation, match="partition"):
        dc_2d._ports(rail.model_copy(update=dict(return_load_terminals=[4])), c)


def test_simultaneous_via_limit():
    args = fixture("bridge")
    a = args[0].contract.dc_rails[0].model_copy(update=dict(max_via_current_density_ma_per_mm2=50000))
    b = a.model_copy(update=dict(rail_id="second"))
    assert extract_fields(*with_rails(args, [a])).overall_verdict == Verdict.VERIFIED
    model = extract_fields(*with_rails(args, [a, b]))
    assert model.superposed_via_currents[0].current_density_a_per_mm2 > 50
    assert model.diagnostics.failed_rails == 2 and model.overall_verdict == Verdict.FAILED
    reverse = b.model_copy(update=dict(source_voltage_mv=-5000))
    assert extract_fields(*with_rails(args, [a, reverse])).overall_verdict == Verdict.VERIFIED


def test_spatial_resistivity_and_junction_guard():
    from schemas.field_model import SpatialTempCell

    args = fixture("bar")
    b = args[0]
    samples = [
        SpatialTempCell(layer_id=1, x_nm=x * MM, y_nm=2 * MM, temp_k=t) for x, t in [(3, 393.15), (9, 293.15)]
    ]
    prior = state(b, temperature_field_k={"board:mean": 293.15}, spatial_temp_map_k=samples)
    row = variant(args, coupled_state=prior, convergence_tol=0.01)
    assert row.loop_resistance_ohm == pytest.approx(SQUARE * 2.5 * 1.1965, rel=0.01)
    heat = row.spatial_joule_heat_map
    assert sum(c.power_w for c in heat if c.x_nm < 6 * MM) > 1.3 * sum(
        c.power_w for c in heat if c.x_nm >= 6 * MM
    )
    with pytest.raises(AssumptionViolation, match="H-11.*junction"):
        variant(args, coupled_state=state(b, temperature_field_k={b.components[0].refdes: 410.0}))


def test_stackup_plating_and_custom_tcr():
    args = fixture("bridge")
    reference = variant(args)
    b, c, _ = args
    stack = b.stackup.model_copy(
        update=dict(copper_rho_ref_temp_mk=310000, copper_tcr_ppm_per_k=2000, via_plating_rho_pohm_m=34480)
    )
    args = (b.model_copy(update=dict(stackup=stack)), c.model_copy(update=dict(stackup=stack)), args[2])
    hot = variant(args, coupled_state=state(b, temperature_field_k={"board:mean": 360.0}))
    assert hot.via_currents[0].barrel_resistance_ohm == pytest.approx(
        2.2 * reference.via_currents[0].barrel_resistance_ohm
    )


@pytest.mark.parametrize(
    ("limit", "diagnostic"),
    [
        ("max_ir_drop_mv", "exceeds max_ir_drop_mv"),
        ("source_voltage_mv", "Voltage collapse"),
        ("max_via_current_density_ma_per_mm2", "superposed density"),
    ],
)
def test_single_pass_limit_breach_stays_inconclusive(limit, diagnostic):
    args = fixture("bridge")
    rail = args[0].contract.dc_rails[0].model_copy(update={limit: 1})
    model = extract_fields(*with_rails(args, [rail]), adaptive_max_passes=1)
    (row,) = model.dc_rails
    assert row.verdict == model.overall_verdict == Verdict.INCONCLUSIVE
    assert any("Adaptive convergence unverified" in note for note in row.notes)
    assert any(diagnostic in note for note in row.notes)


@pytest.mark.parametrize("source_mv", [0, 5000])
def test_dc_ir_drop_limit_applies_even_without_source_voltage(source_mv):
    args = fixture("bar")
    rail = args[0].contract.dc_rails[0].model_copy(update=dict(source_voltage_mv=source_mv, max_ir_drop_mv=1))
    model = extract_fields(*with_rails(args, [rail]))
    (row,) = model.dc_rails
    assert row.voltage_drop_v > 0.001
    assert row.verdict == model.overall_verdict == Verdict.FAILED
    assert any("max_ir_drop_mv" in note for note in row.notes)
    assert not any("collapse" in note for note in row.notes)


@pytest.mark.parametrize("source_mv", [-1, 1])
def test_powered_rail_collapse(source_mv):
    args = fixture("return")
    rail = args[0].contract.dc_rails[0].model_copy(update=dict(source_voltage_mv=source_mv))
    model = extract_fields(*with_rails(args, [rail]))
    (row,) = model.dc_rails
    assert row.voltage_drop_v > abs(source_mv) / 1000
    assert row.verdict == model.overall_verdict == Verdict.FAILED
    assert any("collapse" in note for note in row.notes)


def test_zero_voltage_kelvin_measurement_is_not_collapse():
    args = fixture("bar")
    rail = args[0].contract.dc_rails[0].model_copy(update=dict(source_voltage_mv=0))
    (row,) = extract_fields(*with_rails(args, [rail])).dc_rails
    assert row.voltage_drop_v > 0 and row.sense_voltages[0].voltage_diff_v > 0
    assert row.verdict == Verdict.VERIFIED


def test_shared_rail_limits_use_superposed_drop():
    args = fixture("bar")
    a = args[0].contract.dc_rails[0].model_copy(update=dict(max_ir_drop_mv=2, source_voltage_mv=2))
    b = a.model_copy(update=dict(rail_id="second"))
    model = extract_fields(*with_rails(args, [a, b]))
    for row in model.dc_rails:
        assert row.voltage_drop_v < 0.002 < model.superposed_rail_voltage_drops_v[row.rail_id]
        assert row.verdict == Verdict.FAILED
        assert any("max_ir_drop_mv" in note for note in row.notes)
        assert any("collapse" in note for note in row.notes)
    # At a tighter limit each independent drop would fail, but they cancel.
    a = a.model_copy(update=dict(max_ir_drop_mv=1, source_voltage_mv=1))
    reverse = b.model_copy(update=dict(max_ir_drop_mv=1, source_voltage_mv=-1))
    assert extract_fields(*with_rails(args, [a, reverse])).overall_verdict == Verdict.VERIFIED


@pytest.mark.parametrize("kind", ["bar", "bridge"])
@pytest.mark.parametrize("rule", ["rss", "l1"])
def test_dc_propagated_error_components(monkeypatch, kind, rule):
    def components(bounds):
        return bounds.e_numerical, bounds.e_model, bounds.e_dimensional, bounds.e_input

    if rule == "l1":
        original = dc_2d._errors

        def l1_errors(*args):
            bounds = original(*args)
            return bounds.model_copy(update=dict(combination_rule="l1", e_total=sum(components(bounds))))

        monkeypatch.setattr(dc_2d, "_errors", l1_errors)

    args = fixture(kind)
    rail = args[0].contract.dc_rails[0].model_copy(update=dict(load_current_ua=2_500_000))
    (row,) = extract_fields(*with_rails(args, [rail])).dc_rails
    assert row.verdict == Verdict.VERIFIED
    density = row.max_via_current_density_a_per_mm2
    assert bool(row.via_currents) == (density > 0) == (kind == "bridge")
    for bounds, factor, unit in [
        (row.copper_loss_error_bounds, 2.5**2, "W"),
        (row.max_via_current_density_error_bounds, density / row.loop_resistance_ohm, "A/mm²"),
    ]:
        assert bounds.unit == unit and bounds.combination_rule == rule
        parts = components(bounds)
        assert parts == tuple(x * factor for x in components(row.resistance_error_bounds))
        assert bounds.e_total == (math.hypot(*parts) if rule == "rss" else sum(parts))
        assert 0 <= bounds.e_total < math.inf
