"""Shortest insulation paths on the extruded, integer-grid fabrication outline."""

from collections import defaultdict
from functools import lru_cache
from itertools import combinations, groupby, pairwise, product
from math import ceil, hypot, inf

import numpy as np
import shapely as sh
from scipy.sparse import csr_matrix
from scipy.sparse.csgraph import dijkstra
from shapely import Point, Polygon, maximum_inscribed_circle

from common_primitives.outline import expanded_outline
from schemas.board_ir import BoardIR
from schemas.build_facts import InsulationFact, InsulationMeasurement, ViolationRecord
from schemas.canonical_board import CanonicalBoard
from schemas.errors import (
    AssumptionViolation,
    CandidateViolationCode as CV,
    HypothesisId,
    SkipReason,
    Verdict,
)

from .dfm_checker import coords, copper_polygons, floating_parts

GRID = 1.0  # nm, for incidence predicates only. Never move the substrate or round a length.
SELV_LIMIT_MV = 60_000
GROOVE_X_NM = {1: 250_000, 2: 1_000_000, 3: 1_500_000, 4: 2_500_000}


@lru_cache(maxsize=128)
def _groove_diameter(shape):
    return round(2 * maximum_inscribed_circle(shape, tolerance=0.5).length)


def _wall_contact(shape, boundary):
    """Restore snapped contacts, projecting copper endpoints back onto the actual wall."""
    contact = boundary.intersection(shape.buffer(GRID, join_style="mitre"))
    if contact.is_empty:
        return contact
    vertices = sh.points(sh.get_coordinates(shape))
    xy = sh.get_coordinates(contact)
    ends = sh.points(xy)
    nearest = vertices[sh.STRtree(vertices).nearest(ends)]
    near = sh.distance(ends, nearest) <= 2 * GRID
    xy[near] = sh.get_coordinates(sh.get_point(sh.shortest_line(nearest[near], boundary), -1))
    parts = sh.get_parts(sh.set_coordinates(contact, xy))
    kept = [p if isinstance(p, Point) or p.length > 0 else sh.get_point(p, 0) for p in parts]
    return sh.union_all([p for p in kept if p is not None and not p.is_empty])


def _segments(shape):
    for part in sh.get_parts(shape):
        if isinstance(part, Point):
            yield part
        else:
            for ring in (part.exterior, *part.interiors) if isinstance(part, Polygon) else (part,):
                yield from (sh.LineString([a, b]) for a, b in pairwise(ring.coords) if a != b)


def _shortest(weights, sources, **kwargs):
    # Sparse explicit zeros retain equipotential links.
    i, j = np.where(np.isfinite(weights))
    return dijkstra(csr_matrix((weights[i, j], (i, j)), shape=weights.shape), indices=sources, **kwargs)


def _visible_gap(a, b, face):
    """For a blocked chord, check perpendicular feet on every arm and hole in both directions."""
    best = inf
    for left, right in ((a, b), (b, a)):
        vertices = sh.points(sh.get_coordinates(left))
        edges = np.asarray(list(_segments(right)))
        for k in range(0, len(vertices), 64):
            rays = sh.shortest_line(vertices[k : k + 64, None], edges).ravel()
            distances = sh.length(rays)
            ok = sh.covers(face, rays) | (distances == 0)
            best = min(best, distances[ok].min(initial=inf))
    return best


def _turns(base):
    """A planar geodesic can bend only at reflex vertices of the substrate."""
    if not isinstance(base, Polygon):
        # Preserve point contacts between disconnected pieces.
        return np.unique(sh.get_coordinates(base), axis=0)
    turns = []
    for ring in sh.get_rings(sh.orient_polygons(base)):
        xy = sh.get_coordinates(ring)[:-1]
        incoming = xy - np.roll(xy, 1, axis=0)
        outgoing = np.roll(incoming, -1, axis=0)
        turns.append(xy[incoming[:, 0] * outgoing[:, 1] < incoming[:, 1] * outgoing[:, 0]])
    return np.concatenate(turns) if turns else np.empty((0, 2))


def _plane(base, terminals, *, single_pair=False):
    """Planar visibility graph. Each terminal or non-creditable void is one zero-cost node."""
    face = base.buffer(GRID, join_style="mitre")
    sh.prepare(face)
    n = len(terminals)
    shapes = np.asarray([*terminals, *sh.points(_turns(base))])
    weights = np.full((len(shapes), len(shapes)), inf)
    i, j = np.triu_indices(len(shapes), 1)
    rays = sh.shortest_line(shapes[i], shapes[j])
    lengths = sh.length(rays)
    ok = (lengths == 0) | sh.covers(face, rays)
    weights[i[ok], j[ok]] = lengths[ok]
    # A known path through a shortcut bounds the length of every useful leg.
    bound = (weights[0, 2:n] + weights[1, 2:n]).min(initial=inf) if n > 2 else inf
    for k in np.flatnonzero(~ok & (i < n) & (lengths < (bound if single_pair else inf))):
        x, y = i[k], j[k]
        weights[x, y] = _visible_gap(shapes[x], shapes[y], face)
    return np.minimum(weights, weights.T)


def _dti(metal, layers, outer, solid, shortcuts, plated_shortcuts=()):
    best = inf
    for a, b in product(*metal):
        if a == b and a in outer:
            continue
        lo, hi = sorted((layers[a], layers[b]), key=lambda layer: layer.z_bottom_nm)
        dz = max(0, hi.z_bottom_nm - lo.z_bottom_nm - lo.thickness_nm)
        left, right = metal[0][a], metal[1][b]
        ray = sh.shortest_line(left, right)
        distance = ray.length
        if shortcuts or (distance and not solid.covers(ray)):
            graph = _plane(solid, [left, right, *shortcuts], single_pair=True)
            distance = _shortest(graph, 0)[1]
        best = min(best, hypot(distance, dz))
        if plated_shortcuts:
            # Through-board plated slots short Z across all layers (dz = 0).
            # Mask out the opposite domain so neither layer can teleport through it.
            p_start = 2 + len(shortcuts)
            p_end = p_start + len(plated_shortcuts)
            p_graph = _plane(solid, [left, right, *shortcuts, *plated_shortcuts], single_pair=False)
            g0 = p_graph.copy()
            g0[1, :] = g0[:, 1] = inf
            g1 = p_graph.copy()
            g1[0, :] = g1[:, 0] = inf
            d0 = _shortest(g0, 0)
            d1 = _shortest(g1, 1)
            p_best = (d0[p_start:p_end] + d1[p_start:p_end]).min(initial=inf)
            best = min(best, p_best)
    return None if best == inf else best


def _mesh(solid, contacts, height):
    """Sample the wall rings independently of copper. The fourth coordinate is arc length."""
    nodes, lengths, parts, initial = [], [], [], []
    neighbors = defaultdict(list)
    levels = {0, height, *(z for _, z, _ in contacts)}
    if height > 0:
        levels.add(height / 2)
    rings = sh.get_rings(sh.get_parts(solid))
    for r, ring in enumerate(rings):
        lengths.append(ring.length)
        s = 0
        for a, b in pairwise(ring.coords):
            d = hypot(b[0] - a[0], b[1] - a[1])
            count = max(2, min(24, ceil(d / 500000)))
            for z in (0, height):
                segment = ((*a, z, s), (*b, z, s + d))
                for p in segment:
                    neighbors[r, p[:3]].append(segment)
            for k in range(count):
                xy = tuple(x + (y - x) * k / count for x, y in zip(a, b))
                for z in sorted(levels if not k else (0, height)):
                    initial.append((*xy, z, s + d * k / count))
                    if z in (0, height):
                        nodes.append((Point(xy), ((*a, z, s), (*b, z, s + d)), r))
                    else:
                        nodes.append((Point(xy), ((*xy, 0, s), (*xy, height, s)), r))
            s += d
    n = len(nodes)
    for owner, z, shape in contacts:
        first = len(nodes)
        for segment in _segments(shape):
            a, b = segment.coords[0], segment.coords[-1]
            r = -1
            s = t = 0
            if not isinstance(shape, Polygon):
                r = int(sh.distance(rings, segment.centroid).argmin())
                s, t = rings[r].project(Point(a)), rings[r].project(Point(b))
                if abs(t - s) > lengths[r] / 2:
                    t += lengths[r] if t < s else -lengths[r]
            nodes.append((segment, ((*a, z, s), (*b, z, t)), r))
        if first < len(nodes):
            parts.append((owner, np.arange(first, len(nodes))))
    return n, *map(np.asarray, zip(*nodes)), np.array(lengths), parts, np.asarray(initial), neighbors


def _matrices(mesh, face, core, height):
    """Every wall path is also a clearance candidate. Air adds unobstructed chords."""
    n, nodes, spans, loops, lengths, parts, initial, _ = mesh
    size = len(nodes)
    z = np.r_[initial[:, 2], spans[n:, 0, 2]]
    owner = np.full(size, -1)
    for key, indices in parts:
        owner[indices] = key
    i, j = np.triu_indices(size, 1)
    keep = (i < n) | (owner[i] != owner[j])
    i, j = i[keep], j[keep]
    dz = abs(z[i] - z[j])
    flat = (dz == 0) & ((z[i] == 0) | (z[i] == height))
    rays = sh.shortest_line(nodes[i], nodes[j])
    chord = np.hypot(sh.length(rays), dz)
    visible = flat.copy()
    visible[flat] = sh.covers(face, rays[flat]) | (chord[flat] == 0)
    clearance = flat.copy()
    # Interior copper cannot begin a straight ray between elevations.
    exposed = ~sh.contains_properly(core, nodes)
    through = ~flat & exposed[i] & exposed[j]
    clearance[through] = sh.disjoint(core, rays[through])
    same = (loops[i] == loops[j]) & (loops[i] >= 0)
    s = np.r_[initial[:, 3], spans[n:, :, 3].mean(axis=1)]
    half = abs(spans[:, 0, 3] - spans[:, 1, 3]) / 2
    half[:n] = 0
    perimeter = lengths[loops[i]]
    gap = abs(s[i] - s[j]) % perimeter
    arc = np.where(
        same, np.hypot(np.maximum(0, np.minimum(gap, perimeter - gap) - half[i] - half[j]), dz), inf
    )

    def matrix(ok):
        cost = np.full((size, size), inf)
        wall = np.zeros((size, size), bool)
        straight = np.where(ok, chord, inf)
        cost[i, j] = np.minimum(arc, straight)
        wall[i, j] = arc < straight
        return np.minimum(cost, cost.T), wall | wall.T

    return matrix(visible), matrix(visible | clearance)


def _tighten(path, mesh, wall, air, face, core, height):
    """Minimize the sum of leg lengths over bounded slides. On a line the
    Fermat point is the average of the two feet weighted by opposite heights.
    Validate the entire proposed path before accepting any improvement.
    """
    _, _, spans, loops, lengths, _, initial, neighbors = mesh
    starts, ends = spans[path, 0].tolist(), spans[path, 1].tolist()
    points = starts.copy()
    points[1:-1] = initial[path[1:-1]].tolist()
    arcs = [lengths[loops[i]] if wall[i, j] else 0 for i, j in pairwise(path)]
    levels = [p[2] for p in points]
    flat = [a == b and a in (0, height) for a, b in pairwise(levels)]

    def slide(a, b):
        dx, dy, dz, ds = (v - u for u, v in zip(a, b))
        length = hypot(dx, dy, dz)
        if length:
            return a, length, dx / length, dy / length, dz / length, ds / length

    slides = [slide(a, b) for a, b in zip(starts, ends)]

    def minimum(k, axis):
        (x, y, z, s), limit, dx, dy, dz, ds = axis
        feet = []
        for j in (k - 1, k + 1):
            if j < 0 or j >= len(points):
                continue
            u, v, w, t = points[j]
            period = arcs[min(k, j)]
            if period:
                delta = t - s
                delta -= round((delta - ds * limit / 2) / period) * period
                along = delta * ds + (w - z) * dz
                normal = abs(delta * dz - (w - z) * ds)
            else:
                along = (u - x) * dx + (v - y) * dy + (w - z) * dz
                normal = hypot(u - x - along * dx, v - y - along * dy, w - z - along * dz)
            feet.append((along, normal))
        (p, h), (q, g) = feet[0], feet[-1]
        t = min(limit, max(0, (p * g + q * h) / (g + h) if g + h else p))
        new = (x + t * dx, y + t * dy, z + t * dz, s + t * ds)
        return hypot(t - p, h) + hypot(t - q, g), new, t in (0, limit)

    for _ in range(48):
        change = 0
        for k, axis in enumerate(slides):
            if not axis:
                continue
            cost, new, at_end = minimum(k, axis)
            if at_end and 0 < k < len(points) - 1 and not axis[4]:
                for edge in neighbors[loops[path[k]], new[:3]]:
                    other = slide(*edge)
                    value, candidate, _ = minimum(k, other)
                    if value < cost:
                        cost, new, slides[k] = value, candidate, other
            change = max(change, hypot(*(u - v for u, v in zip(points[k], new))))
            points[k] = new
        if change < GRID / 10:
            break
    total = 0
    for k, ((x, y, z, s), (u, v, w, t)) in enumerate(pairwise(points)):
        if period := arcs[k]:
            delta = abs(t - s) % period
            total += hypot(min(delta, period - delta), z - w)
        else:
            line = sh.LineString([(x, y), (u, v)])
            if flat[k]:
                if not air and line.length and not face.covers(line):
                    return inf
            elif not air or not core.disjoint(line):
                return inf
            total += hypot(x - u, y - v, z - w)
    return total


def _bounds(contacts, solid, surface, air):
    """A path between elevations must reach a wall. Its projection must
    also cross every separating section of the substrate."""
    shapes = np.array([g for _, _, g in contacts])
    z = np.array([z for _, z, _ in contacts])
    xy = sh.distance(shapes[:, None], shapes.copy())
    if not air:
        boxes = sh.bounds(shapes)
        for ring in sh.get_rings(sh.get_parts(surface)):
            for axis, mid in enumerate(ring.centroid.coords[0]):
                across = (boxes[:, axis + 2, None] < mid) & (boxes[:, axis] > mid)
                if across.any():
                    bounds = surface.bounds
                    section = sh.LineString([(y, mid) if axis else (mid, y) for y in bounds[1 - axis :: 2]])
                    gaps = sh.distance(shapes[:, None], sh.get_parts(section.intersection(surface)))
                    via = (gaps[:, None, :] + gaps[None, :, :]).min(axis=2, initial=inf)
                    xy = np.where(across | across.T, np.maximum(xy, via), xy)
    access = sh.distance(shapes, solid.boundary)
    legs = access[:, None] + access
    return legs + np.hypot(np.maximum(0, xy - legs), z[:, None] - z)


def _solve(mesh, metric, air, face, core, height, count, bounds):
    """Attach each part independently. Paths through floating conductors cost zero inside them."""
    n, _, spans, loops, _, parts, _, _ = mesh
    costs, wall = metric
    m = len(parts)
    weights = np.full((n + m, n + m), inf)
    weights[:n, :n] = costs[:n, :n]
    anchors = []
    for k, (_, ids) in enumerate(parts):
        closest = ids[costs[ids, :n].argmin(axis=0)]
        anchors.append(closest)
        weights[n + k, :n] = costs[closest, np.arange(n)]
    distances, prev = _shortest(weights, np.arange(n, n + m), return_predecessors=True)

    def trace(k, v):
        path = [v]
        while prev[k, v] < n:
            v = prev[k, v]
            path.append(v)
        return [anchors[k][v], *reversed(path)]

    result = np.full((count, count), inf)
    for a, b in sorted(combinations(range(m), 2), key=lambda pair: bounds[pair]):
        i, left = parts[a]
        j, right = parts[b]
        if i == j:
            continue
        direct = costs[np.ix_(left, right)].min()
        via = distances[a, :n] + distances[b, :n]
        best = min(result[i, j], direct, via.min())
        if bounds[a, b] + GRID / 10 < best and np.isfinite(via.min()):
            seen = set()
            seen_edges = set()
            order = np.argsort(via)
            # Deduplicate by (ring, segment) homotopy class and cover every boundary segment.
            for v in order:
                if not np.isfinite(via[v]):
                    break
                edge_key = (int(loops[v]), tuple(spans[v].ravel()))
                if len(seen) >= 16 and edge_key in seen_edges:
                    continue
                path = trace(a, v) + trace(b, v)[-2::-1]
                if len(set(path)) != len(path):
                    continue
                sig = tuple(k for k, _ in groupby((int(loops[u]), tuple(spans[u].ravel())) for u in path[1:-1]))
                if sig in seen:
                    continue
                seen.add(sig)
                seen_edges.add(edge_key)
                best = min(best, _tighten(path, mesh, wall, air, face, core, height))
        result[i, j] = result[j, i] = best
    return result


def _routes(solid, surface, contacts, height, count):
    face = surface.buffer(GRID, join_style="mitre")
    core = solid.buffer(-GRID, join_style="mitre")
    sh.prepare(face)
    sh.prepare(core)
    if len({z for _, z, _ in contacts}) == 1 and contacts[0][1] in (0, height):
        ids = sorted({k for k, _, _ in contacts})
        shapes = [sh.union_all([g for k, _, g in contacts if k == i]) for i in ids]
        count = len(shapes)
        graph = _plane(surface, shapes)
        air = sh.distance(np.asarray(shapes)[:, None], shapes)
        creep = _shortest(graph, 0)[1]
        graph[2:count] = inf  # Remove floating bridges for comparison.
        direct = _shortest(graph, 0)[1]
        clearance = _shortest(air, 0)[1]
        return clearance, creep, creep < direct or clearance < air[0, 1]
    mesh = _mesh(solid, contacts, height)
    surface_cost, air_cost = _matrices(mesh, face, core, height)

    args = face, core, height, count
    creep = _solve(mesh, surface_cost, False, *args, _bounds(contacts, solid, surface, False))
    air = _solve(mesh, air_cost, True, *args, _bounds(contacts, solid, surface, True))
    air = np.minimum(creep, air)
    c, a = _shortest(creep, 0)[1], _shortest(air, 0)[1]
    return a, c, c < creep[0, 1] or a < air[0, 1]


def _measure(spec, domains, stack, copper, floating, geometry):
    solid, surface, shortcuts, plated, effective, rejected = geometry
    origin = stack[0].z_bottom_nm + stack[0].thickness_nm
    height = max(0, stack[-1].z_bottom_nm - origin)
    layers = {layer.layer_id: layer for layer in stack}
    outer = {stack[0].layer_id: 0, stack[-1].layer_id: height}
    metal = [defaultdict(list), defaultdict(list)]
    contacts = []

    def expose(node, lid, shape):
        if lid in outer:
            clipped = sh.get_parts(shape.intersection(surface))
            contacts.extend((node, outer[lid], g) for g in clipped if not g.is_empty)
        if sh.dwithin(shape, solid.boundary, GRID):
            wall = _wall_contact(shape, solid.boundary)
            layer = layers[lid]
            z = layer.z_bottom_nm - origin
            for level in [outer[lid]] if lid in outer else [z, z + layer.thickness_nm]:
                contacts.extend((node, level, g) for g in sh.get_parts(wall) if not g.is_empty)

    for i, key in enumerate((spec.domain_a_id, spec.domain_b_id)):
        for lid, net, g in copper:
            if net in domains[key]:
                metal[i][lid].append(g)
                expose(i, lid, g)
    buried = all(metal) and len({i for i, _, _ in contacts}) < 2
    for node, parts in enumerate(floating, 2):
        for lid, shape in parts:
            expose(node, lid, shape)
    for node, wall in enumerate(plated, 2 + len(floating)):
        contacts.extend((node, z, wall) for z in {0, height, *(z for _, z, _ in contacts)})
    count = 2 + len(floating) + len(plated)
    air = creep = None if buried else inf
    bridged = False
    if {0, 1} <= {i for i, _, _ in contacts}:
        air, creep, bridged = _routes(solid, surface, contacts, height, count)
    banks = [{lid: sh.union_all(parts) for lid, parts in bank.items()} for bank in metal]
    dti = _dti(banks, layers, outer, solid, shortcuts, plated)
    violations = []
    for name, value, limit in (
        ("air_clearance", air, spec.min_clearance_nm),
        ("creepage_25d", creep, spec.min_creepage_nm),
        ("dti", dti, spec.min_dti_nm),
    ):
        if value is not None and (value == inf or round(value) < limit):
            reason = "no exposed route" if value == inf else f"{value:g} nm below {limit} nm"
            violations.append(
                ViolationRecord(
                    code=CV.CV_ISOLATION,
                    severity="fatal",
                    rule_id=name,
                    message=f"Barrier {spec.barrier_id} {name} {reason}",
                    measured_nm=None if value == inf else round(value),
                    required_nm=limit,
                )
            )
    # No exposed route (inf) earns zero distance. Buried terminals (None)
    # have no surface constraint and must not contribute to the minimum.
    clearance_nm = round(air) if air not in (None, inf) else 0
    creepage_nm = round(creep) if creep not in (None, inf) else 0
    dti_nm = None if dti is None else round(dti)
    return InsulationMeasurement(
        barrier_id=spec.barrier_id,
        domain_a_id=spec.domain_a_id,
        domain_b_id=spec.domain_b_id,
        measured_air_clearance_nm=clearance_nm,
        measured_creepage_25d_nm=creepage_nm,
        measured_dti_nm=dti_nm,
        clearance_margin_nm=None if air is None else clearance_nm - spec.min_clearance_nm,
        creepage_margin_nm=None if creep is None else creepage_nm - spec.min_creepage_nm,
        dti_margin_nm=None if dti_nm is None else dti_nm - spec.min_dti_nm,
        required_clearance_nm=spec.min_clearance_nm,
        required_creepage_nm=spec.min_creepage_nm,
        required_dti_nm=spec.min_dti_nm,
        floating_metal_bridged=bool(bridged),
        slot_grooves_effective=sorted(effective),
        slot_grooves_rejected_narrow=sorted(rejected),
        passed=not violations,
    ), violations


def _validate_barriers(mapping, domains):
    if mapping.voltage_regime == "BARRIER_RATED" and not mapping.galvanic_barriers:
        raise AssumptionViolation(HypothesisId.H08, "BARRIER_RATED requires explicit galvanic_barriers")
    if mapping.voltage_regime == "SELV_NO_BARRIER" and mapping.galvanic_barriers:
        raise AssumptionViolation(HypothesisId.H08, "SELV_NO_BARRIER conflicts with galvanic_barriers")

    covered = set()
    for spec in mapping.galvanic_barriers:
        if spec.domain_a_id == spec.domain_b_id:
            raise AssumptionViolation(HypothesisId.H08, f"Barrier {spec.barrier_id} requires distinct domains")
        endpoints = {spec.domain_a_id, spec.domain_b_id}
        if not endpoints <= domains.keys():
            raise AssumptionViolation(HypothesisId.H08, f"Unknown domain on barrier {spec.barrier_id}")
        covered.update(endpoints)

    voltages = []
    for domain in mapping.domains:
        levels = (domain.min_voltage_mv, domain.max_voltage_mv, domain.nominal_voltage_mv)
        high = domain.is_mains_or_hv or any(abs(v) > SELV_LIMIT_MV for v in levels)
        if high and domain.domain_id not in covered:
            raise AssumptionViolation(
                HypothesisId.H08,
                f"High-voltage or mains domain {domain.domain_id} requires explicit galvanic_barriers",
            )
        voltages.extend(levels)
    if not mapping.galvanic_barriers and voltages and max(voltages) - min(voltages) > SELV_LIMIT_MV:
        raise AssumptionViolation(HypothesisId.H08, "Unbarriered voltage span exceeds 60 V")


def _substrate(outline, drills):
    rim = Polygon(coords(outline.outer_ring))
    cuts = [(s.slot_id, s.polygon, s.plated) for s in outline.milled_slots]
    milled_count = len(cuts)
    cuts.extend((d.drill_id, d.slot_outline, False) for d in drills if d.kind == "slot_npth")
    voids, plated, seen = [], [], set()
    for i, (key, path, conductive) in enumerate(cuts + [(None, c, False) for c in outline.cutouts]):
        if len(path) < 3:
            raise AssumptionViolation(HypothesisId.H08, f"Invalid slot {key}: fewer than three vertices")
        shape = Polygon(coords(path))
        if not shape.is_valid or not shape.area:
            raise AssumptionViolation(HypothesisId.H08, f"Invalid slot {key}")
        # Compare in board coordinates before translating for the width cache.
        normalized = sh.normalize(sh.simplify(shape, 0))
        if i >= milled_count and normalized in seen:
            continue
        seen.add(normalized)
        width = _groove_diameter(sh.transform(normalized, lambda xy: xy - xy[0]))
        if conductive:
            plated.append(shape.boundary)
        voids.append((key, shape, width, conductive))
    solid = rim - sh.union_all([g for _, g, _, _ in voids])
    pieces = sh.get_parts(solid)
    slots = [(k, g, w, c, sum(sh.intersects(pieces, g)) > 1) for k, g, w, c in voids]

    @lru_cache(maxsize=4)
    def for_degree(degree):
        minimum = GROOVE_X_NM[degree]
        removed, shortcuts, effective, rejected = [], [], set(), set()
        for key, shape, width, conductive, split in slots:
            if conductive or width >= minimum:
                removed.append(shape)
            if conductive:
                continue
            if key is not None:
                (effective if width >= minimum else rejected).add(key)
            if split or width < minimum:
                shortcuts.append(shape.boundary)
        return solid, rim - sh.union_all(removed), shortcuts, plated, effective, rejected

    return for_degree


def check_insulation(board: BoardIR, canonical: CanonicalBoard) -> InsulationFact:
    mapping = board.voltage_domains
    if any(d.name.strip().upper() == "UNRATED" for d in mapping.domains):
        raise AssumptionViolation(
            HypothesisId.H08,
            "Unrated voltage domains cannot pass insulation evaluation. Rate all nets in Pre-Flight (B1).",
        )
    domains = {d.domain_id: set(d.net_ids) for d in mapping.domains}
    assigned = set().union(*domains.values())
    missing = sorted({n.net_id for n in board.nets if n.net_id} - assigned)
    if len(domains) != len(mapping.domains) or sum(len(d.net_ids) for d in mapping.domains) != len(assigned):
        raise AssumptionViolation(HypothesisId.H08, "Ambiguous voltage domain assignment")
    if missing:
        raise AssumptionViolation(
            HypothesisId.H08, f"Missing voltage domains for {missing}", context={"missing_net_ids": missing}
        )
    _validate_barriers(mapping, domains)
    if not mapping.galvanic_barriers:
        return InsulationFact(
            voltage_regime="SELV_NO_BARRIER",
            skip_reason=SkipReason.NOT_APPLICABLE_SELV,
            verdict=Verdict.SKIPPED,
        )
    view = canonical.exact_fab_view
    substrate = _substrate(expanded_outline(view.outline), board.drills)
    degrees = {d.domain_id: d.pollution_degree for d in mapping.domains}
    conductors = (layer for layer in board.stackup.layers if layer.kind == "copper")
    stack = sorted(conductors, key=lambda layer: layer.z_bottom_nm)
    if not stack:
        raise AssumptionViolation(HypothesisId.H08, "Barrier requires copper layers")
    copper = list(copper_polygons(view))
    unassigned = defaultdict(list)
    for lid, net, shape in copper:
        if net == 0:
            unassigned[lid].append(shape)
    for c in board.components:
        if (
            (c.is_shield or c.is_conductive_floating_body)
            and c.body_outline
            and not any(p.net_id for p in c.pads)
        ):
            unassigned[stack[-1 if c.side == "top" else 0].layer_id].append(Polygon(coords(c.body_outline)))
    groups = defaultdict(list)
    for lid, part, root in floating_parts(board, canonical.topology, unassigned):
        groups[root].append((lid, part))
    facts, errors = [], []
    for spec in mapping.galvanic_barriers:
        geometry = substrate(max(degrees[spec.domain_a_id], degrees[spec.domain_b_id]))
        fact, issues = _measure(spec, domains, stack, copper, list(groups.values()), geometry)
        facts.append(fact)
        errors.extend(issues)
    margins = (
        margin
        for fact in facts
        for margin in (fact.clearance_margin_nm, fact.creepage_margin_nm, fact.dti_margin_nm)
        if margin is not None
    )
    return InsulationFact(
        voltage_regime="BARRIER_RATED",
        skip_reason=SkipReason.NONE,
        min_margin_nm=min(margins, default=None),
        measurements=facts,
        violations=errors,
        verdict=Verdict.FAILED if errors else Verdict.VERIFIED,
    )
