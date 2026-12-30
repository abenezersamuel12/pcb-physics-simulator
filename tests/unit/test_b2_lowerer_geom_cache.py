"""Check Shapely cache admission against directly constructed polygon bytes."""

from unittest.mock import patch

import pytest
from shapely import Polygon

from geometry_compiler import clipper2_bridge as clip
from geometry_compiler import lowerer
from schemas.canonical_board import IntPolygonNm


def box(x):
    return ((x, 0), (x + 8, 0), (x + 8, 8), (x, 8))


def test_small_polygon_shares_cached_shape_across_input_types():
    coords = box(0)
    poly = IntPolygonNm(exterior=clip.materialize(coords))
    with clip.geometry_session():
        shape = lowerer.geometry(coords)
        assert shape.wkb == Polygon(coords).wkb
        assert lowerer.geometry(poly) is shape
        assert clip.compile_cache()["geometry", (coords, ())] is shape


@pytest.mark.parametrize(
    "shell_vertices, hole_count, cached",
    [
        (4, 63, True),
        (4, 64, False),
        (4_092, 1, True),
        (4_093, 1, False),
        (5_000, 0, False),
    ],
)
def test_polygon_limits_include_exterior_and_holes(shell_vertices, hole_count, cached):
    # Subdivide the bottom edge without changing the footprint.
    shell = tuple((x, 0) for x in range(shell_vertices - 3)) + ((6_000, 0), (6_000, 8), (0, 8))
    holes = [((x, 2), (x, 6), (x + 4, 6), (x + 4, 2)) for x in range(1, 10 * hole_count, 10)]
    poly = IntPolygonNm(
        exterior=clip.materialize(shell),
        holes=[clip.materialize(h, hole=True) for h in holes],
    )
    expected = Polygon(shell, holes)
    with clip.geometry_session(), patch.object(lowerer, "compile_cache", wraps=clip.compile_cache) as lookup:
        first = lowerer.geometry(poly)
        second = lowerer.geometry(poly)
        assert first.is_valid
        assert first.wkb == second.wkb == expected.wkb
        assert (first is second) == cached
        if not cached:
            lookup.assert_not_called()
            assert not clip.compile_cache()


@pytest.mark.parametrize("vertices, cached", [(4_096, True), (5_000, False)])
def test_tuple_vertex_limit(vertices, cached):
    coords = tuple((x, 0) for x in range(vertices - 2)) + ((vertices - 3, 8), (0, 8))
    with clip.geometry_session():
        shape = lowerer.geometry(coords)
        assert shape.is_valid and shape.wkb == Polygon(coords).wkb
        assert (lowerer.geometry(coords) is shape) == cached
        assert bool(clip.compile_cache()) == cached


def test_geometry_capacity_preserves_hits_and_independent_clipper_budgets():
    subjects = [box(10 * i) for i in range(33)]
    with clip.geometry_session():
        cache = clip.compile_cache()
        result = clip.clipper2_union(subjects)
        ring_count = cache.ring_entries
        assert ring_count > 0 and cache.boolean_entries == 1

        first = lowerer.geometry(box(0))
        assert lowerer.geometry(box(0)) is first
        for i in range(1, 8_192):
            lowerer.geometry(box(i))
        overflow = box(8_192)
        assert lowerer.geometry(overflow) is not lowerer.geometry(overflow)
        assert lowerer.geometry(box(0)) is first
        assert sum(key[0] == "geometry" for key in cache) == 8_192
        assert (cache.ring_entries, cache.boolean_entries) == (ring_count, 1)

        assert clip.clipper2_union(subjects) == result
        clip.materialize(overflow)
        assert (cache.ring_entries, cache.boolean_entries) == (ring_count + 2, 1)

    with clip.geometry_session():
        assert lowerer.geometry(overflow) is lowerer.geometry(overflow)
