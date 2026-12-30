"""Two reconstructions: closed-set polygon adjacency and a noded 1 nm cell complex."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from fractions import Fraction
from itertools import groupby
from math import ceil

import numpy as np
import shapely as sh

from schemas.canonical_board import (
    ComponentAttachmentFlag,
    ConductorComponent,
    CwComplexH1Witness,
    DcSolverView,
    GeometryApproximationWitness,
    NetShortPair,
    PhysicalTopologyGraph,
)
from schemas.errors import AssumptionViolation, HypothesisId

from .clipper2_bridge import canonical_polygon, clipper2_intersection, polygon_area_nm2
from .lowerer import (
    FAB_CIRCLE_SIDES,
    PLATED,
    _offsets,
    barrel,
    bore,
    circle_xy,
    drill_path,
    geometry,
    interiors_overlap,
    outline_polygons,
    pad_polygon,
    primitive_polygons,
    resolve_pad_group,
    solver_barrels,
    solver_sheets,
    span,
    xy,
)


def _fail(message, **context):
    raise AssumptionViolation(HypothesisId.H05, message, context)


class _Sets:
    def __init__(self):
        self.parents = {}

    def root(self, k):
        parent = self.parents
        parent.setdefault(k, k)
        while parent[k] != k:
            parent[k] = parent[parent[k]]
            k = parent[k]
        return k

    def join(self, a, b):
        a, b = self.root(a), self.root(b)
        self.parents[max(a, b)] = min(a, b)

    def partition(self, keys):
        groups = defaultdict(list)
        for i, key in enumerate(keys):
            groups[self.root(key)].append(i)
        return sorted(map(tuple, groups.values()))


@dataclass(frozen=True)
class _Metal:
    layer: int
    net: int
    shape: sh.Polygon
    drill: int | None = None
    twice_area: int = 0


def _fab_walls(board):
    """Translate each annular template in one int64 batch. No intermediate
    schema objects are needed for the fabrication graph's barrel nodes."""

    templates = defaultdict(list)
    walls = {}
    for d in board.drills:
        if d.kind not in PLATED:
            continue
        if d.slot_outline or d.plating_thickness_nm < 3:
            poly = barrel(d)
            walls[d.drill_id] = geometry(poly), int(2 * polygon_area_nm2(poly))
        else:
            templates[d.drill_diameter_nm, d.plating_thickness_nm].append(d)

    def twice(path):
        return sum(x * v - y * u for (x, y), (u, v) in zip(path, path[1:] + path[:1]))

    for (diameter, thickness), drills in templates.items():
        centers = np.array([xy(d.center) for d in drills], dtype=np.int64)[:, None, :]
        radius = diameter / 2
        outer = _offsets(radius, FAB_CIRCLE_SIDES)
        shells = sh.linearrings(centers + outer)
        area = twice(outer)
        holes = None
        if radius > thickness:
            inner = _offsets(radius - thickness, FAB_CIRCLE_SIDES)
            area -= twice(inner)
            holes = sh.linearrings(centers + inner)[:, None]
        for d, ring in zip(drills, sh.polygons(shells, holes), strict=True):
            walls[d.drill_id] = ring, area
    return walls


def _metals(board, sheets, rings):
    metals = [
        _Metal(r.layer_id, r.net_id, geometry(p), twice_area=int(2 * polygon_area_nm2(p)))
        for r in sheets
        for p in r.polygons
    ]
    for d in sorted(board.drills, key=lambda d: d.drill_id):
        if d.kind in PLATED:
            ring, area2 = rings[d.drill_id]
            metals.extend(_Metal(layer, d.net_id, ring, d.drill_id, area2) for layer in span(board, d))
    return metals


def _indices(metals):
    layers = defaultdict(list)
    for i, m in enumerate(metals):
        layers[m.layer].append(i)
    return layers


def _pair(layer, a, b):
    return layer, min(a, b), max(a, b)


def _pairs(keys):
    return [NetShortPair(layer_id=layer, net_a_id=a, net_b_id=b) for layer, a, b in sorted(keys)]


_GRID_DIAGONAL_NM = 2**0.5


@dataclass(frozen=True)
class _LayerBores:
    ids: tuple[int, ...]
    tree: sh.STRtree


def _bore_index(cuts):
    return {
        layer: _LayerBores(tuple(row), sh.STRtree([geometry(p) for p in row.values()]))
        for layer, row in cuts.items()
    }


def _cut_contact(sheet, wall, pre, bores, *, tolerance=_GRID_DIAGONAL_NM):
    """Prove a sub-grid separation came from cutting this particular sheet.

    A nearby land or a different trace entering the same bore is insufficient.
    The source must overlap this sheet and cross the wall locally.
    """
    bore = sh.Polygon(wall.shape.exterior)
    layer = bores[sheet.layer]
    tree = layer.tree
    for source in pre.get((sheet.layer, sheet.net), ()):
        if not source.relate_pattern(sheet.shape, "2********") or not source.relate_pattern(
            bore, "2********"
        ):
            continue
        # Any other cut intersecting this source can split it into separate
        # islands, even when far from `bore`. Test each surviving piece alone.
        others = [tree.geometries[i] for i in tree.query(source) if layer.ids[i] != wall.drill]
        mask = sh.union_all(others) if others else None
        pieces = (source,) if mask is None else sh.get_parts(source.difference(mask))
        if any(_cut_chord_matches(piece, sheet.shape, bore, tolerance) for piece in pieces):
            return True
    return False


def _cut_chord_matches(source, sheet, bore, tolerance=_GRID_DIAGONAL_NM):
    if not source.relate_pattern(sheet, "2********") or not source.relate_pattern(bore, "2********"):
        return False
    chord = source.intersection(bore.exterior)
    if chord.distance(sheet) <= min(1.0, tolerance):
        return True
    if tolerance < 1.0:
        return False
    # Clipper truncates x and y independently. A diagonal cut can
    # exceed 1 nm Euclidean displacement. Require an exact edge match
    # to the two truncated endpoints, not a larger contact tolerance.
    for part in sh.get_parts(chord):
        if part.geom_type != "LineString":
            continue
        path = np.trunc(sh.get_coordinates(part))
        for u, v in zip(path, path[1:]):
            if not np.array_equal(u, v) and sheet.boundary.covers(sh.LineString([u, v])):
                return True
    return False


def _intersections(shapes, a, b):
    # A prepared left operand can retain scratch space proportional to the
    # right boundary. Avoid storing a whole hatch in every small neighbor.
    size = sh.get_num_coordinates(shapes)
    swap = size[a] < size[b]
    return sh.intersects(shapes[np.where(swap, b, a)], shapes[np.where(swap, a, b)])


def _adjacency(metals, pre, bores, cut_edges=None, cut_tolerance=_GRID_DIAGONAL_NM):
    graph, same = _Sets(), _Sets()
    drills = {}
    shorts = set()
    for i, m in enumerate(metals):
        if m.drill is not None:
            other = drills.setdefault(m.drill, i)
            graph.join(i, other)
            same.join(i, other)
    for layer, ids in _indices(metals).items():
        tree = sh.STRtree([metals[i].shape for i in ids])
        shapes = tree.geometries
        sh.prepare(shapes)
        # Only a proven sheet-to-wall cut may bridge a rounding gap.
        # Net labels classify the resulting edges, never the geometry.
        x, y, u, v = sh.bounds(shapes).T
        pad = max(1e-6, cut_tolerance)
        a, b = tree.query(sh.box(x - pad, y - pad, u + pad, v + pad))
        # Large planes must be the prepared (left) operand.
        select = a < b
        a, b = a[select], b[select]
        hit = _intersections(shapes, a, b)
        # Only a sheet/wall miss can be bridged. Do not build persistent
        # prepared-distance indexes for unrelated pairs or later layers.
        wall_node = np.array([metals[i].drill is not None for i in ids])
        misses = np.flatnonzero(~hit & ~wall_node[a] & wall_node[b])
        close = sh.dwithin(shapes[a[misses]], shapes[b[misses]], cut_tolerance)
        sh.destroy_prepared(shapes)
        for pos in misses[close]:
            # Sheets precede all wall nodes in every reconstruction.
            i, other = ids[a[pos]], ids[b[pos]]
            sheet, wall = metals[i], metals[other]
            if _cut_contact(sheet, wall, pre, bores, tolerance=cut_tolerance):
                hit[pos] = True
                if cut_edges is not None:
                    cut_edges.append((other, i))
        for j, k in zip(a[hit], b[hit]):
            i, other = ids[j], ids[k]
            graph.join(i, other)
            if metals[i].net == metals[other].net:
                same.join(i, other)
            else:
                shorts.add(_pair(layer, metals[i].net, metals[other].net))
    keys = range(len(metals))
    return graph.partition(keys), same.partition(keys), shorts


def _raw_sources(board, sources):
    """Enumerate BoardIR independently of the lowerer's grouping and cutting.
    Share only stroke tessellations, never a merged or drilled region."""
    raw = defaultdict(list)
    routes = defaultdict(list)
    linked = set()
    for component in board.components:
        for pad in component.pads:
            linked.add(pad.drill_id)
            shape = pad_polygon(pad)
            for layer in pad.layer_ids:
                raw[layer, pad.net_id].append(shape)
    for prim in board.copper:
        key = prim.layer_id, prim.net_id
        if prim.kind in ("track", "arc"):
            # Transfer the shared tessellation into this independent enumeration.
            parts = sources.pop(prim.primitive_id, None)
            if parts is None:
                parts = primitive_polygons(prim)
            if not parts:
                _fail("Missing source stroke", primitive=prim.primitive_id)
        elif prim.polygon:
            parts = [canonical_polygon(prim.polygon, prim.holes)]
        else:
            continue
        raw[key].extend(parts)
        if prim.kind != "pad":
            routes[key].extend(range(len(raw[key]) - len(parts), len(raw[key])))
    cuts = defaultdict(dict)
    for d in board.drills:
        hole = drill_path(d)
        land = None
        if d.kind == "via" and d.pad_id is None and d.drill_id not in linked and d.pad_diameter_nm:
            land = circle_xy(d.center, d.pad_diameter_nm / 2)
        for layer in span(board, d):
            cuts[layer][d.drill_id] = hole
            if land is not None:
                raw[layer, d.net_id].append(land)
    return raw, cuts, routes


def _positive_parts(shapes):
    """Drop line and point tangencies, including mixed clipping results."""
    # GEOS get_parts clones even simple polygons. Preserve the same owner
    # indices and positive-area test when there is nothing to explode.
    if isinstance(shapes, np.ndarray) and np.all(sh.get_type_id(shapes) == sh.GeometryType.POLYGON):
        keep = sh.area(shapes) > 0
        return shapes[keep], np.flatnonzero(keep)
    parts, owners = sh.get_parts(shapes, return_index=True)
    while np.any(sh.get_type_id(parts) >= sh.GeometryType.MULTIPOLYGON):
        parts, indices = sh.get_parts(parts, return_index=True)
        owners = owners[indices]
    keep = sh.area(parts) > 0
    return parts[keep], owners[keep]


def _union_parts(shapes):
    """Return the positive-area components of an unsnapped source union."""
    if not len(shapes):
        return shapes
    if len(shapes) == 1 or sh.covers(shapes[0], shapes[1:]).all():
        merged = shapes[0]
    else:
        merged = sh.disjoint_subset_union_all(shapes)
    parts = sh.get_parts(merged)
    return parts[sh.area(parts) > 0]


def _cut_raw_shapes(shapes, tree):
    # Cut each source before unioning. Otherwise a floating-point union
    # vertex just outside a coincident bore chord can survive as a spike.
    rows, cols = tree.query(shapes)
    by_source = defaultdict(list)
    for i, j in zip(rows, cols):
        by_source[i].append(j)
    if not by_source:
        return shapes
    ids = list(by_source)
    holes = [
        tree.geometries[ix[0]] if len(ix) == 1 else sh.disjoint_subset_union_all(tree.geometries[ix])
        for ix in by_source.values()
    ]
    cut = shapes.copy()
    cut[ids] = sh.difference(shapes[ids], holes)
    return cut


@dataclass(frozen=True)
class _RawGeometry:
    metals: list[_Metal]
    routes: dict
    pre_shorts: set[tuple[int, int, int]]
    pre_copper: dict
    bores: dict[int, _LayerBores]
    dc_subjects: dict


def _raw_check(board, fab, sources, walls):
    raw, cuts, routes = _raw_sources(board, sources)
    outline = outline_polygons(board.outline)
    mask = sh.union_all(list(map(geometry, outline)))
    sh.prepare(mask)
    before = {(r.layer_id, r.net_id): r for r in fab.pre_drill_copper}
    after = {(r.layer_id, r.net_id): r for r in fab.post_drill_copper}
    if raw.keys() != before.keys() or raw.keys() != after.keys():
        _fail("Missing raw copper layer or net")
    bores = _bore_index(cuts)
    subjects = {}
    raw_metals = []
    raw_pre = {}
    surviving_routes = {}
    queries = defaultdict(list)
    for d in board.drills:
        if d.kind not in PLATED:
            continue
        query, limit = (
            (geometry(bore(d)), 0) if d.slot_outline else (sh.Point(xy(d.center)), d.drill_diameter_nm / 2)
        )
        for layer in span(board, d):
            queries[layer].append((d, query, limit))
    contacts = set()
    for layer, keys in groupby(sorted(raw), key=lambda key: key[0]):
        clipped = []
        for key in keys:
            items = raw.pop(key)
            net = key[1]
            shapes = np.asarray(list(map(geometry, items)), dtype=object)
            outside = ~sh.covers(mask, shapes)
            if outside.any():
                shapes[outside] = sh.intersection(shapes[outside], mask)
            originals = shapes
            shapes, owners = _positive_parts(shapes)
            pre = _union_parts(shapes)
            _compare_coverage(pre, before[key])
            raw_pre[key] = pre
            cut = _cut_raw_shapes(shapes, bores[layer].tree) if layer in bores else shapes
            # Use integer-clipped sources for half-nm contact ties. Preserve all
            # pre-drill contacts, but never project a fully removed source (such
            # as a zero-ring land) into crescents around an inscribed DC bore.
            live = set(owners[sh.area(cut) > 0])
            subjects[key] = []
            for i, item in enumerate(items):
                if outside[i]:
                    parts = clipper2_intersection([item], outline)
                    clipped.extend((net, geometry(p)) for p in parts)
                else:
                    parts = [item]
                    clipped.append((net, originals[i]))
                if i in live:
                    subjects[key].extend(parts)
            if board.components and key in routes:
                routed = cut[np.isin(owners, routes[key])]
                pieces, _ = _positive_parts(routed)
                if len(pieces):
                    surviving_routes[key] = pieces
            parts = _union_parts(cut) if cut is not shapes else pre
            _compare_coverage(parts, after[key])
            raw_metals.extend(_Metal(layer, net, g) for g in parts)
        # Independent, analytic pre-cut predicate on this layer's sources.
        if clipped and queries[layer]:
            tree = sh.STRtree([g for _, g in clipped])
            nets = {n for n, _ in clipped}
            for d, query, limit in queries[layer]:
                if nets == {d.net_id}:
                    continue
                for i in tree.query(query, predicate="dwithin", distance=limit):
                    net = clipped[i][0]
                    if net != d.net_id:
                        contacts.add((d.drill_id, layer, d.net_id, net))
            del tree
        del clipped
    for d in board.drills:
        if d.kind in PLATED:
            ring, _ = walls[d.drill_id]
            for layer in span(board, d):
                raw_metals.append(_Metal(layer, d.net_id, ring, d.drill_id))
    actual = [(h.drill_id, h.layer_id, h.drill_net_id, h.contacted_net_id) for h in fab.pre_drill_pth_shorts]
    if sorted(contacts) != sorted(actual):
        _fail("Independent pre-drill contact mismatch")
    return _RawGeometry(
        metals=raw_metals,
        routes=surviving_routes,
        pre_shorts={_pair(layer, a, b) for _, layer, a, b in contacts},
        pre_copper=raw_pre,
        bores=bores,
        dc_subjects=subjects,
    )


def _acute_snap_matches(r, f):
    # A grid snap can slide a steep intersection along its edge. Limit both
    # the tip displacement and how much area escapes the 1 nm normal band.
    if not (
        sh.relate_pattern(r, f, "2********")
        and sh.hausdorff_distance(r, f) <= 10.0
        and sh.area(sh.symmetric_difference(r, f)) <= sh.length(r) + 1.0
    ):
        return False
    outside_raw = sh.area(sh.difference(f, sh.buffer(r, 1.0)))
    outside_fab = sh.area(sh.difference(r, sh.buffer(f, 1.0)))
    return outside_raw + outside_fab <= 100.0


def _coverage_matches(raw, fab, message):
    """Match by overlapping interiors, independent of vertex and bbox sort order."""
    if len(raw) != len(fab):
        _fail(message)
    tree = sh.STRtree(fab)
    i, j = tree.query(raw)
    bounds_ok = np.all(np.abs(sh.bounds(raw)[i] - sh.bounds(fab)[j]) <= 1, axis=1)
    area_ok = np.abs(sh.area(raw)[i] - sh.area(fab)[j]) <= sh.length(raw)[i] + 1
    keep = bounds_ok & area_ok
    i, j = i[keep], j[keep]
    if np.any(sh.get_num_interior_rings(raw) > 0):
        overlap = np.array([interiors_overlap(raw[u], fab[v]) for u, v in zip(i, j)], dtype=bool)
    else:
        overlap = sh.relate_pattern(raw[i], fab[j], "2********")
    i, j = i[overlap], j[overlap]
    if len(i) < len(raw):
        raw_hits = np.bincount(i, minlength=len(raw))
        fab_hits = np.bincount(j, minlength=len(fab))
        if np.any(raw_hits > 1) or np.any(fab_hits > 1):
            _fail(message)
        raw_ids = np.flatnonzero(raw_hits == 0)
        fab_ids = np.flatnonzero(fab_hits == 0)
        # An unmatched polygon on either side can also match a fast-path partner.
        a, b = tree.query(raw[raw_ids])
        keep_fb = np.array([_acute_snap_matches(raw[raw_ids[u]], fab[v]) for u, v in zip(a, b)], dtype=bool)
        i = np.concatenate((i, raw_ids[a[keep_fb]]))
        j = np.concatenate((j, b[keep_fb]))
        fast_raw_ids = np.flatnonzero(raw_hits == 1)
        if len(fast_raw_ids):
            c, d = sh.STRtree(fab[fab_ids]).query(raw[fast_raw_ids])
            if any(_acute_snap_matches(raw[fast_raw_ids[u]], fab[fab_ids[v]]) for u, v in zip(c, d)):
                _fail(message)
    if len(i) != len(raw) or len(np.unique(i)) != len(raw) or len(np.unique(j)) != len(raw):
        _fail(message)
    return j[np.argsort(i)]


def _compare_coverage(parts, region):
    if len(parts) != len(region.polygons):
        _fail("Raw copper polygon count mismatch", layer=region.layer_id, net=region.net_id)
    if not len(parts):
        return
    expected = np.asarray([geometry(p) for p in region.polygons], dtype=object)
    matches = _coverage_matches(parts, expected, "Independent raw copper bounds or area mismatch")
    ordered = expected[matches]
    counts = sh.get_num_interior_rings(parts)
    if np.any(counts != sh.get_num_interior_rings(ordered)):
        _fail("Independent raw copper bore count mismatch")
    if not counts.any():
        return

    def holes(polygons):
        rings, owners = sh.get_rings(polygons, return_index=True)
        inner = np.r_[False, owners[1:] == owners[:-1]]
        return sh.polygons(rings[inner]), owners[inner]

    raw_holes, raw_parents = holes(parts)
    fab_holes, fab_parents = holes(ordered)
    matches = _coverage_matches(raw_holes, fab_holes, "Independent raw bore location mismatch")
    if not np.array_equal(raw_parents, fab_parents[matches]):
        _fail("Independent raw bore parent mismatch")


def _signature(metals, groups):
    """A connected sheet can have multiple polygon parts at a tangent cut."""
    return sorted(
        tuple(sorted({(metals[i].layer, metals[i].net, metals[i].drill or 0) for i in group}))
        for group in groups
    )


def _bridges(metals, fab, board):
    """Add analytic tangencies in the sagitta between the bore and its chord."""
    if not fab.pre_drill_pth_shorts:
        return []
    nodes = {(m.layer, m.drill): i for i, m in enumerate(metals) if m.drill is not None}
    drills = {d.drill_id: d for d in board.drills}
    edges = []
    sheets = defaultdict(list)
    for i, m in enumerate(metals):
        if m.drill is None:
            sheets[m.layer].append(i)
    trees = {layer: sh.STRtree([metals[i].shape for i in row]) for layer, row in sheets.items()}
    for hit in fab.pre_drill_pth_shorts:
        d = drills[hit.drill_id]
        layer = hit.layer_id
        if d.slot_outline or layer not in trees:
            continue
        a = nodes[layer, d.drill_id]
        center = sh.Point(xy(d.center))
        for j in trees[layer].query(center, predicate="dwithin", distance=d.drill_diameter_nm / 2):
            i = sheets[layer][j]
            m = metals[i]
            if m.net == hit.contacted_net_id and not m.shape.intersects(metals[a].shape):
                edges.append((a, i))
    return edges


def _join_bridges(groups, bridges):
    if not bridges:
        return groups
    sets = _Sets()
    for group in groups:
        for i in group:
            sets.join(group[0], i)
    for a, b in bridges:
        sets.join(a, b)
    return sets.partition(range(sum(map(len, groups))))


def _conformal_cells(metals, ids, tree):
    """Fast path for disjoint sheets with whole shared barrel boundaries.
    Each simple ring contributes n edges and n vertices. Count a coincident
    wall once. Any other contact requires a full unsnapped arrangement."""
    shapes = tree.geometries
    a, b = tree.query(shapes)
    take = a < b
    a, b = a[take], b[take]
    hit = _intersections(shapes, a, b)
    wall_pairs = set(zip(a[hit], b[hit]))
    if any(
        metals[ids[i]].drill is not None
        or metals[ids[j]].drill is None
        or metals[ids[i]].net != metals[ids[j]].net
        for i, j in wall_pairs
    ):
        return None
    # WKB after normalizing orientation and starting point uniquely identifies
    # a shared ring. Repeated vertices across the remaining rings indicate a pinch.
    rings, owners = sh.get_rings(shapes, return_index=True)
    tokens = sh.to_wkb(sh.normalize(rings))
    unique = {}
    for i, key in enumerate(tokens):
        if key in unique:
            pair = unique[key], owners[i]
            if pair not in wall_pairs:
                return None
            wall_pairs.remove(pair)
        else:
            unique[key] = owners[i]
    if wall_pairs:
        return None
    if not np.all(sh.is_valid(shapes)):
        return None
    # Non-shared rings of a valid polygon may still touch at a point.
    # Find those pinches before using the closed-form disk counts.
    coords = sh.get_coordinates(rings)
    total = len(coords) - len(rings)
    # Sort contiguous pairs in C, avoiding hundreds of thousands of tuples.
    vertices = len(np.unique(coords.view("V16")))
    holes = len(rings) - len(ids)
    duplicates = len(rings) - len(unique)
    if duplicates:
        first = np.flatnonzero(np.r_[True, owners[1:] != owners[:-1]])
        shared = first[b[hit]]
        total -= int(sum(sh.get_num_points(rings[shared]) - 1))
    if vertices != total:
        return None
    return vertices, vertices + holes, len(ids), [(ids[i], ids[j]) for i, j in zip(a[hit], b[hit])]


def _complex(metals, groups, expected, pre, bridges):
    # Sparse planar subdivision; no board-sized raster. Node all boundaries
    # (including overlaps), retain only filled faces, cut each holed face
    # from its exterior to each interior ring to obtain a disk cell.
    vertices = _Sets()
    anchors = {}
    vertical = {}
    shorts = set(pre)
    edges = faces = 0
    extra_vertices = 0
    for layer, ids in _indices(metals).items():
        shapes = [metals[i].shape for i in ids]
        tree = sh.STRtree(shapes)
        sh.prepare(tree.geometries)
        fast = _conformal_cells(metals, ids, tree)
        if fast is not None:
            sh.destroy_prepared(tree.geometries)
            v, e, f, joins = fast
            extra_vertices += v - len(ids)
            edges += e
            faces += f
            for i in ids:
                anchors[i] = (layer, i)
                vertices.root(anchors[i])
                if metals[i].drill is not None:
                    vertical.setdefault(metals[i].drill, []).append((i, anchors[i]))
            for i, j in joins:
                vertices.join(anchors[i], anchors[j])
            continue
        for j, shape in enumerate(shapes):
            for k in tree.query(shape):
                if k < j and metals[ids[j]].net != metals[ids[k]].net and shape.distance(shapes[k]) == 0:
                    shorts.add(_pair(layer, metals[ids[j]].net, metals[ids[k]].net))
        lines = sh.union_all(sh.boundary(shapes))

        def vertex(p):
            return layer, p[0], p[1]

        coords, owners = sh.get_coordinates(sh.get_parts(lines), return_index=True)
        path = list(map(vertex, coords.tolist()))
        del coords
        for j in np.flatnonzero(owners[1:] == owners[:-1]):
            vertices.join(path[j], path[j + 1])
            edges += 1
        del path, owners
        faces_on_layer = sh.get_parts(sh.polygonize(sh.get_parts(lines)))
        del lines
        for face in faces_on_layer:
            # Invert "point within sheet" to use the prepared sheet for
            # every face. Keep strict containment (boundary is excluded).
            probe = face.representative_point()
            if not any(shapes[j].contains(probe) for j in tree.query(probe)):
                continue
            faces += 1
            start = vertex(face.exterior.coords[0])
            for hole in face.interiors:
                hole_v = vertex(hole.coords[0])
                if vertices.root(start) != vertices.root(hole_v):
                    vertices.join(start, hole_v)
                    edges += 1
        del faces_on_layer
        sh.destroy_prepared(tree.geometries)
        for i in ids:
            m = metals[i]
            anchor = vertex(m.shape.exterior.coords[0])
            if anchor not in vertices.parents:
                _fail("Missing 1 nm boundary vertex", layer=layer)
            anchors[i] = anchor
            if m.drill is not None:
                vertical.setdefault(m.drill, []).append((i, anchor))
    # Input indices follow stackup z, regardless of numeric layer IDs.
    for row in vertical.values():
        row.sort()
        for (_, a), (_, b) in zip(row, row[1:]):
            vertices.join(a, b)
            edges += 1
    for a, b in set(bridges):
        vertices.join(anchors[a], anchors[b])
        edges += 1
    partition = vertices.partition(anchors[i] for i in range(len(metals)))
    count = len(vertices.parents) + extra_vertices
    b0 = len({vertices.root(v) for v in vertices.parents})
    chi = count - edges + faces
    if partition != groups or b0 != len(groups) or shorts != expected or b0 < chi:
        _fail(
            "Independent 1 nm CW reconstruction mismatch",
            graph_components=len(groups),
            cw_components=b0,
            shorts_difference=sorted(shorts ^ expected),
            euler=chi,
        )
    return CwComplexH1Witness(
        num_vertices=count,
        num_edges=edges,
        num_faces=faces,
        betti_0_components=b0,
        betti_1_loops=b0 - chi,
        euler_characteristic=chi,
        cross_net_short_pairs=_pairs(shorts),
        independent_graph_matches=True,
    )


def _pad_contacts(board, metals, groups, same, routes):
    if not board.components:
        return {}, []
    full = {i: n for n, group in enumerate(groups, 1) for i in group}
    island = {i: n for n, group in enumerate(same) for i in group}
    by_key = defaultdict(list)
    # A completely drilled-out pad can meet only the wall. Index both
    # kinds of metal, regardless of which object supplied a drill link.
    for i, m in enumerate(metals):
        by_key[m.layer, m.net].append(i)
    trees = {key: sh.STRtree([metals[i].shape for i in row]) for key, row in by_key.items()}
    routed = set()
    for key, shapes in routes.items():
        if key in trees:
            # Intersects is symmetric. For dense hatches prepare each sheet
            # once, instead of scanning all its rings for every short track.
            tree = trees[key]
            if len(shapes) > len(tree.geometries):
                hits = sh.STRtree(shapes).query(tree.geometries, predicate="intersects")[0]
            else:
                hits = tree.query(shapes, predicate="intersects")[1]
            for i in hits:
                index = by_key[key][i]
                # A route must reach surviving sheet copper. A plated wall
                # alone is a terminal contact, not evidence of routing.
                if metals[index].drill is None:
                    routed.add(island[index])
    contacts = defaultdict(set)
    pads = defaultdict(set)
    mask = sh.union_all(list(map(geometry, outline_polygons(board.outline))))
    for comp in board.components:
        for pad in comp.pads:
            pieces, _ = _positive_parts([geometry(pad_polygon(pad)).intersection(mask)])
            if not len(pieces):
                continue
            shape = sh.union_all(pieces)
            for layer in pad.layer_ids:
                key = layer, pad.net_id
                if key not in trees:
                    continue
                for k in trees[key].query(shape, predicate="intersects"):
                    i = by_key[key][k]
                    contacts[pad.pad_id].add(full[i])
                    pads[island[i]].add(pad.pad_id)
    attached = {pid for n, row in pads.items() if n in routed or len(row) > 1 for pid in row}
    nc = {(p.component_id, p.logical_pin_group_id) for p in board.contract.nc_pins}
    flags = []
    for c in sorted(board.components, key=lambda c: c.component_id):
        required = [p for p in c.pads if not p.is_nc and (p.component_id, p.logical_pin_group_id) not in nc]
        count = sum(p.pad_id in attached for p in required)
        flags.append(
            ComponentAttachmentFlag(
                component_id=c.component_id,
                attached=count == len(required),
                attached_pad_count=count,
                total_pad_count=len(required),
            )
        )
    return contacts, flags


def _graph(board, metals, groups, shorts, cw, same, routes):
    contacts, flags = _pad_contacts(board, metals, groups, same, routes)
    pads = defaultdict(set)
    terminals = defaultdict(set)
    resolved = []
    for pad, components in contacts.items():
        for n in components:
            pads[n].add(pad)
    for term in sorted(board.contract.terminals, key=lambda t: t.terminal_group_id):
        for p in resolve_pad_group(board, term):
            components = contacts[p.pad_id]
            n = next(iter(components)) if len(components) == 1 else None
            if n is not None:
                terminals[n].add(p.terminal_group_id)
            resolved.append(p.model_copy(update={"topology_component_id": n}))
    parts = []
    for n, group in enumerate(groups, 1):
        row = [metals[i] for i in group]
        parts.append(
            ConductorComponent(
                topology_component_id=n,
                net_ids_present=sorted({m.net for m in row}),
                layer_ids_present=sorted({m.layer for m in row}),
                drill_ids=sorted({m.drill for m in row if m.drill is not None}),
                pad_ids=sorted(pads[n]),
                terminal_group_ids=sorted(terminals[n]),
                total_area_nm2=round(Fraction(sum(m.twice_area for m in row), 2)),
            )
        )
    return PhysicalTopologyGraph(
        components=parts,
        resolved_terminals=resolved,
        component_attachments=flags,
        cross_net_shorts=_pairs(shorts),
        cw_h1_witness=cw,
    )


def _gaps(metals):
    """Local foreign conductor gaps within one barrel diameter."""
    gaps = {}
    for layer, ids in _indices(metals).items():
        if len({metals[i].net for i in ids}) < 2:
            continue
        tree = sh.STRtree([metals[i].shape for i in ids])
        for i in ids:
            m = metals[i]
            if m.drill is None:
                continue
            x, y, u, v = m.shape.bounds
            reach = max(u - x, v - y)
            for j in tree.query(sh.box(x - reach, y - reach, u + reach, v + reach)):
                other = metals[ids[j]]
                if other.net == m.net:
                    continue
                key = layer, m.drill, other.net
                gaps[key] = min(gaps.get(key, float("inf")), m.shape.distance(other.shape))
    return gaps


def _dc_view(board, fab, metals, reference, sides, pre_copper, physical_pairs, subjects):
    barrels = solver_barrels(board, sides)
    outer = {b.drill_id: b.outer_disc_polygon for b in barrels}
    cuts = defaultdict(dict)
    for d in board.drills:
        hole = outer[d.drill_id] if d.kind in PLATED else bore(d, sides)
        for layer in span(board, d):
            cuts[layer][d.drill_id] = hole
    sheets = solver_sheets(fab, cuts, subjects)
    subjects.clear()
    projected = _metals(
        board,
        sheets,
        {
            b.drill_id: (geometry(b.barrel_ring_polygon), int(2 * polygon_area_nm2(b.barrel_ring_polygon)))
            for b in barrels
        },
    )
    groups, nets, shorts = reference
    dc_groups, dc_nets, dc_shorts = _adjacency(projected, pre_copper, _bore_index(cuts))
    ds = len(dc_shorts) - len(shorts)
    do = len(dc_nets) - len(nets)
    # B3 must see analytic pre-drill shorts even if no polygon touches
    # after drilling. Never certify that projection as topology preserving.
    expected = _signature(metals, groups)
    group_change = _signature(projected, dc_groups) != expected
    # Only a missing analytic bridge may explain a different partition.
    # Check that explicitly without adding the bridge to the measured DC graph.
    explained = False
    if group_change and shorts - dc_shorts:
        bridged = _join_bridges(dc_groups, _bridges(projected, fab, board))
        explained = _signature(projected, bridged) == expected
    if (
        dc_shorts - shorts
        or physical_pairs - dc_shorts
        or (group_change and not explained)
        or _signature(projected, dc_nets) != _signature(metals, nets)
    ):
        _fail(
            "DC projection changes connectivity",
            shorts_delta=ds,
            opens_delta=do,
            changed_pairs=sorted(dc_shorts ^ shorts),
        )
    area = width = 0.0
    for a, b in zip(fab.post_drill_copper, sheets, strict=True):
        area = max(area, 100 * abs(b.total_area_nm2 - a.total_area_nm2) / max(1, a.total_area_nm2))
    # Only cut walls move. Compare each once instead of measuring a plane
    # against thousands of unrelated edges on the same plane.
    exact = {m.drill: m.shape for m in metals if m.drill}
    approx = {m.drill: m.shape for m in projected if m.drill}
    measured = set()
    for d in board.drills:
        template = d.kind, d.drill_diameter_nm, d.plating_thickness_nm
        if not d.slot_outline:
            if template in measured:
                continue
            measured.add(template)
        if d.kind in PLATED:
            a, b = exact[d.drill_id], approx[d.drill_id]
            area = max(area, 100 * abs(b.area - a.area) / a.area)
        else:
            a, b = geometry(bore(d)), geometry(bore(d, sides))
        width = max(width, 2 * a.boundary.hausdorff_distance(b.boundary))
    eg, dg = _gaps(metals), _gaps(projected)
    gap = max((abs(eg[k] - dg[k]) for k in eg.keys() & dg.keys()), default=0)
    witness = GeometryApproximationWitness(
        view_name="dc",
        shorts_delta=ds,
        opens_delta=do,
        max_area_delta_pct=area,
        max_width_delta_nm=ceil(width),
        max_inter_conductor_gap_delta_nm=ceil(gap),
        passed=ds == 0 and do == 0 and not group_change,
    )
    return DcSolverView(copper_sheets=sheets, via_barrels=barrels, via_polygon_sides=sides, witness=witness)


def reconstruct(board, fab, sides, *, sources=None):
    walls = _fab_walls(board)
    metals = _metals(board, fab.post_drill_copper, walls)
    pre_copper = {(r.layer_id, r.net_id): [geometry(p) for p in r.polygons] for r in fab.pre_drill_copper}
    cut_edges = []
    try:
        raw = _raw_check(board, fab, {} if sources is None else sources, walls)
        groups, same, pairs = _adjacency(metals, pre_copper, raw.bores, cut_edges)
        rg, rs, rp = _adjacency(raw.metals, raw.pre_copper, raw.bores, None, 1e-6)
        if (
            rp != pairs
            or _signature(raw.metals, rg) != _signature(metals, groups)
            or _signature(raw.metals, rs) != _signature(metals, same)
        ):
            _fail("Independent raw graph mismatch", raw=len(rg), fab=len(groups))
        shorts = pairs | raw.pre_shorts
        bridges = _bridges(metals, fab, board)
        groups = _join_bridges(groups, bridges)
        routes, subjects, pre_shorts = raw.routes, raw.dc_subjects, raw.pre_shorts
        del raw
        cw = _complex(metals, groups, shorts, pre_shorts, bridges + cut_edges)
    except sh.errors.GEOSException as exc:
        raise AssumptionViolation(HypothesisId.H05, "Cannot node 1 nm boundary complex") from exc
    graph = _graph(board, metals, groups, shorts, cw, same, routes)
    del routes
    return graph, _dc_view(board, fab, metals, (groups, same, shorts), sides, pre_copper, pairs, subjects)
