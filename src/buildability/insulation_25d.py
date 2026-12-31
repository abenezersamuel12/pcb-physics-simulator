"""Shortest insulation paths on the extruded, integer-grid fabrication outline."""

from collections import defaultdict
from functools import lru_cache
from itertools import pairwise, product
from math import ceil, hypot, inf

import numpy as np
import shapely as sh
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


def _atoms(shape):
    """GEOS overlays can nest multi-geometries inside collections."""
    if hasattr(shape, "geoms"):
        for part in shape.geoms:
            yield from _atoms(part)
    elif not shape.is_empty:
        yield shape


def _segments(shape):
    for part in _atoms(shape):
        if isinstance(part, Point):
            yield part
        else:
            for ring in (part.exterior, *part.interiors) if isinstance(part, Polygon) else (part,):
                yield from (sh.LineString([a, b]) for a, b in pairwise(ring.coords) if a != b)


_BATCH = 4096


def _batches(items):
    for start in range(0, len(items), _BATCH):
        yield items[start : start + _BATCH]


def _features(shape):
    """Vectorize each ring independently, never connecting disjoint components."""
    lines, points = [], []
    for part in _atoms(shape):
        if isinstance(part, Point):
            points.append(part)
        elif isinstance(part, Polygon):
            lines.extend(sh.get_rings(part))
        else:
            lines.append(part)
    xy, ids = sh.get_coordinates(lines, return_index=True)
    use = (ids[:-1] == ids[1:]) & (xy[:-1] != xy[1:]).any(axis=1)
    edges = sh.linestrings(np.stack([xy[:-1][use], xy[1:][use]], axis=1))
    return sh.points(sh.get_coordinates(shape)), np.concatenate((edges, np.asarray(points, dtype=object)))


def _projections(a, b, face, bound):
    best = bound
    for left, right in ((a, b), (b, a)):
        vertices, edges = left[0], right[1]
        if len(edges) < len(vertices):
            vertices, edges = edges, vertices
        tree = sh.STRtree(edges) if len(vertices) > 1 else None
        for item in vertices:
            ids = (
                tree.query(item, predicate="dwithin", distance=best)
                if tree is not None and best < inf
                else np.arange(len(edges))
            )
            for batch in _batches(ids):
                distances = sh.distance(item, edges[batch])
                order = np.flatnonzero(distances < best)
                order = order[np.argsort(distances[order])]
                for start in range(0, len(order), 128):
                    near = order[start : start + 128]
                    rays = sh.shortest_line(item, edges[batch[near]])
                    ok = sh.covers(face, rays) | (distances[near] == 0)
                    if ok.any():
                        best = distances[near[ok][0]]
                        break
    return best if best < bound else inf


def _visible_gap(a, b, face):
    """For a blocked chord, check both sets of perpendicular feet, including holes."""
    return _projections(_features(a), _features(b), face, inf)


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


def _network(size, lower, edge, *, source=0, target=1, blocked=None, limit=inf):
    """Dijkstra over equipotentials, with a reverse search on optimistic leg costs.

    Every continuation costs at least its relaxed distance to the target, even
    through a chain of zero-cost bridges. Only an actual path sets an upper bound.
    Keep one label per vertex, generating edges as needed.
    """

    def search(start, goal, potential):
        dist = np.full(size, inf)
        dist[start] = 0
        pending = set(range(size))
        pending.discard(blocked)
        direct = inf
        while pending:
            i = min(pending, key=dist.__getitem__)
            pending.remove(i)
            if i == goal or dist[i] == inf:
                break
            for j in sorted(pending, key=lambda v: v != goal):
                if potential is None:
                    dist[j] = min(dist[j], dist[i] + lower(i, j))
                    continue
                cutoff = min(limit, dist[goal]) if goal is not None else limit
                budget = min(dist[j], cutoff - potential[j]) - dist[i]
                if budget <= 0 or lower(i, j) >= budget:
                    continue
                cost = edge(i, j, budget)
                if i == start and j == goal:
                    direct = cost
                dist[j] = min(dist[j], dist[i] + cost)
        return dist, direct

    if target is None:  # All distances to plated walls, excluding the opposite bank.
        return search(source, None, np.zeros(size))[0]
    potential = search(target, None, None)[0] if size > 2 else np.zeros(size)
    dist, direct = search(source, target, potential)
    return dist[target], dist[target] < direct


class _Plane:
    """Implicit planar visibility graph. Bends occur only at substrate reflex vertices."""

    def __init__(self, base, terminals):
        self.face = base.buffer(GRID, join_style="mitre")
        sh.prepare(self.face)
        self.shapes = np.asarray([*terminals, *sh.points(_turns(base))])
        self.n = len(terminals)

    def __getitem__(self, pair):
        i, j = pair
        a, b = self.shapes[[i, j]]
        ray = sh.shortest_line(a, b)
        if not ray.length or self.face.covers(ray):
            return ray.length
        return _visible_gap(a, b, self.face) if min(i, j) < self.n else inf

    def distance(self, limit):
        """A* between two terminals. Projected distance to the goal is consistent."""
        shapes, face = self.shapes, self.face

        @lru_cache(maxsize=2)
        def features(k):
            return _features(shapes[k])

        dist = np.full(len(shapes), inf)
        dist[0] = 0
        remaining = np.zeros(len(shapes))
        remaining[2:] = sh.distance(shapes[1], shapes[2:])
        pending = np.ones(len(shapes), bool)
        while True:
            scores = np.where(pending, dist + remaining, inf)
            i = scores.argmin()
            if scores[i] >= limit or i == 1:
                return dist[1]
            pending[i] = False
            for ids in _batches(np.flatnonzero(pending)):
                rays = sh.shortest_line(shapes[i], shapes[ids])
                lengths = sh.length(rays)
                budgets = np.minimum(dist[ids], limit - remaining[ids]) - dist[i]
                use = lengths < budgets
                valid = use & ((lengths == 0) | sh.covers(face, rays))
                dist[ids[valid]] = dist[i] + lengths[valid]
                for k in np.flatnonzero(use & ~valid & ((i == 0) | (ids == 1))):
                    j = ids[k]
                    left = features(0) if i == 0 else (shapes[[i]],) * 2
                    right = features(1) if j == 1 else (shapes[[j]],) * 2
                    gap = _projections(left, right, face, budgets[k])
                    dist[j] = min(dist[j], dist[i] + gap)
                limit = min(limit, dist[1])


def _plane(base, terminals):
    return _Plane(base, terminals)


def _nearest(left, right):
    if len(left) > len(right):
        left, right = right, left
    ids, distances = right.query_nearest(left.geometries, all_matches=False, return_distance=True)
    x, y = ids[:, distances.argmin()]
    return sh.shortest_line(left.geometries[x], right.geometries[y])


def _detour(base, left, right, budget):
    """A blocked nearest pair is not necessarily the winning pair. Use a
    visible witness to restrict the search to components within its radius.
    """
    if len(left) > len(right):
        left, right = right, left
    if sum(sh.get_num_coordinates(t.geometries).sum() for t in (left, right)) <= _BATCH:
        terminals = [sh.union_all(t.geometries) for t in (left, right)]
        return _plane(base, terminals).distance(budget)
    best = budget
    if best == inf:
        ids, distances = right.query_nearest(left.geometries, all_matches=False, return_distance=True)
        for k in np.argsort(distances):
            i, j = ids[:, k]
            ray = sh.shortest_line(left.geometries[i], right.geometries[j])
            if base.covers(ray):
                best = ray.length
                break
    for a in left.geometries:
        parts = right.geometries
        if best < inf:
            parts = parts[right.query(a, predicate="dwithin", distance=best)]
        for b in parts:
            ray = sh.shortest_line(a, b)
            if ray.length < best:
                if not ray.length or base.covers(ray):
                    best = ray.length
                else:
                    best = min(best, _plane(base, [a, b]).distance(best))
    return best if best < budget else inf


def _dti(metal, layers, outer, solid, shortcuts, plated_shortcuts=()):
    nearest = lru_cache(maxsize=512)(_nearest)
    banks = [{lid: sh.STRtree(parts) for lid, parts in bank.items()} for bank in metal]
    extras = [sh.STRtree([g]) for g in (*shortcuts, *plated_shortcuts)]
    best = inf
    for a, b in sorted(product(*metal), key=lambda pair: pair[0] != pair[1]):
        if a == b and a in outer:
            continue
        lo, hi = sorted((layers[a], layers[b]), key=lambda layer: layer.z_bottom_nm)
        dz = max(0, hi.z_bottom_nm - lo.z_bottom_nm - lo.thickness_nm)
        if dz >= best and not plated_shortcuts:
            continue
        shapes = [banks[0][a], banks[1][b], *extras]

        def ray(i, j):
            return nearest(shapes[min(i, j)], shapes[max(i, j)])

        def lower(i, j):
            return ray(i, j).length

        def edge(i, j, budget):
            chord = ray(i, j)
            if not chord.length or solid.covers(chord):
                return chord.length
            return _detour(solid, shapes[i], shapes[j], budget)

        start = 2 + len(shortcuts)
        if dz < best:
            # A visible pair of legs through one shortcut is a feasible
            # witness, even if the shortest bank-to-bank chord is blocked.
            for k in range(2, start):
                x, y = ray(0, k), ray(1, k)
                via = hypot(x.length + y.length, dz)
                if via < best and (not x.length or solid.covers(x)) and (not y.length or solid.covers(y)):
                    best = via
            distance, _ = _network(start, lower, edge, limit=best)
            best = min(best, hypot(distance, dz))
        if plated_shortcuts:
            # Through-board plating shorts Z. Never traverse the opposite domain for free.
            d0, d1 = (
                _network(len(shapes), lower, edge, source=i, target=None, blocked=1 - i, limit=best)
                for i in (0, 1)
            )
            best = min(best, (d0[start:] + d1[start:]).min())
    return None if best == inf else best


def _mesh(solid, contacts, height, levels=(), best=inf):
    """Sample the wall rings independently of copper. The fourth coordinate is arc length."""
    nodes, lengths, parts, initial = [], [], [], []
    neighbors = defaultdict(list)
    levels = {0, height, *levels, *(z for _, z, _ in contacts)}
    if height > 0:
        levels.add(height / 2)
    rings = sh.get_rings(sh.get_parts(solid))
    for r, ring in enumerate(rings):
        lengths.append(ring.length)
        s = 0
        xy = sh.get_coordinates(ring)
        edges = sh.linestrings(np.stack([xy[:-1], xy[1:]], axis=1))
        active = np.ones(len(edges), bool)
        if best < inf:
            # A path visiting ANY point of this span projects to at least
            # these two distances, and still has to cover the full rise.
            (_, z1, left), (_, z2, right) = contacts
            dx, dy = sh.distance(edges, left), sh.distance(edges, right)
            active = np.hypot(dx + dy, z1 - z2) <= best
        for index, (a, b) in enumerate(pairwise(ring.coords)):
            d = hypot(b[0] - a[0], b[1] - a[1])
            count = max(2, min(24, ceil(d / 500000)))
            for z in (0, height):
                segment = ((*a, z, s), (*b, z, s + d))
                for p in segment:
                    neighbors[r, p[:3]].append(segment)
            if not active[index]:
                s += d
                continue
            for k in range(count):
                xy = tuple(x + (y - x) * k / count for x, y in zip(a, b))
                for z in sorted(levels if not k else (0, height)):
                    if best < inf and z in (0, height):
                        if hypot(dx[index], z - z1) + hypot(dy[index], z - z2) > best:
                            continue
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
    return (
        n,
        *map(np.asarray, zip(*nodes)),
        np.array(lengths),
        parts,
        np.asarray(initial).reshape(-1, 4),
        neighbors,
    )


class _Wall:
    """Implicit wall graph. Only predecessors need to retain the chosen leg type."""

    def __init__(self, mesh, face, core, height, air):
        n, self.nodes, spans, self.loops, self.lengths, _, initial, _ = mesh
        self.z = np.r_[initial[:, 2], spans[n:, 0, 2]]
        self.s = np.r_[initial[:, 3], spans[n:, :, 3].mean(axis=1)]
        self.half = abs(spans[:, 0, 3] - spans[:, 1, 3]) / 2
        self.half[:n] = 0
        self.exposed = ~sh.contains_properly(core, self.nodes)
        self.face, self.core, self.height, self.air = face, core, height, air
        self.n = n

    def legs(self, i, j):
        dz = abs(self.z[i] - self.z[j])
        flat = (dz == 0) & ((self.z[i] == 0) | (self.z[i] == self.height))
        through = ~flat & self.exposed[i] & self.exposed[j] & self.air
        straight = np.full(dz.shape, inf)
        use = flat | through
        if use.any():
            rays = sh.shortest_line(self.nodes[i[use]], self.nodes[j[use]])
            length = sh.length(rays)
            if self.air:
                ok = flat[use].copy()
                ok[~ok] = sh.disjoint(self.core, rays[~ok])
            else:
                ok = (length == 0) | sh.covers(self.face, rays)
            straight[use] = np.where(ok, np.hypot(length, dz[use]), inf)
        same = (self.loops[i] == self.loops[j]) & (self.loops[i] >= 0)
        perimeter = self.lengths[self.loops[i]]
        gap = abs(self.s[i] - self.s[j]) % perimeter
        along = np.maximum(0, np.minimum(gap, perimeter - gap) - self.half[i] - self.half[j])
        arc = np.where(same, np.hypot(along, dz), inf)
        return np.minimum(arc, straight), arc < straight

    def attach(self, ids):
        """Start on any segment of this contact. Relax each unsettled wall node once per row."""
        dist = np.full(self.n, inf)
        prev = np.full(self.n, -1)
        wall = np.zeros(self.n, bool)
        for j in _batches(np.arange(self.n)):
            width = _BATCH // len(j)
            for start in range(0, len(ids), width):
                segments = ids[start : start + width]
                costs, arcs = self.legs(np.repeat(segments, len(j)), np.tile(j, len(segments)))
                k = costs.reshape(-1, len(j)).argmin(axis=0)
                selected = k * len(j) + np.arange(len(j))
                better = costs[selected] < dist[j]
                dest = j[better]
                dist[dest] = costs[selected[better]]
                prev[dest] = segments[k[better]]
                wall[dest] = arcs[selected[better]]

        pending = np.ones(self.n, bool)
        for _ in range(self.n):
            scores = np.where(pending, dist, inf)
            i = scores.argmin()
            if scores[i] == inf:
                break
            pending[i] = False
            for j in _batches(np.flatnonzero(pending & (dist > dist[i]))):
                costs, arcs = self.legs(np.full_like(j, i), j)
                better = dist[i] + costs < dist[j]
                dest = j[better]
                dist[dest] = dist[i] + costs[better]
                prev[dest], wall[dest] = i, arcs[better]
        return dist, prev, wall


def _tighten(path, mesh, wall, air, face, core, height):
    """Minimize the sum of leg lengths over bounded slides. On a line the
    Fermat point is the average of the two feet weighted by opposite heights.
    Validate the entire proposed path before accepting any improvement.
    """
    _, _, spans, loops, lengths, _, initial, neighbors = mesh
    starts, ends = spans[path, 0].tolist(), spans[path, 1].tolist()
    points = starts.copy()
    points[1:-1] = initial[path[1:-1]].tolist()
    arcs = [lengths[loops[i]] if flag else 0 for i, flag in zip(path, wall)]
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


def _solve(mesh, face, core, height, air, best):
    """Shortest paths from the two contacts meet at a wall sample or directly."""
    n, _, spans, loops, _, parts, _, _ = mesh
    (_, left), (_, right) = parts
    graph = _Wall(mesh, face, core, height, air)
    # Same-face routes are handled in leg(). Keep all contacts for attachment below.
    direct_left = left[graph.exposed[left]]
    direct_right = right[graph.exposed[right]]
    pairs = len(direct_left) * len(direct_right)
    for start in range(0, pairs, _BATCH):
        k = np.arange(start, min(start + _BATCH, pairs))
        i, j = np.divmod(k, len(direct_right))
        costs, _ = graph.legs(direct_left[i], direct_right[j])
        best = min(best, costs.min())

    def trace(prev, flags, v):
        path, arcs = [v], []
        while v < n:
            arcs.append(flags[v])
            v = prev[v]
            path.append(v)
        return path, arcs

    if not n:
        return best
    a, pa, wa = graph.attach(left)
    b, pb, wb = graph.attach(right)
    via = a + b
    best = min(best, via.min())
    seen = set()
    for v in np.argsort(via):
        if not np.isfinite(via[v]):
            break
        p, x = trace(pa, wa, v)
        q, y = trace(pb, wb, v)
        path = p[::-1] + q[1:]
        if len(set(path)) != len(path):
            continue
        flags = x[::-1] + y
        sig = tuple((int(loops[u]), tuple(spans[u].ravel())) for u in path), tuple(flags)
        if sig not in seen:
            seen.add(sig)
            best = min(best, _tighten(path, mesh, flags, air, face, core, height))
    return best


def _bounds(left, right, dz, solid, surface, air, best):
    """Stream one row at a time. A change in elevation requires access to the wall.

    A surface path must also cross every separating section. Its projected
    length is at least the sum of the two distances to the same component.
    """
    tree = sh.STRtree(right)
    boundary = solid.boundary
    for a in left:
        right = tree.geometries
        if best < inf:
            ids = tree.query(a, predicate="dwithin", distance=best)
            if not len(ids):
                continue
            right = right[ids]
        xy = sh.distance(a, right)
        improves = np.hypot(xy, dz) < best
        right = right[improves]
        if not len(right):
            continue
        xy = xy[improves]
        legs = a.distance(boundary) + sh.distance(right, boundary)
        boxes = sh.bounds(right)
        bounds = legs + np.hypot(np.maximum(0, xy - legs), dz)
        if not air and (bounds < best).any():
            for ring in sh.get_rings(sh.get_parts(surface)):
                for axis, mid in enumerate(ring.centroid.coords[0]):
                    across = ((a.bounds[axis + 2] < mid) & (boxes[:, axis] > mid)) | (
                        (a.bounds[axis] > mid) & (boxes[:, axis + 2] < mid)
                    )
                    ids = np.flatnonzero(across & (bounds < best))
                    if len(ids):
                        section = sh.LineString(
                            [(y, mid) if axis else (mid, y) for y in surface.bounds[1 - axis :: 2]]
                        )
                        via = np.full(len(ids), inf)
                        for part in sh.get_parts(section.intersection(surface)):
                            via = np.minimum(via, a.distance(part) + sh.distance(right[ids], part))
                        xy[ids] = np.maximum(xy[ids], via)
                        bounds[ids] = legs[ids] + np.hypot(np.maximum(0, xy[ids] - legs[ids]), dz)
        for k in np.argsort(bounds):
            if bounds[k] >= best:
                break
            yield bounds[k], a, right[k]


def _routes(solid, surface, contacts, height, count):
    groups = [defaultdict(list) for _ in range(count)]
    for owner, level, shape in contacts:
        groups[owner][level].extend(_atoms(shape))
    groups = [{z: np.asarray(parts) for z, parts in group.items()} for group in groups if group]
    trees = [{z: sh.STRtree(parts) for z, parts in group.items()} for group in groups]
    levels = {z for group in groups for z in group}
    face = surface.buffer(GRID, join_style="mitre")
    core = solid.buffer(-GRID, join_style="mitre")
    sh.prepare(face)
    sh.prepare(core)

    # Retain source and destination queries across the two metrics.
    terminal_ray = lru_cache(maxsize=8 * len(groups))(_nearest)
    other_ray = lru_cache(maxsize=512)(_nearest)

    def nearest(i, j, z, w):
        if i > j:
            i, j, z, w = j, i, w, z
        lookup = terminal_ray if i < 2 else other_ray
        return lookup(trees[i][z], trees[j][w])

    def lower(i, j):
        return min(hypot(nearest(i, j, z, w).length, z - w) for z, w in product(groups[i], groups[j]))

    def wrap(i, j, z, w, a, b, air, best):
        if best == inf and {z, w} == {0, height}:
            # A feasible vertical drop at a corner gives a first upper bound.
            for ring in sh.get_rings(sh.get_parts(solid)):
                corners = sh.points(sh.get_coordinates(ring))
                x, y = sh.shortest_line(a, corners), sh.shortest_line(b, corners)
                dx, dy = sh.length(x), sh.length(y)
                ok = (
                    np.ones(len(x), bool)
                    if air
                    else ((sh.covers(face, x) | (dx == 0)) & (sh.covers(face, y) | (dy == 0)))
                )
                best = min(best, (dx[ok] + dy[ok] + height).min(initial=inf))
                u, v = dx.argmin(), dy.argmin()
                if (not dx[u] or face.covers(x[u])) and (not dy[v] or face.covers(y[v])):
                    gap = abs(ring.project(corners[u]) - ring.project(corners[v]))
                    arc = min(gap, ring.length - gap)
                    best = min(best, dx[u] + dy[v] + hypot(arc, height))
        mesh = _mesh(solid, [(i, z, a), (j, w, b)], height, levels, best)
        return _solve(mesh, face, core, height, air, best)

    def leg(i, j, budget, air):
        best = budget
        # A same-face path projects onto the face without increasing length.
        # Air can cross any void. Surface travel must detour around credited slots.
        for z in sorted(groups[i].keys() & groups[j].keys() & {0, height}):
            ray = nearest(i, j, z, z)
            if ray.length >= best:
                continue
            if air or not ray.length or face.covers(ray):
                best = ray.length
            else:
                best = min(best, _detour(surface, trees[i][z], trees[j][z], best))
        for z, w in product(groups[i], groups[j]):
            if z == w and z in (0, height):
                continue
            if hypot(nearest(i, j, z, w).length, z - w) >= best:
                continue

            def candidates():
                return _bounds(groups[i][z], groups[j][w], z - w, solid, surface, air, best)

            first = min(candidates(), key=lambda entry: entry[0], default=None)
            if first is None:
                continue
            _, a, b = first
            best = wrap(i, j, z, w, a, b, air, best)
            for bound, a, b in candidates():
                if bound < best and (a is not first[1] or b is not first[2]):
                    best = wrap(i, j, z, w, a, b, air, best)
        return best if best < budget else inf

    def surface_leg(i, j, budget):
        return leg(i, j, budget, False)

    def air_leg(i, j, budget):
        return leg(i, j, budget, True)

    creep, surface_bridge = _network(len(groups), lower, surface_leg)
    clearance, air_bridge = _network(len(groups), lower, air_leg)
    return min(clearance, creep), creep, surface_bridge or air_bridge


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
    dti = _dti(metal, layers, outer, solid, shortcuts, plated)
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
            raise AssumptionViolation(
                HypothesisId.H08, f"Barrier {spec.barrier_id} requires distinct domains"
            )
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
    if rim.is_empty or not rim.is_valid:
        raise AssumptionViolation(HypothesisId.H08, "Invalid insulation outline")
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
    for lid, net, shape in copper:
        if shape.is_empty or not shape.is_valid:
            raise AssumptionViolation(HypothesisId.H08, f"Invalid copper on layer {lid}, net {net}")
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
            body = Polygon(coords(c.body_outline)) if len(c.body_outline) >= 3 else Polygon()
            if body.is_empty or not body.is_valid:
                raise AssumptionViolation(HypothesisId.H08, f"Invalid floating body outline for {c.refdes}")
            unassigned[stack[-1 if c.side == "top" else 0].layer_id].append(body)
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
