"""Conforming sheet triangulation. Geometry in nm, MeshTri coordinates in m."""

from __future__ import annotations

import math
import os
import sys
from threading import Lock

import numpy as np
import shapely as sh
from scipy.spatial import Delaunay
from skfem import MeshTri

from schemas.errors import AssumptionViolation, HypothesisId

try:
    import gmsh
except ModuleNotFoundError as exc:
    if exc.name != "gmsh":
        raise
    gmsh = None

_BACKEND_LOCK = Lock()
GMSH_LOCKS = {"General.NumThreads": 1, "Mesh.RandomSeed": 1}
_OPTIONS = {
    **GMSH_LOCKS,
    "General.Terminal": 0,
    "Mesh.RandomFactor": 1e-9,
    "Mesh.Algorithm": 6,
    "Mesh.MeshSizeExtendFromBoundary": 0,
    "Mesh.ElementOrder": 1,
    "Mesh.RecombineAll": 0,
}


def backend() -> str:
    if gmsh is not None:
        return "gmsh_2d"
    if "pytest" in sys.modules or "PYTEST_CURRENT_TEST" in os.environ:
        return "scipy_constrained_2d_host"
    raise AssumptionViolation(HypothesisId.H09, "Gmsh required outside host tests")


def _gmsh(faces, spacing):
    # Shared signed lines make pad interfaces conforming on both sides.
    with _BACKEND_LOCK:
        own = not gmsh.isInitialized()
        previous = None
        saved = {}
        added = False
        if own:
            gmsh.initialize([], readConfigFiles=False, interruptible=False)
        try:
            model = gmsh.model
            options = {**_OPTIONS, "Mesh.MeshSizeMax": spacing * 1e-6}
            if not own:
                previous = model.getCurrent()
                saved = {k: gmsh.option.getNumber(k) for k in options}
            model.add("b4_dc_sheet")
            added = True
            for key, value in options.items():
                gmsh.option.setNumber(key, value)
            geo = model.geo
            points, lines = {}, {}
            for face in faces:
                loops = []
                for ring in (face.exterior, *face.interiors):
                    ids = []
                    for xy in ring.coords:
                        if xy not in points:
                            points[xy] = geo.addPoint(xy[0] * 1e-6, xy[1] * 1e-6, 0, spacing * 1e-6)
                        ids.append(points[xy])
                    edges = []
                    for a, b in zip(ids, ids[1:]):
                        if (a, b) not in lines:
                            tag = geo.addLine(a, b)
                            lines[a, b], lines[b, a] = tag, -tag
                        edges.append(lines[a, b])
                    loops.append(geo.addCurveLoop(edges))
                geo.addPlaneSurface(loops)
            geo.synchronize()
            model.mesh.generate(2)
            tags, xyz, _ = model.mesh.getNodes()
            _, triangles = model.mesh.getElementsByType(2)
            order = np.argsort(tags)
            nodes = xyz.reshape(-1, 3)[order, :2] * 1e6
            return nodes, np.searchsorted(tags[order], triangles.reshape(-1, 3))
        finally:
            if own:
                gmsh.finalize()
            else:
                if added:
                    model.remove()
                if previous is not None:
                    model.setCurrent(previous)
                for key, value in saved.items():
                    gmsh.option.setNumber(key, value)


def _scipy(sheet, faces, spacing):
    """Recover every constrained edge by bisection BEFORE centroid filtering.

    Missing edges include concavities and holes. Never accept a partial mesh
    if Qhull cannot recover all segments within the bounded iteration count.
    """
    rings = [sh.get_coordinates(r) for f in faces for r in (f.exterior, *f.interiors)]
    a = np.vstack([r[:-1] for r in rings])
    b = np.vstack([r[1:] for r in rings])
    # Traverse shared edges in the same direction to avoid roundoff slivers.
    swap = (a[:, 0] > b[:, 0]) | ((a[:, 0] == b[:, 0]) & (a[:, 1] > b[:, 1]))
    a[swap], b[swap] = b[swap], a[swap]
    n = np.maximum(1, np.ceil(np.linalg.norm(b - a, axis=1) / spacing).astype(int))
    idx = np.repeat(np.arange(len(a)), n)
    step = (b - a) / n[:, None]
    k = np.arange(len(idx)) - np.repeat(np.cumsum(n) - n, n)
    start = a[idx] + step[idx] * k[:, None]
    end = np.where((k + 1 == n[idx])[:, None], b[idx], a[idx] + step[idx] * (k + 1)[:, None])
    x, y, X, Y = sheet.bounds
    xx, yy = np.mgrid[x + spacing / 2 : X : spacing, y + spacing / 2 : Y : spacing]
    sh.prepare(sheet)
    grid = np.column_stack([xx.ravel(), yy.ravel()])
    grid = grid[sh.contains_xy(sheet, *grid.T)]
    # Keep Steiner points off constrained edges (including internal pad seams).
    if len(grid):
        tree = sh.STRtree(sh.linestrings(np.stack([a, b], axis=1)))
        near = tree.query(sh.points(grid), predicate="dwithin", distance=spacing * 0.12)[0]
        grid = np.delete(grid, np.unique(near), axis=0)
    nodes, inv = np.unique(np.vstack([start, end, grid]), axis=0, return_inverse=True)
    constraints = np.unique(np.sort(inv[: 2 * len(start)].reshape(2, -1).T, axis=1), axis=0)
    limit = 4 * len(nodes) + 512
    for _ in range(24):
        if len(nodes) > limit:
            break
        tri = Delaunay(nodes).simplices
        a0, b0, c0 = nodes[tri].transpose(1, 0, 2)
        u, v = b0 - a0, c0 - a0
        tri = tri[(u[:, 0] * v[:, 1] - u[:, 1] * v[:, 0]) != 0]
        edges = np.sort(tri[:, [[0, 1], [1, 2], [2, 0]]].reshape(-1, 2), axis=1)
        key = np.array([len(nodes), 1], dtype=np.int64)
        missing = ~np.isin(constraints @ key, edges @ key)
        if not missing.any():
            return nodes, tri[sh.contains_xy(sheet, *nodes[tri].mean(axis=1).T)]
        left, right = constraints[missing].T
        mid = (nodes[left] + nodes[right]) / 2
        ids = len(nodes) + np.arange(len(mid))
        nodes = np.vstack([nodes, mid])
        constraints = np.vstack([constraints[~missing], np.c_[left, ids], np.c_[right, ids]])
    raise AssumptionViolation(HypothesisId.H09, "Could not recover all PSLG edges")


def polygons(geometry):
    """Yield all positive-area polygon leaves, ignoring line/point contacts."""
    if isinstance(geometry, sh.Polygon):
        if geometry.area > 0:
            yield geometry
    elif isinstance(geometry, (sh.MultiPolygon, sh.GeometryCollection)):
        for part in geometry.geoms:
            yield from polygons(part)


def _cuts(lo, hi, pitch, vertices):
    """Integer-nm seams away from vertices, with one shared coordinate per cut."""
    first, last = math.floor(lo) - 100, math.ceil(hi) + 100
    coords = np.unique(vertices)
    cuts = [first]
    margin = max(200, pitch // 10)
    for nominal in range(round(lo) + pitch, last, pitch):
        cut = nominal
        while cut < last - margin:
            i = np.searchsorted(coords, cut + 100, side="left") - 1
            if i < 0 or coords[i] <= cut - 100:
                break
            cut = math.ceil(coords[i] + 100)
        if cuts[-1] + margin <= cut < last - margin:
            cuts.append(cut)
    return [*cuts, last]


def _tiles(faces, bounds, pitch):
    x, y, X, Y = bounds
    vertices = sh.get_coordinates(faces)
    xs = _cuts(x, X, pitch, vertices[:, 0])
    ys = _cuts(y, Y, pitch, vertices[:, 1])
    return [sh.box(x0, y0, x1, y1) for x0, x1 in zip(xs, xs[1:]) for y0, y1 in zip(ys, ys[1:])]


def pads_intersect(pads):
    if len(pads) < 2:
        return False
    tree = sh.STRtree(pads)
    # Each nonempty pad also matches itself.
    return any(len(tree.query(pad, predicate="intersects")) > 1 for pad in pads)


def triangulate(sheet: sh.Polygon, pads: list[sh.Polygon]) -> MeshTri:
    """Partition at electrode boundaries so exact nodal elimination covers the full pad."""
    sheet = sh.normalize(sheet)
    faces = [sheet]
    pads = list(dict.fromkeys(pads))
    if pads_intersect(pads):
        # Node the original outlines together once. Unioning the pad areas
        # would erase seams needed when only one of the pads is driven.
        lines = sh.union_all([sheet.boundary, *sh.boundary(pads)])
        cells = sh.get_parts(sh.polygonize([lines]))
        inside = sh.covers(sheet, sh.point_on_surface(cells))
        faces = list(sh.normalize(cells[inside]))
    elif pads:
        mask = sh.union_all(pads)
        faces = [sh.normalize(f) for side in (sheet - mask, sheet & mask) for f in polygons(side)]

    x, y, X, Y = sheet.bounds
    spacing = max(max(X - x, Y - y) / 512, min(max(X - x, Y - y) / 32, min(X - x, Y - y) / 5))
    if len(sheet.interiors) > 250:
        spacing = min(
            spacing, math.sqrt(sheet.area / (len(sheet.interiors) * (6 if gmsh is not None else 14)))
        )
    # Partition perforated surfaces to bound Gmsh's per-face hole search.
    # All tiles share signed edges in the same model, with no seam interpolation.
    if backend() == "gmsh_2d" and len(sheet.interiors) > 100:
        pitch = max(1, round(math.sqrt((X - x) * (Y - y) * 36 / len(sheet.interiors))))
        tiles = _tiles(faces, sheet.bounds, pitch)
        faces = [
            sh.normalize(p) for f in faces for piece in sh.intersection(tiles, f) for p in polygons(piece)
        ]
    faces.sort(key=lambda f: (f.bounds, f.wkb))
    nodes, t = _gmsh(faces, spacing) if gmsh is not None else _scipy(sheet, faces, spacing)
    used, connectivity = np.unique(t, return_inverse=True)
    nodes = nodes[used]
    t = connectivity.reshape(-1, 3).astype(np.int32)
    a, b, c = nodes[t].transpose(1, 0, 2)
    area = abs((b[:, 0] - a[:, 0]) * (c[:, 1] - a[:, 1]) - (b[:, 1] - a[:, 1]) * (c[:, 0] - a[:, 0])) / 2
    if not len(t) or area.min() <= 0 or not math.isclose(area.sum(), sheet.area, rel_tol=1e-9):
        raise AssumptionViolation(HypothesisId.H09, "Invalid triangulation or lost copper area")
    mesh = MeshTri(np.ascontiguousarray(nodes.T * 1e-9), np.ascontiguousarray(t.T))
    # Cracks or hanging edges add unmatched perimeter even when area agrees.
    edge = mesh.facets[:, mesh.boundary_facets()]
    perimeter = np.linalg.norm(nodes[edge[0]] - nodes[edge[1]], axis=1).sum()
    if not math.isclose(perimeter, sheet.length, rel_tol=1e-9):
        raise AssumptionViolation(HypothesisId.H09, "Non-conforming mesh boundary")
    return mesh


def refine(mesh: MeshTri, indicator: np.ndarray) -> MeshTri:
    """Stable top-error marking with conforming newest-vertex bisection."""
    if not np.any(indicator):
        return mesh
    ranked = np.argsort(-indicator, kind="stable")
    # Bulk marking for large sheets. Concentrated errors require fewer splits
    # than diffuse errors. Retain the original marking on small sheets.
    limit = max(256, math.ceil(0.05 * len(ranked)))
    bulk = np.searchsorted(np.cumsum(indicator[ranked]), 0.025 * indicator.sum()) + 1
    minimum = min(256, math.ceil(0.075 * len(ranked)))
    count = min(limit, max(minimum, math.ceil(0.01 * len(ranked)), bulk))
    marked = ranked[:count]
    return mesh.refined(marked[indicator[marked] > 0])
