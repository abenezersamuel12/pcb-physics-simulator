"""B2 regression witnesses. Board fixtures use integer nm."""

from __future__ import annotations

import json
from fractions import Fraction
from hashlib import sha256
from math import cos, hypot, radians, sin
from pathlib import Path
from time import perf_counter

import numpy as np
import pytest
import shapely as sh
from PIL import Image
from shapely import Point

from geometry_compiler import clipper2_bridge as clip
from geometry_compiler import topology_witness as topology
from geometry_compiler.compiler import compile_board, compile_board_bytes, decode_board_ir
from geometry_compiler.lowerer import (
    _region,
    barrel,
    bore,
    disc,
    drill_path,
    geometry,
    lower_board,
    pad_polygon,
    primitive_polygons,
    pth_contacts,
)
from schemas.board_ir import BoardIR, CopperPrimitive, DrillHole, PadSpec, PointNm, dumps_canonical_board_ir
from schemas.canonical_board import IntPolygonNm
from schemas.errors import AssumptionViolation, CandidateViolation, HypothesisId, InfraViolation

MM = 1_000_000


def p(x, y):
    return PointNm(x_nm=x, y_nm=y)


def rect(x, y, a, b):
    return [p(x, y), p(a, y), p(a, b), p(x, b)]


def fill(i, net, points, layer=1, **kwargs):
    return CopperPrimitive(primitive_id=i, net_id=net, layer_id=layer, kind="fill", polygon=points, **kwargs)


def track(i, start, end, layer=1, net=1, mid=None):
    return CopperPrimitive(
        primitive_id=i,
        kind="arc" if mid else "track",
        start=p(*start),
        end=p(*end),
        mid=p(*mid) if mid else None,
        width_nm=200_000,
        layer_id=layer,
        net_id=net,
    )


def drill(**kwargs):
    return DrillHole(
        **(
            dict(
                drill_id=1,
                kind="via",
                net_id=1,
                center=p(5 * MM, 4 * MM),
                drill_diameter_nm=300_000,
                pad_diameter_nm=600_000,
                plating_thickness_nm=25_000,
                start_layer_id=1,
                end_layer_id=3,
            )
            | kwargs
        )
    )


def pad(i, x, y, group=1, net=1, **kwargs):
    return PadSpec(
        **(
            dict(
                pad_id=i,
                component_id=1,
                pin_id=group,
                logical_pin_group_id=group,
                pin_number=str(group),
                net_id=net,
                layer_ids=[1],
                center=p(x, y),
                shape="rect",
                width_nm=700_000,
                height_nm=600_000,
            )
            | kwargs
        )
    )


def fixture(copper=(), drills=(), pads=(), terms=(), **outline):
    return BoardIR(
        board_id="B2-control",
        source_format="synthetic",
        stackup={
            "layers": [
                dict(
                    layer_id=i,
                    name=name,
                    kind="dielectric" if i == 2 else "copper",
                    thickness_nm=35000,
                    z_bottom_nm=(3 - i) * MM,
                )
                for i, name in enumerate(("Top", "Core", "Bottom"), 1)
            ]
        },
        outline=dict(outer_ring=rect(0, 0, 10 * MM, 8 * MM), **outline),
        nets=[dict(net_id=1, name="VCC", is_power=True), dict(net_id=2, name="GND", is_ground=True)],
        voltage_domains=dict(
            domains=[
                dict(
                    domain_id=1,
                    name="DC",
                    net_ids=[1, 2],
                    min_voltage_mv=0,
                    max_voltage_mv=3300,
                    nominal_voltage_mv=3300,
                )
            ]
        ),
        copper=list(copper),
        drills=list(drills),
        components=[
            dict(
                component_id=1,
                refdes="U1",
                part_id="EPAD",
                side="top",
                center=p(2 * MM, 4 * MM),
                pads=list(pads),
            )
        ]
        if pads
        else [],
        contract={
            "terminals": [
                dict(
                    terminal_group_id=i,
                    name=f"Port {i}",
                    component_id=1,
                    logical_pin_group_id=i,
                    net_id=2 if role == "return" else 1,
                    role=role,
                )
                for i, role in enumerate(terms, 1)
            ]
        },
    )


def compile_fixture(*args, **kwargs):
    return compile_board_bytes(dumps_canonical_board_ir(fixture(*args, **kwargs)))[1]


def example():
    return fixture(
        [
            track(1, (MM, 4 * MM), (5 * MM, 4 * MM)),
            track(2, (5 * MM, 4 * MM), (9 * MM, 4 * MM), layer=3),
            track(3, (MM, 2 * MM), (9 * MM, 2 * MM), net=2),
        ],
        [drill()],
        [
            pad(1, MM, 4 * MM),
            pad(2, 2 * MM, 4 * MM),
            pad(3, 9 * MM, 4 * MM, 2, layer_ids=[3], shape="oval"),
            pad(4, MM, 2 * MM, 3, 2, shape="circle", width_nm=600_000),
        ],
        ["source", "load", "return"],
        milled_slots=[dict(slot_id=1, width_nm=MM, polygon=rect(4 * MM, 6 * MM, 6 * MM, 7 * MM))],
    )


def test_int64_booleans_canonical_holes_and_island():
    x = 2**53 + 49
    a = IntPolygonNm(exterior=rect(x, 0, x + 1000, 1000)[::-1])
    b = IntPolygonNm(exterior=rect(x + 100, 100, x + 900, 900))
    c = IntPolygonNm(exterior=rect(x + 200, 200, x + 300, 300))
    (ring,) = clip.clipper2_difference([a], [b])
    assert ring.exterior == a.exterior[::-1]
    assert ring.holes == [[b.exterior[0], *b.exterior[:0:-1]]]
    assert clip.polygon_area_nm2(ring) == 360000
    assert clip.clipper2_union([c, ring]) == clip.clipper2_union([ring, c]) == [ring, c]
    assert clip.clipper2_intersection([a], [b]) == [b]
    assert clip.clipper2_intersection([ring], [c]) == []
    assert clip.polygon_area_nm2(IntPolygonNm(exterior=[p(0, 0), p(1, 0), p(0, 1)])) == Fraction(1, 2)


def test_missing_native_is_outage(monkeypatch):
    monkeypatch.setenv("CLIPPER2_LIB_PATH", "/missing/libclipper2_nm.so")
    with pytest.raises(InfraViolation, match="IV-OUTAGE"):
        clip.clipper2_union([])


@pytest.mark.parametrize("gap", [-8, 0, 1])
def test_pth_closed_set_before_cut(gap):
    x = 5 * MM + 150000 + gap
    board = fixture(
        [
            fill(1, 2, rect(x, 3990000, x + MM, 4010000)),
            fill(2, 2, rect(4999999, 3999900, 5000001, 4000100), 3),
        ],
        [drill(kind="pth_pad", pad_diameter_nm=0)],
    )
    # The drill removes the layer-3 copper entirely, losing its pre-drill short.
    _, canonical = compile_board_bytes(dumps_canonical_board_ir(board), require_dc_witness=False)
    assert canonical.solver_views.dc_view.witness.shorts_delta == -1
    assert canonical.solver_views.dc_view.witness.passed is False
    fab = canonical.exact_fab_view
    assert [h.layer_id for h in fab.pre_drill_pth_shorts] == ([3, 1] if gap <= 0 else [3])
    assert not fab.post_drill_copper[-1].polygons
    assert all(h.min_distance_nm == 0 and h.drill_outer_radius_nm == 150000 for h in fab.pre_drill_pth_shorts)
    assert canonical.topology.cross_net_shorts == canonical.topology.cw_h1_witness.cross_net_short_pairs


def perforated_plane():
    # 18,000 exterior vertices plus 500 rectangular anti-pads on a 220 µm grid.
    outer = disc(p(5 * MM, 4 * MM), 3_800_000, 18_000).exterior
    holes, drills = [], []
    for i in range(500):
        x = 5 * MM + (i % 25 - 12) * 220_000
        y = 4 * MM + (i // 25 - 10) * 220_000
        holes.append(rect(x - 90_000, y - 90_000, x + 90_000, y + 90_000)[::-1])
        drills.append(drill(drill_id=i + 1, center=p(x, y), drill_diameter_nm=100_000, pad_diameter_nm=0))
    plane = IntPolygonNm(exterior=outer, holes=holes)
    return fixture(drills=drills), _region(1, (1, 2), [plane])


def test_pth_large_plane_nm_boundary():
    board, region = perforated_plane()
    # Move toward the right wall so its distance is r-1, r, r+1 nm, respectively.
    for i, gap in enumerate((-1, 0, 1)):
        d = board.drills[i]
        center = p(d.center.x_nm + 40_000 - gap, d.center.y_nm)
        board.drills[i] = d.model_copy(update={"center": center})
    hits = pth_contacts(board, [region])
    assert [(h.drill_id, h.layer_id, h.contacted_net_id) for h in hits] == [(1, 1, 2), (2, 1, 2)]


def test_pth_corner_just_beyond_radius_rounds_to_tangency():
    # sqrt(r**2 + 1) rounds to r in binary64. Only the first drill touches.
    r = 100 * MM
    copper = IntPolygonNm(exterior=rect(r, 1, r + MM, MM))
    board = fixture(
        drills=[
            drill(drill_id=i, center=p(0, y), drill_diameter_nm=2 * r, pad_diameter_nm=0)
            for i, y in enumerate((1, 0), 1)
        ]
    )
    hits = pth_contacts(board, [_region(1, (1, 2), [copper])])
    assert [h.drill_id for h in hits] == [1]


def test_pth_tiny_drill_near_long_edge_false_vertex_clamp():
    # GEOS 3.13.1 clamps the projection to B (sqrt(10) nm), but AB is only 0.9184 nm away.
    copper = IntPolygonNm(
        exterior=[
            p(-4494592428115814, 3184525836263403),
            p(4494592428115813, -3184525836263403),
            p(4494592429115813, -3184525835263403),
        ]
    )
    center = p(4494592428115810, -3184525836263402)
    board = fixture(drills=[drill(center=center, drill_diameter_nm=2, pad_diameter_nm=0)])
    hits = pth_contacts(board, [_region(1, (1, 2), [copper])])
    assert [(h.drill_id, h.layer_id, h.contacted_net_id) for h in hits] == [(1, 1, 2)]


@pytest.mark.parametrize("diameter", (1, 2, 3, 4))
def test_pth_tiny_drill_in_copper_hole_and_at_wall(diameter):
    copper = IntPolygonNm(exterior=rect(0, 0, 100, 100), holes=[rect(30, 30, 70, 70)[::-1]])
    # Deep in copper, deep in the hole, then at most one radius from the left hole wall.
    board = fixture(
        drills=[
            drill(drill_id=i, center=p(x, 50), drill_diameter_nm=diameter, pad_diameter_nm=0)
            for i, x in enumerate((15, 50, 30 + diameter // 2), 1)
        ]
    )
    hits = pth_contacts(board, [_region(1, (1, 2), [copper])])
    assert [h.drill_id for h in hits] == [1, 3]


@pytest.mark.parametrize("diameter, contact", [(9007199254642604, False), (9007199254642606, True)])
def test_pth_near_precision_limit(diameter, contact):
    # The first edge is 4503599627321302.03583... nm away. GEOS can round down by over 2 nm.
    copper = IntPolygonNm(
        exterior=[
            p(4500295658587492, -263325927006180),
            p(4256282100289310, -2633286170004761),
            p(4503599627370486, -4503599627370486),
        ]
    )
    board = fixture(drills=[drill(center=p(11, -107), drill_diameter_nm=diameter, pad_diameter_nm=0)])
    hits = pth_contacts(board, [_region(1, (1, 2), [copper])])
    assert [(h.drill_id, h.layer_id, h.contacted_net_id) for h in hits] == ([(1, 1, 2)] if contact else [])


def test_pth_perforated_plane_performance():
    board, region = perforated_plane()
    assert geometry(region.polygons[0]).is_valid
    start = perf_counter()
    hits = pth_contacts(board, [region])
    elapsed = perf_counter() - start
    print(f"20,000 vertices, 500 cross-net anti-pads: pth_contacts {elapsed:.6f}s")
    assert hits == []
    assert elapsed < 0.5


@pytest.mark.parametrize("sides", [8, 9, 12, 16])
def test_union_before_bore_and_inward_plating(sides):
    raw = dumps_canonical_board_ir(example())
    _, canonical = compile_board_bytes(raw, via_polygon_sides=sides)
    fab = canonical.exact_fab_view
    for reg in fab.post_drill_copper:
        if reg.net_id == 1:
            (poly,) = reg.polygons
            assert len(poly.holes) == 1
            assert geometry(poly).covers(Point(5 * MM + 200000, 4 * MM))
            assert not geometry(poly).covers(Point(5 * MM, 4 * MM))
    dc = canonical.solver_views.dc_view
    (via,) = dc.via_barrels
    assert via.outer_disc_polygon.exterior == via.barrel_ring_polygon.exterior
    for ring, radius in [
        (via.outer_disc_polygon.exterior, 150000),
        (via.barrel_ring_polygon.holes[0], 125000),
    ]:
        assert len(ring) == sides
        assert all(abs(hypot(pt.x_nm - 5 * MM, pt.y_nm - 4 * MM) - radius) < 1 for pt in ring)
    assert dc.witness.shorts_delta == dc.witness.opens_delta == 0
    assert dc.witness.max_area_delta_pct > 0 and dc.witness.max_width_delta_nm > 0
    assert dc.witness.passed
    topo = canonical.topology
    assert topo.component_attachments[0].attached
    assert [r.pad_id for r in topo.resolved_terminals] == [1, 2, 3, 4]
    assert len({r.topology_component_id for r in topo.resolved_terminals[:3]}) == 1
    assert next(c for c in topo.components if c.drill_ids).terminal_group_ids == [1, 2]


@pytest.mark.parametrize("overlap", [12000, 8, 0, -1])
def test_sliver_contact_both_reconstructions(overlap):
    result = compile_fixture(
        [fill(1, 1, rect(MM, MM, 4 * MM, 2 * MM)), fill(2, 2, rect(4 * MM - overlap, MM, 5 * MM, 3 * MM))]
    )
    topo = result.topology
    cw = topo.cw_h1_witness
    assert cw.independent_graph_matches
    assert cw.cross_net_short_pairs == topo.cross_net_shorts
    assert len(topo.cross_net_shorts) == int(overlap >= 0)
    assert cw.betti_0_components == (1 if overlap >= 0 else 2)


@pytest.mark.parametrize("variant", range(7), ids=[f"M{i}" for i in range(7)])
def test_collinear_split_and_off_center_landings(variant):
    pads = [pad(1, MM, 4 * MM), pad(2, 9 * MM, 4 * MM, 2)]
    y = 4 * MM + [0, 0, 0, 0, 275000, -275000, 325000][variant]
    path = [(i * MM, y) for i in ([1, 9] if variant in (0, 4) else [1, 2, 5, 7, 9])]
    if variant in (2, 5):
        path.reverse()
    tracks = [track(i, a, b) for i, (a, b) in enumerate(zip(path, path[1:]), 1)]
    if variant in (3, 6):
        tracks.reverse()
    topo = compile_fixture(tracks, pads=pads, terms=["source", "load"]).topology
    assert len(topo.components) == 1 and topo.components[0].pad_ids == [1, 2]
    assert topo.cw_h1_witness.betti_1_loops == 0 and topo.component_attachments[0].attached


def test_cut_decap_and_severed_via():
    case = example()
    case.drills.clear()
    case.copper.pop()
    topo = compile_board_bytes(dumps_canonical_board_ir(case))[1].topology
    assert not topo.component_attachments[0].attached
    assert topo.component_attachments[0].attached_pad_count == 3
    assert (
        topo.resolved_terminals[0].topology_component_id != topo.resolved_terminals[2].topology_component_id
    )


def test_closed_trace_vs_cut_h1():
    path = [(MM, MM), (4 * MM, MM), (4 * MM, 4 * MM), (MM, 4 * MM), (MM, MM)]
    tracks = [track(i, a, b) for i, (a, b) in enumerate(zip(path, path[1:]), 1)]
    for copper, loops in [(tracks, 1), (tracks[:-1], 0)]:
        cw = compile_fixture(copper).topology.cw_h1_witness
        assert cw.betti_0_components == 1 and cw.betti_1_loops == loops
        assert cw.euler_characteristic == cw.num_vertices - cw.num_edges + cw.num_faces == 1 - loops


def test_arc_rotation_slot_and_cutouts():
    case = fixture(
        [
            track(1, (MM, 3 * MM), (5 * MM, 3 * MM), mid=(3 * MM, 5 * MM)),
            fill(2, 2, rect(-MM, 0, 11 * MM, 8 * MM), 3),
        ],
        cutouts=[rect(MM, MM, 2 * MM, 2 * MM)],
        milled_slots=[dict(slot_id=1, width_nm=MM, polygon=rect(6 * MM, 0, 7 * MM, MM))],
    )
    fab = compile_board_bytes(dumps_canonical_board_ir(case))[1].exact_fab_view
    assert fab.preserved_arcs[0].mid == p(3 * MM, 5 * MM)
    assert 0 < fab.max_arc_chord_margin_nm <= 100
    assert geometry(fab.post_drill_copper[0].polygons[0]).contains(Point(3 * MM, 5 * MM))
    assert fab.post_drill_copper[1].total_area_nm2 == 78 * MM**2
    for shape in ("rect", "roundrect", "oval"):
        assert geometry(pad_polygon(pad(1, 0, 0, shape=shape, rotation_mdeg=90000))).bounds == (
            -300000,
            -350000,
            300000,
            350000,
        )


@pytest.mark.parametrize("radius", [None, 0, 1, 75_123, 300_000])
def test_roundrect_exact_corner_tangent(radius):
    spec = pad(1, 2 * MM, 3 * MM, shape="roundrect", corner_radius_nm=radius)
    expected = 150_000 if radius is None else radius
    shape = geometry(pad_polygon(spec))
    assert shape.bounds == (1_650_000, 2_700_000, 2_350_000, 3_300_000)
    assert (2_350_000 - expected, 3_300_000) in shape.exterior.coords
    assert (2_350_000, 3_300_000 - expected) in shape.exterior.coords
    # At 1 nm the diagonal sample snaps back to the corner.
    assert shape.covers(Point(2_350_000, 3_300_000)) == (expected <= 1)


def test_roundrect_rejects_oversize_radius():
    spec = pad(1, MM, MM, shape="roundrect", corner_radius_nm=300_001)
    with pytest.raises(CandidateViolation, match="CV-SCHEMA.*corner_radius_nm"):
        compile_fixture(pads=[spec])


def test_decode_strict_limits():
    raw = dumps_canonical_board_ir(example())
    start = perf_counter()
    board = decode_board_ir(raw, require_canonical_bytes=True)
    elapsed = perf_counter() - start
    print(f"BoardIR {len(raw)} bytes {sha256(raw).hexdigest()} decode {elapsed * 1000:.6f} ms")
    assert elapsed < 0.2
    assert board == example()
    missing = json.loads(raw)
    missing["voltage_domains"]["domains"] = []
    for bad in (
        raw.replace(b"1000000", b"1000000.0", 1),
        raw[:-1] + b',"board_id":"x"}',
        raw[:-1] + b',"extra":0}',
    ):
        with pytest.raises(CandidateViolation, match="CV-SCHEMA"):
            decode_board_ir(bad)
    with pytest.raises(AssumptionViolation, match="H-08"):
        decode_board_ir(json.dumps(missing))
    for decode in (decode_board_ir, compile_board_bytes):
        with pytest.raises(AssumptionViolation, match="H-04"):
            decode(raw + b" ", require_canonical_bytes=True)
        for cap in ("max_bytes", "max_vias", "max_primitives"):
            with pytest.raises(CandidateViolation, match="CV-COMPLEXITY"):
                decode(raw, **{cap: 0})


def test_compile_hashes_current_canonical_board():
    raw = dumps_canonical_board_ir(example())
    board, canonical = compile_board_bytes(raw + b" ")
    assert canonical.board_ir_sha256 == sha256(raw).hexdigest()
    board.copper.reverse()
    updated = compile_board(board)
    assert updated.board_ir_sha256 == sha256(dumps_canonical_board_ir(board)).hexdigest()
    assert updated.board_ir_sha256 != canonical.board_ir_sha256


def test_png_html(tmp_path):
    raw = dumps_canonical_board_ir(example())

    def render():
        _, canonical = compile_board_bytes(raw, render_out_dir=str(tmp_path))
        png, html = map(Path, canonical.render_artifacts)
        assert png.name == "B2-control_board.png" and html.name == "B2-control_board.html"
        with Image.open(png) as image:
            assert image.width >= 1400 and image.format == "PNG"
            assert image.getpixel((675, 595)) == (9, 19, 30)
            assert image.getpixel((692, 595)) != (9, 19, 30)
        page = html.read_text()
        assert page.count('type="checkbox"') == 2
        assert all(x in page for x in ("<svg", "SOURCE", "RETURN", "LOAD", " mm", "onchange", "layer-3"))
        return png.read_bytes(), html.read_bytes()

    assert render() == render()


def test_complex_disagreement_fails(monkeypatch):
    monkeypatch.setattr(topology, "_adjacency", lambda *args: ([], [], set()))
    with pytest.raises(AssumptionViolation, match="H-05"):
        compile_fixture([fill(1, 1, rect(0, 0, MM, MM))])


@pytest.mark.parametrize("change", [{"shorts_delta": 1}, {"passed": False}])
def test_dc_witness_checks_both_fields_independently(monkeypatch, change):
    reconstruct = topology.reconstruct

    def altered_witness(*args, **kwargs):
        graph, dc = reconstruct(*args, **kwargs)
        witness = dc.witness.model_copy(update=change)
        return graph, dc.model_copy(update={"witness": witness})

    monkeypatch.setattr(topology, "reconstruct", altered_witness)
    with pytest.raises(AssumptionViolation, match="H-05.*Canonical geometry failed its topology witness"):
        compile_board(example())


def test_signed_short_loss(monkeypatch):
    board = fixture([fill(1, 2, rect(5150000, 3990000, 6 * MM, 4010000))], [drill(pad_diameter_nm=0)])
    fab = lower_board(board)
    actual = topology.solver_barrels

    def smaller(board, sides):
        (item,) = actual(board, sides)
        return [
            item.model_copy(
                update={
                    "barrel_ring_polygon": IntPolygonNm(exterior=rect(4999000, 3999000, 5001000, 4001000))
                }
            )
        ]

    monkeypatch.setattr(topology, "solver_barrels", smaller)
    with pytest.raises(AssumptionViolation, match="H-05") as exc:
        topology.reconstruct(board, fab, 12)
    assert exc.value.context["shorts_delta"] == -1


@pytest.mark.parametrize(("net", "ds", "do"), [(1, 0, 1), (2, -1, 0)])
def test_real_flat_facet_misses_landing(net, ds, do):
    # A small overlap around 15 degrees falls between the 0 and 30 degree
    # vertices. There is no annular land to supply an alternate route.
    copper = fill(1, net, rect(5144000, 4040000, 6 * MM, 4200000))
    with pytest.raises(AssumptionViolation, match="H-05") as caught:
        compile_fixture([copper], [drill(pad_diameter_nm=0)])
    assert caught.value.context["shorts_delta"] == ds
    assert caught.value.context["opens_delta"] == do


@pytest.mark.parametrize("plated", [True, False])
def test_slot_wall_contact(plated):
    slot = drill(
        kind="slot_pth" if plated else "slot_npth", slot_outline=rect(4500000, 3850000, 5500000, 4150000)
    )
    board = fixture([fill(1, 2, rect(4500000, 3900000, 4600000, 4 * MM))], [slot])
    _, result = compile_board_bytes(dumps_canonical_board_ir(board), require_dc_witness=not plated)
    witness = result.solver_views.dc_view.witness
    assert witness.shorts_delta == (-1 if plated else 0)
    assert witness.passed == (not plated)
    hits = result.exact_fab_view.pre_drill_pth_shorts
    vias = result.solver_views.dc_view.via_barrels
    assert len(vias) == len(hits) == int(plated)
    if plated:
        assert len(vias[0].outer_disc_polygon.exterior) == 12
        assert geometry(vias[0].barrel_ring_polygon).bounds == (4500000, 3850000, 5500000, 4150000)
        assert geometry(vias[0].barrel_ring_polygon).interiors[0].bounds == (
            4525000,
            3875000,
            5475000,
            4125000,
        )


def test_plating_reaches_center():
    result = compile_fixture(drills=[drill(plating_thickness_nm=160000)])
    (via,) = result.solver_views.dc_view.via_barrels
    assert via.barrel_ring_polygon == via.outer_disc_polygon
    assert result.topology.cw_h1_witness.betti_1_loops == 0


@pytest.mark.parametrize("sides", [7, 17])
def test_facet_bounds(sides):
    with pytest.raises(CandidateViolation, match="CV-SCHEMA"):
        compile_board_bytes(dumps_canonical_board_ir(example()), via_polygon_sides=sides)


def test_gap_changes_without_contact():
    result = compile_fixture(
        [fill(1, 2, rect(5150000, 4040000, 6 * MM, 4200000))], [drill(pad_diameter_nm=0)]
    )
    witness = result.solver_views.dc_view.witness
    assert 4000 < witness.max_inter_conductor_gap_delta_nm < 6000
    assert witness.shorts_delta == witness.opens_delta == 0


def test_interior_island_and_point_contact():
    plane = fill(1, 1, rect(MM, MM, 4 * MM, 4 * MM), holes=[rect(2 * MM, 2 * MM, 3 * MM, 3 * MM)])
    island = fill(2, 2, rect(2100000, 2100000, 2900000, 2900000))
    touch = fill(3, 2, rect(4 * MM, 4 * MM, 5 * MM, 5 * MM))
    topo = compile_fixture([plane, island, touch]).topology
    assert len(topo.cross_net_shorts) == 1
    assert (topo.cw_h1_witness.betti_0_components, topo.cw_h1_witness.betti_1_loops) == (2, 1)


def test_tht_route_on_other_layer():
    term = pad(1, 5 * MM, 4 * MM, drill_id=1)
    plated = drill(kind="pth_pad", component_id=1, pad_id=1)
    route = track(1, (5 * MM, 4 * MM), (8 * MM, 4 * MM), 3)
    for copper, attached in [([], False), ([route], True)]:
        topo = compile_fixture(copper, [plated], [term], ["load"]).topology
        assert topo.component_attachments[0].attached is attached
        assert topo.components[0].drill_ids == topo.components[0].terminal_group_ids == [1]


def test_bad_paths_do_not_get_repaired():
    with pytest.raises(CandidateViolation, match="CV-SCHEMA"):
        compile_fixture([fill(1, 1, [p(0, 0), p(1, 1), p(0, 1), p(1, 0)])])
    with pytest.raises(CandidateViolation, match="CV-SCHEMA"):
        compile_fixture([track(1, (0, 0), (MM, 0), mid=(10000, 0))])


def test_empty_board_and_nc():
    empty = compile_fixture()
    assert empty.topology.cw_h1_witness.betti_0_components == 0
    topo = compile_fixture(pads=[pad(1, MM, MM, net=0, is_nc=True)]).topology
    assert topo.component_attachments[0].total_pad_count == 0


def test_decode_duplicate_ids():
    payload = json.loads(dumps_canonical_board_ir(example()))
    payload["drills"] *= 2
    with pytest.raises(CandidateViolation, match="CV-SCHEMA"):
        decode_board_ir(json.dumps(payload))


def test_pad_reference_is_not_a_route():
    ref = CopperPrimitive(primitive_id=1, layer_id=1, net_id=1, kind="pad", pad_id=1, component_id=1)
    result = compile_fixture([ref], pads=[pad(1, MM, MM)])
    assert not result.topology.component_attachments[0].attached
    assert result.exact_fab_view.pre_drill_copper[0].total_area_nm2 == 700000 * 600000
    with pytest.raises(CandidateViolation, match="CV-SCHEMA"):
        compile_fixture([ref])


def test_copper_order_winding_and_duplicate_noop():
    pts = rect(MM, MM, 3 * MM, 3 * MM)
    left = fill(1, 1, pts).model_copy(update={"kind": "pour"})
    right = fill(2, 1, rect(2 * MM, MM, 4 * MM, 3 * MM)).model_copy(update={"kind": "region"})
    dup = fill(3, 1, pts[::-1]).model_copy(update={"kind": "pad"})
    a, b = compile_fixture([left, right]), compile_fixture([dup, right, left])
    assert a.exact_fab_view == b.exact_fab_view
    assert a.topology == b.topology
    assert a.solver_views == b.solver_views


def test_outline_chord_error_against_known_radius():
    arc = dict(start=p(0, 0), mid=p(5 * MM, 5 * MM), end=p(10 * MM, 0))
    result = compile_fixture([fill(1, 1, rect(0, 0, 10 * MM, 8 * MM))], analytic_arcs=[arc])
    fab = result.exact_fab_view
    (poly,) = fab.pre_drill_copper[0].polygons
    assert fab.outline.analytic_arcs == []
    assert fab.preserved_arcs[0].mid in fab.outline.outer_ring
    assert set(fab.outline.outer_ring) == set(poly.exterior)
    boundary = geometry(poly).boundary
    assert 0 <= 5 * MM - boundary.distance(Point(5 * MM, 0)) <= fab.max_arc_chord_margin_nm <= 100
    assert not geometry(poly).covers(Point(5 * MM, MM))


def dense_board(count, source_length=0):
    drills = [
        drill(drill_id=i + 1, center=p((i % 40 + 1) * MM, (i // 40 + 1) * MM), source_id="v" * source_length)
        for i in range(count)
    ]
    board = fixture(drills=drills)
    edge = rect(0, 0, 42 * MM, (count // 40 + 2) * MM)
    board.outline.outer_ring[:] = edge
    board.copper.extend([fill(1, 1, edge, 1), fill(2, 1, edge, 3)])
    return dumps_canonical_board_ir(board)


@pytest.mark.parametrize("isolated", [False, True], ids=["planes", "alternating_nets"])
def test_dense_1000_vias(isolated):
    data = dense_board(1000)
    if isolated:
        payload = json.loads(data)
        payload["copper"] = []
        for item in payload["drills"]:
            item["net_id"] = item["drill_id"] % 2 + 1
        data = dumps_canonical_board_ir(BoardIR.model_validate(payload))
    start = perf_counter()
    _, result = compile_board_bytes(data)
    elapsed = perf_counter() - start
    print(f"1000 via compile {elapsed:.6f}s {len(data)} bytes {sha256(data).hexdigest()}")
    assert len(result.solver_views.dc_view.via_barrels) == 1000
    assert len(result.topology.components) == (1000 if isolated else 1)
    assert sorted(i for c in result.topology.components for i in c.drill_ids) == list(range(1, 1001))
    assert elapsed < 8


def test_decode_large_2000():
    data = dense_board(2000, 1250)
    start = perf_counter()
    board = decode_board_ir(data, require_canonical_bytes=True)
    elapsed = perf_counter() - start
    print(f"2000 via decode {elapsed * 1000:.6f}ms {len(data)} bytes {sha256(data).hexdigest()}")
    assert len(board.drills) == 2000 and len(data) >= 3000000
    assert elapsed < 0.2


@pytest.mark.parametrize("sides", [8, 12, 16])
def test_conformal_walls(sides):
    raw = dumps_canonical_board_ir(example())
    _, canonical = compile_board_bytes(raw, via_polygon_sides=sides)
    dc = canonical.solver_views.dc_view
    (barrel,) = dc.via_barrels
    wall = barrel.barrel_ring_polygon.exterior
    assert len(wall) == sides
    for region in dc.copper_sheets:
        if region.net_id == 1:
            (sheet,) = region.polygons
            assert sheet.holes == [wall[:1] + wall[:0:-1]]
            assert geometry(sheet).touches(geometry(barrel.barrel_ring_polygon))
    for region in canonical.exact_fab_view.post_drill_copper:
        if region.net_id == 1:
            assert 32 <= len(region.polygons[0].holes[0]) <= 48


def test_npth_cut_and_bisected_terminal():
    slot = drill(kind="npth", net_id=0, drill_diameter_nm=650000, pad_diameter_nm=0)
    pad1 = pad(1, 5 * MM, 4 * MM, width_nm=MM, height_nm=400000)
    c = compile_fixture(drills=[slot], pads=[pad1], terms=["load"])
    assert c.topology.resolved_terminals[0].topology_component_id is None
    assert len(c.topology.components) == 2
    assert not c.solver_views.dc_view.via_barrels
    full = compile_fixture([fill(1, 1, rect(MM, MM, 9 * MM, 7 * MM))], [slot])
    assert len(full.solver_views.dc_view.copper_sheets[0].polygons[0].holes[0]) == 12


@pytest.mark.parametrize("forward", [True, False])
def test_four_layer_tht_antipad(forward):
    d = drill(kind="pth_pad", pad_id=1 if forward else None, pad_diameter_nm=900000)
    land = pad(1, 5 * MM, 4 * MM, drill_id=None if forward else 1, layer_ids=[1, 3])
    plane = fill(1, 2, rect(MM, MM, 9 * MM, 7 * MM), 2, holes=[rect(4800000, 3800000, 5200000, 4200000)])
    b = fixture([plane], [d], [land])
    middle = b.stackup.layers[1].model_copy(update={"kind": "copper"})
    b.stackup.layers[1] = middle
    b.stackup.layers.append(middle.model_copy(update={"layer_id": 4, "z_bottom_nm": 500000}))
    _, canonical = compile_board_bytes(dumps_canonical_board_ir(b))
    assert not canonical.topology.cross_net_shorts
    assert {(r.layer_id, r.net_id) for r in canonical.exact_fab_view.pre_drill_copper} == {
        (1, 1),
        (2, 2),
        (3, 1),
    }


def test_integer_vertices_with_subnanometre_gap():
    a = fill(1, 1, [p(100, 100), p(600, 200), p(100, 600)])
    b = fill(2, 2, [p(101, 100), p(601, 200), p(601, 20)])
    c = compile_fixture([a, b])
    regions = c.exact_fab_view.post_drill_copper
    left, right = [geometry(r.polygons[0]) for r in regions]
    assert 0.19 < left.distance(right) < 0.20
    assert c.topology.cw_h1_witness.betti_0_components == 2
    assert not c.topology.cross_net_shorts


def test_via_in_pad_smd():
    pads = [pad(1, 5 * MM, 4 * MM), pad(2, 7 * MM, 4 * MM, 2, 2)]
    drills = [drill(), drill(drill_id=2, center=p(7 * MM, 4 * MM), net_id=2)]
    routes = [track(1, (MM, 4 * MM), (5 * MM, 4 * MM), 3), track(2, (7 * MM, 4 * MM), (9 * MM, 4 * MM), 3, 2)]
    c = compile_fixture(routes, drills, pads)
    (flag,) = c.topology.component_attachments
    assert flag.attached and flag.attached_pad_count == 2
    assert not compile_fixture(routes, drills[:1], pads).topology.component_attachments[0].attached


def test_distinct_pad_contact():
    c = compile_fixture(pads=[pad(1, MM, MM), pad(2, 1600000, MM)])
    assert c.topology.component_attachments[0].attached


@pytest.mark.parametrize("mutation", ["pre", "post", "hole", "contact"])
def test_raw_reconstruction_rejects_corruption(mutation):
    b = fixture([fill(1, 2, rect(4900000, 3900000, 5500000, 4100000))], [drill()])
    fab = lower_board(b)
    if mutation == "pre":
        fab.pre_drill_copper.pop()
    if mutation == "post":
        fab.post_drill_copper.pop()
    if mutation == "hole":
        fab.post_drill_copper[0] = fab.pre_drill_copper[0]
    if mutation == "contact":
        fab.pre_drill_pth_shorts.clear()
    with pytest.raises(AssumptionViolation, match="H-05"):
        topology.reconstruct(b, fab, 12)


def test_pre_drill_dedup_and_sagitta_bridge():
    # Both corners lie inside the analytic disc but outside its 48-gon.
    a = fill(1, 2, rect(5149650, 4009800, 6 * MM, 4010200))
    b = fill(2, 2, rect(5149650, 3989800, 6 * MM, 3990200))
    board = fixture([a, b], [drill(kind="pth_pad", pad_diameter_nm=0)])
    raw = dumps_canonical_board_ir(board)
    with pytest.raises(AssumptionViolation, match="Canonical geometry failed its topology witness") as exc:
        compile_board_bytes(raw)
    assert exc.value.hypothesis_id == HypothesisId.H05
    with pytest.raises(AssumptionViolation, match="H-05"):
        compile_board(board)
    _, c = compile_board_bytes(raw, require_dc_witness=False)
    assert compile_board(board, require_dc_witness=False) == c
    assert len(c.exact_fab_view.pre_drill_pth_shorts) == 1
    assert c.topology.cw_h1_witness.betti_0_components == 1
    assert c.topology.components[0].net_ids_present == [1, 2]
    assert c.solver_views.dc_view.witness.shorts_delta == -1
    assert c.solver_views.dc_view.witness.passed is False


def test_pinch_hole():
    poly = fill(
        1,
        1,
        rect(MM, MM, 5 * MM, 5 * MM),
        holes=[[p(3 * MM, MM), p(4 * MM, 2 * MM), p(3 * MM, 3 * MM), p(2 * MM, 2 * MM)]],
    )
    cw = compile_fixture([poly]).topology.cw_h1_witness
    assert (cw.euler_characteristic, cw.betti_1_loops) == (0, 1)


def test_outside_board_candidate():
    with pytest.raises(CandidateViolation, match="CV-DFM"):
        compile_fixture([fill(1, 1, rect(-MM, -MM, -10, -10))])


def test_board_space_pad_polygon():
    shape = rect(MM, MM, 2 * MM, 3 * MM)
    spec = pad(1, 1500000, 2 * MM, shape="polygon", polygon=shape, rotation_mdeg=90000)
    assert pad_polygon(spec).exterior == shape


def test_keepout_shield_layer_order(tmp_path):
    payload = json.loads(dumps_canonical_board_ir(example()))
    payload["components"][0].update(
        is_shield=True, body_outline=[pt.model_dump() for pt in rect(MM, MM, 2 * MM, 2 * MM)]
    )
    payload["keepouts"] = [
        dict(
            keepout_id=1,
            name="shield clearance",
            layer_ids=[1],
            kind="rf_keepout",
            polygon=[pt.model_dump() for pt in rect(0, 0, 3 * MM, 3 * MM)],
        )
    ]
    _, c = compile_board_bytes(json.dumps(payload), render_out_dir=str(tmp_path))
    html = Path(c.render_artifacts[1]).read_text()
    assert 'class="keepout"' in html and 'class="shield"' in html
    assert html.index('id="layer-3"') < html.index('id="layer-1"')


def test_native_linux_local_probe():
    assert any(str(path).endswith(".local/native/libclipper2_nm.so") for path in clip._locations())


def test_one_dump_one_stroke_pass(monkeypatch):
    from geometry_compiler import lowerer
    from schemas import board_ir

    data = dumps_canonical_board_ir(example())
    counts = []
    dumps = board_ir.dumps_canonical_board_ir
    stroke = lowerer.primitive_polygons

    def count_dump(b):
        counts.append("dump")
        return dumps(b)

    def count_stroke(p):
        counts.append(p.primitive_id)
        return stroke(p)

    monkeypatch.setattr(board_ir, "dumps_canonical_board_ir", count_dump)
    monkeypatch.setattr(lowerer, "primitive_polygons", count_stroke)
    monkeypatch.setattr(topology, "primitive_polygons", count_stroke)
    compile_board_bytes(data)
    assert counts == ["dump", 1, 2, 3]


def test_reject_sub_grid_drill_diameter():
    b = fixture([fill(1, 2, rect(MM, MM, 6 * MM, 5 * MM))], [drill(drill_diameter_nm=1, pad_diameter_nm=0)])
    with pytest.raises(CandidateViolation, match="CV-SCHEMA"):
        lower_board(b)


def test_detect_shifted_hole_same_area():
    b = fixture([fill(1, 1, rect(MM, MM, 9 * MM, 7 * MM))], [drill(kind="npth", net_id=0, pad_diameter_nm=0)])
    fab = lower_board(b)
    poly = fab.post_drill_copper[0].polygons[0]
    poly.holes[0] = [p(v.x_nm + 1000, v.y_nm) for v in poly.holes[0]]
    with pytest.raises(AssumptionViolation, match="H-05"):
        topology.reconstruct(b, fab, 12)


@pytest.mark.parametrize("kind", ["pth_pad", "via"])
def test_unrouted_multilayer_island_is_not_an_attachment(kind):
    """A plated layer transition by itself is not a route."""
    tht = kind == "pth_pad"
    pads = [pad(1, 5 * MM, 4 * MM, layer_ids=[1, 3] if tht else [1], drill_id=1 if tht else None)]
    drills = [drill(kind=kind, pad_id=1 if tht else None)]
    routes = [track(1, (MM, 4 * MM), (5 * MM, 4 * MM), layer=3)]
    if not tht:
        pads.append(pad(2, 7 * MM, 4 * MM, 2, 2))
        drills.append(drill(drill_id=2, center=p(7 * MM, 4 * MM), net_id=2))
        routes.append(track(2, (7 * MM, 4 * MM), (9 * MM, 4 * MM), layer=3, net=2))
    for copper, expected in [(routes, True), ([], False)]:
        board = fixture(copper, drills, pads)
        board.components[0] = board.components[0].model_copy(
            update={"is_tht": tht, "refdes": "J1" if tht else "C1"}
        )
        _, canonical = compile_board_bytes(dumps_canonical_board_ir(board))
        (flag,) = canonical.topology.component_attachments
        assert flag.attached is expected
        assert flag.attached_pad_count == (len(pads) if expected else 0)
        assert all(c.layer_ids_present == [1, 3] for c in canonical.topology.components)


@pytest.mark.parametrize("diameter", [300_000, 301_000])
@pytest.mark.parametrize("kind", ["via", "pth_pad"])
def test_concentric_zero_and_narrow_lands(kind, diameter):
    tht = kind == "pth_pad"
    hole = drill(kind=kind, pad_diameter_nm=diameter, pad_id=1 if tht else None)
    pads = (
        [
            pad(
                1,
                5 * MM,
                4 * MM,
                shape="circle",
                width_nm=diameter,
                height_nm=diameter,
                drill_id=1,
                layer_ids=[1, 3],
            )
        ]
        if tht
        else []
    )
    result = compile_fixture(drills=[hole], pads=pads, terms=["load"] if tht else [])
    fab = result.exact_fab_view
    assert len(fab.post_drill_copper) == 2
    for before, after in zip(fab.pre_drill_copper, fab.post_drill_copper, strict=True):
        assert len(before.polygons[0].exterior) == 48
        if diameter == hole.drill_diameter_nm:
            assert not after.polygons and after.total_area_nm2 == 0
        else:
            (annulus,) = after.polygons
            assert len(annulus.exterior) == len(annulus.holes[0]) == 48
            assert geometry(annulus).is_valid and after.total_area_nm2 > 0
    (component,) = result.topology.components
    assert component.drill_ids == [1]
    assert result.solver_views.dc_view.witness.passed
    assert all(
        len(reg.polygons) == int(diameter > hole.drill_diameter_nm)
        for reg in result.solver_views.dc_view.copper_sheets
    )
    if tht:
        (terminal,) = result.topology.resolved_terminals
        assert terminal.topology_component_id == component.topology_component_id
        assert component.pad_ids == component.terminal_group_ids == [1]
        assert not result.topology.component_attachments[0].attached


def test_zero_land_terminal_contacts_routed_barrel():
    hole = drill(kind="pth_pad", pad_diameter_nm=300000, pad_id=1)
    land = pad(1, 5 * MM, 4 * MM, shape="circle", width_nm=300000, height_nm=300000, drill_id=1)
    route = track(1, (5 * MM, 4 * MM), (9 * MM, 4 * MM), layer=3)
    c = compile_fixture([route], [hole], [land], ["load"])
    assert not c.exact_fab_view.post_drill_copper[0].polygons
    assert c.topology.component_attachments[0].attached
    assert (
        c.topology.resolved_terminals[0].topology_component_id
        == c.topology.components[0].topology_component_id
    )


@pytest.mark.parametrize("sides", [8, 9, 12, 16])
def test_tangent_drill_splits_trace_without_area_loss(sides):
    route = track(1, (MM, 4 * MM), (9 * MM, 4 * MM)).model_copy(update={"width_nm": 300000})
    hole = drill(pad_diameter_nm=0)
    _, c = compile_board_bytes(dumps_canonical_board_ir(fixture([route], [hole])), via_polygon_sides=sides)
    fab = c.exact_fab_view
    (before,) = fab.pre_drill_copper
    (after,) = fab.post_drill_copper
    direct = clip.clipper2_difference(primitive_polygons(route), [bore(hole)])
    assert direct == after.polygons and len(direct) == 2
    assert sum(map(clip.polygon_area_nm2, direct)) + clip.polygon_area_nm2(
        bore(hole)
    ) == clip.polygon_area_nm2(before.polygons[0])
    if sides == 9:
        # No facet touches the top or bottom edge, so the trace remains one piece.
        assert len(c.solver_views.dc_view.copper_sheets[0].polygons) == 1
    assert all(
        geometry(poly).is_valid
        for reg in [before, after, *c.solver_views.dc_view.copper_sheets]
        for poly in reg.polygons
    )
    assert len(c.topology.components) == 1
    assert c.topology.cw_h1_witness.independent_graph_matches


def test_shifted_hole_in_island_with_overlapping_pour_bounds():
    pour = fill(
        1,
        1,
        [p(MM, MM), p(9 * MM, MM), p(9 * MM, 2 * MM), p(2 * MM, 2 * MM), p(2 * MM, 7 * MM), p(MM, 7 * MM)],
    )
    island = fill(2, 1, rect(4 * MM, 3 * MM, 6 * MM, 5 * MM))
    board = fixture([pour, island], [drill(kind="npth", pad_diameter_nm=0, net_id=0)])
    fab = lower_board(board)
    (region,) = fab.post_drill_copper
    assert len(region.polygons) == 2
    region.polygons.reverse()
    topo, _ = topology.reconstruct(board, fab, 12)
    assert len(topo.components) == 2
    cut = next(poly for poly in region.polygons if poly.holes)
    initial = clip.polygon_area_nm2(cut)
    cut.holes[0] = [p(v.x_nm + 200_000, v.y_nm) for v in cut.holes[0]]
    assert geometry(cut).is_valid and clip.polygon_area_nm2(cut) == initial
    with pytest.raises(AssumptionViolation, match="H-05.*bore location mismatch"):
        topology.reconstruct(board, fab, 12)


def test_sub_32nm_drill_and_wall_share_the_same_edges():
    d = drill(drill_diameter_nm=30, plating_thickness_nm=2, pad_diameter_nm=100)
    assert geometry(bore(d)).equals(geometry(drill_path(d)))
    assert barrel(d).exterior == bore(d).exterior
    c = compile_fixture(drills=[d])
    wall = geometry(barrel(d))
    for sheet in c.exact_fab_view.post_drill_copper:
        (ring,) = sheet.polygons
        assert geometry(ring).touches(wall)
        assert geometry(ring).interiors[0].equals(wall.exterior)
    assert c.topology.cw_h1_witness.num_faces == 4


@pytest.mark.parametrize("board_id", [".", ".."])
def test_dot_ids_rejected_before_rendering(tmp_path, board_id):
    b = example().model_copy(update={"board_id": board_id})
    with pytest.raises(CandidateViolation, match="CV-SCHEMA"):
        compile_board_bytes(dumps_canonical_board_ir(b), render_out_dir=str(tmp_path))
    assert not list(tmp_path.iterdir())


def zero_ring_pad(**kwargs):
    return pad(1, 5 * MM, 4 * MM, shape="circle", width_nm=300_000, height_nm=300_000, **kwargs)


@pytest.mark.parametrize("kind", ["via", "pth_pad"])
@pytest.mark.parametrize("degrees", range(0, 360, 15))
@pytest.mark.parametrize("width", [100_000, 150_000, 200_000, 250_000])
def test_routed_zero_ring_sweep(kind, degrees, width):
    tht = kind == "pth_pad"
    hole = drill(kind=kind, pad_id=1 if tht else None, pad_diameter_nm=300_000)
    pads = [zero_ring_pad(layer_ids=[1, 3], drill_id=1)] if tht else []
    angle = radians(degrees)
    end = (5 * MM + round(3 * MM * cos(angle)), 4 * MM + round(3 * MM * sin(angle)))
    route = track(1, (5 * MM, 4 * MM), end, layer=3).model_copy(update={"width_nm": width})
    c = compile_fixture([route], [hole], pads, ["load"] if tht else [])
    fab = c.exact_fab_view
    top, bottom = fab.pre_drill_copper
    assert top.polygons == [bore(hole)]
    assert bottom.polygons == clip.clipper2_union([*primitive_polygons(route), bore(hole)])
    assert not fab.post_drill_copper[0].polygons
    assert fab.post_drill_copper[1].polygons == clip.clipper2_difference(
        primitive_polygons(route), [bore(hole)]
    )
    assert len(c.topology.components) == 1
    assert c.topology.cw_h1_witness.independent_graph_matches
    assert c.solver_views.dc_view.witness.passed
    if tht:
        assert c.topology.component_attachments[0].attached


def test_zero_ring_at_offset_pour_edge():
    pour = fill(1, 1, rect(5 * MM + 50_000, MM, 9 * MM, 7 * MM)).model_copy(update={"kind": "pour"})
    hole = drill(pad_diameter_nm=300_000)
    c = compile_fixture([pour], [hole])
    fab = c.exact_fab_view
    assert geometry(fab.pre_drill_copper[0].polygons[0]).contains(Point(5 * MM, 4 * MM))
    assert fab.post_drill_copper[0].polygons == clip.clipper2_difference(
        primitive_polygons(pour), [bore(hole)]
    )
    assert len(c.topology.components) == 1
    assert c.solver_views.dc_view.witness.passed


@pytest.mark.parametrize("kind", ["pth_pad", "via"])
@pytest.mark.parametrize("routed", [True, False])
def test_zero_ring_spatial_terminal_without_reverse_link(kind, routed):
    tht = kind == "pth_pad"
    land = zero_ring_pad(layer_ids=[1, 3] if tht else [1])
    hole = drill(
        kind=kind, component_id=1 if tht else None, pad_id=1 if tht else None, pad_diameter_nm=300_000
    )
    routes = [track(1, (5 * MM, 4 * MM), (8 * MM, 4 * MM), layer=3)] if routed else []
    c = compile_fixture(routes, [hole], [land], ["load"])
    assert not c.exact_fab_view.post_drill_copper[0].polygons
    (flag,) = c.topology.component_attachments
    assert flag.attached is routed and flag.attached_pad_count == int(routed)
    (terminal,) = c.topology.resolved_terminals
    (component,) = c.topology.components
    assert terminal.topology_component_id == component.topology_component_id == 1
    assert component.pad_ids == component.terminal_group_ids == [1]


def test_zero_ring_via_with_fully_drilled_stub_is_unattached():
    stub = track(1, (5 * MM, 4 * MM), (5 * MM + 130_000, 4 * MM), layer=3)
    stub = stub.model_copy(update={"width_nm": 10_000})
    c = compile_fixture([stub], [drill(pad_diameter_nm=300_000)], [zero_ring_pad()], ["load"])
    assert all(not reg.polygons for reg in c.exact_fab_view.post_drill_copper)
    assert c.topology.resolved_terminals[0].topology_component_id == 1
    assert not c.topology.component_attachments[0].attached


@pytest.mark.parametrize("sides", [9, 8, 12, 16])
def test_ten_tangent_traces_and_zero_ring_have_no_phantom_crescents(sides):
    routes = []
    holes = []
    for i in range(1, 11):
        y = 650_000 * i
        routes.append(track(i, (MM, y), (6 * MM, y)).model_copy(update={"width_nm": 300_000}))
        holes.append(drill(drill_id=i, center=p(3 * MM, y), pad_diameter_nm=0))
    holes.append(drill(drill_id=11, center=p(8 * MM, 4 * MM), pad_diameter_nm=300_000))
    _, c = compile_board_bytes(dumps_canonical_board_ir(fixture(routes, holes)), via_polygon_sides=sides)
    assert len(c.exact_fab_view.post_drill_copper[0].polygons) == 20
    dc = c.solver_views.dc_view
    assert len(dc.copper_sheets[0].polygons) == (10 if sides == 9 else 20)
    assert all(geometry(poly).bounds[2] < 7 * MM for reg in dc.copper_sheets for poly in reg.polygons)
    assert len(c.topology.components) == 11
    assert dc.witness.shorts_delta == dc.witness.opens_delta == 0


def radial_track(degrees, width=100_000, layer=1):
    angle = radians(degrees)
    end = (5 * MM + round(3 * MM * cos(angle)), 4 * MM + round(3 * MM * sin(angle)))
    return track(1, (5 * MM, 4 * MM), end, layer=layer).model_copy(update={"width_nm": width})


def assert_routed(board, sides=12):
    _, c = compile_board_bytes(dumps_canonical_board_ir(board), via_polygon_sides=sides)
    assert len(c.topology.components) == 1
    assert c.topology.cw_h1_witness.betti_0_components == 1
    assert c.solver_views.dc_view.witness.passed
    assert c.solver_views.dc_view.witness.opens_delta == 0


@pytest.mark.parametrize(
    "kind,diameter", [("bare", 2 * MM), ("zero", 2 * MM), ("inner", MM), ("inner", MM // 2)]
)
@pytest.mark.parametrize("degrees", range(360))
def test_single_facet_landing(kind, diameter, degrees):
    inner = kind == "inner"
    size = diameter + (400_000 if inner else 0)
    pads = (
        []
        if kind == "bare"
        else [
            pad(
                1, 5 * MM, 4 * MM, shape="circle", width_nm=size, height_nm=size, layer_ids=[1, 3], drill_id=1
            )
        ]
    )
    hole = drill(kind="pth_pad", drill_diameter_nm=diameter, pad_diameter_nm=size if pads else 0)
    board = fixture([radial_track(degrees, layer=2 if inner else 1)], [hole], pads)
    if inner:
        middle = board.stackup.layers[1].model_copy(update={"kind": "copper"})
        board.stackup.layers[1] = middle
        board.stackup.layers.append(middle.model_copy(update={"layer_id": 4, "z_bottom_nm": 500_000}))
    assert_routed(board)


def rotated_slot(degrees):
    a = radians(degrees)
    outline = [
        p(5 * MM + round(x * cos(a) - y * sin(a)), 4 * MM + round(x * sin(a) + y * cos(a)))
        for x, y in [(-MM, -300000), (MM, -300000), (MM, 300000), (-MM, 300000)]
    ]
    return drill(kind="slot_pth", slot_outline=outline, drill_diameter_nm=600000, pad_diameter_nm=0)


@pytest.mark.parametrize("degrees", range(180))
def test_rotated_slot_landing(degrees):
    hole = rotated_slot(degrees)
    assert_routed(fixture([radial_track(0)], [hole]))


@pytest.mark.parametrize("sides", range(8, 17))
@pytest.mark.parametrize("diameter", [300_100, 300_500])
def test_thin_annulus_across_barrel_facets(sides, diameter):
    assert_routed(fixture(drills=[drill(pad_diameter_nm=diameter)]), sides)


@pytest.mark.parametrize("degrees", range(0, 360, 5))
@pytest.mark.parametrize("case", ["offset", "rect", "negative", "oval"])
def test_one_pass_drill_difference(case, degrees):
    routes = [radial_track(degrees, 200000)]
    pads = []
    if case == "offset":
        routes.append(
            fill(2, 1, rect(5 * MM + 50_000, MM, 9 * MM, 7 * MM)).model_copy(update={"kind": "pour"})
        )
    if case in ("rect", "oval"):
        w, h = (400000, 200000) if case == "rect" else (300000, 300000)
        land = pad(1, 5 * MM, 4 * MM, shape=case, width_nm=w, height_nm=h, drill_id=1)
        if case == "oval":
            assert pad_polygon(land) == bore(drill())
        pads.append(land)
    hole = drill(kind="pth_pad" if pads else "via", pad_diameter_nm=280000 if case == "negative" else 0)
    assert_routed(fixture(routes, [hole], pads))


def test_actual_clearance_is_not_cut_contact():
    # Same-net copper on the opposite side of this bore really was cut.
    clear = fill(2, 1, rect(5150001, 3950000, 6 * MM, 4050000))
    c = compile_fixture([radial_track(180), clear], [drill(pad_diameter_nm=0)])
    assert len(c.topology.components) == 2
    assert c.solver_views.dc_view.witness.passed


def test_drilled_stub_does_not_attach_annular_pad():
    land = pad(1, 5 * MM, 4 * MM, shape="circle", width_nm=600000, height_nm=600000, drill_id=1)
    # End at the bore vertex, with the entire triangle inside the bore.
    stub = fill(1, 1, [p(4900000, 3990000), p(4900000, 4010000), p(5150000, 4000000)])
    c = compile_fixture([stub], [drill(kind="pth_pad")], [land])
    assert not c.topology.component_attachments[0].attached


def test_board_edge_tangent_is_not_a_route_or_pre_drill_short():
    outside = fill(1, 1, rect(-MM, MM, 0, 7 * MM))
    land = pad(1, 350000, 2 * MM)
    hole = drill(center=p(150000, 5 * MM), net_id=2, pad_diameter_nm=0)
    c = compile_fixture([outside], [hole], [land])
    assert not c.topology.component_attachments[0].attached
    assert not c.exact_fab_view.pre_drill_pth_shorts
    assert not c.topology.cross_net_shorts


@pytest.mark.parametrize("sides", range(8, 17))
def test_capsule_slot_inner_wall_follows_simplified_outer(sides):
    points = []
    for sign in (1, -1):
        for j in range(12):
            angle = radians(-90 + 180 * j / 11)
            points.append(
                p(
                    5 * MM + sign * (700000 + round(300000 * cos(angle))),
                    4 * MM + sign * round(300000 * sin(angle)),
                )
            )
    hole = drill(kind="slot_pth", slot_outline=points, drill_diameter_nm=600000, pad_diameter_nm=0)
    _, c = compile_board_bytes(dumps_canonical_board_ir(fixture(drills=[hole])), via_polygon_sides=sides)
    (wall,) = c.solver_views.dc_view.via_barrels
    ring = geometry(wall.barrel_ring_polygon)
    assert ring.is_valid and len(ring.interiors) == 1
    assert len(wall.outer_disc_polygon.exterior) == sides
    assert abs(ring.exterior.distance(ring.interiors[0]) - hole.plating_thickness_nm) < 2


def test_tiny_plated_render_uses_solver_disc(tmp_path):
    hole = drill(drill_diameter_nm=2, plating_thickness_nm=1, pad_diameter_nm=0)
    _, c = compile_board_bytes(
        dumps_canonical_board_ir(fixture(drills=[hole])), via_polygon_sides=8, render_out_dir=str(tmp_path)
    )
    assert len(c.render_artifacts) == 2
    assert all(Path(path).stat().st_size for path in c.render_artifacts)


@pytest.mark.parametrize("x", [2**52, -(2**52)])
@pytest.mark.parametrize("kind", ["track", "arc", "circle", "drill"])
def test_predicate_precision_limit(x, kind):
    if kind == "circle":
        board = fixture(pads=[pad(1, x, MM, shape="circle", width_nm=600000)])
    elif kind == "drill":
        board = fixture(drills=[drill(center=p(x, MM), pad_diameter_nm=0)])
    else:
        board = fixture(
            [track(1, (x, MM), (x - 10000, MM), mid=(x - 5000, MM + 5000) if kind == "arc" else None)]
        )
    with pytest.raises(CandidateViolation, match="CV-SCHEMA"):
        compile_board_bytes(dumps_canonical_board_ir(board))


def test_excessive_arc_sweep_preserves_complexity_error():
    radius = 2**50
    arc = track(1, (-radius, 0), (radius, 0), mid=(0, radius))
    with pytest.raises(CandidateViolation, match="CV-COMPLEXITY.*Excessive arc sweep"):
        primitive_polygons(arc)


def test_sub_grid_facet_at_bore_corner():
    board = fixture(
        [radial_track(105, 250000)], [drill(kind="pth_pad", drill_diameter_nm=500000, pad_diameter_nm=0)]
    )
    _, c = compile_board_bytes(dumps_canonical_board_ir(board))
    (sheet,) = c.exact_fab_view.post_drill_copper[0].polygons
    assert p(5064705, 4241481) in sheet.exterior
    assert len(c.topology.components) == 1


def test_sub_nm_bore_clearance_survives_nearby_cut():
    clear = fill(2, 1, rect(5149935, 4001000, 6 * MM, 4050000))
    hole = drill(pad_diameter_nm=0)
    assert 0 < geometry(primitive_polygons(clear)[0]).distance(geometry(bore(hole))) < 1
    c = compile_fixture([radial_track(180), clear], [hole])
    assert len(c.topology.components) == 2


def test_tangent_fill_alone_does_not_short_edge_via():
    outside = fill(1, 1, rect(-MM, MM, 0, 7 * MM))
    hole = drill(center=p(150000, 5 * MM), net_id=2, pad_diameter_nm=0)
    c = compile_fixture([outside], [hole])
    assert not c.topology.cross_net_shorts
    assert not c.exact_fab_view.pre_drill_pth_shorts


def test_dropped_sagitta_short_cannot_mask_a_new_short_or_open(monkeypatch):
    foreign = fill(1, 2, rect(5149650, 4009800, 6 * MM, 4010200))
    hole = drill(kind="pth_pad", pad_diameter_nm=0)
    # A real landing on the other layer vanishes behind the DC facet.
    landing = fill(2, 1, rect(5144000, 4040000, 6 * MM, 4200000), layer=3)
    with pytest.raises(AssumptionViolation, match="H-05") as lost:
        compile_fixture([foreign, landing], [hole])
    assert lost.value.context["opens_delta"] == 1

    # A different layer acquires a spurious short. The net count delta
    # cancels, but the set of shorted layer/net pairs has changed.
    clear = fill(2, 2, rect(5200000, 3990000, 6 * MM, 4010000), layer=3)
    original = topology.solver_sheets

    def shifted(fab, cuts, subjects):
        sheets = original(fab, cuts, subjects)
        sheets[1].polygons[0] = IntPolygonNm(exterior=rect(5150000, 3990000, 6 * MM, 4010000))
        return sheets

    monkeypatch.setattr(topology, "solver_sheets", shifted)
    with pytest.raises(AssumptionViolation, match="H-05") as added:
        compile_fixture([foreign, clear], [hole])
    assert added.value.context["shorts_delta"] == 0
    assert added.value.context["changed_pairs"] == [(1, 1, 2), (3, 1, 2)]


def with_outline(board, points):
    return board.model_copy(update={"outline": board.outline.model_copy(update={"outer_ring": points})})


@pytest.mark.parametrize(
    "slot,angle", [(slot, a) for slot in (False, True) for a in range(180 if slot else 360)]
)
def test_foreign_trace_cut_is_a_short(slot, angle):
    hole = rotated_slot(angle) if slot else drill(kind="pth_pad", drill_diameter_nm=2 * MM, pad_diameter_nm=0)
    route = radial_track(0 if slot else angle).model_copy(update={"net_id": 2})
    c = compile_fixture([route], [hole])
    assert len(c.topology.cross_net_shorts) == 1
    assert c.topology.cw_h1_witness.betti_0_components == 1
    assert c.solver_views.dc_view.witness.shorts_delta == 0


@pytest.mark.parametrize("slot", [False, True])
def test_another_bore_leaves_real_one_nm_clearance(slot):
    hole = drill(kind="pth_pad", pad_diameter_nm=0)
    clear = drill(
        drill_id=2,
        kind="slot_npth" if slot else "npth",
        net_id=0,
        plating_thickness_nm=0,
        slot_outline=rect(4800000, 3800000, 5150001, 4200000) if slot else [],
        drill_diameter_nm=300002,
        pad_diameter_nm=0,
    )
    c = compile_fixture([radial_track(0)], [hole, clear])
    (sheet,) = c.exact_fab_view.post_drill_copper[0].polygons
    assert 0 < geometry(sheet).distance(geometry(bore(hole))) <= 1
    assert len(c.topology.components) == 2
    assert c.solver_views.dc_view.witness.passed


def test_slanted_outline_swaps_bounds_order():
    board = fixture([fill(i, 1, rect(-MM, y * MM, 2 * MM, (y + 1) * MM)) for i, y in enumerate((4, 6), 1)])
    board = with_outline(board, [p(1, 0), p(10 * MM, 0), p(10 * MM, 8 * MM), p(0, 8 * MM)])
    c = compile_board_bytes(dumps_canonical_board_ir(board))[1]
    assert len(c.topology.components) == 2
    assert [geometry(poly).bounds[0] for poly in c.exact_fab_view.post_drill_copper[0].polygons] == [0, 0]


def test_geometric_hole_pairing_across_rounding_tie():
    outer = rect(0, 0, 8 * MM, 8 * MM)
    holes = [rect(MM, y, 2 * MM, y + MM) for y in (MM, 4 * MM)]
    (region,) = lower_board(fixture([fill(1, 1, outer, holes=holes)])).pre_drill_copper
    raw = sh.Polygon(
        [(v.x_nm, v.y_nm) for v in outer],
        [[(v.x_nm + dx, v.y_nm) for v in hole] for hole, dx in zip(holes, [0.75, 0.25])],
    )
    topology._compare_coverage(sh.get_parts(raw), region)


def _hatched_hole(apex):
    # The left edge has slope -5 up to the fixed vertex 10 nm from the nominal tip.
    return sh.Polygon([(-2000, 10000), (-2, 10), apex, (0, 10), (2000, 10000)])


def test_acute_hole_snap_preserves_pairing_with_reordered_fast_match():
    raw, fab = _hatched_hole((0.5, -2.5)), _hatched_hole((0, 0))
    assert raw.hausdorff_distance(fab) == pytest.approx(hypot(0.5, 2.5))
    assert raw.symmetric_difference(fab).area < 5
    bore = sh.box(5000, 0, 15000, 10000)
    matches = topology._coverage_matches(np.array([raw, bore]), np.array([bore, fab]), "hole mismatch")
    assert matches.tolist() == [1, 0]


def test_two_nm_bore_shift_exceeds_normal_band():
    raw, fab = sh.box(0, 0, 10000, 10000), sh.box(2, 0, 10002, 10000)
    assert raw.symmetric_difference(fab).area <= raw.length + 1
    assert raw.difference(fab.buffer(1)).area + fab.difference(raw.buffer(1)).area == 20000
    with pytest.raises(AssumptionViolation, match="H-05.*hole mismatch"):
        topology._coverage_matches(sh.get_parts(raw), sh.get_parts(fab), "hole mismatch")


def test_acute_hole_cannot_match_two_fab_holes_and_leave_a_bore_unmatched():
    raw = np.array([_hatched_hole((0.5, -2.5)), sh.box(5000, 0, 15000, 10000)])
    fab = np.array([_hatched_hole((0, 0)), _hatched_hole((0, 0))])
    with pytest.raises(AssumptionViolation, match="H-05.*hole mismatch"):
        topology._coverage_matches(raw, fab, "hole mismatch")


@pytest.mark.parametrize(
    ("raw_tip", "fab_tip", "cross_pair"),
    [
        pytest.param(-6, -12, (1, 0), id="raw-rem-fab-fast"),
        pytest.param(-12, -6, (0, 1), id="raw-fast-fab-rem"),
    ],
)
def test_acute_hole_rejects_cross_ambiguity(raw_tip, fab_tip, cross_pair):
    fast = _hatched_hole((0, 0))
    raw = np.array([fast, _hatched_hole((0, raw_tip))])
    fab = np.array([fast, _hatched_hole((0, fab_tip))])
    u, v = cross_pair
    assert topology._acute_snap_matches(raw[1], fab[1])
    assert topology._acute_snap_matches(raw[u], fab[v])
    with pytest.raises(AssumptionViolation, match="H-05.*hole mismatch"):
        topology._coverage_matches(raw, fab, "hole mismatch")


@pytest.mark.parametrize("duplicate_side", ["raw", "fab"])
def test_duplicate_fast_match_fails_before_acute_fallback(monkeypatch, duplicate_side):
    fast = sh.box(5000, 0, 15000, 10000)
    raw = np.array([fast, fast, _hatched_hole((0, 0))])
    fab = np.array([fast, sh.box(20000, 0, 30000, 10000), _hatched_hole((0, -6))])
    if duplicate_side == "fab":
        raw, fab = fab, raw

    def unexpected_fallback(r, f):
        pytest.fail("Two fast matches already share a hole")

    monkeypatch.setattr(topology, "_acute_snap_matches", unexpected_fallback)
    with pytest.raises(AssumptionViolation, match="H-05.*hole mismatch"):
        topology._coverage_matches(raw, fab, "hole mismatch")


def test_twelve_nm_acute_apex_slide_exceeds_distance_limit():
    raw, fab = _hatched_hole((0, -12)), _hatched_hole((0, 0))
    assert raw.hausdorff_distance(fab) == 12
    assert raw.symmetric_difference(fab).area < 100
    with pytest.raises(AssumptionViolation, match="H-05.*hole mismatch"):
        topology._coverage_matches(sh.get_parts(raw), sh.get_parts(fab), "hole mismatch")


def test_off_board_tangent_pad_does_not_resolve():
    land = pad(1, -350000, 4 * MM)
    c = compile_fixture([fill(1, 1, rect(0, MM, 2 * MM, 7 * MM))], pads=[land], terms=["load"])
    assert not c.topology.component_attachments[0].attached
    assert c.topology.resolved_terminals[0].topology_component_id is None
    assert not c.topology.components[0].pad_ids


@pytest.mark.parametrize("sides", range(8, 17))
def test_concave_slot_valid_ear_removal(sides):
    points = [
        (2, 0),
        (20, 8),
        (6, 5),
        (17, 34),
        (2, 24),
        (-1, 3),
        (-22, 30),
        (-26, 16),
        (-2, 0),
        (-25, -5),
        (-20, -12),
        (-16, -22),
        (-2, -6),
        (3, -34),
        (5, -10),
        (19, -18),
        (4, -1),
    ]
    hole = drill(kind="slot_pth", slot_outline=[p(5 * MM + x * 90000, 4 * MM + y * 90000) for x, y in points])
    outer = bore(hole, sides)
    assert len(outer.exterior) == sides
    assert geometry(barrel(hole, sides, outer)).is_valid


@pytest.mark.parametrize("angle", range(1, 90))
def test_slot_subdivision_rounds_inward(angle):
    hole = rotated_slot(angle)
    exact = geometry(bore(hole))
    for sides in range(8, 17):
        assert exact.covers(geometry(bore(hole, sides)))


def test_first_boolean_result_does_not_alias_cache():
    polys = [
        IntPolygonNm(
            exterior=rect(i * 100, 0, i * 100 + 80, 80),
            holes=[rect(i * 100 + 20, 20, i * 100 + 60, 60)[::-1]],
        )
        for i in range(33)
    ]
    with clip.geometry_session():
        first = clip.clipper2_union(polys)
        first[0].exterior.clear()
        first[0].holes[0].clear()
        first.clear()
        second = clip.clipper2_union(polys)
        assert len(second) == 33
        assert len(second[0].exterior) == 4
        assert len(second[0].holes) == 1 and len(second[0].holes[0]) == 4


def test_tiny_npth_obeys_solver_facets_and_renders(tmp_path):
    hole = drill(kind="npth", net_id=0, drill_diameter_nm=2, pad_diameter_nm=0, plating_thickness_nm=0)
    board = fixture([fill(1, 1, rect(MM, MM, 9 * MM, 7 * MM))], [hole])
    _, c = compile_board_bytes(
        dumps_canonical_board_ir(board), via_polygon_sides=8, render_out_dir=str(tmp_path)
    )
    # Collinear points of a 2 nm octagon collapse to the same square.
    sheet = c.solver_views.dc_view.copper_sheets[0].polygons[0]
    assert geometry(sheet).interiors[0].equals(geometry(bore(hole, 8)).exterior)
    assert all(Path(path).stat().st_size for path in c.render_artifacts)


def test_half_nm_outline_contact_uses_integer_clip():
    copper = fill(1, 2, rect(0, 4 * MM, 3 * MM, 7 * MM))
    hole = drill(center=p(850000, 4 * MM), drill_diameter_nm=300001, pad_diameter_nm=0)
    board = with_outline(
        fixture([copper], [hole]), [p(MM, 0), p(10 * MM, 0), p(10 * MM, 8 * MM), p(MM + 1, 8 * MM)]
    )
    _, c = compile_board_bytes(dumps_canonical_board_ir(board))
    assert geometry(c.exact_fab_view.pre_drill_copper[0].polygons[0]).bounds[0] == MM + 1
    assert not c.topology.cross_net_shorts


def test_dc_difference_uses_unmerged_subjects():
    route = radial_track(35, 100000)
    land = pad(1, 5 * MM, 4 * MM, width_nm=400000, height_nm=200000, drill_id=1)
    hole = drill(kind="pth_pad")
    c = compile_fixture([route], [hole], [land])
    dc = c.solver_views.dc_view
    expected = clip.clipper2_difference(
        [*primitive_polygons(route), pad_polygon(land)], [dc.via_barrels[0].outer_disc_polygon]
    )
    assert dc.copper_sheets[0].polygons == expected
    assert expected != clip.clipper2_difference(
        c.exact_fab_view.pre_drill_copper[0].polygons, [dc.via_barrels[0].outer_disc_polygon]
    )


@pytest.mark.parametrize("duplicate", [True, False])
def test_preserve_interior_cut_corner_without_duplicate_vertices(duplicate):
    from geometry_compiler.lowerer import _preserve_cut_corners

    diamond = IntPolygonNm(exterior=[p(0, 5), p(5, 0), p(10, 5), p(5, 10)])
    outer = rect(-5, -5, 15, 15)
    ring = [p(0, 5), p(5, 10), p(9, 5)]
    if duplicate:
        ring.append(p(10, 5))
    ring.append(p(5, 0))
    sheets = [IntPolygonNm(exterior=outer, holes=[ring])]
    _preserve_cut_corners(sheets, [diamond], [IntPolygonNm(exterior=outer)])
    (inner,) = sheets[0].holes
    assert p(10, 5) in inner
    assert len(set(inner)) == len(inner)
    assert geometry(sheets[0]).is_valid


def test_distant_npth_u_pour_split_keeps_one_nm_clearance_open():
    # Left arm overlaps via (right wall x=5_150_000); right arm sits at x=5_150_001
    # (1 nm clearance). A distant 500 um NPTH severs the top bridge of the U-pour.
    u_pour = fill(
        1,
        1,
        [
            p(4_500_000, 3_700_000),
            p(5_150_000, 3_700_000),
            p(5_150_000, 5_500_000),
            p(5_150_001, 5_500_000),
            p(5_150_001, 3_950_000),
            p(5_500_000, 3_950_000),
            p(5_500_000, 5_800_000),
            p(4_500_000, 5_800_000),
        ],
    )
    via = drill(drill_id=1, kind="via", center=p(5 * MM, 4 * MM), drill_diameter_nm=300_000, pad_diameter_nm=0)
    distant_npth = drill(
        drill_id=2,
        kind="npth",
        net_id=0,
        center=p(5_150_000, 5_650_000),
        drill_diameter_nm=500_000,
        pad_diameter_nm=0,
        plating_thickness_nm=0,
    )
    p_src = pad(1, 4_700_000, 4_000_000, width_nm=100_000, height_nm=100_000)
    p_load = pad(2, 5_350_000, 4_200_000, width_nm=100_000, height_nm=100_000)
    b = fixture([u_pour], [via, distant_npth], [p_src, p_load])
    _, c = compile_board_bytes(dumps_canonical_board_ir(b))
    assert len(c.topology.components) == 2
    assert c.solver_views.dc_view.witness.passed is True


def test_chained_npth_slots_keep_one_nm_clearance_open():
    pour = fill(1, 1, rect(4_500_000, 3_700_000, 6_000_000, 4_300_000))
    via = drill(drill_id=1, kind="via", center=p(5 * MM, 4 * MM), drill_diameter_nm=300_000, pad_diameter_nm=0)
    cut_a = drill(
        drill_id=2,
        kind="slot_npth",
        net_id=0,
        center=p(5_150_000, 4_100_000),
        drill_diameter_nm=200_000,
        pad_diameter_nm=0,
        plating_thickness_nm=0,
        slot_outline=rect(5_140_000, 3_950_000, 5_150_001, 4_300_000),
    )
    cut_b = drill(
        drill_id=3,
        kind="slot_npth",
        net_id=0,
        center=p(5_150_000, 3_800_000),
        drill_diameter_nm=200_000,
        pad_diameter_nm=0,
        plating_thickness_nm=0,
        slot_outline=rect(5_140_000, 3_700_000, 5_150_001, 3_960_000),
    )
    _, c = compile_board_bytes(dumps_canonical_board_ir(fixture([pour], [via, cut_a, cut_b])))
    assert len(c.topology.components) == 2
    assert c.solver_views.dc_view.witness.passed is True



@pytest.mark.parametrize(
    ("count", "pitch", "digest"),
    [
        (6, 300_000, "d785f283cba6da229d63d37d0feffbed495b22b78c0c7108237200baf58dfed0"),
        (18, 300_000, "948989708685828cc1581a0db21a5bcb5e8d439db389014f86dced0cd00f3130"),
        (34, 205_000, "fc0e4a28e07a3c5ded57bdc31b8e53dd1a7ff256535a5dacde0d00c18e4ef24f"),
    ],
)
def test_hatch_wire_and_independent_loops(count, pitch, digest):
    # Whole CanonicalBoard reference from 368b4eec, including every cut corner and DC facet.
    copper = []
    end = MM + (count - 1) * pitch
    for layer in (1, 3):
        for i in range(count):
            z = MM + i * pitch
            copper.append(track(len(copper) + 1, (MM, z), (end, z), layer))
            copper.append(track(len(copper) + 1, (z, MM), (z, end), layer))
    via = drill(center=p(MM + 3 * pitch, MM + 3 * pitch), drill_diameter_nm=120_000, pad_diameter_nm=200_000)
    result = compile_fixture(copper, [via])
    holes = (count - 1) ** 2
    fab = result.exact_fab_view
    assert [len(r.polygons[0].holes) for r in fab.pre_drill_copper] == [holes, holes]
    assert [len(r.polygons[0].holes) for r in fab.post_drill_copper] == [holes + 1, holes + 1]
    cw = result.topology.cw_h1_witness
    assert cw.grid_resolution_nm == 1 and cw.independent_graph_matches
    assert (cw.betti_0_components, cw.betti_1_loops) == (1, 2 * (holes + 1))
    assert result.solver_views.dc_view.witness.passed
    assert sha256(result.model_dump_json().encode()).hexdigest() == digest
    # A consumer mutating one view's ring must never change another view.
    before = fab.pre_drill_copper[0].polygons[0]
    after = fab.post_drill_copper[0].polygons[0]
    ring = next(r for r in after.holes if r == before.holes[0])
    ring.clear()
    assert before.holes[0]


def test_packed_track_preserves_wide_area_and_mixed_path_order():
    origin = 2**49
    stroke = track(1, (origin + 2_000_000_000_000, -origin), (origin, -origin))
    stroke = stroke.model_copy(update={"width_nm": 20_000_000})
    (ordinary,) = primitive_polygons(stroke)
    (packed,) = primitive_polygons(stroke, compact=True)
    assert isinstance(packed, clip.PackedPath)
    assert clip.polygon_area_nm2(ordinary) > 2**63
    assert geometry(packed).equals_exact(geometry(ordinary), 0)
    cut = IntPolygonNm(exterior=rect(origin, -origin - MM, origin + MM, -origin + MM))
    assert clip.clipper2_union([packed, cut]) == clip.clipper2_union([cut, ordinary])
    assert clip.clipper2_difference([packed], [cut]) == clip.clipper2_difference([ordinary], [cut])


def test_dense_hatch_overlap_requires_common_interior():
    from geometry_compiler.lowerer import interiors_overlap

    holes = [list(sh.box(x, 1, x + 1, 2).exterior.coords) for x in range(1, 200, 2)]
    sheet = sh.Polygon(sh.box(0, 0, 201, 3).exterior, holes)
    assert not interiors_overlap(sheet, sh.box(1, 1, 2, 2))
    assert not interiors_overlap(sheet, sh.box(201, 0, 202, 3))
    assert interiors_overlap(sheet, sh.box(200, 0, 202, 1))
    assert interiors_overlap(sheet, sheet)
