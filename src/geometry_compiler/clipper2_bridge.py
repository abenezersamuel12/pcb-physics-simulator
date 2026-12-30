"""Binding for native/clipper2_cabi.cpp. Native operations use signed integer nm."""

from __future__ import annotations

import ctypes as C
import math
import os
from array import array
from contextlib import contextmanager
from contextvars import ContextVar
from fractions import Fraction
from functools import lru_cache
from itertools import chain
from pathlib import Path

import numpy as np
from pydantic import TypeAdapter
from shapely import Polygon, make_valid

from schemas.board_ir import PointNm
from schemas.canonical_board import IntPolygonNm
from schemas.errors import (
    AssumptionViolation,
    CandidateViolation,
    CandidateViolationCode,
    HypothesisId,
    InfraViolation,
    InfraViolationCode,
)

_I, _L, _D = C.c_int32, C.c_int64, C.c_double
_PTR = C.POINTER(_L)
_PATHS = [_I, C.POINTER(_I), _PTR]
_points = TypeAdapter(list[PointNm])
_ROOT = Path(__file__).resolve().parents[2]


def _locations():
    yield Path("/opt/clipper2/libclipper2_nm.so")
    paths = [".local/native/libclipper2_nm.so", ".local/native/libclipper2_nm.dylib"]
    for path in paths:
        yield _ROOT / path
    link = _ROOT / ".git"
    if link.is_file():
        gitdir = _ROOT / link.read_text().strip().removeprefix("gitdir: ")
        common = gitdir / "commondir"
        if common.is_file():
            for path in paths:
                yield (gitdir / common.read_text().strip()).resolve().parent / path


@lru_cache(maxsize=4)
def _library(override):
    errors = []
    for path in [Path(override)] if override else _locations():
        try:
            lib = C.CDLL(str(path))
            for function, args in (
                (lib.clipper2_boolean_polytree64, [_I, _I, *_PATHS, *_PATHS, _PTR]),
                (lib.clipper2_inflate_polytree64, [*_PATHS, _D, _I, _I, _D, _PTR]),
            ):
                function.argtypes = args
                function.restype = _PTR
            lib.clipper2_free_buffer.argtypes = [_PTR]
            lib.clipper2_free_buffer.restype = None
            return lib
        except (OSError, AttributeError) as exc:
            errors.append(str(exc))
    raise InfraViolation(InfraViolationCode.IV_OUTAGE, "Clipper2 unavailable", {"errors": errors})


_MAX_RING_VERTICES = 4_096
_MAX_RING_ENTRIES = 16_384
_MAX_BOOLEAN_RINGS = 1_024
_MAX_BOOLEAN_VERTICES = 32_768
_MAX_BOOLEAN_ENTRIES = 256


class _SessionCache(dict):
    """Track independent budgets without scanning the shared geometry cache."""

    def __init__(self):
        super().__init__()
        self.ring_entries = 0
        self.boolean_entries = 0


_session = ContextVar("rings", default=None)


@contextmanager
def geometry_session():
    reset = _session.set(_SessionCache())
    try:
        yield
    finally:
        _session.reset(reset)


def compile_cache():
    return _session.get()


def _orient(coords, hole):
    # Keep products and their sum in Python integers, even for packed strokes.
    area = sum(x * v - y * u for (x, y), (u, v) in zip(coords, coords[1:] + coords[:1]))
    if not area:
        raise CandidateViolation(CandidateViolationCode.CV_SCHEMA, "Zero-area path")
    return coords[:1] + coords[:0:-1] if (area < 0) != hole else coords


def materialize(coords, hole=False, reference=None):
    """Orient a native int64 path before allocating any schema objects."""
    if len(coords) < 3:
        raise CandidateViolation(CandidateViolationCode.CV_SCHEMA, "Degenerate path")
    start = coords.index(min(coords))
    coords = coords[start:] + coords[:start]
    cache = _session.get() if len(coords) <= _MAX_RING_VERTICES else None
    if cache is not None and (points := cache.get((coords, hole))) is not None:
        return list(points)
    coords = _orient(coords, hole)
    if cache is not None and (points := cache.get((coords, hole))) is not None:
        return list(points)
    if reference is not None:
        # Bores can change just a few vertices of a very long boundary.
        # Share only frozen points with identical integer coordinates.
        points = list(map(reference.get, coords))
        missing = [i for i, p in enumerate(points) if p is None]
        if not missing:
            return points
        new = _points.validate_python([{"x_nm": coords[i][0], "y_nm": coords[i][1]} for i in missing])
        for i, p in zip(missing, new, strict=True):
            points[i] = p
    else:
        # Pydantic's compiled bulk validator avoids a Python __init__ per point.
        points = _points.validate_python([{"x_nm": x, "y_nm": y} for x, y in coords])
    # Reserve space for both orientations. Existing entries stay usable when full.
    if cache is not None and cache.ring_entries + 2 <= _MAX_RING_ENTRIES:
        cache[coords, hole] = points
        cache[coords[:1] + coords[:0:-1], not hole] = points[:1] + points[:0:-1]
        cache.ring_entries += 2
    return points.copy()


def _area2(ring):
    return sum(a.x_nm * b.y_nm - a.y_nm * b.x_nm for a, b in zip(ring, ring[1:] + ring[:1]))


def polygon_area_nm2(polygon: IntPolygonNm) -> int | Fraction:
    """Keep half-nm² triangles exact until aggregation into integer schema fields."""
    twice = abs(_area2(polygon.exterior)) - sum(abs(_area2(h)) for h in polygon.holes)
    return Fraction(twice, 2) if twice % 2 else twice // 2


def _key(ring):
    return tuple((p.x_nm, p.y_nm) for p in ring)


def _ring(points, hole=False):
    if points and points[0] == points[-1]:
        points = points[:-1]
    signed = _area2(points)
    if not signed:
        raise CandidateViolation(CandidateViolationCode.CV_SCHEMA, "Degenerate polygon ring")
    if (signed < 0) != hole:
        points = points[::-1]
    keys = _key(points)
    low = min(keys)
    starts = [i for i, v in enumerate(keys) if v == low]
    start = starts[0] if len(starts) == 1 else min(starts, key=lambda i: keys[i:] + keys[:i])
    return points[start:] + points[:start]


def canonical_polygon(exterior, holes=()):
    return IntPolygonNm(exterior=_ring(exterior), holes=sorted((_ring(h, True) for h in holes), key=_key))


def _pack(paths):
    return _pack_xy([_key(p) for p in paths])


class PackedPath:
    """One validated, canonical CCW stroke. Only temporary inputs use this representation."""

    __slots__ = ("values",)

    def __init__(self, coords):
        self.values = _flat(coords)

    def __len__(self):
        return len(self.values) // 2

    def polygon(self):
        return Polygon(np.frombuffer(self.values, dtype=np.int64).reshape(-1, 2))


def _flat(path):
    if isinstance(path, PackedPath):
        return path.values
    values = array("q")
    for x, y in path:
        if max(abs(x), abs(y)) >= 1 << 61:
            raise CandidateViolation(
                CandidateViolationCode.CV_SCHEMA, "Coordinate outside Clipper2 safe range"
            )
        values.append(x)
        values.append(y)
    return values


def _pack_xy(paths):
    lengths = (_I * len(paths))(*(len(p) for p in paths))
    if any(isinstance(p, PackedPath) for p in paths):
        values = array("q")
        for path in paths:
            values.extend(_flat(path))
        return len(paths), lengths, (_L * len(values)).from_buffer(values)
    values = list(chain.from_iterable(chain.from_iterable(paths)))
    if any(abs(v) >= 1 << 61 for v in values):
        raise CandidateViolation(CandidateViolationCode.CV_SCHEMA, "Coordinate outside Clipper2 safe range")
    return len(paths), lengths, (_L * len(values)).from_buffer(array("q", values))


def _simple_parts(poly):
    """Split only native output pinches, never repair input geometry.

    Use a local origin for GEOS so boards translated past 2**53 retain their
    lattice spacing. Valid polygons keep their original int64 paths untouched.
    """
    origin = poly.exterior[0]
    x0, y0 = origin.x_nm, origin.y_nm

    def local(ring):
        return [(p.x_nm - x0, p.y_nm - y0) for p in ring]

    shape = Polygon(local(poly.exterior), [local(h) for h in poly.holes])
    if shape.is_valid:
        return [poly]

    def path(ring, hole=False):
        coords = []
        for x, y in list(ring.coords)[:-1]:
            if not x.is_integer() or not y.is_integer() or max(abs(x), abs(y)) >= 2**53:
                raise AssumptionViolation(HypothesisId.H05, "Inexact intersection in Clipper output")
            coords.append((x0 + int(x), y0 + int(y)))
        return materialize(tuple(coords), hole)

    split = make_valid(shape)
    if split.geom_type not in ("Polygon", "MultiPolygon") or not split.is_valid or split.is_empty:
        raise AssumptionViolation(HypothesisId.H05, "Non-polygonal Clipper pinch")
    parts = [
        IntPolygonNm(
            exterior=path(piece.exterior), holes=sorted((path(h, True) for h in piece.interiors), key=_key)
        )
        for piece in (split.geoms if split.geom_type == "MultiPolygon" else [split])
    ]
    if sum(map(polygon_area_nm2, parts)) != polygon_area_nm2(poly):
        raise AssumptionViolation(HypothesisId.H05, "Splitting Clipper pinch changed copper area")
    return parts


def _read(lib, fn, *args, compact=False, reference=None):
    length = _L()
    ptr = fn(*args, C.byref(length))
    try:
        if not ptr or length.value < 1:
            raise InfraViolation(InfraViolationCode.IV_OUTAGE, "Clipper2 returned no result")
        # A single simple exterior needs no schema objects until it survives
        # the Boolean. Pinches, holes and split outputs take the usual path.
        if (
            compact
            and length.value >= 9
            and ptr[0] == 1
            and 3 + 2 * ptr[1] == length.value
            and ptr[length.value - 1] == 0
        ):
            values = iter(ptr[2 : length.value - 1])
            coords = tuple(zip(values, values))
            start = coords.index(min(coords))
            coords = _orient(coords[start:] + coords[:start], False)
            x0, y0 = coords[0]
            if Polygon([(x - x0, y - y0) for x, y in coords]).is_valid:
                return [PackedPath(coords)]
        data = iter(ptr[: length.value])

        def count():
            n = next(data)
            if n < 0 or n > length.value:
                raise ValueError("bad length")
            return n

        def path(hole=False):
            return materialize(tuple((next(data), next(data)) for _ in range(count())), hole, reference)

        polygons = []
        for _ in range(count()):
            ext = path()
            poly = IntPolygonNm.model_construct(
                exterior=ext, holes=sorted((path(True) for _ in range(count())), key=_key)
            )
            polygons.extend(_simple_parts(poly))
        if next(data, None) is not None:
            raise ValueError("trailing data")
        return sorted(polygons, key=lambda p: (_key(p.exterior), tuple(map(_key, p.holes))))
    except (StopIteration, ValueError) as exc:
        raise InfraViolation(InfraViolationCode.IV_OUTAGE, "Malformed Clipper2 buffer") from exc
    finally:
        if ptr:
            lib.clipper2_free_buffer(ptr)


def _fits_boolean_output(polygons):
    rings = vertices = 0
    for polygon in polygons:
        rings += 1 + len(polygon.holes)
        if rings > _MAX_BOOLEAN_RINGS:
            return False
        vertices += len(polygon.exterior) + sum(map(len, polygon.holes))
        if vertices > _MAX_BOOLEAN_VERTICES:
            return False
    return True


def _boolean(op, subjects, clips=(), reference=None):
    lib = _library(os.getenv("CLIPPER2_LIB_PATH"))
    cache = _session.get()

    def oriented(ring, hole):
        if cache is not None and len(ring) <= _MAX_RING_VERTICES:
            coords = _key(ring)
            if (coords, hole) in cache:
                return coords
        return _key(_ring(ring, hole))

    def paths(polys):
        out = []
        for p in polys:
            # Generated disc templates are already CCW and canonical.
            if isinstance(p, (tuple, PackedPath)):
                out.append(p)
                continue
            out.append(oriented(p.exterior, False))
            out.extend(oriented(h, True) for h in p.holes)
        # Flattening pairs preserves signed numeric lexicographic order.
        if any(isinstance(path, PackedPath) for path in out):
            return tuple(sorted(out, key=_flat))
        return tuple(sorted(out))

    def _copy_polygons(polys):
        return [
            IntPolygonNm.model_construct(exterior=p.exterior.copy(), holes=[h.copy() for h in p.holes])
            for p in polys
        ]

    left, right = paths(subjects), paths(clips)
    # Reject large inputs before hashing their coordinates, even on lookup.
    key = None
    if (
        cache is not None
        and not any(isinstance(p, PackedPath) for p in chain(left, right))
        and 32 < len(left) + len(right) <= _MAX_BOOLEAN_RINGS
        and sum(map(len, chain(left, right))) <= _MAX_BOOLEAN_VERTICES
    ):
        key = ("boolean", op, left, right)
        if (cached := cache.get(key)) is not None:
            return _copy_polygons(cached)
    result = _read(
        lib, lib.clipper2_boolean_polytree64, op, 0, *_pack_xy(left), *_pack_xy(right), reference=reference
    )
    if key is not None and cache.boolean_entries < _MAX_BOOLEAN_ENTRIES and _fits_boolean_output(result):
        cache[key] = result
        cache.boolean_entries += 1
        return _copy_polygons(result)
    return result


def clipper2_union(polygons: list[IntPolygonNm]) -> list[IntPolygonNm]:
    return _boolean(0, polygons)


def clipper2_difference(subjects, clips, *, pre_drill=()) -> list[IntPolygonNm]:
    # Bound the point index to one region, even after the ring cache fills.
    reference = None
    if pre_drill:
        reference = {
            (p.x_nm, p.y_nm): p for poly in pre_drill for ring in (poly.exterior, *poly.holes) for p in ring
        }
    return _boolean(1, subjects, clips, reference)


def clipper2_intersection(subjects: list[IntPolygonNm], clips: list[IntPolygonNm]) -> list[IntPolygonNm]:
    return _boolean(2, subjects, clips)


def clipper2_inflate_paths(
    paths: list[list[PointNm]],
    delta_nm: int,
    *,
    end_type: int = 1,
    join_type: int = 0,
    arc_tolerance_nm: float = 50.0,
    compact: bool = False,
) -> list[IntPolygonNm | PackedPath]:
    lib = _library(os.getenv("CLIPPER2_LIB_PATH"))
    if (
        type(delta_nm) is not int
        or abs(delta_nm) >= 1 << 61
        or end_type not in range(4)
        or join_type not in range(3)
        or not math.isfinite(arc_tolerance_nm)
        or arc_tolerance_nm < 0
    ):
        raise CandidateViolation(CandidateViolationCode.CV_SCHEMA, "Invalid Clipper2 offset parameters")
    return _read(
        lib,
        lib.clipper2_inflate_polytree64,
        *_pack(paths),
        delta_nm,
        join_type,
        end_type,
        arc_tolerance_nm,
        compact=compact,
    )
