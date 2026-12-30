"""Expand analytic arcs and board outlines on the integer nanometre lattice."""

from math import asin, atan2, ceil, hypot, isfinite, sin, sqrt, tau

from shapely import LineString, Point, Polygon

from schemas.board_ir import ArcSegmentNm, BoardOutline, PointNm
from schemas.errors import CandidateViolation, CandidateViolationCode

CHORD_SAGITTA_NM = 45


def _invalid(reason):
    raise CandidateViolation(CandidateViolationCode.CV_SCHEMA, reason)


def point(x: float, y: float) -> PointNm:
    return PointNm(x_nm=round(x), y_nm=round(y))


def xy(p: PointNm) -> tuple[int, int]:
    return p.x_nm, p.y_nm


def check_precision(points, margin=0):
    if any(abs(v) + margin >= 2**52 for p in points for v in xy(p)):
        _invalid("Coordinate exceeds 1 nm predicate precision")


def _steps(radius, angle, sagitta_nm):
    # sagitta = 2*r*sin(step/4)^2. Leave headroom for lattice rounding.
    step = 4 * asin(sqrt(min(0.01, sagitta_nm / (2 * radius))))
    if not step or abs(angle) / step > 1_000_000:
        raise CandidateViolation(CandidateViolationCode.CV_COMPLEXITY, "Excessive arc sweep")
    return max(1, ceil(abs(angle) / step))


def arc_points(arc: ArcSegmentNm, *, sagitta_nm: float = CHORD_SAGITTA_NM) -> list[PointNm]:
    """Sample through the midpoint. Sagitta controls chord error before integer rounding."""
    check_precision((arc.start, arc.mid, arc.end))
    x, y = xy(arc.start)
    ax, ay = arc.mid.x_nm - x, arc.mid.y_nm - y
    bx, by = arc.end.x_nm - x, arc.end.y_nm - y
    det = 2 * (ax * by - ay * bx)
    if not det:
        _invalid("Arc requires three non-collinear points")
    if not isfinite(sagitta_nm) or sagitta_nm <= 0:
        _invalid("Arc sagitta must be finite and positive")
    a, b = ax * ax + ay * ay, bx * bx + by * by
    cx, cy = (a * by - b * ay) / det, (b * ax - a * bx) / det
    radius = hypot(cx, cy)
    direction = 1 if det > 0 else -1
    result = [arc.start]
    for target in (arc.mid, arc.end):
        start = result[-1]
        ux, uy = start.x_nm - x - cx, start.y_nm - y - cy
        vx, vy = target.x_nm - x - cx, target.y_nm - y - cy
        sweep = direction * ((direction * atan2(ux * vy - uy * vx, ux * vx + uy * vy)) % tau)
        n = _steps(radius, sweep, sagitta_nm)
        for i in range(1, n):
            theta = sweep * i / n
            # Evaluate displacement relative to the endpoint even on shallow arcs.
            dc = -2 * sin(theta / 2) ** 2
            result.append(
                point(
                    start.x_nm + round(ux * dc - uy * sin(theta)),
                    start.y_nm + round(uy * dc + ux * sin(theta)),
                )
            )
        result.append(target)
    return result


def expanded_outline(outline: BoardOutline) -> BoardOutline:
    """Replace chords or pre-flight samples, including arcs across the ring seam."""
    if outline.analytic_arcs:
        outline = _expand_arcs(outline)
    for ring in (outline.outer_ring, *outline.cutouts):
        check_precision(ring)
        if len(ring) < 3:
            _invalid("Outline ring requires at least three vertices")
        polygon = Polygon(list(map(xy, ring)))
        if not polygon.is_valid or polygon.area <= 0:
            _invalid("Outline ring must be a simple polygon with positive area")
    return outline


def _expand_arcs(outline):
    rings = [outline.outer_ring, *outline.cutouts]
    positions = [{p: i for i, p in enumerate(ring)} for ring in rings]
    replacements = [{} for _ in rings]
    for arc in outline.analytic_arcs:
        path = arc_points(arc)
        curve = LineString(list(map(xy, path)))
        for ring, index, edits in zip(rings, positions, replacements):
            if arc.start not in index or arc.end not in index:
                continue
            start, end = index[arc.start], index[arc.end]
            # Polygonization may reverse a ring or retain intermediate points.
            # Prefer the sampled arc over its closing chord on a D-shaped ring.
            choices = [(start, end, path), (end, start, path[::-1])]
            choices.sort(key=lambda item: (item[1] - item[0]) % len(ring) == 1)
            for i, j, vertices in choices:
                span = (j - i) % len(ring)
                if any(
                    curve.distance(Point(xy(ring[(i + k) % len(ring)]))) > CHORD_SAGITTA_NM + 2
                    for k in range(1, span)
                ):
                    continue
                # A matched span cannot fall back to its closing chord on conflict.
                if any((i + k) % len(ring) in edits for k in range(span)):
                    _invalid("Overlapping analytic arcs on outline")
                edits[i] = vertices[:-1]
                for k in range(1, span):
                    edits[(i + k) % len(ring)] = ()
                break
            else:
                _invalid("Analytic arc does not follow an outline edge")
            break
        else:
            _invalid("Analytic arc endpoints missing from outline")

    outer, *cuts = [
        [v for i, p in enumerate(ring) for v in edits.get(i, (p,))]
        for ring, edits in zip(rings, replacements)
    ]
    return outline.model_copy(update=dict(outer_ring=outer, cutouts=cuts, analytic_arcs=[]))
