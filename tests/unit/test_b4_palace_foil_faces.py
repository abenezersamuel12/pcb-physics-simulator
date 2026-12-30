"""Port contacts on perforated Palace conductor sheets."""

from itertools import combinations, pairwise
import math
import random

import pytest
import shapely as sh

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
    assert all(isinstance(f, sh.Polygon) and f.is_valid and f.area > 1e-9 * foil.area for f in faces)
    assert math.fsum(f.area for f in faces) == pytest.approx(foil.area, rel=0, abs=2 * math.ulp(foil.area))
    assert sh.union_all(faces).equals(foil)
    assert all(a.intersection(b).area == 0 for a, b in combinations(faces, 2))
    assert sh.coverage_is_valid(faces)  # Shared edges must have matching vertices.
    for contact in contacts:
        assert sum(face.boundary.covers(contact) for face in faces) == 2
        assert all(face.relate_pattern(contact, "F********") for face in faces)


def split_both_orders(foil, contacts):
    bridges = [bridge(c) for c in contacts]
    faces = list(_foil_faces(foil, 0, bridges))
    assert [f.wkb for f in faces] == [f.wkb for f in _foil_faces(foil, 0, bridges[::-1])]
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
        (12, [(1, 1), (4, 2)], [(7, 3), (10, 4)]),
        (12, [(1, 1), (4, 3)], [(7, 5), (10, 7)]),
        (12, [(1, 1), (7, 3)], [(10, 4), (4, 2)]),
        (1e8, [(7e6, 3e6), (14e6, 6e6)], [(56e6, 24e6), (63e6, 27e6)]),
    ],
)
def test_collinear_contacts_share_one_continuous_cut(size, first, second):
    foil = sh.box(0, 0, size, size) - sh.box(1, size - 3, 2, size - 2)
    contacts = [sh.LineString(first), sh.LineString(second)]
    faces = split_both_orders(foil, contacts)
    assert len(faces) == 2
    span = sh.LineString([min(first + second), max(first + second)])
    assert_partition(foil, faces, [*contacts, span])
    if size == 1e8:
        assert_no_short_edges(faces)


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
    contact = sh.LineString([(0, 0), (1e-10, 2e-10)])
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
