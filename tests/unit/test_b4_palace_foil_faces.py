"""Port contacts on perforated Palace conductor sheets."""

from itertools import combinations, pairwise, permutations
import math
import random

import pytest
import shapely as sh
from shapely.affinity import rotate

from field_extractor import pdn_palace_3d as pdn
from field_extractor.pdn_palace_3d import _foil_faces, _vertical
from schemas.errors import AssumptionViolation, HypothesisId


@pytest.fixture
def foil():
    holes = [sh.box(x - 0.5, y - 0.5, x + 0.5, y + 0.5) for x, y in [(2, 4), (6, 2), (6, 10), (10, 8)]]
    return sh.box(0, 0, 12, 12).difference(sh.union_all(holes))


def bridge(contact):
    return _vertical(contact, 3, 0, {}, {})


def assert_partition(foil, faces, contacts=()):
    tol = max(1e-6, 64 * math.ulp(max(1.0, *map(abs, foil.bounds))))
    assert all(isinstance(f, sh.Polygon) and f.is_valid and f.area > 0 for f in faces)
    assert all(2 * f.area / f.length > 4 * tol for f in faces)
    assert math.fsum(f.area for f in faces) == pytest.approx(foil.area, rel=0, abs=2 * math.ulp(foil.area))
    assert sh.union_all(faces).equals(foil)
    assert all(a.intersection(b).area == 0 for a, b in combinations(faces, 2))
    assert sh.coverage_is_valid(faces)  # Shared edges must have matching vertices.
    assert sh.coverage_union_all(faces).equals(foil)
    for contact in contacts:
        assert sum(face.boundary.covers(contact) for face in faces) == 2
        assert all(face.relate_pattern(contact, "F********") for face in faces)


def split_both_orders(foil, contacts):
    bridges = [bridge(c) for c in contacts]
    faces = list(_foil_faces(foil, 0, bridges))
    assert [f.wkb for f in faces] == [f.wkb for f in _foil_faces(foil, 0, bridges[::-1])]
    return faces


def assert_single_seam(foil, contacts):
    groups = pdn._contact_lines(contacts)
    assert len(groups) == 1
    assert len(groups[0]) == 2
    faces = split_both_orders(foil, contacts)
    assert len(faces) == 2
    assert_partition(foil, faces)
    # A straight cut need not contain the rounded contact coordinates exactly.
    seam = faces[0].boundary.intersection(faces[1].boundary)
    assert isinstance(seam, sh.LineString) and len(seam.coords) == 2
    assert all(seam.buffer(1e-6).covers(c) for c in contacts)
    return faces


def assert_no_short_edges(faces):
    for face in faces:
        for ring in (face.exterior, *face.interiors):
            assert all(math.dist(a, b) >= 1 for a, b in pairwise(ring.coords))


@pytest.mark.parametrize("height", [0, 3])
def test_closure_and_drive_are_both_seams(foil, height):
    closure = sh.LineString([(8, 1), (8, 11)])
    drive = sh.LineString([(4, 5), (4, 7)])
    bridges = [bridge(closure), bridge(drive)]
    faces = list(_foil_faces(foil, height, bridges))

    assert len(faces) == 3
    assert sorted(len(face.interiors) for face in faces) == [1, 1, 2]
    assert_partition(foil, faces, [closure, drive])
    reversed_faces = _foil_faces(foil.reverse(), height, bridges[::-1])
    assert [face.wkb for face in faces] == [face.normalize().wkb for face in reversed_faces]


def test_closure_extension_crosses_the_drive(foil):
    closure = sh.LineString([(5, 1), (5, 3)])
    drive = sh.LineString([(4, 6), (7, 6)])
    faces = list(_foil_faces(foil, 0, [bridge(closure), bridge(drive)]))

    # Neither half of the foil covers the whole drive after the first cut.
    assert len(faces) == 4
    left = sh.LineString([(4, 6), (5, 6)])
    right = sh.LineString([(5, 6), (7, 6)])
    assert_partition(foil, faces, [closure, left, right])


@pytest.mark.parametrize(
    "ends",
    [
        [(5, 4), (5, 7)],
        [(4, 5), (7, 5)],
        [(3, 3), (7, 7)],
        [(4, 7), (8, 5)],
    ],
)
def test_short_contact_splits_across_entire_foil(foil, ends):
    contact = sh.LineString(ends)
    faces = list(_foil_faces(foil, 0, [bridge(contact)]))
    assert len(faces) == 2
    assert_partition(foil, faces, [contact])


def test_exterior_contact_does_not_cut_across_a_recess(foil):
    # Extending this edge of the notch would cut through copper on both sides.
    foil = foil.difference(sh.box(4, 8, 7, 13))
    contact = sh.LineString([(4, 8), (7, 8)])
    assert foil.exterior.covers(contact)
    assert list(_foil_faces(foil, 0, [bridge(contact)])) == [foil.normalize()]


def test_only_covered_vertical_contacts_on_perforated_layers_split(foil):
    contact = bridge(sh.LineString([(5, 4), (5, 7)]))
    coplanar = [(4, 4, 0), (5, 4, 0), (5, 7, 0), (4, 7, 0)]
    across_hole = bridge(sh.LineString([(2, 1), (2, 7)]))
    outer = bridge(sh.LineString([(12, 0), (12, 12)]))
    assert list(_foil_faces(foil, 0, [coplanar, across_hole, outer])) == [foil.normalize()]
    assert list(_foil_faces(foil, 1, [contact])) == [foil.normalize()]
    solid = foil.envelope
    assert list(_foil_faces(solid, 0, [contact])) == [solid.normalize()]


def test_asymmetric_crossing_nodes_all_four_faces():
    foil = sh.box(0, 0, 12, 12) - sh.box(1, 8, 3, 10)
    closure = sh.LineString([(5, 1), (5, 11)])
    drive = sh.LineString([(2, 6), (10, 6)])
    faces = split_both_orders(foil, [closure, drive])
    assert sorted(len(f.interiors) for f in faces) == [0, 0, 0, 1]
    assert all((5, 6) in f.exterior.coords for f in faces)
    halves = []
    for contact in (closure, drive):
        assert all(f.relate_pattern(contact, "F********") for f in faces)
        halves.extend(sh.LineString([end, (5, 6)]) for end in contact.coords)
    assert_partition(foil, faces, halves)


@pytest.mark.parametrize(
    "size, first, second",
    [
        (12, [(1, 1 / 3), (4, 4 / 3)], [(7, 7 / 3), (10, 10 / 3)]),
        (12, [(1, 1), (4, 2)], [(7, 3), (10, 4)]),
        (12, [(1, 1), (4, 3)], [(7, 5), (10, 7)]),
        (12, [(1, 1), (7, 3)], [(10, 4), (4, 2)]),
        (1e8, [(7e6, 3e6), (14e6, 6e6)], [(56e6, 24e6), (63e6, 27e6)]),
    ],
)
def test_collinear_contacts_share_one_continuous_cut(size, first, second):
    foil = sh.box(0, 0, size, size) - sh.box(1, size - 3, 2, size - 2)
    contacts = [sh.LineString(first), sh.LineString(second)]
    faces = assert_single_seam(foil, contacts)
    if size == 1e8:
        assert_no_short_edges(faces)


def test_rotated_collinear_contacts():
    foil = sh.box(0, 0, 1e8, 1e8) - sh.box(1e7, 8e7, 2e7, 9e7)

    def point(t):
        return 2e7 + t * math.cos(0.7), 2e7 + t * math.sin(0.7)

    contacts = [sh.LineString([point(a), point(b)]) for a, b in [(0, 5e6), (3e7, 3.5e7)]]
    assert_single_seam(foil, contacts)


def test_collinear_groups_reconsidered_after_merge():
    # The first two spans disagree by more than tol on their own baseline.
    # Adding the long third span puts all endpoints within tol of y = 5.
    contacts = [
        sh.LineString([(1, 5), (2, 5 + 0.9e-6)]),
        sh.LineString([(3, 5 - 0.9e-6), (4, 5 + 0.9e-6)]),
        sh.LineString([(8, 5), (11, 5)]),
    ]
    for order in permutations(contacts):
        assert pdn._contact_lines(order) == [((1, 5), (11, 5))]
    assert_single_seam(sh.box(0, 0, 12, 12) - sh.box(1, 8, 3, 10), contacts)


def interpolated_contacts(section):
    return [
        sh.LineString([section.interpolate(t, normalized=True) for t in interval])
        for interval in [(0.1, 0.25), (0.65, 0.85)]
    ]


def test_random_interpolated_collinear_pairs():
    rng = random.Random(42)
    foil = sh.box(0, 0, 1e8, 1e8) - sh.box(1e7, 8e7, 2e7, 9e7)
    for _ in range(100):
        section = sh.LineString(
            [(rng.uniform(1e6, 3e7), rng.uniform(1e6, 3e7)), (rng.uniform(7e7, 9e7), rng.uniform(3e7, 9e7))]
        )
        assert_single_seam(foil, interpolated_contacts(section))


def test_dropped_interpolated_slivers_fail_h10(monkeypatch):
    foil = (sh.box(0, 0, 1e8, 1e8) - sh.box(1e7, 8e7, 2e7, 9e7)).normalize()
    contacts = interpolated_contacts(sh.LineString([(1e6, 1e6), (9e7, 3e7)]))
    assert_single_seam(foil, contacts)

    # Replay the two separate extensions from 5ad5951. GEOS drops two thin
    # polygons because their representative points round onto the outer rim.
    cuts = sh.MultiLineString(
        [
            [
                (-252351363.21822548, -81552691.38571392),
                *contacts[0].coords,
                (285501363.2182255, 93702691.38571392),
            ],
            [
                (-201176363.21822554, -64877691.38571392),
                *contacts[1].coords,
                (336676363.21822554, 110377691.38571392),
            ],
        ]
    )
    damaged = pdn.split(foil, cuts)
    assert sh.coverage_is_valid(damaged.geoms)
    assert foil.symmetric_difference(sh.coverage_union_all(damaged.geoms)).area == 0.234375
    monkeypatch.setattr(pdn, "split", lambda part, cuts: damaged)
    with pytest.raises(AssumptionViolation, match="area") as exc:
        list(_foil_faces(foil, 0, [bridge(c) for c in contacts]))
    assert exc.value.hypothesis_id == HypothesisId.H10


@pytest.mark.parametrize("width", [2e7, 0.05 / math.ulp(5e7)])
def test_dropped_cap_on_short_arm_of_u_fails_h10(width):
    foil = (
        sh.box(0, 0, 1e8, 1e8)
        - sh.box(width, 2e7, 8e7, 1e8)
        - sh.box(0, 5e7, width, 1e8)
        - sh.box(1e7, 1e7, 1.5e7, 1.5e7)
    ).normalize()
    y = math.nextafter(5e7, 0)
    contact = sh.LineString([(8.5e7, y), (9.5e7, y)])
    faces = list(pdn.split(foil, sh.LineString([(-1e6, y), (1.01e8, y)])).geoms)
    assert len(faces) == 2 and sh.coverage_is_valid(faces)
    assert all(p.boundary.covers(contact) for p in faces)
    assert foil.symmetric_difference(sh.coverage_union_all(faces)).area == width * math.ulp(5e7)
    with pytest.raises(AssumptionViolation, match="area") as exc:
        list(_foil_faces(foil, 0, [bridge(contact)]))
    assert exc.value.hypothesis_id == HypothesisId.H10


def test_intersection_roundoff_on_oblique_rim():
    foil = sh.Polygon([(0, 0), (12, 0), (0, 10)]) - sh.box(1, 6, 2, 7)
    contact = sh.LineString([(1, 4.01), (4, 4.01)])
    faces = list(_foil_faces(foil, 0, [bridge(contact)]))
    assert len(faces) == 2 and sh.coverage_is_valid(faces)
    assert all(p.boundary.covers(contact) for p in faces)
    assert foil.symmetric_difference(sh.coverage_union_all(faces)).area <= math.ulp(foil.area)


def test_integer_cuts_on_large_oblique_rims():
    rng = random.Random(2602)
    sloped = sh.Polygon([(0, 0), (1e8, 0), (7e7, 1e8), (0, 1e8)]) - sh.box(1e7, 1e7, 2e7, 2e7)
    rotated = rotate(sh.box(0, 0, 5e7, 3e7) - sh.box(1e7, 1e7, 1.2e7, 1.2e7), 15)
    for foil, cuts in [
        (sloped, [[(3e7, y), (6e7, y)] for y in rng.sample(range(1_000_000, 99_000_001), 100)]),
        (rotated, [[(x, 1.4e7), (x, 1.6e7)] for x in rng.sample(range(5_000_000, 45_000_001), 100)]),
    ]:
        errors = []
        for ends in cuts:
            contact = sh.LineString(ends)
            faces = list(_foil_faces(foil, 0, [bridge(contact)]))
            assert len(faces) == 2 and sh.coverage_is_valid(faces)
            assert all(f.boundary.covers(contact) for f in faces)
            merged = sh.coverage_union_all(faces)
            assert len(merged.interiors) == 1
            errors.append(foil.symmetric_difference(merged).area)
        # Exercise rounding large enough to exceed the former area-only cap.
        assert 1e-10 * foil.length < max(errors) <= 4 * math.ulp(max(map(abs, foil.bounds))) * foil.length


def test_non_dyadic_endpoint_one_ulp_inside_diagonal_rim():
    foil = sh.Polygon([(0, 0), (8e6, 0), (0, 8e6)]) - sh.box(1e6, 4e6, 2e6, 5e6)
    x = 0.73 * 8e6
    contact = sh.LineString([(4e6, 2e6), (x, math.nextafter(8e6 - x, 0))])
    faces = list(_foil_faces(foil, 0, [bridge(contact)]))
    assert len(faces) == 2 and sh.coverage_is_valid(faces)
    assert_no_short_edges(faces)
    assert all(f.boundary.distance(sh.Point(p)) < 1e-7 for f in faces for p in contact.coords)
    assert foil.symmetric_difference(sh.coverage_union_all(faces)).area <= math.ulp(foil.area)


def test_dropped_sub_nm_rim_triangle_fails_h10():
    foil = sh.box(0, 0, 1e8, 1e8)
    missing = sh.Polygon([(1e7, 0), (1e7 + 0.1, 0.3), (1e7 + 0.2, 0)])
    faces = [sh.box(0, 0, 5e7, 1e8) - missing, sh.box(5e7, 0, 1e8, 1e8)]
    assert sh.coverage_is_valid(faces)
    merged = sh.coverage_union_all(faces)
    assert set(foil.exterior.coords) <= set(merged.exterior.coords)
    assert foil.symmetric_difference(merged).area == pytest.approx(0.03)
    with pytest.raises(AssumptionViolation, match="area") as exc:
        pdn._check_foil_coverage(foil, faces, 1e-6)
    assert exc.value.hypothesis_id == HypothesisId.H10


def test_contact_endpoints_alone_do_not_prove_seam_coverage(foil, monkeypatch):
    contact = sh.LineString([(1, 6), (11, 6)])
    bent = sh.LineString([(0, 6), (4, 6), (6, 7), (8, 6), (12, 6)])
    result = pdn.split(foil, bent)
    assert_partition(foil, list(result.geoms))
    assert all(face.boundary.covers(contact.boundary) for face in result.geoms)
    monkeypatch.setattr(pdn, "split", lambda part, cuts: result)
    with pytest.raises(AssumptionViolation, match="uncovered") as exc:
        list(_foil_faces(foil, 0, [bridge(contact)]))
    assert exc.value.hypothesis_id == HypothesisId.H10


@pytest.mark.parametrize(
    "spans, expected",
    [
        ([[(5e7, 2000), (8e7, 2000)], [(2000, 5e7), (2000, 5.1e7)]], sh.box(0, 0, 2000, 2000)),
        ([[(500, 2500), (2500, 500)]], sh.Polygon([(0, 0), (0, 3000), (3000, 0)])),
    ],
)
def test_small_corner_faces_survive(spans, expected):
    foil = sh.box(0, 0, 1e8, 1e8) - sh.box(1e6, 8e6, 2e6, 9e6)
    contacts = [sh.LineString(span) for span in spans]
    faces = split_both_orders(foil, contacts)
    assert_partition(foil, faces, contacts)
    assert min(faces, key=lambda p: p.area).equals(expected)


def test_500_nm_tab_cap_survives():
    tab = sh.box(1e7, 2e7 - 1000, 1e7 + 500, 2e7)
    foil = (sh.box(0, 0, 2e7, 2e7 - 1000) | tab) - sh.box(1e6, 8e6, 2e6, 9e6)
    contact = sh.LineString([(1e7 + 100, 2e7 - 500), (1e7 + 400, 2e7 - 500)])
    faces = list(_foil_faces(foil, 0, [bridge(contact)]))
    assert_partition(foil, faces, [contact])
    assert min(faces, key=lambda p: p.area).equals(sh.box(1e7, 2e7 - 500, 1e7 + 500, 2e7))


def test_random_crossing_contacts_nm():
    rng = random.Random(2604)
    foil = sh.box(0, 0, 1e8, 1e8) - sh.box(3e6, 79e6, 7e6, 86e6)

    def coord(upper):
        return rng.uniform(66e6, 90e6) if upper else rng.uniform(10e6, 34e6)

    for _ in range(300):
        contacts = [
            sh.LineString([(coord(False), coord(high)), (coord(True), coord(not high))])
            for high in (False, True)
        ]
        faces = split_both_orders(foil, contacts)
        assert len(faces) == 4
        assert_partition(foil, faces)
        # The exact intersection of two random lines need not fit in a double.
        for face in faces:
            interior = face.buffer(-1e-6)
            assert all(interior.disjoint(c) for c in contacts)


def test_underflowing_contact_fails_loudly(foil):
    contact = sh.LineString([(0, 0), (1e-305, 2e-305)])
    assert foil.contains(contact)
    with pytest.raises(AssumptionViolation, match="contact length") as exc:
        list(_foil_faces(foil, 0, [bridge(contact)]))
    assert exc.value.hypothesis_id == HypothesisId.H10


def test_tiny_diagonal_reaches_both_corners():
    foil = sh.box(0, 0, 1e8, 2e8) - sh.box(1e7, 15e7, 2e7, 16e7)
    corner = sh.LineString([(0, 0), (1e-10, 2e-10)])
    assert list(_foil_faces(foil, 0, [bridge(corner)])) == [foil.normalize()]
    # Keep the tiny span in the interior, outside the corner's tolerance band.
    contact = sh.LineString([(1e-4, 2e-4), (1e-4 + 1e-10, 2e-4 + 2e-10)])
    faces = list(_foil_faces(foil, 0, [bridge(contact)]))
    assert len(faces) == 2
    assert_partition(foil, faces, [contact, sh.LineString([(0, 0), (1e8, 2e8)])])
    assert_no_short_edges(faces)


@pytest.mark.parametrize("start", [(4e6, 2e6), (1e6, 2e6)])
def test_endpoint_one_ulp_inside_diagonal_rim(start):
    foil = sh.Polygon([(0, 0), (8e6, 0), (0, 8e6)]) - sh.box(1e6, 4e6, 2e6, 5e6)
    contact = sh.LineString([start, (4e6, math.nextafter(4e6, 0))])
    faces = list(_foil_faces(foil, 0, [bridge(contact)]))
    assert len(faces) == 2
    assert_partition(foil, faces)
    assert_no_short_edges(faces)
    assert all(face.boundary.buffer(1e-7).covers(contact) for face in faces)


def test_whole_contact_one_ulp_inside_diagonal_rim_is_already_a_seam():
    foil = sh.Polygon([(0, 0), (8e6, 0), (0, 8e6)]) - sh.box(1e6, 4e6, 2e6, 5e6)
    contact = sh.LineString([(2e6, math.nextafter(6e6, 0)), (6e6, math.nextafter(2e6, 0))])
    assert foil.contains(contact)
    assert list(_foil_faces(foil, 0, [bridge(contact)])) == [foil.normalize()]


def test_oblique_edge_reach_includes_interior_tangencies():
    ring = sh.LinearRing([(0, 0), (10, 10), (0, 10)])
    # The line y=5 is within one unit of the diagonal out to x=5 ± sqrt(2).
    assert pdn._covered_by_rings(sh.LineString([(3.6, 5), (6.4, 5)]), [ring], 1)
    assert not pdn._covered_by_rings(sh.LineString([(3.6, 5), (6.42, 5)]), [ring], 1)


def test_two_ulp_rim_edge_needs_no_buffer(monkeypatch):
    x = 5e7
    hole = sh.Polygon([(x, x), (x + 2 * math.ulp(x), x), (6e7, x), (6e7, 6e7), (x, 6e7)])
    foil = sh.box(0, 0, 1e8, 1e8) - hole
    assert foil.is_valid and len(foil.interiors[0].coords) == 6
    y = math.nextafter(x, 0)
    contact = sh.LineString([(5.1e7, y), (5.9e7, y)])
    assert foil.contains(contact)
    monkeypatch.setattr(sh, "buffer", lambda *args, **kwargs: pytest.fail("Unexpected GEOS buffer"))
    assert list(_foil_faces(foil, 0, [bridge(contact)])) == [foil.normalize()]


def assert_seams_near_contacts(foil, contacts):
    faces = split_both_orders(foil, contacts)
    assert len(faces) >= 2
    assert_partition(foil, faces)
    seams = sh.union_all([a.boundary.intersection(b.boundary) for a, b in combinations(faces, 2)])
    # Independent samples on shared edges, allowing one ULP in the distance calculation.
    for contact in contacts:
        for t in (0, 0.25, 0.5, 0.75, 1):
            assert seams.distance(contact.interpolate(t, normalized=True)) <= 1e-6 + math.ulp(1e8)
    return faces


def test_integer_oblique_cuts_through_hole_corner():
    foil = sh.box(0, 0, 1e8, 1e8) - sh.box(5e7, 5e7, 6e7, 6e7)
    rng = random.Random(2608)
    # The first extension hits (5e7, 5e7) with a nearly coincident second vertex.
    steps = [(1_000_000, 5_000_000)]
    steps.extend(rng.sample(range(1_000_000, 20_000_001), 2) for _ in range(200))
    for dx, dy in steps:
        contact = sh.LineString([(5e7 - 2 * dx, 5e7 + 2 * dy), (5e7 - dx, 5e7 + dy)])
        assert len(assert_seams_near_contacts(foil, [contact])) == 2


def test_corner_trim_reserves_seam_headroom():
    foil = sh.box(0, 0, 1e8, 1e8) - sh.box(1e7, 8e7, 2e7, 9e7)
    shift = 3.5 * math.ulp(1e8) * math.sqrt(2)
    contacts = [
        sh.LineString([(x, x + shift), (y, y + shift + 0.98e-6 * math.sqrt(2))])
        for x, y in [(1e7, 2e7), (9e7, 8e7)]
    ]
    assert len(pdn._contact_lines(contacts, 1e-6)) == 1
    assert len(pdn._contact_lines(contacts, 0.5e-6)) == 2
    assert len(assert_seams_near_contacts(foil, contacts)) == 4


def test_near_tolerance_collinear_pairs():
    foil = sh.box(0, 0, 1e8, 1e8) - sh.box(1e7, 8e7, 2e7, 9e7)
    rng = random.Random(2603)
    for _ in range(200):
        shift = rng.uniform(-4, 4) * math.ulp(1e8) * math.sqrt(2)
        a, b, c, d = sorted(rng.sample(range(10_000_000, 90_000_001), 4))
        contacts = []
        for x, y in [(a, b), (d, c)]:
            offset = rng.choice([-1, 1]) * rng.uniform(0.9, 1) * 1e-6 * math.sqrt(2)
            contacts.append(sh.LineString([(x, x + shift), (y, y + shift + offset)]))
        assert_seams_near_contacts(foil, contacts)


def test_distinct_parallel_cuts_cannot_hide_a_sliver():
    foil = sh.box(0, 0, 1e8, 1e8) - sh.box(1e7, 8e7, 2e7, 9e7)
    contacts = [sh.LineString([(1e7, y), (9e7, y)]) for y in (5e7, 5e7 + 1.02e-6)]
    with pytest.raises(AssumptionViolation, match="sliver") as exc:
        list(_foil_faces(foil, 0, [bridge(c) for c in contacts]))
    assert exc.value.hypothesis_id == HypothesisId.H10


def test_cut_stays_straight_past_nearby_hole_vertex():
    foil = sh.box(0, 0, 1e8, 1e8) - sh.box(5e7, 5e7, 6e7, 6e7)
    offset = 0.4 * 1e-6
    contact = sh.LineString([(4e7, 6e7 - offset), (6e7, 4e7 - offset)])
    faces = assert_single_seam(foil, [contact])
    seam = faces[0].boundary.intersection(faces[1].boundary)
    assert seam.distance(sh.Point(5e7, 5e7)) == pytest.approx(offset / math.sqrt(2), abs=3e-8)
    assert sum(len(p.interiors) for p in faces) == 1


@pytest.mark.parametrize("ends", [[(1, 11), (3, 9)], [(1, 7), (3, 7)], [(1, 1), (3, 3)]])
def test_extension_grazes_or_crosses_hole(ends):
    foil = sh.box(0, 0, 12, 12) - sh.box(6, 6, 8, 8)
    contact = sh.LineString(ends)
    faces = list(_foil_faces(foil, 0, [bridge(contact)]))
    assert len(faces) == 2
    assert_partition(foil, faces, [contact])


def test_hole_edge_is_already_a_seam(foil):
    contact = sh.LineString([(1.5, 3.5), (2.5, 3.5)])
    assert foil.boundary.covers(contact)
    assert list(_foil_faces(foil, 0, [bridge(contact)])) == [foil.normalize()]


def test_multipolygon_only_splits_active_perforated_parts(foil):
    other = sh.box(20, 0, 32, 12) - sh.box(21, 1, 22, 2)
    solid = sh.box(40, 0, 52, 12)
    shape = sh.MultiPolygon([foil, other, solid])
    contacts = [sh.LineString([(4, 5), (7, 5)]), sh.LineString([(27, 2), (27, 9)])]
    faces = split_both_orders(shape, [*contacts, sh.LineString([(44, 3), (44, 7)])])
    assert len(faces) == 5
    assert solid.normalize() in faces
    assert_partition(shape, faces, contacts)


def test_ring_start_rotation_is_deterministic(foil):
    def rotate(ring):
        points = list(ring.coords)[:-1]
        return points[1:] + points[:1]

    rotated = sh.Polygon(rotate(foil.exterior), [rotate(r) for r in foil.interiors])
    bridges = [bridge(sh.LineString([(3, 3), (7, 7)])), bridge(sh.LineString([(5, 4), (5, 7)]))]
    assert [f.wkb for f in _foil_faces(foil, 0, bridges)] == [f.wkb for f in _foil_faces(rotated, 0, bridges)]


@pytest.mark.parametrize(
    "bad",
    [
        [],
        [(4, 5, 0), (4, 5, 0), (7, 5, 3), (4, 5, 3)],
        [(4, 5, 0), (5, 5, 0), (7, 5, 0), (7, 5, 3), (4, 5, 3)],
        [(4, 5, 0), (7, 5, 0), (7, 5, 2), (4, 5, 3)],
    ],
)
def test_degenerate_bridges_leave_foil_unchanged(foil, bad):
    assert list(_foil_faces(foil, 0, [bad])) == [foil.normalize()]


@pytest.mark.parametrize(
    "pieces, reason",
    [
        ([sh.Point(0, 0)], "Invalid"),
        ([sh.Polygon([(0, 0), (3, 3), (0, 2), (2, 0)])], "Invalid"),
        ([sh.box(0, 0, 12, 12)], "Missing"),
        ([sh.box(0, 0, 11, 12)], "area"),
        ([sh.box(0, 0, 1e-10, 12), sh.box(1e-10, 0, 12, 12)], "sliver"),
        ([sh.box(0, 0, 5, 12), sh.box(5, 0, 12, 12)], "Embedded"),
        ([sh.box(0, 0, 5, 12), sh.box(5, 0, 12, 6), sh.box(5, 6, 12, 12)], "nonconformal"),
    ],
)
def test_bad_split_fails_h10(monkeypatch, pieces, reason):
    hole = sh.box(1, 8, 3, 10)
    foil = sh.box(0, 0, 12, 12) - hole
    # Keep the original hole in the simulated splitter output.
    result = sh.GeometryCollection([p - hole if p.is_valid else p for p in pieces])
    monkeypatch.setattr(pdn, "split", lambda part, cuts: result)
    contacts = [sh.LineString([(5, 1), (5, 11)]), sh.LineString([(7, 6), (10, 6)])]
    with pytest.raises(AssumptionViolation, match=reason) as exc:
        list(_foil_faces(foil, 0, [bridge(c) for c in contacts]))
    assert exc.value.hypothesis_id == HypothesisId.H10


def test_perforated_foil_with_roundoff_at_clipped_endpoint(foil):
    # An interior contact constructed in a smaller window can extend a
    # fraction of a nanometre past the re-intersected foil boundary.
    line = sh.LineString([(-1e-9, 5), (8, 5)])
    faces = list(_foil_faces(foil, 0, [bridge(line)]))
    assert len(faces) == 2
    assert_partition(foil, faces, [sh.LineString([(0, 5), (8, 5)])])
