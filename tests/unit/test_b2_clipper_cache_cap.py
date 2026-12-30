"""Exercise cache admission and isolation with real integer-nm Clipper2 operations."""

from unittest.mock import patch

import pytest

from geometry_compiler import clipper2_bridge as clip


def box(x, y=0, width=8, height=8):
    return ((x, y), (x + width, y), (x + width, y + height), (x, y + height))


def subdivided_box(x, vertices):
    # Extra integer points on the bottom edge increase input size without changing the box.
    return tuple((x + i, 0) for i in range(vertices - 2)) + ((x + vertices - 3, 8), (x, 8))


def boolean_keys():
    return {key for key in clip.compile_cache() if key[0] == "boolean"}


def test_medium_difference_hits_and_isolates_every_mutable_list():
    subjects = [box(i * 10) for i in range(40)]
    clips = [box(2, 2, 4, 4)]
    expected = clip.clipper2_difference(subjects, clips)
    with clip.geometry_session(), patch.object(clip, "_read", wraps=clip._read) as read:
        for _ in range(3):
            result = clip.clipper2_difference(subjects, clips)
            assert result == expected
            result[0].exterior.clear()
            result[0].holes[0].clear()
            result[0].holes.clear()
            result.clear()
        assert read.call_count == 1


@pytest.mark.parametrize(
    "rings, vertices, cached",
    [(32, 4, False), (33, 4, True), (1024, 4, True), (1025, 4, False), (64, 512, True), (64, 513, False)],
)
def test_input_limits_across_both_operands(rings, vertices, cached):
    # Keep the output small so only the input controls admission.
    subjects = [subdivided_box(0, vertices)]
    clips = [subdivided_box(2_000 * i, vertices) for i in range(rings - 1)]
    expected = clip.clipper2_intersection(subjects, clips)
    assert len(expected) == 1
    with clip.geometry_session(), patch.object(clip, "_read", wraps=clip._read) as read:
        for _ in range(2):
            assert clip.clipper2_intersection(subjects, clips) == expected
        assert read.call_count == (1 if cached else 2)


@pytest.mark.parametrize("bars, vertex_limit", [(33, 32_768), (20, 1_024)])
def test_output_limits_include_holes(monkeypatch, bars, vertex_limit):
    # A grid of 2n bars creates (n-1)**2 holes. Lower just the vertex budget
    # in the second case to isolate vertex overflow below the ring limit.
    monkeypatch.setattr(clip, "_MAX_BOOLEAN_VERTICES", vertex_limit)
    span = (bars - 1) * 10 + 2
    grid = [box(10 * i, 0, 2, span) for i in range(bars)]
    grid.extend(box(0, 10 * i, span, 2) for i in range(bars))
    expected = clip.clipper2_union(grid)
    assert len(expected) == 1 and len(expected[0].holes) == (bars - 1) ** 2
    with clip.geometry_session():
        assert clip.clipper2_union(grid) == expected
        assert not boolean_keys()


def test_boolean_capacity_keeps_old_entries_and_skips_new_ones():
    subjects = [box(10 * i) for i in range(32)]
    with clip.geometry_session():
        for i in range(256):
            clip.clipper2_intersection(subjects, [box(i)])
        original = boolean_keys()
        assert len(original) == 256
        with patch.object(clip, "_read", wraps=clip._read) as read:
            for _ in range(2):
                clip.clipper2_intersection(subjects, [box(0)])
                clip.clipper2_intersection(subjects, [box(256)])
            assert read.call_count == 2
        assert boolean_keys() == original


def test_ring_cache_limits_both_orientations():
    large = subdivided_box(0, 4_097)
    expected = clip.materialize(large)
    with clip.geometry_session():
        cache = clip.compile_cache()
        assert clip.materialize(large) == expected
        assert not cache
        clip.materialize(subdivided_box(0, 4_096))
        assert len(cache) == 2
        for i in range(8_191):
            clip.materialize(box(i))
        assert len(cache) == 16_384
        clip.materialize(box(8_191))
        assert len(cache) == 16_384
        assert (box(0), False) in cache and (box(8_191), False) not in cache
