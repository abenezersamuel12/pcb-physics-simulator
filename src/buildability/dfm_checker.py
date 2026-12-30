"""Exact fabrication geometry and spatially indexed DFM checks."""

from collections import defaultdict
from math import cos, hypot, inf, isfinite, ldexp, pi, sqrt

from shapely import GeometryCollection, LineString, Point, Polygon, STRtree
from shapely import box, get_parts, get_rings, maximum_inscribed_circle, polygons, prepare, union_all
from shapely.affinity import rotate, translate

from common_primitives.outline import check_precision, expanded_outline
from common_primitives.pads import pad_shapely_nm
from schemas.board_ir import BoardIR
from schemas.build_facts import DfmFact, ViolationRecord
from schemas.canonical_board import CanonicalBoard
from schemas.errors import CandidateViolation, CandidateViolationCode as CV, Verdict


def coords(points):
    return [(p.x_nm, p.y_nm) for p in points]


def rounded_buffer(shape, radius, *, launch):
    """Circumscribe the one-nanometre launch envelope even between chord vertices."""
    q = 64
    if launch:
        radius = (radius + 1.0) / cos(pi / (4 * q))
    return shape.buffer(radius, quad_segs=q)


def pad_geometry(pad, *, launch=False):
    if not launch or pad.polygon or pad.shape == "polygon":
        return pad_shapely_nm(pad)

    # RF exemptions must cover the analytic pad between snapped fab vertices.
    x, y = pad.width_nm / 2, pad.height_nm / 2
    if pad.shape in ("circle", "oval"):
        if pad.shape == "circle" and x != y:
            raise CandidateViolation(CV.CV_SCHEMA, "Circle pad has unequal diameters")
        r = min(x, y)
        shape = rounded_buffer(LineString([(r - x, r - y), (x - r, y - r)]), r, launch=True)
    elif pad.shape == "rect":
        shape = box(-x - 1, -y - 1, x + 1, y + 1)
    else:  # roundrect
        r = min(x, y) / 2 if pad.corner_radius_nm is None else pad.corner_radius_nm
        if not 0 <= r <= min(x, y):
            raise CandidateViolation(CV.CV_SCHEMA, f"Invalid corner_radius_nm for pad {pad.pad_id}")
        core = box(r - x, r - y, x - r, y - r).convex_hull
        shape = rounded_buffer(core, r, launch=True)
    return translate(rotate(shape, pad.rotation_mdeg / 1000, origin=(0, 0)), pad.center.x_nm, pad.center.y_nm)


def copper_polygons(view):
    """Use finished metal, retaining holes. Allow a pre-drill-only view."""
    yield from _polygons(view.post_drill_copper or view.pre_drill_copper)


def _polygons(regions):
    for region in regions:
        for p in region.polygons:
            yield region.layer_id, region.net_id, Polygon(coords(p.exterior), [coords(h) for h in p.holes])


def substrate(outline, slots):
    outline = expanded_outline(outline)
    base = Polygon(coords(outline.outer_ring))
    voids = [Polygon(coords(c)) for c in outline.cutouts] + list(slots)
    return base.difference(union_all(voids)) if voids else base


def _slot_polygon(slot):
    check_precision(slot.polygon)
    polygon = Polygon(coords(slot.polygon)) if len(slot.polygon) >= 3 else None
    if polygon is None or not polygon.is_valid or polygon.area <= 0:
        raise CandidateViolation(
            CV.CV_SCHEMA, f"Milled slot {slot.slot_id} polygon must be a simple polygon with positive area"
        )
    return polygon


def _opposite_wall_distance(vertex, neighbors, start, end):
    """Clip a wall to the inward normal cone of a reflex vertex."""
    x, y = vertex
    ax, ay = start[0] - x, start[1] - y
    dx, dy = end[0] - start[0], end[1] - start[1]
    lo, hi = 0.0, 1.0
    # At a concave corner the inward offset is a circular arc. Its radii
    # project backwards onto BOTH incident edges. Include the limiting
    # normals: these run directly across the arms of an L or a T.
    for u, v in neighbors:
        dot = ax * (u - x) + ay * (v - y)
        slope = dx * (u - x) + dy * (v - y)
        if slope > 0:
            hi = min(hi, -dot / slope)
        elif slope < 0:
            lo = max(lo, -dot / slope)
        elif dot > 0:
            return inf
    if lo > hi:
        return inf
    t = min(hi, max(lo, -(ax * dx + ay * dy) / (dx * dx + dy * dy)))
    return hypot(ax + t * dx, ay + t * dy)


def _slot_width(slot, polygon, required):
    diameter = 2 * maximum_inscribed_circle(polygon, tolerance=0.1).length
    width = min(slot.width_nm, round(diameter))
    # The widest disk can sit in a pocket or junction. Look for earlier
    # collisions of opposing walls under erosion, excluding convex tips.
    ring = polygon.simplify(0).exterior
    vertices = list(ring.coords)[:-1]
    n = len(vertices)
    ccw = ring.is_ccw
    corners = []
    for i, (x, y) in enumerate(vertices):
        a, b = vertices[i - 1], vertices[(i + 1) % n]
        cross = (a[0] - x) * (b[1] - y) - (a[1] - y) * (b[0] - x)
        if cross and (cross > 0) == ccw:
            corners.append(i)
    if not corners:
        return width

    walls = STRtree([LineString([vertices[j - 1], p]) for j, p in enumerate(vertices)])
    for i in corners:
        neighbors = vertices[i - 1], vertices[(i + 1) % n]
        for j in walls.query(Point(vertices[i]), predicate="dwithin", distance=min(width, required)):
            if j == i or j == (i + 1) % n:
                continue
            gap = _opposite_wall_distance(vertices[i], neighbors, vertices[j - 1], vertices[j])
            if gap < width:
                width = round(gap)

    if width < required:
        return width

    # Erode to cutter centers, allowing half a nanometre for width rounding.
    r = (required - 0.5) / 2.0
    q = 32
    core = polygon.buffer(-r, quad_segs=q)
    if core.is_empty:
        return width

    # A square corner is sqrt(2) radii from the nearest center. Circumscribe
    # that envelope between buffer vertices and allow 2 nm for snapped walls.
    reach = r * sqrt(2) / cos(pi / (4 * q)) + 2.0
    far = polygon.difference(core.buffer(reach, quad_segs=q))
    if not far.is_empty and far.area > 0:
        for part in get_parts(far):
            if isinstance(part, Polygon) and part.area > 0:
                part_diam = 2 * maximum_inscribed_circle(part, tolerance=0.1).length
                if isfinite(part_diam):
                    width = min(width, required - 1, round(part_diam))
    return width


def _minimum_gap(shapes, nets):
    """Every unlike pair differs in some bit. Query across each partition once."""
    codes = {net: i for i, net in enumerate(sorted(set(nets)))}
    best = inf
    for bit in range((len(codes) - 1).bit_length()):
        groups = ([], [])
        for shape, net in zip(shapes, nets):
            groups[(codes[net] >> bit) & 1].append(shape)
        _, distances = STRtree(groups[0]).query_nearest(groups[1], return_distance=True, all_matches=False)
        best = min(best, float(distances.min()))
    return best


def _bore(d):
    if d.slot_outline:
        return Polygon(coords(d.slot_outline)), 0
    return Point(d.center.x_nm, d.center.y_nm), d.drill_diameter_nm / 2


def floating_parts(board, topology, unassigned):
    """Bind net-zero polygons to 3D islands via physical pad and barrel contacts."""
    pads = {p.pad_id: p for c in board.components for p in c.pads if not p.net_id}
    drills = {
        d.drill_id: d for d in board.drills if not d.net_id and d.kind in ("via", "pth_pad", "slot_pth")
    }
    z = {layer.layer_id: layer.z_bottom_nm for layer in board.stackup.layers}
    for lid, items in unassigned.items():
        parts = list(get_parts(union_all(items)))
        tree = STRtree(parts)
        roots = {}
        for island in topology.components:
            if 0 not in island.net_ids_present:
                continue
            if island.layer_ids_present and lid not in island.layer_ids_present:
                continue
            for did in island.drill_ids:
                if did not in drills:
                    continue
                d = drills[did]
                low, high = sorted((z[d.start_layer_id], z[d.end_layer_id]))
                if low <= z[lid] <= high:
                    shape, radius = _bore(d)
                    for i in tree.query(
                        shape, predicate="dwithin", distance=radius + d.plating_thickness_nm + 1
                    ):
                        roots[i] = island.topology_component_id
            for pid in island.pad_ids:
                if pid in pads and lid in pads[pid].layer_ids:
                    for i in tree.query(pad_geometry(pads[pid]), predicate="intersects"):
                        roots[i] = island.topology_component_id
        for i, part in enumerate(parts):
            yield lid, part, roots.get(i, (lid, i))


def _mask_dams(board, outer, report):
    layers = defaultdict(list)
    limit = board.fab_rules.min_mask_dam_nm
    expansion = 2 * board.fab_rules.soldermask_expansion_per_side_nm
    for component in board.components:
        for pad in component.pads:
            for lid in outer.intersection(pad.layer_ids):
                layers[lid].append((pad, pad_geometry(pad)))
    for layer, items in layers.items():
        tree = STRtree([g for _, g in items])
        for i, (pad, g) in enumerate(items):
            for j in sorted(tree.query(g, predicate="dwithin", distance=limit + expansion)):
                other, h = items[j]
                if j <= i or (pad.net_id and pad.net_id == other.net_id):
                    continue
                gap = max(0, g.distance(h) - expansion)
                if gap < limit:
                    report(
                        "min_mask_dam",
                        gap,
                        limit,
                        layer_id=layer,
                        net_ids=[pad.net_id, other.net_id],
                        component_ids=[pad.component_id, other.component_id],
                    )


def _ring_piece(polygon):
    boundary = polygon.exterior
    holes = STRtree(polygons(get_rings(polygon)[1:])) if polygon.interiors else None
    return boundary, Polygon(boundary), holes


class _RingGroup:
    """Cache indexed pieces by their source positions in one layer/net tree."""

    def __init__(self, shapes):
        self.tree = STRtree(shapes)
        self.singles = {}
        self.union_key = None
        self.union_pieces = ()

    def pieces(self, bounds):
        ids = self.tree.query(bounds)
        if not len(ids):
            return ()
        if len(ids) == 1:
            i = ids[0]
            if i not in self.singles:
                self.singles[i] = _ring_piece(self.tree.geometries[i])
            return (self.singles[i],)
        # Preserve GEOS input order. Retain just the last union: distinct pads
        # inside one large pour could otherwise cache many copies of the pour.
        key = tuple(ids)
        if key != self.union_key:
            merged = union_all(self.tree.geometries.take(ids))
            self.union_pieces = tuple(_ring_piece(p) for p in get_parts(merged))
            self.union_key = key
        return self.union_pieces


def _ring_index(polygons):
    groups = defaultdict(list)
    for lid, net, g in polygons:
        groups[lid, net].append(g)
    return {key: _RingGroup(shapes) for key, shapes in groups.items()}


def _own_openings(holes, d, shape, radius, boundary, distance):
    margin = d.plating_thickness_nm + 100
    point = shape.representative_point()
    if not radius:
        slot = shape.buffer(margin, join_style="mitre")
        ids = holes.query(slot, predicate="intersects")
        # A nearby void can fit in the plating margin without being the bore.
        skipped = {i for i in ids if holes.geometries[i].covers(point) and slot.covers(holes.geometries[i])}
        return skipped, None, distance

    skipped = set()
    offset = None
    # Even offset bores must cover the drill point. Point intersection
    # includes boundary ties, and sorting preserves the last offset on ties.
    ids = holes.query(point, predicate="intersects")
    for i in sorted(ids):
        opening = holes.geometries[i]
        center = opening.centroid
        concentric = center.distance(shape) <= 100
        x, y = (d.center.x_nm, d.center.y_nm) if concentric else (center.x, center.y)
        radii = [hypot(u - x, v - y) for u, v in opening.exterior.coords]
        if max(radii) > radius + margin or max(radii) - min(radii) > 200:
            continue
        if not concentric:
            # Inside this hole the nearest copper is its rim. Measuring that
            # rim avoids walking every other ring in polygon.distance(shape).
            if opening.exterior.distance(shape) > radius + margin:
                continue
            offset = opening
            distance = min(distance, boundary.distance(opening) + radius)
        skipped.add(i)
    return skipped, offset, distance


def _nearest_other(holes, shape, skipped, limit):
    """Find the nearest non-bore opening that could improve the current bound."""
    if len(skipped) == len(holes):
        return inf
    reach = min(1000, limit)
    while True:
        # Pad only the spatial filter. Measure with the original operand order
        # and never terminate early on a hit in the guard band alone.
        ids = holes.query(shape, predicate="dwithin", distance=reach + 1.0 + ldexp(reach, -48))
        best = min((shape.distance(holes.geometries[i]) for i in ids if i not in skipped), default=inf)
        if best <= reach or reach == limit:
            return best
        reach = min(2 * reach, limit)


def _ring_width(index, lid, d, shape, radius, post):
    group = index.get((lid, d.net_id))
    if group is None:
        return 0
    bounds = box(*shape.bounds) if not radius else _bounds(shape, radius)
    # A pad can sit inside an opening in another same-net region. A
    # containing shell alone does not establish which annulus owns the bore.
    best = 0
    for boundary, shell, holes in group.pieces(bounds):
        if not shell.covers(shape):
            continue
        distance = shape.distance(boundary)
        if holes is not None:
            skipped, offset = set(), None
            if post:
                skipped, offset, distance = _own_openings(holes, d, shape, radius, boundary, distance)
            distance = min(distance, _nearest_other(holes, shape, skipped, distance))
            if offset is not None:
                distance = min(distance, _nearest_other(holes, offset, skipped, distance) + radius)
        best = max(best, distance - radius)
    return best


def _bounds(shape, r):
    x, y, u, v = shape.bounds
    return box(x - r, y - r, u + r, v + r)


def _body_collisions(items, tree, report):
    for i, (a, left) in enumerate(items):
        for j in sorted(tree.query(left, predicate="intersects")):
            if j <= i:
                continue
            b, right = items[j]
            if left.touches(right):
                continue
            if a.is_shield and left.covers(right) and not (b.is_shield and left.equals(right)):
                can, part = a, b
            elif b.is_shield and right.covers(left) and not (a.is_shield and left.equals(right)):
                can, part = b, a
            else:
                report("body_collision", component_ids=[a.component_id, b.component_id])
                continue
            if can.height_nm <= 0 or part.height_nm <= 0:
                # Zero denotes unknown height, so no clearance can be inferred.
                report("body_collision", component_ids=[can.component_id, part.component_id])
            elif can.height_nm <= part.height_nm:
                report(
                    "body_collision",
                    can.height_nm,
                    part.height_nm + 1,
                    component_ids=[can.component_id, part.component_id],
                )


def _holes(board, view, copper, report):
    drills = board.drills
    rules = board.fab_rules
    shapes, radii = [], []
    bodies = defaultdict(list)
    owners = {c.component_id: c for c in board.components}
    by_pad = {p.pad_id: c for c in board.components for p in c.pads}
    by_drill = {p.drill_id: c for c in board.components for p in c.pads if p.drill_id}
    for c in board.components:
        if c.body_outline:
            body = Polygon(coords(c.body_outline))
        elif len(c.pads) >= 2:
            body = GeometryCollection([pad_geometry(p) for p in c.pads]).convex_hull
        else:
            continue
        bodies[c.side].append((c, body))
    trees = {side: STRtree([shape for _, shape in items]) for side, items in bodies.items()}
    for side, tree in trees.items():
        _body_collisions(bodies[side], tree, report)
    layers = sorted(
        (layer.z_bottom_nm, layer.layer_id) for layer in board.stackup.layers if layer.kind == "copper"
    )
    outer = {layers[0][1], layers[-1][1]} if layers else set()
    _mask_dams(board, outer, report)
    indices = []
    if drills and view.pre_drill_copper:
        before = _polygons(view.pre_drill_copper) if view.post_drill_copper else copper
        indices.append((False, _ring_index(before)))
    if drills and view.post_drill_copper:
        indices.append((True, _ring_index(copper)))
    rings = []
    collisions = 0
    for d in drills:
        shape, radius = _bore(d)
        shapes.append(shape)
        radii.append(radius)
        if d.kind in ("via", "pth_pad", "slot_pth"):
            ring = min(
                (
                    _ring_width(index, lid, d, shape, radius, post)
                    for lid in {d.start_layer_id, d.end_layer_id}
                    for post, index in indices
                ),
                default=0,
            )
            rings.append(max(0, ring))
            if ring < rules.min_annular_ring_nm:
                report("min_annular_ring", ring, rules.min_annular_ring_nm, drill_ids=[d.drill_id])
        owner = owners.get(d.component_id) or by_pad.get(d.pad_id) or by_drill.get(d.drill_id)
        if d.kind == "via" or (d.kind in ("npth", "slot_npth") and not (owner and owner.is_tht)):
            continue
        if not (owner and owner.is_tht) and {d.start_layer_id, d.end_layer_id} != outer:
            continue
        for side, tree in trees.items():
            if owner and owner.side == side:
                continue
            for j in sorted(tree.query(shape, predicate="dwithin", distance=radius)):
                cid = bodies[side][j][0].component_id
                collisions += 1
                report(
                    "tht_cross_side_collision",
                    drill_ids=[d.drill_id],
                    component_ids=([owner.component_id] if owner else []) + [cid],
                )

    # Use physical Z coordinates, independent of layer numbering or drill direction.
    layer_z = {
        layer.layer_id: (layer.z_bottom_nm, layer.z_bottom_nm + layer.thickness_nm)
        for layer in board.stackup.layers
    }
    spans = []
    for d in drills:
        first, last = layer_z[d.start_layer_id], layer_z[d.end_layer_id]
        spans.append((min(first[0], last[0]), max(first[1], last[1])))
    bounds = [_bounds(shape, r) for shape, r in zip(shapes, radii)]
    tree = STRtree(bounds)
    for i, a in enumerate(drills):
        for j in sorted(tree.query(bounds[i], predicate="dwithin", distance=rules.min_drill_spacing_nm)):
            if j <= i:
                continue
            if spans[i][1] <= spans[j][0] or spans[j][1] <= spans[i][0]:
                continue
            b = drills[j]
            if a.drill_id == b.drill_id or (
                a.kind == b.kind
                and a.net_id == b.net_id
                and a.drill_diameter_nm == b.drill_diameter_nm
                and {a.start_layer_id, a.end_layer_id} == {b.start_layer_id, b.end_layer_id}
                and shapes[i].equals(shapes[j])
            ):
                continue
            gap = max(0, shapes[i].distance(shapes[j]) - radii[i] - radii[j])
            if gap < rules.min_drill_spacing_nm:
                report(
                    "min_drill_spacing", gap, rules.min_drill_spacing_nm, drill_ids=[a.drill_id, b.drill_id]
                )
    return min(rings, default=inf), collisions


def check_dfm(board: BoardIR, canonical: CanonicalBoard) -> DfmFact:
    rules = board.fab_rules
    view = canonical.exact_fab_view
    violations = []

    def report(rule, value=None, required=None, *, subject=None, **ids):
        violations.append(
            ViolationRecord(
                code=CV.CV_DFM,
                rule_id=rule,
                severity="fatal",
                message=f"{rules.deck_id} failed {rule} for {subject or ids}",
                measured_nm=None if value is None else round(value),
                required_nm=required,
                **ids,
            )
        )

    # Primitive metadata is lost in the layer/net union.
    for trace in board.copper:
        if trace.kind in ("track", "arc") and not trace.is_teardrop and trace.width_nm is not None:
            if trace.width_nm < rules.min_trace_width_nm:
                report(
                    "min_trace_width",
                    trace.width_nm,
                    rules.min_trace_width_nm,
                    layer_id=trace.layer_id,
                    net_ids=[trace.net_id],
                )

    outline = view.outline
    slots = outline.milled_slots
    polygons = [_slot_polygon(slot) for slot in slots]
    if slots != board.outline.milled_slots:
        raise CandidateViolation(CV.CV_SCHEMA, "Milled slots disagree between board and exact fab view")
    for slot, polygon in zip(slots, polygons):
        width = _slot_width(slot, polygon, rules.min_slot_groove_width_nm)
        if width < rules.min_slot_groove_width_nm:
            report(
                "min_slot_groove_width",
                width,
                rules.min_slot_groove_width_nm,
                subject=f"milled slot {slot.slot_id}",
            )

    base = substrate(outline, polygons)
    prepare(base)
    boundary = base.boundary
    layers = defaultdict(list)
    edge = clearance = inf
    floating = 0
    zero = defaultdict(list)
    copper = list(copper_polygons(view))
    for layer, net, shape in copper:
        if net:
            layers[layer].append((net, shape, net))
        else:
            zero[layer].append(shape)
        gap = shape.distance(boundary) if base.covers(shape) else 0
        edge = min(edge, gap)
        if gap < rules.min_edge_clearance_nm:
            report("min_edge_clearance", gap, rules.min_edge_clearance_nm, layer_id=layer, net_ids=[net])
    # Only topology knows whether two geometrically separate polygons share a barrel.
    labels = {}
    for lid, part, root in floating_parts(board, canonical.topology, zero):
        label = labels.setdefault(root, -1 - len(labels))
        layers[lid].append((0, part, label))
    for island in canonical.topology.components:
        if not island.pad_ids and not island.drill_ids and any(island.net_ids_present):
            floating += 1
            if not rules.allow_floating_copper_stubs:
                report("floating_copper_stub", net_ids=sorted(island.net_ids_present))
    floating_zero = set()
    attached = {
        labels[c.topology_component_id]
        for c in canonical.topology.components
        if c.pad_ids and c.topology_component_id in labels
    }
    for layer, items in layers.items():
        nets, shapes, classes = zip(*items)
        tree = STRtree(shapes)
        clearance = min(clearance, _minimum_gap(shapes, classes))
        for i, (net, shape, label) in enumerate(items):
            if not net:
                floating_zero.add(label)
            for j in sorted(tree.query(shape, predicate="dwithin", distance=rules.min_clearance_nm)):
                if j <= i or classes[j] == label:
                    continue
                gap = shape.distance(shapes[j])
                if gap == 0 and bool(net) != bool(nets[j]):
                    attached.add(label if not net else classes[j])
                if gap < rules.min_clearance_nm:
                    report(
                        "min_clearance", gap, rules.min_clearance_nm, layer_id=layer, net_ids=[net, nets[j]]
                    )
    for label in sorted(floating_zero - attached):
        floating += 1
        if not rules.allow_floating_copper_stubs:
            report("floating_copper_stub", net_ids=[0])
    ring, collisions = _holes(board, view, copper, report)

    def measured(value):
        return None if value == inf else round(value)

    return DfmFact(
        deck_id=rules.deck_id,
        min_observed_clearance_nm=measured(clearance),
        min_observed_edge_clearance_nm=measured(edge),
        min_observed_annular_ring_nm=measured(ring),
        floating_copper_island_count=floating,
        tht_cross_side_collisions=collisions,
        violations=violations,
        verdict=Verdict.FAILED if violations else Verdict.VERIFIED,
    )
