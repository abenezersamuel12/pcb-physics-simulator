"""Exact parity with the pre-index annular-ring calculation, in nanometres."""

from math import hypot
from time import perf_counter

import numpy as np
import pytest
from shapely import Point, Polygon, box, covers, distance, get_parts, union_all
from shapely.affinity import rotate, translate
from test_b3_buildability import board, canonical, drill, points

from buildability import dfm_checker as dfm


def _openings(polygon):
    return np.array([Polygon(h) for h in polygon.interiors], dtype=object)


def _brute_width(pieces, d, shape, radius, post):
    # Scan every opening. Batch only the independent GEOS predicates and
    # distances so the dense reference can run without a spatial index.
    best = 0
    margin = d.plating_thickness_nm + 100
    for polygon, openings in pieces:
        boundary = polygon.exterior
        if not Polygon(boundary).covers(shape):
            continue
        gap = shape.distance(boundary)
        offset = None
        other = np.ones(len(openings), dtype=bool)
        if post:
            for i in np.flatnonzero(covers(openings, shape.representative_point())):
                opening = openings[i]
                if radius and opening.centroid.distance(shape) <= 100:
                    radii = [hypot(x - d.center.x_nm, y - d.center.y_nm) for x, y in opening.exterior.coords]
                    if max(radii) <= radius + margin and max(radii) - min(radii) <= 200:
                        other[i] = False
                elif radius and polygon.distance(shape) <= radius + margin:
                    c = opening.centroid
                    radii = [hypot(x - c.x, y - c.y) for x, y in opening.exterior.coords]
                    if max(radii) <= radius + margin and max(radii) - min(radii) <= 200:
                        offset = opening
                        gap = min(gap, boundary.distance(opening) + radius)
                        other[i] = False
                if not radius and shape.buffer(margin, join_style="mitre").covers(opening):
                    other[i] = False
        remaining = openings[other]
        if len(remaining):
            gap = min(gap, float(distance(shape, remaining).min()))
            if offset is not None:
                gap = min(gap, float(distance(offset, remaining).min()) + radius)
        best = max(best, gap - radius)
    return best


def _compare(parts, shape=Point(0, 0), radius=100_000, plating=20_000):
    d = drill(1, plating_thickness_nm=plating)
    index = dfm._ring_index([(1, 1, p) for p in parts])
    x, y, u, v = shape.bounds
    bounds = box(x - radius, y - radius, u + radius, v + radius)
    candidates = [p for p in parts if p.envelope.intersects(bounds)]
    pieces = candidates if len(candidates) <= 1 else get_parts(union_all(candidates))
    reference = [(p, _openings(p)) for p in pieces]
    for post in (False, True):
        expected = _brute_width(reference, d, shape, radius, post)
        actual = dfm._ring_width(index, 1, d, shape, radius, post)
        assert actual == expected
    return actual


def _circle(x=0, r=100_000):
    return Point(x, 0).buffer(r, quad_segs=16)


def _plane(*holes):
    return Polygon(box(-60_000_000, -2_000_000, 60_000_000, 2_000_000).exterior, [h.exterior for h in holes])


@pytest.mark.parametrize(
    "opening",
    [
        _circle(),
        _circle(r=120_100),
        _circle(r=120_101),
        _circle(99),
        _circle(101),
        _circle(30_000),
        _circle(100_000),  # the drill point is on the boundary
        _circle(100_001),  # close, but does not cover the drill point
        _circle(30_000, 130_000),
        box(-20_000, -80_000, 90_000, 80_000),
    ],
)
def test_circular_ownership_and_tolerances(opening):
    _compare([_plane(opening, _circle(-50_000_000), _circle(50_000_000))])


@pytest.mark.parametrize("reverse", [False, True])
def test_offset_and_nominal_centers_have_different_nearest_holes(reverse):
    holes = [_circle(30_000), box(-180_000, -10, -160_000, 10), box(180_000, -10, 190_000, 10)]
    assert _compare([_plane(*(holes[::-1] if reverse else holes))]) == 50_000


def test_distant_via_is_a_limiting_hole_not_an_offset_bore():
    outer = box(-60_000_000, -60_000_000, 60_000_000, 60_000_000)
    plane = Polygon(outer.exterior, [_circle().exterior, _circle(50_000_000).exterior])
    assert _compare([plane]) == 49_800_000


@pytest.mark.parametrize("gap", [0, 1, 10_000, 28_000, 28_000.25, 28_001])
def test_tight_and_tied_foreign_holes_at_search_boundary(gap):
    x = 100_000 + gap
    left = box(-x - 10, -10, -x, 10)
    right = box(x, -10, x + 10, 10)
    assert _compare([_plane(left, _circle(), right)]) == gap


def test_touching_bores_both_cover_point_and_last_offset_wins():
    # Both openings are skipped. Keep the original interior order even when
    # the tree visits the left opening first.
    left, right = _circle(-100_000), _circle(100_000)
    foreign = box(210_000, -10, 220_000, 10)
    assert _compare([_plane(left, right, foreign)]) == 10_000
    assert _compare([_plane(right, left, foreign)]) == 110_000


@pytest.mark.parametrize("angle", [0, 37])
@pytest.mark.parametrize("expansion", [0, 20_000, 20_101])
def test_nonconvex_slot_and_foreign_openings(angle, expansion):
    slot = box(-500_000, -500_000, 500_000, -300_000) | box(-500_000, -500_000, -300_000, 500_000)
    slot = rotate(slot, angle)
    opening = slot.buffer(expansion, join_style="mitre")
    _compare([_plane(opening, _circle(1_200_000), _circle(-1_500_000))], slot, 0)


def test_slot_buffer_alone_does_not_make_a_foreign_opening_own():
    slot = box(-100_000, -300_000, 100_000, 300_000)
    foreign = box(100_001, -10, 100_010, 10)
    assert _compare([_plane(foreign)], slot, 0) == 1


@pytest.mark.parametrize("reverse", [False, True])
def test_nested_pad_and_touching_shells(reverse):
    pour = _plane(box(-500_000, -500_000, 500_000, 500_000))
    pad = box(-200_000, -200_000, 200_000, 200_000) - _circle()
    parts = [pour, pad]
    assert _compare(parts[::-1] if reverse else parts) == 100_000
    halves = [pad & box(x, -300_000, x + 300_000, 300_000) for x in (-300_000, 0)]
    assert _compare(halves[::-1] if reverse else halves) == 100_000


def test_alternating_union_candidates_do_not_reuse_stale_holes():
    void = box(-500_000, -500_000, 500_000, 500_000)
    pour = _plane(void, translate(void, xoff=2_000_000))
    pad = box(-300_000, -300_000, 300_000, 300_000) - _circle()
    second = translate(pad - box(120_000, -10, 130_000, 10), xoff=2_000_000)
    index = dfm._ring_index([(1, 1, p) for p in (pour, pad, second)])
    for x, expected in [(0, 200_000), (2, 20_000), (0, 200_000)]:
        d = drill(1, x)
        assert dfm._ring_width(index, 1, d, *dfm._bore(d), True) == expected


def test_empty_no_holes_and_missing_copper():
    assert _compare([]) == 0
    assert _compare([_plane()]) == 1_900_000
    assert _compare([box(1, 1, 2, 2)]) == 0
    assert _compare([_circle(50_000_000)]) == 0
    assert _compare([_plane(_circle(20_000))]) == 1_900_000


def test_perforated_plane_all_drills_match_brute_force(monkeypatch):
    # Fixture helpers take mm and snap to integer nm in the canonical view.
    hatch = [box(x + 0.375, y + 0.375, x + 0.625, y + 0.625) for x in range(100) for y in range(50)]
    drills = [drill(i + 1, 1.15 + 3 * (i % 30), 1.5 + 5 * (i // 30)) for i in range(300)]
    bores = [
        Point(d.center.x_nm / 1e6 + (i % 3) * 0.02, d.center.y_nm / 1e6).buffer(0.1, quad_segs=4)
        for i, d in enumerate(drills)
    ]
    b = board(drills=drills, outline=dict(outer_ring=points(box(-1, -1, 101, 51))))

    def regions(holes):
        plane = Polygon(box(0, 0, 100, 50).exterior, [h.exterior for h in holes])
        return canonical(b, [(lid, 1, plane) for lid in (1, 3)]).exact_fab_view.post_drill_copper

    view = canonical(b).exact_fab_view.model_copy(
        update={"pre_drill_copper": regions(hatch), "post_drill_copper": regions(hatch + bores)}
    )
    copper = list(dfm.copper_polygons(view))
    widths = {}
    indexed = dfm._ring_width

    def record(index, lid, d, shape, radius, post):
        result = indexed(index, lid, d, shape, radius, post)
        widths[lid, post, d.drill_id] = result
        return result

    monkeypatch.setattr(dfm, "_ring_width", record)
    start = perf_counter()
    minimum, collisions = dfm._holes(b, view, copper, lambda *args, **kwargs: None)
    elapsed = perf_counter() - start
    print(f"DFM 5000 hatch holes, 300 drills, 2 layers, pre/post: {elapsed:.6f} s")
    assert elapsed < 1.5
    assert collisions == 0
    assert len(widths) == 1200
    # The two layers are identical. Evaluate the full scan once per stage
    # and drill, then compare both layers before rounding or aggregation.
    for post, items in [(False, list(dfm._polygons(view.pre_drill_copper))), (True, copper)]:
        polygon = items[0][2]
        reference = [(polygon, _openings(polygon))]
        for d in drills:
            expected = _brute_width(reference, d, *dfm._bore(d), post)
            for lid in (1, 3):
                assert widths[lid, post, d.drill_id] == expected
    assert minimum == min(widths.values())
