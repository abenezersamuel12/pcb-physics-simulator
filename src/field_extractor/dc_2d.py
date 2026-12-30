"""Coupled DC P1 sheets with exact electrode elimination and resistive barrels."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
import math
import re

import numpy as np
import shapely as sh
from scipy import sparse
from scipy.spatial import cKDTree
from scipy.sparse.csgraph import connected_components
from scipy.sparse.linalg import splu
from skfem import BilinearForm, Basis, ElementTriP1, MeshTri, asm
from skfem.models.poisson import laplace

from schemas.board_ir import BoardIR, DcRailContract, FabProcessCalibration
from schemas.canonical_board import CanonicalBoard, IntPolygonNm, SolverViaBarrel
from schemas.coupled_state import CoupledIterationState
from schemas.errors import AssumptionViolation, FidelityMode, HypothesisId, Verdict
from schemas.field_model import (
    DcRailExtraction,
    ErrorDecomposition,
    SenseVoltageResult,
    SpatialHeatCell,
    ViaCurrentEntry,
)
from .gmsh_mesher import pads_intersect, polygons, refine, triangulate


def _require(condition, message):
    if not condition:
        raise AssumptionViolation(HypothesisId.H09, message)


def _polygon(poly: IntPolygonNm):
    def points(ring):
        return [(p.x_nm, p.y_nm) for p in ring]

    return sh.Polygon(points(poly.exterior), [points(h) for h in poly.holes])


@dataclass
class Sheet:
    layer: int
    g: float
    mesh: MeshTri
    electrodes: list[tuple[int, int, sh.Geometry]]
    spatial: tuple | None = None
    element_g: np.ndarray | float = 0.0

    def conductance(self):
        if self.spatial is None:
            return self.g
        tree, factors = self.spatial
        centers = self.mesh.p.T[self.mesh.t.T].mean(axis=1) * 1e9
        return self.g / factors[tree.query(centers)[1]]


@dataclass
class Network:
    sheets: list[Sheet]
    pad_count: int
    vias: list[SolverViaBarrel]
    rings: dict
    z: dict
    barrel_rho: list[float]
    areas: np.ndarray
    span_resistances: list[float]
    electrode_count: int = 2


@dataclass
class Link:
    via: int
    top: int
    bottom: int
    a: int
    b: int
    resistance: float


def _wall_vertices(polygon):
    """Drop rounded chord subdivisions, including at the ring closure."""
    xy = sh.get_coordinates(polygon.exterior)[:-1]
    neighbors = np.stack([np.roll(xy, 1, axis=0), np.roll(xy, -1, axis=0)], axis=1)
    corners = sh.distance(sh.points(xy), sh.linestrings(neighbors)) > 1.5
    return xy[corners] if corners.sum() >= 3 else xy


def _bore_spine(vertices, radius):
    """Infer a point or segment in drill-centered nm, verifying every wall vertex."""
    if len(vertices) < 8:
        return None
    points = sh.points(vertices)
    origin = sh.Point(0, 0)
    if np.all(abs(sh.distance(points, origin) - radius) <= 3):
        return origin

    # Work near the origin to avoid cancellation at large board coordinates.
    # GEOS may flag invalid intermediate slopes for axis-aligned edges.
    with np.errstate(invalid="ignore", divide="ignore"):
        rect = sh.get_coordinates(sh.Polygon(vertices).minimum_rotated_rectangle)
    edges = np.diff(rect, axis=0)
    lengths = np.linalg.norm(edges, axis=1)
    major = lengths.argmax()
    length = lengths[major]
    center = rect[:-1].mean(axis=0)
    if np.linalg.norm(center) <= 3 and length > 0:
        half = max(0.0, length / 2 - radius)
        delta = edges[major] * (half / length)
        axis = sh.LineString([center - delta, center + delta]) if half > 1 else sh.Point(center)
        if np.all(abs(sh.distance(points, axis) - radius) <= 3):
            return axis

    # On short faceted slots the minimum rectangle can align with a cap
    # chord. Each straight wall is a translated copy of the entire spine.
    following = np.roll(vertices, -1, axis=0)
    midpoints = (vertices + following) / 2
    walls = abs(np.linalg.norm(midpoints, axis=1) - radius) <= 3
    for delta in (following - vertices)[walls] / 2:
        axis = sh.LineString([-delta, delta])
        if np.all(abs(sh.distance(points, axis) - radius) <= 3):
            return axis
    return None


def _matches_bore(hole, disc, via):
    """Match fab cuts to the physical bore without filling clearance copper."""
    if hole.equals(disc):
        return True
    overlap = hole.intersection(disc).area
    iou = overlap / (hole.area + disc.area - overlap)
    if iou < 0.86:
        return False

    center = np.array([via.center.x_nm, via.center.y_nm])
    radius = via.drill_diameter_nm / 2

    spine = _bore_spine(_wall_vertices(disc) - center, radius)
    if spine is not None:
        distances = sh.distance(sh.points(_wall_vertices(hole) - center), spine)
        on_wall = abs(distances - radius) <= 3
        if distances.max() <= radius + 3 and (
            on_wall.all() or (iou >= 0.90 and 2 * on_wall.sum() >= len(on_wall))
        ):
            return True

    # Non-stadium slots may be lattice-rounded or clipped. Similar area
    # alone cannot distinguish an eccentric clearance from a bore.
    return hole.boundary.hausdorff_distance(disc.boundary) <= 3 or (
        iou >= 0.98 and hole.area <= disc.area and disc.covers(hole)
    )


def _drill_geometry(parts, rings, vias, overetch_nm=0):
    """Re-cut matching holes once. Return the expected contacts before meshing."""
    if not rings and not overetch_nm:
        return sh.union_all(parts), []
    discs = [d for _, d in rings]
    index = sh.STRtree(discs)
    filled = []
    for part in parts:
        keep = []
        for contour in part.interiors:
            hole = sh.Polygon(contour)
            if not any(_matches_bore(hole, discs[k], vias[rings[k][0]]) for k in index.query(hole)):
                keep.append(contour)
        filled.append(sh.Polygon(part.exterior, keep))
    copper = sh.union_all(filled)
    sh.prepare(copper)
    touching = [rings[k] for k in np.flatnonzero(sh.intersects(copper, discs))] if rings else []
    if overetch_nm:
        # Keep the original contact inventory. Recomputing it after etching
        # would turn a lost barrel contact into an apparently valid open stub.
        copper = copper.buffer(-overetch_nm, join_style="mitre", mitre_limit=2.0)
        _require(copper.area > 0, "Overetch erased copper sheet")
        sh.prepare(copper)
        for i, disc in touching:
            _require(copper.contains_properly(disc), f"Overetch broke ring for drill {vias[i].drill_id}")
    if not touching:
        return copper, []
    return copper - sh.union_all([d for _, d in touching]), touching


class _Scales(dict):
    def __init__(self, stack):
        super().__init__()
        self.reference = stack.copper_rho_ref_temp_mk / 1000
        self.tcr = stack.copper_tcr_ppm_per_k * 1e-6
        self.spatial = {}

    def factor(self, temp, key):
        _require(math.isfinite(temp) and temp > 0, f"Invalid copper temperature at {key}")
        value = 1 + self.tcr * (temp - self.reference)
        _require(math.isfinite(value) and value > 0.1, f"Invalid copper resistivity scale at {key}")
        return value

    def at(self, lid, point):
        if lid not in self.spatial:
            return self.get(lid, 1.0)
        tree, factors = self.spatial[lid]
        return factors[tree.query((point.x_nm, point.y_nm))[1]]


def _rho_scales(board, coupled_state):
    scales = _Scales(board.stackup)
    if coupled_state is None:
        return scales
    field = coupled_state.temperature_field_k
    refdes = {c.refdes.casefold() for c in board.components}
    for key in field:
        if key.casefold() in refdes or key.startswith("comp:") or re.fullmatch(r"[A-Z]+[0-9]+[A-Z]?", key):
            raise AssumptionViolation(HypothesisId.H11, f"Component junction temperature {key} is not copper")
    if not field and not coupled_state.spatial_temp_map_k:
        return scales
    values = {key: scales.factor(t, key) for key, t in field.items()}
    fallback = values.get("board:mean", values.get("copper:mean"))
    if fallback is None:
        fallback = math.fsum(values.values()) / len(values) if values else 1.0
    for layer in board.stackup.layers:
        if layer.kind == "copper":
            scales[layer.layer_id] = values.get(f"layer:{layer.layer_id}", fallback)
    samples = defaultdict(dict)
    for cell in coupled_state.spatial_temp_map_k:
        lid, xy = cell.layer_id, (cell.x_nm, cell.y_nm)
        _require(lid in scales and xy not in samples[lid], "Invalid or duplicate copper temperature cell")
        samples[lid][xy] = scales.factor(cell.temp_k, xy)
    for lid, cells in samples.items():
        points = sorted(cells)
        scales.spatial[lid] = cKDTree(points), np.array([cells[p] for p in points])
    return scales


def _network(board, view, net, electrode_groups, hollow, rho_scales):
    fab = board.fab_process_calibration or FabProcessCalibration()
    thickness_scale = fab.copper_thickness_scale_ppm / 1_000_000
    layers_by_id = {layer.layer_id: layer for layer in board.stackup.layers if layer.kind == "copper"}
    z = {layer.layer_id: layer.z_bottom_nm + layer.thickness_nm / 2 for layer in layers_by_id.values()}
    rho = (board.stackup.via_plating_rho_pohm_m or board.stackup.default_copper_rho_pohm_m) * 1e-12
    vias = sorted((v for v in view.via_barrels if v.net_id == net), key=lambda v: v.drill_id)
    required = {
        d.drill_id for d in board.drills if d.net_id == net and d.kind in ("via", "pth_pad", "slot_pth")
    }
    ids = {v.drill_id for v in vias}
    slots = {d.drill_id for d in board.drills if d.kind == "slot_pth"}
    _require(
        required == ids and len(ids) == len(vias), "Missing, unexpected or duplicate plated drill in DC view"
    )
    rings = defaultdict(list)
    areas = []
    barrel_rho = []
    span_resistances = []
    for i, v in enumerate(vias):
        r = v.drill_diameter_nm / 2
        plating = fab.via_plating_thickness_nm
        disc = _polygon(v.outer_disc_polygon)
        if v.drill_id in slots:
            if hollow and plating is not None:
                area = disc.area - disc.buffer(-plating).area
            else:
                area = _polygon(v.barrel_ring_polygon).area if hollow else disc.area
        else:
            if plating is None:
                plating = v.plating_thickness_nm
            inner = max(0, r - plating) if hollow else 0
            area = math.pi * (r * r - inner * inner)
        _require(area > 0, f"Invalid plated barrel area for drill {v.drill_id}")
        areas.append(area * 1e-18)
        _require(
            v.drill_id in slots
            or abs(disc.exterior.distance(sh.Point(v.center.x_nm, v.center.y_nm)) - r) <= r * 0.09 + 2,
            f"Invalid drill boundary {v.drill_id}",
        )
        _require(v.start_layer_id in z and v.end_layer_id in z, f"Invalid copper span for drill {v.drill_id}")
        lo, hi = sorted([z[v.start_layer_id], z[v.end_layer_id]])
        # Open stubs carry no current. Report their physical full-span R;
        # a single-foil plated hole traverses just the foil thickness.
        span = hi - lo if hi > lo else layers_by_id[v.start_layer_id].thickness_nm * thickness_scale
        spanned = [lid for lid, height in z.items() if lo <= height <= hi]
        scale = (
            math.fsum(rho_scales.at(lid, v.center) for lid in spanned) / len(spanned) if rho_scales else 1.0
        )
        barrel_rho.append(rho * scale)
        span_resistances.append(barrel_rho[i] * span * 1e-9 / areas[-1])
        for lid in spanned:
            rings[lid].append((i, disc))
    pads = [(side, p, _polygon(p.polygon)) for side, group in enumerate(electrode_groups) for p in group]
    copper = defaultdict(list)
    for region in view.copper_sheets:
        _require(region.layer_id in z, f"Invalid copper layer {region.layer_id} in DC view")
        if region.net_id == net:
            copper[region.layer_id].extend(_polygon(p) for p in region.polygons)
    # Congruent planes can share an initial mesh. Split at each electrode
    # outline, then impose ties on each layer separately.
    regions = defaultdict(list)
    for lid, layer in sorted(layers_by_id.items()):
        if not copper[lid]:
            rings[lid] = []
            continue
        g = (
            layer.thickness_nm
            * thickness_scale
            * 1e-9
            / ((layer.copper_rho_pohm_m or board.stackup.default_copper_rho_pohm_m) * 1e-12)
        )
        geometry, rings[lid] = _drill_geometry(copper[lid], rings[lid], vias, fab.trace_overetch_per_edge_nm)
        for region in polygons(sh.normalize(geometry)):
            regions[region].append((lid, g))
    sheets = []
    for region in sorted(regions, key=lambda p: (p.bounds, p.wkb)):
        layers = regions[region]
        lids = {lid for lid, _ in layers}
        electrodes = defaultdict(list)
        masks = []
        for j, (side, pad, poly) in enumerate(pads):
            contacts = lids.intersection(pad.layer_ids)
            if not contacts or not poly.intersects(region):
                continue
            clipped = poly
            if fab.trace_overetch_per_edge_nm:
                # A residual edge or point must not become an ideal electrode.
                clipped = sh.union_all(list(polygons(poly.intersection(region))))
                if clipped.is_empty:
                    continue
            # The mesher intersects masks with the sheet itself. Re-clipping
            # rounded oblique intersections can create zero-angle spikes.
            masks.append(poly)
            for lid in contacts:
                electrodes[lid].append((j, side, clipped))
        # Avoid introducing intersections between pads on different layers.
        if len(layers) > 1 and pads_intersect(masks):
            for lid, g in layers:
                local = [pads[j][2] for j, _, _ in electrodes[lid]]
                sheets.append(Sheet(lid, g, triangulate(region, local), electrodes[lid]))
            continue
        mesh = triangulate(region, masks)
        sheets.extend(Sheet(lid, g, mesh, electrodes[lid]) for lid, g in layers)
    _require(sheets, "No copper on driven net")
    for sheet in sheets:
        if rho_scales:
            sheet.spatial = rho_scales.spatial.get(sheet.layer)
            if sheet.spatial is None:
                sheet.g /= rho_scales[sheet.layer]
    return Network(
        sheets,
        len(pads),
        vias,
        rings,
        z,
        barrel_rho,
        np.array(areas),
        span_resistances,
        len(electrode_groups),
    )


def _ring_nodes(edges, drill_id, layer):
    """A single cycle is required in addition to matching the bore perimeter."""
    adjacency = defaultdict(list)
    for a, b in edges:
        adjacency[a].append(b)
        adjacency[b].append(a)
    message = f"Broken ring for drill {drill_id} on layer {layer}"
    _require(len(adjacency) >= 3 and all(len(v) == 2 for v in adjacency.values()), message)
    pending = [next(iter(adjacency))]
    visited = set()
    while pending:
        node = pending.pop()
        if node not in visited:
            visited.add(node)
            pending.extend(adjacency[node])
    _require(len(visited) == len(adjacency), message)
    return sorted(visited)


def _symmetrize_zero_row_sum(matrix: sparse.spmatrix) -> sparse.csr_matrix:
    """Verify finiteness/symmetry/conservation fail-loudly, then enforce exact K @ 1 == 0."""
    csr = matrix.tocsr()
    _require(bool(np.all(np.isfinite(csr.data))), "Non-finite DC stiffness matrix")
    asym = (csr - csr.T).tocsr()
    scale = float(np.max(np.abs(csr.data))) if csr.nnz else 0.0
    max_asym = float(np.max(np.abs(asym.data))) if asym.nnz else 0.0
    _require(max_asym <= 1e-10 * max(scale, 1.0), "Asymmetric DC stiffness matrix")
    row_sum = np.abs(np.asarray(csr.sum(axis=1), dtype=np.float64).ravel())
    row_abs = np.asarray(abs(csr).sum(axis=1), dtype=np.float64).ravel()
    _require(
        bool(np.all(row_sum <= 1e-10 * np.maximum(row_abs, 1.0))),
        "Non-conservative DC stiffness row sum",
    )
    sym = (0.5 * (csr + csr.T)).tocsr()
    off = sym.copy()
    off.setdiag(0.0)
    off.eliminate_zeros()
    diag = -np.asarray(off.sum(axis=1), dtype=np.float64).ravel()
    return (off + sparse.diags(diag, format="csr")).tocsr()


def _edge_flux(upper_coo: sparse.coo_matrix, values: np.ndarray) -> np.ndarray:
    """Evaluate symmetric zero-row-sum Laplacian product via pairwise potential differences."""
    n = upper_coo.shape[0]
    if upper_coo.nnz == 0:
        return np.zeros(n, dtype=np.float64)
    flux = (-upper_coo.data) * (values[upper_coo.row] - values[upper_coo.col])
    return np.bincount(upper_coo.row, weights=flux, minlength=n) - np.bincount(
        upper_coo.col, weights=flux, minlength=n
    )


def _contract_laplacian(
    k_triu: sparse.coo_matrix, dof: np.ndarray, count: int
) -> tuple[sparse.csr_matrix, sparse.coo_matrix]:
    """Contract a verified zero-row-sum Laplacian by equivalence classes without intra-tie cancellation."""
    a = dof[k_triu.row]
    b = dof[k_triu.col]
    keep = a != b
    if not np.any(keep):
        empty = sparse.csr_matrix((count, count), dtype=np.float64)
        return empty, empty.tocoo()
    ak, bk, wk = a[keep], b[keep], k_triu.data[keep]
    lo = np.minimum(ak, bk)
    hi = np.maximum(ak, bk)
    upper = sparse.coo_matrix((wk, (lo, hi)), shape=(count, count), dtype=np.float64).tocsr()
    upper.sum_duplicates()
    upper.eliminate_zeros()
    off = (upper + upper.T).tocsr()
    diag = -np.asarray(off.sum(axis=1), dtype=np.float64).ravel()
    reduced = (off + sparse.diags(diag, format="csr")).tocsr()
    return reduced, upper.tocoo()


@dataclass
class _Ties:
    ring_ties: np.ndarray
    electrode_ties: list[np.ndarray]

    def for_port(self, port):
        # Unselected virtual nodes stay isolated. Their pads conduct as ordinary copper.
        return np.vstack((self.ring_ties, self.electrode_ties[port], self.electrode_ties[port + 1]))


@BilinearForm
def _weighted_laplace(u, v, w):
    return w.g * np.einsum("i...,i...->...", u.grad, v.grad)


def _assemble(net: Network):
    """Assemble shared copper and barrel conductances, keeping terminal constraints per side."""
    matrices, ring_ties = [], []
    electrode_ties = [[] for _ in range(net.electrode_count)]
    ring_edges = defaultdict(lambda: defaultdict(list))
    coverage = defaultdict(float)
    touched = set()
    offset = net.electrode_count  # one virtual drive/ground pair per rail
    for sheet in net.sheets:
        mesh = sheet.mesh
        basis = Basis(mesh, ElementTriP1())
        sheet.element_g = sheet.conductance()
        if sheet.spatial is None:
            matrices.append(sheet.g * asm(laplace, basis))
        else:
            matrices.append(asm(_weighted_laplace, basis, g=sheet.element_g[:, None]))
        points = sh.points(mesh.p.T * 1e9)
        tree = sh.STRtree(points)
        for j, side, poly in sheet.electrodes:
            nodes = tree.query(poly, predicate="dwithin", distance=1e-3)
            if len(nodes):
                touched.add(j)
                electrode_ties[side].append(np.column_stack((nodes + offset, np.full(len(nodes), side))))
        rings = net.rings[sheet.layer]
        if rings:
            # Count actual boundary edges, not isolated vertices. Tiling and
            # refinement can subdivide an edge, so compare physical lengths.
            edges = mesh.facets[:, mesh.boundary_facets()].T
            xy = mesh.p.T[edges] * 1e9
            mids = sh.STRtree(sh.points(xy.mean(axis=1)))
            which, indices = mids.query([d.exterior for _, d in rings], predicate="dwithin", distance=1e-3)
            lengths = np.linalg.norm(xy[indices, 0] - xy[indices, 1], axis=1)
            totals = np.bincount(which, weights=lengths, minlength=len(rings))
            for k in np.flatnonzero(totals):
                coverage[rings[k][0], sheet.layer] += totals[k]
            for k, edge in zip(which, edges[indices] + offset):
                ring_edges[rings[k][0]][sheet.layer].append(tuple(edge))
        offset += mesh.nvertices
    _require(len(touched) == net.pad_count, "A driven terminal pad has no mesh contact")
    for layer, rings in net.rings.items():
        for i, disc in rings:
            _require(
                math.isclose(coverage[i, layer], disc.length, rel_tol=1e-8, abs_tol=0.001),
                f"Incomplete ring for drill {net.vias[i].drill_id} on layer {layer}",
            )
    links = []
    for i, v in enumerate(net.vias):
        layers = sorted(ring_edges[i], key=net.z.get, reverse=True)
        terminals = {}
        for layer in layers:
            group = _ring_nodes(ring_edges[i][layer], v.drill_id, layer)
            terminals[layer] = group[0]
            ring_ties.append(np.column_stack((group, np.full(len(group), group[0]))))
        for top, bottom in zip(layers, layers[1:]):
            r = (net.z[top] - net.z[bottom]) * 1e-9 * net.barrel_rho[i] / net.areas[i]
            _require(r > 0, "Coincident copper layer centers")
            links.append(Link(i, top, bottom, terminals[top], terminals[bottom], r))
    virtual = sparse.csr_matrix((net.electrode_count, net.electrode_count))
    K = sparse.block_diag([virtual, *matrices], format="csr")
    if links:
        a, b, g = np.array([(link.a, link.b, 1 / link.resistance) for link in links]).T
        K += sparse.coo_matrix((np.r_[g, g, -g, -g], (np.r_[a, b, a, b], np.r_[a, b, b, a])), shape=K.shape)
    ties = _Ties(
        np.vstack(ring_ties) if ring_ties else np.empty((0, 2), dtype=np.intp),
        [np.vstack(side) for side in electrode_ties],
    )
    return _symmetrize_zero_row_sum(K), ties, links


@dataclass
class Solution:
    v: np.ndarray
    active: np.ndarray
    currents: np.ndarray
    power: float
    kcl: float
    joule: float
    elements: list
    drop: float


def spsolve(matrix, rhs, *, residual_fn=None, **_):
    """Symmetric Jacobi-scaled SuperLU with monotone deterministic iterative refinement."""
    A = matrix.tocsc()
    rhs = np.asarray(rhs, dtype=np.float64)
    _require(A.ndim == 2 and A.shape[0] == A.shape[1] and A.shape[0] > 0, "Invalid DC stiffness matrix shape")
    _require(rhs.ndim == 1 and rhs.shape[0] == A.shape[0], "Invalid DC right-hand side shape")
    _require(bool(np.all(np.isfinite(A.data))) and bool(np.all(np.isfinite(rhs))), "Non-finite DC system")
    diag = A.diagonal()
    _require(bool(np.all(np.isfinite(diag))) and bool(np.all(diag > 0)), "Non-positive DC stiffness diagonal")
    inv_sqrt = 1.0 / np.sqrt(diag)
    D = sparse.diags(inv_sqrt, format="csc")
    try:
        lu = splu((D @ A @ D).tocsc(), permc_spec="COLAMD")
    except RuntimeError as exc:
        raise AssumptionViolation(HypothesisId.H09, f"Singular DC stiffness matrix: {exc}") from exc
    x = inv_sqrt * lu.solve(inv_sqrt * rhs)
    _require(bool(np.all(np.isfinite(x))), "Non-finite DC solution")
    res_eval = (lambda vec: rhs - A @ vec) if residual_fn is None else residual_fn
    res = res_eval(x)
    res_norm = float(np.linalg.norm(res, ord=np.inf))
    _require(math.isfinite(res_norm), "Non-finite DC residual")
    for _ in range(4):
        if res_norm == 0.0:
            break
        delta = inv_sqrt * lu.solve(inv_sqrt * res)
        candidate = x + delta
        if not np.all(np.isfinite(candidate)):
            break
        new_res = res_eval(candidate)
        new_norm = float(np.linalg.norm(new_res, ord=np.inf))
        if not math.isfinite(new_norm) or new_norm >= res_norm:
            break
        x, res, res_norm = candidate, new_res, new_norm
    return x


def _solve(net, K, ties: _Ties, links, current, port=0):
    k_triu = sparse.triu(K, k=1, format="coo")
    edges = ties.for_port(port)
    count, dof = connected_components(
        sparse.coo_matrix((np.ones(len(edges)), edges.T), shape=K.shape), directed=False
    )
    drive, ground = dof[port : port + 2]
    _require(drive != ground, "Electrodes shorted by a rigid tie")
    P = sparse.csr_matrix((np.ones(len(dof)), (np.arange(len(dof)), dof)), shape=(len(dof), count))
    reduced, reduced_triu = _contract_laplacian(k_triu, dof, count)
    _, islands = connected_components(reduced, directed=False)
    active = islands == islands[drive]
    _require(active[ground], "Open circuit in solver geometry")
    # Eliminate both high-degree electrodes before factorization. Linearity
    # lets us scale a unit drop to exactly the specified load current.
    free = active.copy()
    free[[drive, ground]] = False
    u = np.zeros(count)
    u[drive] = 1
    if free.any():
        rhs_free = -_edge_flux(reduced_triu, u)[free]

        def _free_residual(vec: np.ndarray) -> np.ndarray:
            trial = u.copy()
            trial[free] = vec
            return -_edge_flux(reduced_triu, trial)[free]

        u[free] = spsolve(reduced[free][:, free].tocsc(), rhs_free, residual_fn=_free_residual)
    conductance = float(_edge_flux(reduced_triu, u)[drive])
    _require(conductance > 0, "Non-positive conductance")
    u *= current / conductance
    rhs = np.zeros(count)
    rhs[drive] = current
    v = u[dof]
    reactions = P.T @ _edge_flux(k_triu, v)
    kcl = abs(reactions[drive] + reactions[ground]) / current
    rhs[ground] = -current
    kcl = max(kcl, float(np.max(abs(reactions - rhs))) / current)
    _require(kcl <= 1e-7, "Nodal KCL failed")
    currents = np.array([(v[link.a] - v[link.b]) / link.resistance for link in links])
    power, elements = _losses(net, v, links, currents)
    drop = v[port]
    joule = abs(power - current * drop) / max(power, 1e-30)
    _require(drop > 0 and kcl <= 1e-7 and joule <= 1e-7, f"Conservation failed {kcl=} {joule=}")
    return Solution(v, active[dof], currents, float(power), float(kcl), float(joule), elements, drop)


def _losses(net, v, links, currents):
    power = sum(i * i * link.resistance for i, link in zip(currents, links))
    elements = []
    offset = net.electrode_count
    for sheet in net.sheets:
        mesh = sheet.mesh
        values = v[offset : offset + mesh.nvertices]
        offset += mesh.nvertices
        basis = Basis(mesh, ElementTriP1())
        grad = basis.interpolate(values).grad[:, :, 0]
        density = sheet.element_g * np.einsum("ij,ij->j", grad, grad)
        # Elementwise quadratic form of the P1 Laplacian, independent of reactions.
        losses = density * basis.dx.sum(axis=1)
        power += losses.sum()
        elements.append((values, density, losses))
    return power, elements


def _sense(net, sol, pads):
    """Integrate P1 over actual pad/copper intersections, including annuli.

    A linear field's integral on any clipped cell equals its area times the
    field evaluated at the clipped centroid. Weight all layers and pads by
    contacted area, never sampling the empty center of a plated hole.
    """
    integral = total = 0.0
    for pad in pads:
        poly = _polygon(pad.polygon)
        x, y, X, Y = poly.bounds
        offset = net.electrode_count
        contacted = False
        for sheet, (values, _, _) in zip(net.sheets, sol.elements):
            mesh = sheet.mesh
            live = sol.active[offset]
            offset += mesh.nvertices
            if sheet.layer not in pad.layer_ids or not live:
                continue
            tri = mesh.p.T[mesh.t.T] * 1e9
            near = np.flatnonzero(((tri.min(axis=1) < [X, Y]) & (tri.max(axis=1) > [x, y])).all(axis=1))
            if not len(near):
                continue
            pieces = sh.intersection(sh.polygons(tri[near]), poly)
            areas = sh.area(pieces)
            use = areas > 0
            if not use.any():
                continue
            contacted = True
            idx = near[use]
            centers = sh.get_coordinates(sh.centroid(pieces[use]))
            a, b, c = tri[idx].transpose(1, 0, 2)
            uv = np.linalg.solve(np.stack((b - a, c - a), axis=2), (centers - a)[:, :, None])[:, :, 0]
            weights = np.column_stack((1 - uv.sum(axis=1), uv))
            averages = (weights * values[mesh.t.T[idx]]).sum(axis=1)
            integral += float(np.sum(averages * areas[use]))
            total += float(areas[use].sum())
        _require(contacted, f"Unconnected sense pad {pad.pad_id}")
    _require(total > 0, "Empty sense group")
    return integral / total


def _measure(rail, networks, solutions, senses, polarity):
    voltages = {}
    for gid, pads in senses.items():
        n = pads[0].net_id
        sol = solutions[n][0]
        value = polarity * _sense(networks[n], sol, pads)
        if n == rail.supply_net_id and len(networks) > 1:
            value += rail.source_voltage_mv * 1e-3 - polarity * sol.drop
        voltages[gid] = value
    return [voltages[p.pos_terminal_group_id] - voltages[p.neg_terminal_group_id] for p in rail.sense_pairs]


def _groups(net, sol, links, terminals):
    """Propose only two-contact, like-geometry barrels far from pads and hot elements."""
    if len(net.vias) <= 250:
        return []
    protected = [_polygon(p.polygon) for p in terminals]
    for sheet, (_, density, _) in zip(net.sheets, sol.elements):
        hot = density > 0.5 * density.max()
        protected.extend(sh.polygons(sheet.mesh.p.T[sheet.mesh.t.T[hot]] * 1e9))
    tree = sh.STRtree(protected)
    bins = defaultdict(list)
    for j, link in enumerate(links):
        v = net.vias[link.via]
        if (j and links[j - 1].via == link.via) or (j + 1 < len(links) and links[j + 1].via == link.via):
            continue
        x, y = v.center.x_nm, v.center.y_nm
        if not sol.active[link.a] or len(
            tree.query(sh.Point(x, y), predicate="dwithin", distance=5e6 + v.pad_diameter_nm / 2)
        ):
            continue
        bins[x // 2_000_000, y // 2_000_000, link.top, link.bottom, link.resistance].append(j)
    # Avoid an extra factorization for cells with an appreciable in-plane drop.
    return [
        g
        for g in bins.values()
        if len(g) > 1
        and all(np.ptp(sol.v[[getattr(links[j], end) for j in g]]) < 0.0005 * sol.drop for end in ("a", "b"))
    ]


def _bounded_group(net, assembly, sol, current, terminals):
    K, ties, links = assembly
    groups = _groups(net, sol, links, terminals)
    if not groups:
        return sol, []
    # P.T K P adds parallel conductances. Reject the whole approximation
    # unless the explicit solution on this exact mesh certifies it.
    extra = [
        (getattr(links[g[0]], end), getattr(links[j], end))
        for g in groups
        for j in g[1:]
        for end in ("a", "b")
    ]
    grouped = _Ties(np.vstack([ties.ring_ties, extra]), ties.electrode_ties)
    trial = _solve(net, K, grouped, links, current)
    if (
        abs(trial.drop - sol.drop) >= 0.002 * sol.drop
        or np.max(abs(trial.currents - sol.currents)) >= 0.002 * current
    ):
        return sol, []
    return trial, groups


def _bin_heat(net, links, currents, elements, heat):
    # Split segment loss equally between the two adjacent planes.
    for link, i in zip(links, currents):
        barrel_power = float(i * i * link.resistance / 2)
        if barrel_power:
            p = net.vias[link.via].center
            for layer in (link.top, link.bottom):
                heat[layer, p.x_nm, p.y_nm] += barrel_power
    for sheet, (_, _, loss) in zip(net.sheets, elements):
        centers = sheet.mesh.p.T[sheet.mesh.t.T].mean(axis=1)
        bins, ids = np.unique(np.floor(centers * 1000).astype(int), axis=0, return_inverse=True)
        for (x, y), power in zip(bins, np.bincount(ids.ravel(), weights=loss)):
            if power:
                heat[sheet.layer, int(x) * 1_000_000 + 500_000, int(y) * 1_000_000 + 500_000] += float(power)


def _via_rows(net, currents, links, groups, polarity):
    rows = []
    connected = {link.via for link in links}
    for i, v in enumerate(net.vias):
        if i not in connected:
            rows.append(
                ViaCurrentEntry(
                    drill_id=v.drill_id,
                    net_id=v.net_id,
                    x_nm=v.center.x_nm,
                    y_nm=v.center.y_nm,
                    current_a=0.0,
                    current_density_a_per_mm2=0.0,
                    barrel_resistance_ohm=net.span_resistances[i],
                    power_w=0.0,
                )
            )
    parallel = {g[0]: g for g in groups}
    omit = {j for g in groups for j in g[1:]}
    for j, link in enumerate(links):
        if j in omit:
            continue
        members = parallel.get(j, [j])
        v = net.vias[link.via]
        i = float(math.fsum(currents[m] for m in members))
        r = link.resistance / len(members)
        rows.append(
            ViaCurrentEntry(
                drill_id=v.drill_id,
                net_id=v.net_id,
                x_nm=v.center.x_nm,
                y_nm=v.center.y_nm,
                current_a=polarity * i,
                current_density_a_per_mm2=abs(i) / (net.areas[link.via] * len(members) * 1e6),
                barrel_resistance_ohm=r,
                power_w=i * i * r,
                grouped_via_count=len(members),
            )
        )
    return rows


def _errors(value, previous, unit):
    v = abs(value)
    numerical = max(abs(value - previous), 1e-4 * v) if previous is not None else 0.05 * v
    parts = numerical, 0.03 * v, 0.02 * v, 0.02 * v
    return _error_bounds(parts, unit, "rss")


def _error_bounds(parts, unit, rule):
    return ErrorDecomposition(
        e_numerical=parts[0],
        e_model=parts[1],
        e_dimensional=parts[2],
        e_input=parts[3],
        e_total=math.hypot(*parts) if rule == "rss" else sum(parts),
        combination_rule=rule,
        unit=unit,
    )


def _scaled_errors(bounds: ErrorDecomposition, factor: float, unit: str) -> ErrorDecomposition:
    parts = (
        bounds.e_numerical * factor,
        bounds.e_model * factor,
        bounds.e_dimensional * factor,
        bounds.e_input * factor,
    )
    return _error_bounds(parts, unit, bounds.combination_rule)


def _ports(rail, canonical):
    resolved = defaultdict(list)
    for p in canonical.topology.resolved_terminals:
        resolved[p.terminal_group_id].append(p)

    def pads(ids, net):
        out = []
        for gid in ids:
            group = resolved[gid]
            _require(group and all(p.net_id == net for p in group), f"Invalid terminal group {gid}")
            out.extend(group)
        return out

    supply, ret = rail.supply_net_id, rail.return_net_id
    source = pads(rail.source_terminals, supply)
    load = pads(rail.load_terminals, supply)
    ports = {supply: (source, load)}
    ids = sorted(set(rail.return_terminals))
    returning = pads(ids, ret)
    if supply == ret:
        _require(
            {p.pad_id for p in returning} == {p.pad_id for p in load},
            "Single-net return must identify the load pads",
        )
    elif rail.return_source_terminals or rail.return_load_terminals:
        src, dst = set(rail.return_source_terminals), set(rail.return_load_terminals)
        _require(
            src and dst and not src & dst and src | dst == set(ids),
            "Explicit return terminals must partition the return groups",
        )
        ports[ret] = pads(sorted(dst), ret), pads(sorted(src), ret)
    else:
        _require(len(ids) >= 2, "Missing distinct return electrodes")
        src_ids = {p.component_id for p in source}
        load_ids = {p.component_id for p in load}

        def centroid(group):
            return sh.union_all([_polygon(p.polygon) for p in group]).centroid

        src, dst = centroid(source), centroid(load)

        def preference(gid):
            group = resolved[gid]
            components = {p.component_id for p in group}
            # Negative scores prefer source. Component identity takes
            # precedence over distance, with group ID as the last tie-break.
            priority = int(bool(components & load_ids)) - int(bool(components & src_ids))
            c = centroid(group)
            return priority, c.distance(src) - c.distance(dst), gid

        scores = sorted(map(preference, ids))
        split = sum((p, d) < (0, 0.0) for p, d, _ in scores)
        split = max(1, min(len(ids) - 1, split))
        ground = pads([gid for _, _, gid in scores[:split]], ret)
        drive = pads([gid for _, _, gid in scores[split:]], ret)
        ports[ret] = drive, ground
    senses = {}
    for pair in rail.sense_pairs:
        for gid in (pair.pos_terminal_group_id, pair.neg_terminal_group_id):
            group = resolved[gid]
            _require(group and group[0].net_id in ports, f"Unresolved sense terminal {gid}")
            senses[gid] = pads([gid], group[0].net_id)
    return ports, senses


def heat_cells(heat):
    return [
        SpatialHeatCell(layer_id=layer, x_nm=x, y_nm=y, power_w=p)
        for (layer, x, y), p in sorted(heat.items())
    ]


@dataclass
class _RailBasis:
    rail: DcRailContract
    base: dict
    ports: dict
    senses: dict
    networks: dict[int, Network] = field(default_factory=dict)
    solutions: dict[int, tuple[Solution, tuple]] = field(default_factory=dict)
    history: list[float] = field(default_factory=list)
    measurements: list[list[float]] = field(default_factory=list)

    @property
    def current(self):
        return self.base["load_current_a"]

    @property
    def polarity(self):
        # _ports already reverses the return. Negative supplies reverse both legs.
        return -1 if self.rail.source_voltage_mv < 0 else 1

    def check_pass(self, passes, tol):
        rail, current = self.rail, self.current
        networks, solutions = self.networks, self.solutions
        history, measurements = self.history, self.measurements
        r = sum(sol.drop for sol, _ in solutions.values()) / current
        values = _measure(rail, networks, solutions, self.senses, self.polarity)
        # Near symmetry, compare probe changes against one ppm of the rail
        # drop. Only the subtraction roundoff term depends on common mode.
        rail_drop_v = current * r
        scale = max(rail_drop_v, abs(rail.source_voltage_mv) * 1e-3 if len(networks) > 1 else 0.0)
        sense_floor = max(1e-6 * rail_drop_v, 64 * math.ulp(scale))
        converged = bool(
            history
            and abs(r - history[-1]) <= tol * r
            and all(
                abs(v - prev) <= max(tol * abs(v), sense_floor) for v, prev in zip(values, measurements[-1])
            )
        )
        if len(history) + 1 == passes and not converged and passes > 1:
            raise AssumptionViolation(
                HypothesisId.H09,
                "Adaptive non-convergence",
                context={
                    "rail_id": rail.rail_id,
                    "resistances_ohm": [*history, float(r)],
                    "sense_v": [*measurements, values],
                    "tol": tol,
                },
            )
        history.append(float(r))
        measurements.append(values)
        return converged


def _refine_net(net, solutions):
    # Mark once on the common mesh. Normalize each indicator so a smaller
    # current can still refine its own hot spots, even under cancellation.
    for index, sheet in enumerate(net.sheets):
        indicators = []
        for sol in solutions:
            _, density, loss = sol.elements[index]
            indicator = np.sqrt(density * loss)
            if len(solutions) > 1 and indicator.any():
                indicator /= indicator.max()
            indicators.append(indicator)
        marked = indicators[0] if len(indicators) == 1 else np.maximum.reduce(indicators)
        sheet.mesh = refine(sheet.mesh, marked)


@dataclass
class Superposition:
    vias: list[ViaCurrentEntry] = field(default_factory=list)
    drops: dict[str, float] = field(default_factory=lambda: defaultdict(float))


def _superpose(net, net_id, bases, heat, total):
    first, (matrix, _, links) = bases[0].solutions[net_id]
    v = np.zeros_like(first.v)
    signed = []
    independent = []
    for basis in bases:
        sol, _ = basis.solutions[net_id]
        v += basis.polarity * sol.v
        signed.append(basis.polarity * sol.currents)
        independent.append(sol.power)
    currents = np.array([math.fsum(values) for values in zip(*signed, strict=True)])
    power, elements = _losses(net, v, links, currents)
    _bin_heat(net, links, currents, elements, heat)
    total.vias.extend(_via_rows(net, currents, links, [], 1))
    # Transfer voltage = v_i.T K v_total / I_i. This weights every
    # electrode node by its actual injection, including multi-pad ports.
    flux = _edge_flux(sparse.triu(matrix, k=1, format="coo"), v)
    work = []
    for basis in bases:
        sol, _ = basis.solutions[net_id]
        power_at_port = math.fsum(sol.v * flux) * basis.polarity
        work.append(power_at_port)
        total.drops[basis.rail.rail_id] += power_at_port / basis.current
    _require(abs(math.fsum(work) - power) <= 1e-7 * math.fsum(independent), "Superposed Joule balance failed")
    return float(power) - math.fsum(independent)


def solve_rail(
    board: BoardIR,
    canonical: CanonicalBoard,
    rail: DcRailContract,
    *,
    passes: int,
    tol: float,
    base: dict,
    coupled_state: CoupledIterationState | None = None,
) -> DcRailExtraction:
    rows, _, _ = solve_rail_group(
        board, canonical, [(rail, base)], passes=passes, tol=tol, coupled_state=coupled_state, combined=None
    )
    return rows[0]


def solve_rail_group(board, canonical, requests, *, passes, tol, coupled_state, combined, total=None):
    """Adapt all rails sharing copper together, keeping one assembly per net per pass."""
    base = requests[0][1]
    view = canonical.solver_views.dc_view
    _require(
        view.witness.passed and not view.witness.opens_delta and not view.witness.shorts_delta,
        "Unqualified DC geometry",
    )
    _require(
        view.via_polygon_sides == base["via_polygon_sides"]
        and all(v.polygon_sides == view.via_polygon_sides for v in view.via_barrels),
        "Barrel resolution differs from compiled geometry",
    )
    rho_scales = _rho_scales(board, coupled_state)
    bases = [_RailBasis(rail, data, *_ports(rail, canonical)) for rail, data in requests]
    by_net = defaultdict(list)
    for basis in bases:
        for n in basis.ports:
            by_net[n].append(basis)
    networks = {}
    for n, members in by_net.items():
        electrodes = [group for basis in members for group in basis.ports[n]]
        networks[n] = _network(board, view, n, electrodes, base["barrel_only"], rho_scales)
    for basis in bases:
        basis.networks = {n: networks[n] for n in basis.ports}

    for iteration in range(1, passes + 1):
        for n, net in networks.items():
            assembly = _assemble(net)
            for index, basis in enumerate(by_net[n]):
                sol = _solve(net, *assembly, basis.current, port=2 * index)
                basis.solutions[n] = sol, assembly
        # Every rail must record each pass, including those after a peer converges.
        checks = [basis.check_pass(passes, tol) for basis in bases]
        if all(checks) or iteration == passes:
            break
        for n, net in networks.items():
            _refine_net(net, [b.solutions[n][0] for b in by_net[n]])
        for basis in bases:
            basis.solutions.clear()

    terminals = canonical.topology.resolved_terminals
    rows = [
        _rail_result(b, converged, tol, terminals, rho_scales, combined)
        for b, converged in zip(bases, checks, strict=True)
    ]
    if total is None:
        total = Superposition()
    start = len(total.vias)
    cross = math.fsum(
        _superpose(networks[n], n, members, combined, total)
        for n, members in by_net.items()
        if len(members) > 1
    )
    for basis, row in zip(bases, rows, strict=True):
        for n in basis.ports:
            if len(by_net[n]) == 1:
                total.vias.extend(v for v in row.via_currents if v.net_id == n)
                total.drops[row.rail_id] += basis.solutions[n][0].drop
    for i, (basis, row) in enumerate(zip(bases, rows, strict=True)):
        rail = basis.rail
        # A single rail may have grouped barrels. Use its final reported drop.
        drop_v = total.drops[row.rail_id] if len(bases) > 1 else row.voltage_drop_v
        failures = []
        if rail.max_ir_drop_mv is not None and drop_v > rail.max_ir_drop_mv / 1000.0:
            failures.append(f"IR drop {drop_v * 1000:.9g} mV exceeds max_ir_drop_mv={rail.max_ir_drop_mv}.")
        # A zero source voltage denotes a Kelvin resistance measurement.
        if rail.source_voltage_mv != 0 and drop_v > abs(rail.source_voltage_mv) / 1000.0:
            failures.append(
                f"Voltage collapse: IR drop {drop_v * 1000:.9g} mV exceeds "
                f"source magnitude {abs(rail.source_voltage_mv)} mV."
            )
        limit = rail.max_via_current_density_ma_per_mm2
        if limit is not None:
            worst = max(
                (v for v in total.vias[start:] if v.net_id in basis.ports),
                key=lambda v: v.current_density_a_per_mm2,
                default=None,
            )
            if worst and worst.current_density_a_per_mm2 * 1000 > limit:
                failures.append(
                    f"Drill {worst.drill_id} superposed density "
                    f"{worst.current_density_a_per_mm2 * 1000:.9g} exceeds {limit} mA/mm²."
                )
        if failures:
            verdict = Verdict.FAILED if row.verdict == Verdict.VERIFIED else row.verdict
            rows[i] = row.model_copy(update={"verdict": verdict, "notes": row.notes + failures})
    elements = sum(sheet.mesh.nelements for net in networks.values() for sheet in net.sheets)
    return rows, cross, elements


def _rail_result(basis, converged, tol, terminals, rho_scales, combined):
    rail, current = basis.rail, basis.current
    networks, solutions = basis.networks, basis.solutions
    history, measurements = basis.history, basis.measurements
    r = history[-1]
    notes = []
    if rho_scales:
        scales = ", ".join(f"layer:{lid}={s:.12g}" for lid, s in sorted(rho_scales.items()))
        notes.append(
            f"Copper rho(T) scales at {rho_scales.tcr:g}/K relative to {rho_scales.reference:g} K: {scales}. "
            "Barrels use the mean over spanned copper layers."
        )
        if rho_scales.spatial:
            notes.append(
                f"Nearest copper temperature per element and barrel on layers {sorted(rho_scales.spatial)}."
            )
    if len(networks) > 1 and not rail.return_source_terminals:
        notes.append("Return partition inferred from component identity and distance.")
    # Keep the final grouped result within the same convergence test.
    margin = max(0.0, (tol * r - abs(r - history[-2])) / (1 + tol)) if converged else 0.0
    heat = defaultdict(float)
    rows = []
    results = {}
    for n, (sol, assembly) in solutions.items():
        net = networks[n]
        groups = []
        # Shared nets require identical explicit links across every basis.
        # Kelvin rails also stay explicit to preserve the probe convergence test.
        if (
            not basis.senses
            and converged
            and combined is None
            and not rail.max_via_current_density_ma_per_mm2
        ):
            trial, proposed = _bounded_group(net, assembly, sol, current, terminals)
            if proposed and abs(trial.drop - sol.drop) <= margin * current / len(networks):
                groups = proposed
                notes.append(
                    f"Net {n} grouping relative resistance error {abs(trial.drop / sol.drop - 1):.12g}"
                )
                members = [[net.vias[assembly[2][j].via].drill_id for j in g] for g in groups]
                notes.append(f"Net {n} grouped drill IDs {members}")
                sol = trial
        rows.extend(_via_rows(net, sol.currents, assembly[2], groups, basis.polarity))
        include_independent = combined is not None and net.electrode_count == 2
        local = defaultdict(float) if include_independent else heat
        _bin_heat(net, assembly[2], sol.currents, sol.elements, local)
        if include_independent:
            for key, power in local.items():
                combined[key] += power
                heat[key] += power
        results[n] = sol
    supply = float(results[rail.supply_net_id].drop / current)
    ret = float(results[rail.return_net_id].drop / current) if len(results) > 1 else 0.0
    resistance = supply + ret
    previous = history[-2] if len(history) > 1 else None
    notes.append(f"Explicit loop resistance by pass (ohm) {history}")
    if not converged:
        notes.append("Single pass requested. Adaptive convergence unverified.")
    if any(len({link.via for link in a[2]}) < len(a[2]) for _, a in solutions.values()):
        notes.append("Repeated drill IDs report consecutive segments from highest to lowest z.")
    sense_results = []
    for j, pair in enumerate(rail.sense_pairs):
        value = measurements[-1][j]
        prev = measurements[-2][j] if len(measurements) > 1 else None
        sense_results.append(
            SenseVoltageResult(
                **pair.model_dump(), voltage_diff_v=value, error_bounds=_errors(value, prev, "V")
            )
        )
    bounds = _errors(resistance, previous, "ohm")
    density = max((row.current_density_a_per_mm2 for row in rows), default=0.0)
    return DcRailExtraction(
        **dict(
            basis.base,
            fidelity_mode=FidelityMode.TWO_D_ONLY,
            executed_fidelity_mode=FidelityMode.TWO_D_ONLY,
        ),
        verdict=Verdict.VERIFIED if converged else Verdict.INCONCLUSIVE,
        supply_resistance_ohm=supply,
        return_resistance_ohm=ret,
        loop_resistance_ohm=resistance,
        voltage_drop_v=current * resistance,
        copper_loss_w=sum(s.power for s in results.values()),
        kcl_residual=max(s.kcl for s in results.values()),
        joule_residual=max(s.joule for s in results.values()),
        adaptive_passes=len(history),
        mesh_element_count=sum(s.mesh.nelements for net in networks.values() for s in net.sheets),
        via_currents=sorted(rows, key=lambda row: row.drill_id),
        max_via_current_density_a_per_mm2=density,
        sense_voltages=sense_results,
        notes=notes,
        spatial_joule_heat_map=heat_cells(heat),
        resistance_error_bounds=bounds,
        copper_loss_error_bounds=_scaled_errors(bounds, current**2, "W"),
        max_via_current_density_error_bounds=_scaled_errors(bounds, density / resistance, "A/mm²"),
        voltage_drop_error_bounds=_errors(
            current * resistance, previous * current if previous is not None else None, "V"
        ),
    )
