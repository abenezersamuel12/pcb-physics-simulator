"""Port contacts on perforated Palace conductor sheets."""

import pytest
import shapely as sh

from field_extractor.pdn_palace_3d import _foil_faces, _vertical


@pytest.fixture
def foil():
    holes = [sh.box(x - 0.5, y - 0.5, x + 0.5, y + 0.5) for x, y in [(2, 4), (6, 2), (6, 10), (10, 8)]]
    return sh.box(0, 0, 12, 12).difference(sh.union_all(holes))


def bridge(contact):
    return _vertical(contact, 3, 0, {}, {})


def assert_partition(foil, faces, contacts):
    assert all(face.is_valid and face.area > 0 for face in faces)
    assert sum(face.area for face in faces) == pytest.approx(foil.area, rel=0, abs=1e-12)
    assert sh.union_all(faces).equals(foil)
    for contact in contacts:
        assert sum(face.boundary.covers(contact) for face in faces) == 2
        assert all(face.relate_pattern(contact, "F********") for face in faces)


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
