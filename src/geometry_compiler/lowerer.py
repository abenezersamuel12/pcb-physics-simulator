"""Physical BoardIR lowering. All polygon construction and clipping uses nm."""

from __future__ import annotations

from collections import defaultdict
from functools import lru_cache
from itertools import product
from math import asin, atan2, ceil, cos, hypot, ldexp, pi, radians, sin, sqrt, tau

from shapely import LineString, Point, Polygon, STRtree, box, dwithin, linestrings, prepare, union_all

from schemas.board_ir import ArcSegmentNm, BoardIR, PadSpec, PointNm, TerminalGroupSpec
from schemas.canonical_board import (
    ExactFabView,
    IntPolygonNm,
    LayerNetCopperRegion,
    PreDrillPthShortWitness,
    ResolvedTerminalPad,
    SolverViaBarrel,
)
from schemas.errors import CandidateViolation, CandidateViolationCode

from .clipper2_bridge import (
    canonical_polygon,
    clipper2_difference,
    clipper2_inflate_paths,
    clipper2_intersection,
    clipper2_union,
    compile_cache,
    materialize,
    polygon_area_nm2,
)

PLATED = {"via", "pth_pad", "slot_pth"}
_CHORD_SAGITTA_NM = 45
_MAX_GEOM_CACHE_RINGS = 64
_MAX_GEOM_CACHE_VERTICES = 4_096
_MAX_GEOM_CACHE_ENTRIES = 8_192
# Common azimuths for concentric lands, bores and inward plating.
FAB_CIRCLE_SIDES = 48


def invalid(reason):
    raise CandidateViolation(CandidateViolationCode.CV_SCHEMA, reason)


def point(x, y):
    return PointNm(x_nm=round(x), y_nm=round(y))


def xy(p):
    return p.x_nm, p.y_nm


def _fits_geometry_cache(poly):
    exterior, holes = (poly, ()) if isinstance(poly, tuple) else (poly.exterior, poly.holes)
    if 1 + len(holes) > _MAX_GEOM_CACHE_RINGS:
        return False
    return len(exterior) + sum(map(len, holes)) <= _MAX_GEOM_CACHE_VERTICES


def geometry(poly):
    # Avoid building or hashing a coordinate key for dense hatched planes.
    cache = compile_cache() if _fits_geometry_cache(poly) else None
    if cache is None:
        if isinstance(poly, tuple):
            return Polygon(poly)
        return Polygon(map(xy, poly.exterior), [map(xy, h) for h in poly.holes])

    paths = (
        (poly, ())
        if isinstance(poly, tuple)
        else (tuple(map(xy, poly.exterior)), tuple(tuple(map(xy, h)) for h in poly.holes))
    )
    key = ("geometry", paths)
    if (cached := cache.get(key)) is not None:
        return cached
    shape = Polygon(*paths)
    entries = getattr(cache, "geometry_entries", 0)
    if entries < _MAX_GEOM_CACHE_ENTRIES:
        cache[key] = shape
        cache.geometry_entries = entries + 1
    return shape


def _check_precision(points, margin=0):
    if any(abs(v) + margin >= 2**52 for p in points for v in xy(p)):
        invalid("Coordinate exceeds 1 nm predicate precision")


def checked(exterior, holes=()):
    for ring in (exterior, *holes):
        _check_precision(ring)
    poly = canonical_polygon(exterior, holes)
    if not geometry(poly).is_valid:
        invalid("Invalid copper, pad, drill or outline polygon")
    return poly


def _steps(radius, angle):
    # sagitta = 2*r*sin(step/4)^2. Leave headroom for lattice rounding.
    return max(1, ceil(abs(angle) / (4 * asin(sqrt(min(0.01, _CHORD_SAGITTA_NM / (2 * radius)))))))


@lru_cache(maxsize=32)
def _unit_circle(n):
    return tuple((cos(tau * i / n), sin(tau * i / n)) for i in range(n))


@lru_cache(maxsize=512)
def _offsets(radius, n):
    return tuple(dict.fromkeys((round(radius * x), round(radius * y)) for x, y in _unit_circle(n)))


def circle_xy(center, radius, sides=FAB_CIRCLE_SIDES):
    if radius < 1:
        invalid("Disc radius below 1 nm")
    _check_precision([center], ceil(radius))
    offsets = _offsets(radius, sides)
    x, y = xy(center)
    start = offsets.index(min(offsets))
    return tuple((x + dx, y + dy) for dx, dy in offsets[start:] + offsets[:start])


def disc(center, radius, sides=None):
    coords = circle_xy(center, radius, sides or FAB_CIRCLE_SIDES)
    if sides and len(coords) != sides:
        invalid("Barrel facets collapse on integer grid")
    return IntPolygonNm.model_construct(exterior=materialize(coords), holes=[])


def _check_drill(d):
    if d.drill_diameter_nm < 2:
        invalid(f"Drill {d.drill_id} diameter below 2 nm")


def drill_path(d):
    _check_drill(d)
    if d.slot_outline or d.kind.startswith("slot"):
        return bore(d)
    return circle_xy(d.center, d.drill_diameter_nm / 2)


def _arc_points(arc):
    _check_precision((arc.start, arc.mid, arc.end))
    x, y = xy(arc.start)
    ax, ay = arc.mid.x_nm - x, arc.mid.y_nm - y
    bx, by = arc.end.x_nm - x, arc.end.y_nm - y
    det = 2 * (ax * by - ay * bx)
    if not det:
        invalid("Arc requires three non-collinear points")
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
        n = _steps(radius, sweep)
        if n > 1_000_000:
            raise CandidateViolation(CandidateViolationCode.CV_COMPLEXITY, "Excessive arc sweep")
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


def expanded_outline(outline):
    """Replace chords or pre-flight samples, including arcs across the ring seam."""
    if outline.analytic_arcs:
        outline = _expand_arcs(outline)
    for ring in (outline.outer_ring, *outline.cutouts):
        _check_precision(ring)
        if len(ring) < 3:
            invalid("Outline ring requires at least three vertices")
        polygon = Polygon(list(map(xy, ring)))
        if not polygon.is_valid or polygon.area <= 0:
            invalid("Outline ring must be a simple polygon with positive area")
    return outline


def _expand_arcs(outline):
    rings = [outline.outer_ring, *outline.cutouts]
    positions = [{p: i for i, p in enumerate(ring)} for ring in rings]
    replacements = [{} for _ in rings]
    for arc in outline.analytic_arcs:
        path = _arc_points(arc)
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
                    curve.distance(Point(xy(ring[(i + k) % len(ring)]))) > _CHORD_SAGITTA_NM + 2
                    for k in range(1, span)
                ):
                    continue
                # A matched span cannot fall back to its closing chord on conflict.
                if any((i + k) % len(ring) in edits for k in range(span)):
                    invalid("Overlapping analytic arcs on outline")
                edits[i] = vertices[:-1]
                for k in range(1, span):
                    edits[(i + k) % len(ring)] = ()
                break
            else:
                invalid("Analytic arc does not follow an outline edge")
            break
        else:
            invalid("Analytic arc endpoints missing from outline")

    outer, *cuts = [
        [v for i, p in enumerate(ring) for v in edits.get(i, (p,))]
        for ring, edits in zip(rings, replacements)
    ]
    return outline.model_copy(update=dict(outer_ring=outer, cutouts=cuts, analytic_arcs=[]))


def outline_polygons(outline):
    outline = expanded_outline(outline)
    outer = checked(outline.outer_ring)
    cuts = [checked(r) for r in outline.cutouts] + [checked(s.polygon) for s in outline.milled_slots]
    result = clipper2_difference([outer], cuts)
    if not result:
        invalid("Empty board outline")
    return result


def pad_polygon(pad: PadSpec) -> IntPolygonNm:
    x, y = xy(pad.center)
    w, h = pad.width_nm, pad.height_nm
    theta = radians((pad.rotation_mdeg % 360000) / 1000)
    c, s = cos(theta), sin(theta)

    def rotate(dx, dy):
        return point(x + round(dx * c - dy * s), y + round(dx * s + dy * c))

    if pad.shape == "roundrect" and pad.corner_radius_nm is not None:
        if not 0 <= 2 * pad.corner_radius_nm <= min(w, h):
            invalid(f"Invalid corner_radius_nm for pad {pad.pad_id}")
    if pad.polygon:
        return checked(pad.polygon)
    if pad.shape == "polygon":
        invalid(f"Missing polygon for pad {pad.pad_id}")
    if pad.shape == "circle" or (pad.shape == "oval" and w == h):
        if w != h:
            invalid("Circle pad has unequal diameters")
        return disc(pad.center, w / 2)
    if pad.shape == "roundrect":
        r = min(w, h) / 4 if pad.corner_radius_nm is None else pad.corner_radius_nm
    else:
        r = min(w, h) / 2 if pad.shape == "oval" else 0
    n = 10 if r else 0
    vertices = []
    for k, (sx, sy) in enumerate(((1, 1), (-1, 1), (-1, -1), (1, -1))):
        for j in range(n + 1):
            angle = (k + j / max(1, n)) * pi / 2
            vertices.append(rotate(sx * (w / 2 - r) + r * cos(angle), sy * (h / 2 - r) + r * sin(angle)))
    return checked(list(dict.fromkeys(vertices)))


def primitive_polygons(prim):
    if prim.kind not in ("track", "arc"):
        return [checked(prim.polygon, prim.holes)]
    if not prim.start or not prim.end or not prim.width_nm or prim.width_nm < 2:
        invalid(f"Missing or invalid stroke data for {prim.primitive_id}")
    path = [prim.start, prim.end]
    if prim.kind == "arc":
        if not prim.mid:
            invalid("Arc missing midpoint")
        path = _arc_points(ArcSegmentNm(start=prim.start, mid=prim.mid, end=prim.end))
    elif path[0] == path[1]:
        invalid("Zero length track")
    _check_precision(path, prim.width_nm // 2)
    # A reversed path must use the same round-cap sampling phase.
    if xy(path[0]) > xy(path[-1]):
        path.reverse()
    result = clipper2_inflate_paths(
        [path], prim.width_nm // 2, end_type=1, arc_tolerance_nm=min(40, prim.width_nm / 100)
    )
    if not result:
        invalid(f"Stroke {prim.primitive_id} disappeared")
    return result


def resolve_pad_group(board: BoardIR, terminal: TerminalGroupSpec) -> list[ResolvedTerminalPad]:
    pads = [
        p
        for comp in board.components
        if comp.component_id == terminal.component_id
        for p in comp.pads
        if p.logical_pin_group_id == terminal.logical_pin_group_id
    ]
    if not pads or any(p.net_id != terminal.net_id for p in pads):
        invalid(f"Missing or inconsistent terminal group {terminal.terminal_group_id}")
    return [
        ResolvedTerminalPad(
            terminal_group_id=terminal.terminal_group_id,
            component_id=p.component_id,
            logical_pin_group_id=p.logical_pin_group_id,
            pad_id=p.pad_id,
            net_id=p.net_id,
            layer_ids=p.layer_ids,
            center=p.center,
            polygon=pad_polygon(p),
        )
        for p in sorted(pads, key=lambda p: p.pad_id)
    ]


def span(board, d):
    layers = sorted(
        (layer for layer in board.stackup.layers if layer.kind == "copper"),
        key=lambda layer: (layer.z_bottom_nm, layer.layer_id),
    )
    ids = [layer.layer_id for layer in layers]
    if d.start_layer_id not in ids or d.end_layer_id not in ids:
        invalid(f"Drill {d.drill_id} must end on copper")
    i, j = sorted((ids.index(d.start_layer_id), ids.index(d.end_layer_id)))
    return ids[i : j + 1]


def _slot_facets(points, sides):
    """Keep corners when subdividing straight walls. For dense routed
    contours remove the least-area ear first, subject to the DC witness."""
    exact = checked(points)
    path = exact.exterior.copy()
    if sides is None:
        return path
    while len(path) > sides:

        def loss(i):
            a, b, c = path[i - 2], path[i - 1], path[i]
            return abs((b.x_nm - a.x_nm) * (c.y_nm - a.y_nm) - (c.x_nm - a.x_nm) * (b.y_nm - a.y_nm))

        for i in sorted(range(len(path)), key=loss):
            candidate = path.copy()
            del candidate[i - 1]
            if Polygon(list(map(xy, candidate))).is_valid:
                path = candidate
                break
        else:
            invalid("No simple slot simplification")
    outline = geometry(exact)
    while len(path) < sides:
        path = _subdivide_slot(path, outline)
    return path


def _subdivide_slot(path, outline):
    """Split the longest feasible edge without expanding the exact slot."""

    def length(i):
        a, b = path[i - 1], path[i]
        return (a.x_nm - b.x_nm) ** 2 + (a.y_nm - b.y_nm) ** 2

    def midpoint_choices(a, b):
        total = a + b
        return range(total // 2, (total + 1) // 2 + 1)

    for i in sorted(range(len(path)), key=length, reverse=True):
        a, b = path[i - 1], path[i]
        for x, y in product(midpoint_choices(a.x_nm, b.x_nm), midpoint_choices(a.y_nm, b.y_nm)):
            if (x, y) in (xy(a), xy(b)) or not outline.covers(Point(x, y)):
                continue
            candidate = path[:i] + [point(x, y)] + path[i:]
            if Polygon(list(map(xy, candidate))).is_valid:
                return candidate
    invalid("Plated slot cannot be subdivided on integer grid")


def bore(d, sides=None):
    _check_drill(d)
    if d.slot_outline:
        return checked(_slot_facets(d.slot_outline, sides))
    if d.kind.startswith("slot"):
        invalid(f"Missing slot outline for drill {d.drill_id}")
    return disc(d.center, d.drill_diameter_nm / 2, sides)


def barrel(d, sides=None, outer=None):
    if not d.plating_thickness_nm:
        invalid(f"No plating specified for plated drill {d.drill_id}")
    outer = outer or bore(d, sides)
    inner_r = max(0, d.drill_diameter_nm / 2 - d.plating_thickness_nm)
    if d.slot_outline:
        inner = clipper2_inflate_paths([outer.exterior], -d.plating_thickness_nm, end_type=0)
        return checked(outer.exterior, [poly.exterior for poly in inner])
    holes = []
    if inner_r:
        path = disc(d.center, inner_r, sides).exterior
        holes = [path[:1] + path[:0:-1]]
    if d.plating_thickness_nm < 3:
        return checked(outer.exterior, holes)
    return IntPolygonNm.model_construct(exterior=outer.exterior.copy(), holes=holes)


def solver_barrels(board, sides):
    if type(sides) is not int or not 8 <= sides <= 16:
        invalid("via_polygon_sides must be 8..16")
    return [
        SolverViaBarrel(
            **{
                key: getattr(d, key)
                for key in (
                    "drill_id",
                    "net_id",
                    "center",
                    "drill_diameter_nm",
                    "pad_diameter_nm",
                    "plating_thickness_nm",
                    "start_layer_id",
                    "end_layer_id",
                )
            },
            polygon_sides=sides,
            outer_disc_polygon=(outer := bore(d, sides)),
            barrel_ring_polygon=barrel(d, sides, outer),
        )
        for d in sorted(board.drills, key=lambda d: d.drill_id)
        if d.kind in PLATED
    ]


def _disc_tolerance(r):
    # GEOS distance error can exceed 2 nm near the 2**52 coordinate limit.
    return 8.0 + ldexp(r, -48)


def _touches_disc(poly, shape, center, diameter, *, pt=None, edge_trees=None):
    cx, cy = xy(center)
    pt = Point(cx, cy) if pt is None else pt
    r = diameter / 2
    tol = _disc_tolerance(r)
    if not dwithin(shape, pt, r + tol):
        return False
    if r > tol and dwithin(shape, pt, r - tol):
        return True
    # A tiny drill can be wholly inside copper without touching any edge.
    if r <= tol and shape.covers(pt):
        return True

    # Only index edges for polygons within the tolerance band. The caller
    # holds the polygons alive for the lifetime of this contact pass.
    if edge_trees is None:
        edge_trees = {}
    if id(poly) not in edge_trees:
        edges = [(ring[i - 1], b) for ring in (poly.exterior, *poly.holes) for i, b in enumerate(ring)]
        edge_trees[id(poly)] = STRtree(linestrings([(xy(a), xy(b)) for a, b in edges])), edges
    tree, edges = edge_trees[id(poly)]
    margin = r + tol
    window = box(cx - margin, cy - margin, cx + margin, cy + margin)
    # Compare squared distances without even rounding a half-nm radius.
    for i in tree.query(window):
        a, b = edges[i]
        dx, dy = b.x_nm - a.x_nm, b.y_nm - a.y_nm
        x, y = cx - a.x_nm, cy - a.y_nm
        length = dx * dx + dy * dy
        if 4 * (x * x + y * y) <= diameter**2 or (
            0 < x * dx + y * dy < length and 4 * (x * dy - y * dx) ** 2 <= diameter**2 * length
        ):
            return True
    return False


def pth_contacts(board, regions):
    indexed = defaultdict(list)
    for reg in regions:
        indexed[reg.layer_id].extend((reg.net_id, p) for p in reg.polygons)
    trees = {}
    edge_trees = {}
    hits = []
    seen = set()
    nets = {layer: {n for n, _ in row} for layer, row in indexed.items()}
    for d in sorted(board.drills, key=lambda d: d.drill_id):
        if d.kind not in PLATED:
            continue
        r = d.drill_diameter_nm / 2
        x, y = xy(d.center)
        if d.slot_outline:
            query = geometry(bore(d))
            pt = None
        else:
            margin = ceil(r + _disc_tolerance(r))
            query = box(x - margin, y - margin, x + margin, y + margin)
            pt = Point(x, y)
        for layer in span(board, d):
            if layer not in nets or nets[layer] == {d.net_id}:
                continue
            if layer not in trees:
                trees[layer] = STRtree([geometry(p) for _, p in indexed[layer]])
                prepare(trees[layer].geometries)
            for i in sorted(trees[layer].query(query)):
                net, p = indexed[layer][i]
                key = (d.drill_id, layer, net)
                if net == d.net_id or key in seen:
                    continue
                if (
                    query.intersects(trees[layer].geometries[i])
                    if d.slot_outline
                    else _touches_disc(
                        p, trees[layer].geometries[i], d.center, d.drill_diameter_nm,
                        pt=pt, edge_trees=edge_trees,
                    )
                ):
                    seen.add(key)
                    hits.append(
                        PreDrillPthShortWitness(
                            drill_id=d.drill_id,
                            drill_net_id=d.net_id,
                            layer_id=layer,
                            contacted_net_id=net,
                            drill_outer_radius_nm=max(1, int(r)),
                            min_distance_nm=0,
                        )
                    )
    return hits


def _region(index, key, polys):
    return LayerNetCopperRegion(
        region_id=index,
        layer_id=key[0],
        net_id=key[1],
        polygons=polys,
        total_area_nm2=round(sum(map(polygon_area_nm2, polys))),
    )


def lower_board(board: BoardIR, *, sources=None) -> ExactFabView:
    fab_outline = expanded_outline(board.outline)
    mask = outline_polygons(fab_outline)
    raw = defaultdict(list)
    arcs = list(board.outline.analytic_arcs)
    pads = {}
    for comp in board.components:
        for pad in comp.pads:
            poly = pad_polygon(pad)
            pads[pad.pad_id] = pad
            for layer in pad.layer_ids:
                raw[layer, pad.net_id].append(poly)
    for prim in board.copper:
        if prim.kind == "pad" and not prim.polygon:
            # An explicit reference is already present in the physical pad set.
            pad = pads.get(prim.pad_id)
            if (
                not pad
                or prim.component_id not in (None, pad.component_id)
                or prim.layer_id not in pad.layer_ids
                or prim.net_id != pad.net_id
                or prim.holes
            ):
                invalid(f"Unresolved pad primitive {prim.primitive_id}")
            continue
        shapes = primitive_polygons(prim)
        if sources is not None:
            sources[prim.primitive_id] = shapes
        raw[prim.layer_id, prim.net_id].extend(shapes)
        if prim.kind == "arc":
            arcs.append(ArcSegmentNm(start=prim.start, mid=prim.mid, end=prim.end))
    linked = {pad.drill_id for pad in pads.values()}
    cuts = defaultdict(list)
    for d in board.drills:
        hole = drill_path(d)
        land = None
        if d.kind == "via" and d.pad_id is None and d.drill_id not in linked and d.pad_diameter_nm:
            land = circle_xy(d.center, d.pad_diameter_nm / 2)
        for layer in span(board, d):
            cuts[layer].append(hole)
            if land:
                raw[layer, d.net_id].append(land)
    # Clip individual sources only at the board boundary. Difference uses
    # NonZero winding on both sets, so overlapping subjects are unioned in
    # the same sweep that cuts the bores, without an intermediate snap.
    outline = union_all([geometry(poly) for poly in mask])
    prepare(outline)
    pre = []
    subjects = {}
    for i, (key, items) in enumerate(sorted(raw.items()), 1):
        clipped = []
        for poly in items:
            if outline.covers(geometry(poly)):
                clipped.append(poly)
            else:
                clipped.extend(clipper2_intersection([poly], mask))
        polys = clipper2_union(clipped)
        if not polys and not any(outline.touches(geometry(poly)) for poly in items):
            raise CandidateViolation(CandidateViolationCode.CV_DFM, f"Copper outside board on {key}")
        pre.append(_region(i, key, polys))
        subjects[key] = clipped
    hits = pth_contacts(board, pre)
    post = cut_sheets(pre, cuts, subjects)
    return ExactFabView(
        outline=fab_outline,
        pre_drill_copper=pre,
        post_drill_copper=post,
        pre_drill_pth_shorts=hits,
        preserved_arcs=arcs,
        max_arc_chord_margin_nm=_CHORD_SAGITTA_NM + 1 if arcs else 0,
    )


def _preserve_cut_corners(polys, holes, inputs):
    """Keep an integer bore corner when a sub-nm facet collapses into it.

    Clipper can retract the corner one lattice step *inside* the cut.
    Only restore the next vertex of an existing bore edge, and only if
    the original copper extends strictly across it.
    """
    neighbors = defaultdict(list)
    for hole in holes:
        path = hole if isinstance(hole, tuple) else tuple(map(xy, hole.exterior))
        for a, b in zip(path, path[1:] + path[:1]):
            neighbors[a].append((b, hole))
            neighbors[b].append((a, hole))

    def restore(ring):
        restored = ring.copy()
        for i, vertex in enumerate(ring):
            x, y = xy(vertex)
            if (x, y) in neighbors:
                continue
            replaced = False
            for adjacent in (ring[i - 1], ring[(i + 1) % len(ring)]):
                for (u, v), hole in neighbors.get(xy(adjacent), ()):
                    if abs(x - u) + abs(y - v) != 1 or not geometry(hole).contains(Point(x, y)):
                        continue
                    corner = Point(u, v)
                    if any(geometry(p).contains(corner) for p in inputs) and not any(
                        geometry(h).contains(corner) for h in holes
                    ):
                        replacement = point(u, v)
                        if replacement not in restored:
                            restored[i] = replacement
                            replaced = True
                            break
                if replaced:
                    break
        return restored

    for index, poly in enumerate(polys):
        outer = restore(poly.exterior)
        inner = [restore(ring) for ring in poly.holes]
        if outer != poly.exterior or inner != poly.holes:
            polys[index] = checked(outer, inner)


def cut_sheets(pre, cuts, subjects):
    """Only send holes whose bounding boxes meet a region to Clipper."""
    result = []
    trees = {}
    for reg in pre:
        layer = reg.layer_id
        holes = cuts.get(layer, [])
        if len(holes) > 32 and len(reg.polygons) < len(holes) // 4:
            if layer not in trees:
                trees[layer] = STRtree([geometry(h) for h in holes])
            relevant = set()
            for poly in reg.polygons:
                relevant.update(trees[layer].query(geometry(poly)))
            holes = [holes[i] for i in sorted(relevant)]
        inputs = subjects[layer, reg.net_id]
        polys = clipper2_difference(inputs, holes) if holes else reg.polygons
        if holes and polys:
            _preserve_cut_corners(polys, holes, inputs)
        result.append(_region(reg.region_id, (layer, reg.net_id), polys))
    return result


def solver_sheets(fab, bores, subjects):
    cuts = {layer: list(row.values()) for layer, row in bores.items()}
    sheets = cut_sheets(fab.pre_drill_copper, cuts, subjects)
    # An inscribed solver bore can leave disconnected crescents where a
    # same-diameter land was completely drilled away. Keep every split part
    # with surviving copper, including genuine splits for the topology check.
    for i, (sheet, exact) in enumerate(zip(sheets, fab.post_drill_copper, strict=True)):
        if not sheet.polygons:
            continue
        live = STRtree([geometry(p) for p in exact.polygons])
        kept = []
        for poly in sheet.polygons:
            shape = geometry(poly)
            if any(shape.relate_pattern(live.geometries[j], "2********") for j in live.query(shape)):
                kept.append(poly)
        if len(kept) != len(sheet.polygons):
            sheets[i] = _region(sheet.region_id, (sheet.layer_id, sheet.net_id), kept)
    return sheets
