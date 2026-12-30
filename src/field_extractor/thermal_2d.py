"""Cell-centred PCB finite volumes. Geometry in mm, solver quantities in SI.

Each stack layer has its own temperature field. Exterior half cells are
eliminated locally, including the surface sources and nonlinear boundary law.
Cut edges are adiabatic. No package or junction model is implicit here.
"""

from __future__ import annotations

from dataclasses import dataclass
import math

import numpy as np
from scipy import sparse
from scipy.integrate import BDF, solve_ivp
from scipy.sparse.linalg import cg, splu
import shapely as sh
from shapely.affinity import rotate

from schemas.board_ir import FabProcessCalibration, ThermalBoundarySpec
from schemas.errors import (
    AssumptionViolation,
    CandidateViolation,
    CandidateViolationCode,
    FidelityMode,
    HypothesisId,
    Verdict,
)
from schemas.field_model import ErrorDecomposition, ThermalFieldExtraction, SpatialTempCell

CU, XY, Z = 385.0, 0.80, 0.30
SIGMA = 5.670374419e-8
MM = 1e6  # nm per mm
SIDES = ("bottom", "top")
_BALANCE_TOL = 1e-6


def _require(condition, message):
    if not condition:
        raise AssumptionViolation(HypothesisId.H11, message)


def _xy(p):
    return p.x_nm / MM, p.y_nm / MM


def _poly(p):
    return sh.Polygon(list(map(_xy, p.exterior)), [list(map(_xy, h)) for h in p.holes])


def _pad(p):
    if p.polygon:
        return sh.Polygon(list(map(_xy, p.polygon)))
    _require(p.shape != "polygon", f"Missing pad polygon {p.pad_id}")
    x, y = _xy(p.center)
    a, b = p.width_nm / (2 * MM), p.height_nm / (2 * MM)
    r = min(a, b) * {"circle": 1, "oval": 1, "roundrect": 0.5, "rect": 0}[p.shape]
    if p.shape == "roundrect" and p.corner_radius_nm is not None:
        r = p.corner_radius_nm / MM
        _require(r <= min(a, b), f"Invalid corner radius on pad {p.pad_id}")
    shape = sh.box(x - a + r, y - b + r, x + a - r, y + b - r)
    if r:
        shape = shape.convex_hull.buffer(r, quad_segs=16)
    return rotate(shape, p.rotation_mdeg / 1000, origin=(x, y))


def resolve_pad_group(board, comp):
    """Mirror physical pin expansion without importing B2."""
    pads = sorted(comp.pads, key=lambda p: p.pad_id)
    group = comp.thermal_pad_group_id
    if group is not None:
        matches = [
            t
            for t in board.contract.terminals
            if t.component_id == comp.component_id and t.terminal_group_id == group
        ]
        logical = matches[0].logical_pin_group_id if matches else group
        return [p for p in pads if p.logical_pin_group_id == logical]
    return [p for p in pads if p.is_thermal_pad] or pads


@dataclass
class Layer:
    lid: int | None
    depth: float  # mm
    metal: sh.Geometry
    copper: bool = False
    kxy: float = XY
    kz: float = Z
    capacity: float = 1.8e6

    def material(self, metal):
        if metal == self.copper:
            return self.kxy, self.kz, self.capacity
        return (CU, CU, 3.45e6) if metal else (XY, Z, 1.8e6)


@dataclass
class Barrel:
    point: sh.Point
    outer: float
    inner: float
    first: int
    last: int

    @property
    def area(self):
        return math.pi * (self.outer**2 - self.inner**2)


@dataclass
class Contact:
    cid: int
    ref: str
    side: int
    shape: sh.Geometry
    watts: float


@dataclass
class Domain:
    outline: sh.Geometry
    layers: list[Layer]
    vias: list[Barrel]
    contacts: list[Contact]
    joule: list[tuple[int, float, float, float]]
    openings: list[sh.Geometry]
    bc: ThermalBoundarySpec
    fab: FabProcessCalibration
    study: str
    bores: dict[int, sh.Geometry]
    exclusions: list[str]

    def barrel_cells(self):
        # B4 DC exports via I²R at the drill centre on each end layer.
        return {
            (k, v.point.x, v.point.y): i for i, v in enumerate(self.vias) for k in range(v.first, v.last + 1)
        }

    @property
    def ambient(self):
        return self.bc.ambient_temp_mk / 1000

    @property
    def power(self):
        return math.fsum([c.watts for c in self.contacts] + [j[-1] for j in self.joule])

    @property
    def length(self):
        x, y, X, Y = self.outline.bounds
        return max(X - x, Y - y) * 0.001

    def emissivity(self, side, x, y):
        copper = sh.intersects_xy(self.layers[-side].metal, x, y)
        bare = getattr(self.bc, "bare_copper_" + SIDES[side]) | sh.intersects_xy(self.openings[side], x, y)
        return (
            np.where(
                copper,
                np.where(bare, self.fab.bare_copper_emissivity_ppm, self.fab.soldermask_emissivity_ppm),
                self.fab.fr4_emissivity_ppm,
            )
            * 1e-6
        )


def _domain(board, canonical, device_power_map_w=None, spatial_joule_heat_map=None, crop_box=None):
    _require(board.board_id == canonical.board_id, "Board identity mismatch")
    fab = board.fab_process_calibration or FabProcessCalibration()
    bc = board.thermal_boundary or ThermalBoundarySpec(ambient_temp_mk=board.stackup.ambient_temp_mk)
    exact = canonical.exact_fab_view
    dc = canonical.solver_views.dc_view
    o = exact.outline
    outline = sh.Polygon(list(map(_xy, o.outer_ring)), [list(map(_xy, h)) for h in o.cutouts])
    for slot in o.milled_slots:
        outline = outline.difference(sh.Polygon(list(map(_xy, slot.polygon))))
    drills = {v.drill_id: v for v in dc.via_barrels}
    drills.update({v.drill_id: v for v in board.drills})
    for _, v in sorted(drills.items()):
        if getattr(v, "kind", None) in ("npth", "slot_npth"):
            hole = (
                sh.Polygon(list(map(_xy, v.slot_outline)))
                if v.slot_outline
                else sh.Point(_xy(v.center)).buffer(v.drill_diameter_nm / (2 * MM), quad_segs=12)
            )
            outline = outline.difference(hole)
    full_outline = outline
    included = set()
    exclusions = []
    if crop_box:
        b = crop_box
        included = set(b.included_component_ids)
        _require(included.issubset({c.component_id for c in board.components}), "Unknown included component")
        _require(b.min_x_nm < b.max_x_nm and b.min_y_nm < b.max_y_nm, "Invalid crop")
        outline = outline.intersection(
            sh.box(b.min_x_nm / MM, b.min_y_nm / MM, b.max_x_nm / MM, b.max_y_nm / MM)
        )
    _require(outline.is_valid and outline.area > 0, "Empty or invalid thermal domain")
    # Use B2's continuous copper before drilling. Bores, end caps and
    # plating are accounted separately. This preserves intentional antipads.
    sheets = exact.pre_drill_copper or exact.post_drill_copper or dc.copper_sheets
    copper_ids = {s.layer_id for s in board.stackup.layers if s.kind == "copper"}
    layers = []
    index = {}
    end = 0
    for spec in sorted(board.stackup.layers, key=lambda s: (s.z_bottom_nm, s.layer_id)):
        _require(spec.z_bottom_nm >= end, "Overlapping stack layers")
        if spec.z_bottom_nm > end:
            layers.append(Layer(None, (spec.z_bottom_nm - end) / MM, sh.Polygon()))
        end = spec.z_bottom_nm + spec.thickness_nm
        index[spec.layer_id] = len(layers)
        depth = spec.thickness_nm / MM
        metal = sh.Polygon()
        if spec.kind == "copper":
            depth *= fab.copper_thickness_scale_ppm / 1e6
            metal = sh.union_all(
                [_poly(p) for r in sheets if r.layer_id == spec.layer_id for p in r.polygons]
            ).intersection(outline)
        conductor = spec.kind == "copper"
        layers.append(
            Layer(
                spec.layer_id,
                depth,
                metal,
                conductor,
                spec.k_xy_mw_per_mk / 1000 if spec.k_xy_mw_per_mk else CU if conductor else XY,
                spec.k_z_mw_per_mk / 1000 if spec.k_z_mw_per_mk else CU if conductor else Z,
                spec.volumetric_heat_capacity_j_per_m3k or (3.45e6 if conductor else 1.8e6),
            )
        )
    _require(all(s.layer_id in index for s in sheets), "Unknown copper layer")
    filled = {v.via_template_id: v.is_filled for v in board.via_templates}
    vias = []
    for _, v in sorted(drills.items()):
        pt = sh.Point(_xy(v.center))
        r = v.drill_diameter_nm / (2 * MM)
        if not outline.intersects(pt.buffer(r)):
            continue
        kind = getattr(v, "kind", "via")
        if kind in ("npth", "slot_npth"):
            continue
        _require(kind != "slot_pth", "Plated slot barrel is not cylindrical")
        _require(outline.covers(pt.buffer(r)), f"Clipped barrel {v.drill_id}")
        plating = fab.via_plating_thickness_nm or v.plating_thickness_nm or board.stackup.plating_thickness_nm
        inner = 0 if filled.get(getattr(v, "via_template_id", None)) else r - plating / MM
        _require(inner >= 0, "Via plating exceeds radius")
        first, last = sorted([index[v.start_layer_id], index[v.end_layer_id]])
        vias.append(Barrel(pt, r, inner, first, last))

    # Remove physical bores from the contact area even for pre-drill sheets.
    # A filled via restores the copper disc in post-drill geometry.
    bores = {}
    for k, layer in enumerate(layers):
        relevant = [v for v in vias if v.first <= k <= v.last]
        if relevant:
            if layer.lid in copper_ids:
                # Match B2's 48-gon at integer nm even for post-drill-only inputs.
                walls = sh.union_all(
                    [sh.set_precision(v.point.buffer(v.outer, quad_segs=12), 1e-6) for v in relevant]
                )
                layer.metal = sh.union(layer.metal, walls, grid_size=1e-6).intersection(outline)
            holes = sh.union_all([v.point.buffer(v.inner, quad_segs=12) for v in relevant if v.inner])
            sh.prepare(holes)
            bores[k] = holes
    resolved = {(p.component_id, p.pad_id): _poly(p.polygon) for p in canonical.topology.resolved_terminals}
    overrides = dict(device_power_map_w or {})
    contacts = []
    openings = [[], []]
    contract = board.contract.thermal
    for c in sorted(board.components, key=lambda c: c.component_id):
        cid = c.component_id
        values = [overrides.pop(k) for k in (cid, f"comp:{cid}", c.refdes) if k in overrides]
        _require(len(values) <= 1, f"Duplicate power for {c.refdes}")
        power = float(values[0]) if values else c.dissipation_uw * 1e-6
        _require(math.isfinite(power) and power >= 0, "Invalid component power")
        required = cid in included or power > 0 or (contract and cid in contract.monitored_component_ids)
        side = SIDES.index(c.side)
        face = layers[-side]
        group = resolve_pad_group(board, c)
        patches = []
        outside = 0
        for p in sorted(c.pads, key=lambda p: p.pad_id):
            if p not in group and not c.has_soldermask_opening:
                continue
            shape = resolved.get((cid, p.pad_id))
            if shape is None:
                shape = _pad(p)
            if c.has_soldermask_opening:
                for s in range(2):
                    if layers[-s].lid in p.layer_ids:
                        openings[s].append(shape)
            if p not in group:
                continue
            if crop_box and not outline.intersects(shape):
                outside += 1
                continue
            if required:
                _require(outline.covers(shape), f"Clipped heat source or monitor {c.refdes}:{p.pad_id}")
            patch = shape.intersection(face.metal)
            k = (len(layers) - 1) * side
            if k in bores:
                patch = patch.difference(bores[k])
            if face.lid not in p.layer_ids or not patch.area:
                _require(not required, f"Unattached pad {c.refdes}:{p.pad_id}")
                continue
            patches.append(patch)
        if outside and required:
            _require(outside == len(group) and cid not in included, f"Clipped pad group {c.refdes}")
        if (outside and outside == len(group)) or (included and cid not in included):
            exclusions.append(f"ROI excluded {c.refdes} ({power:.12g} W)")
            continue
        area = math.fsum(p.area for p in patches)
        _require(not required or area > 0, f"No thermal pads for {c.refdes}")
        for p in patches:
            contacts.append(Contact(cid, c.refdes, side, p, power * p.area / area))
    _require(not overrides, f"Unknown power map keys {list(overrides)}")
    joule = []
    drill_centres = {
        _xy(v.center) for v in drills.values() if getattr(v, "kind", "via") not in ("npth", "slot_npth")
    }
    excluded_heat = []
    for j in spatial_joule_heat_map or ():
        _require(j.layer_id in index, "Unknown Joule layer")
        _require(math.isfinite(j.power_w) and j.power_w >= 0, "Invalid Joule power")
        if not j.power_w:
            continue
        x, y = j.x_nm / MM, j.y_nm / MM
        kept = j.power_w
        if crop_box:
            if _is_sheet_bin(x, y) and (x, y) not in drill_centres:
                # Scale before _sheet_weights normalizes the remaining footprint.
                # A board edge or cutout already limited the original bin area.
                box = sh.box(x - 0.5, y - 0.5, x + 0.5, y + 0.5)
                clip_area = box.intersection(outline).area
                if clip_area:
                    full_area = box.intersection(full_outline).area
                    kept *= min(1.0, clip_area / full_area)
                else:
                    kept = 0.0
            elif not outline.covers(sh.Point(x, y)):
                kept = 0.0
            if kept < j.power_w:
                excluded_heat.append(j.power_w - kept)
        if kept:
            joule.append((index[j.layer_id], x, y, kept))
    if excluded_heat:
        exclusions.append(
            f"ROI excluded {math.fsum(excluded_heat):.12g} W from {len(excluded_heat)} Joule cells"
        )
    return Domain(
        outline,
        layers,
        vias,
        contacts,
        sorted(joule),
        [sh.union_all(o) for o in openings],
        bc,
        fab,
        contract.study_id if contract else "board_thermal",
        bores,
        exclusions,
    )


def _axis(lo, hi, regions, features, fine):
    # Merge projected hot intervals before subdividing. Preserve contact edges.
    # Snap derived polygon boundaries back to the nm lattice.
    edges = sorted(
        {
            lo,
            hi,
            *[round(v, 6) for v in features if lo < v < hi],
            *[round(v, 6) for pair in regions for v in pair if lo < v < hi],
        }
    )
    # Collapse near-coincident projections before tensor expansion.
    merged = [lo]
    for v in edges[1:-1]:
        if v - merged[-1] >= 0.001 and hi - v >= 0.001:
            merged.append(v)
    merged.append(hi)
    result = [lo]
    for a, b in zip(merged, merged[1:]):
        hot = any(left < (a + b) / 2 < right for left, right in regions)
        small, large = (0.25, 0.5) if hot else (1.5, 2.5)
        minimum = math.ceil((b - a) / large)
        subdivisions = max(minimum, math.floor((b - a) / small)) if fine else minimum
        result.extend(np.linspace(a, b, subdivisions + 1)[1:])
    return np.array(result)


def _grid(d, fine):
    hot = [c.shape.envelope.buffer(1, join_style="mitre") for c in d.contacts if c.watts]
    hot.extend(sh.box(x - 1, y - 1, x + 1, y + 1) for _, x, y, _ in d.joule)
    territory = sh.union_all(hot)
    features = [c.shape.bounds for c in d.contacts if c.watts]
    for v in d.vias:
        if territory.covers(v.point):
            features.append(v.point.buffer(v.outer).bounds)
            features.append(v.point.bounds)
    # Keep long axial copper edges on cell boundaries even for sub-grid gaps.
    for layer in d.layers:
        for part in sh.get_parts(layer.metal):
            if part.geom_type == "Polygon":
                for ring in (part.exterior, *part.interiors):
                    xy = sh.get_coordinates(ring)
                    for (x, y), (u, v) in zip(xy, xy[1:]):
                        if (x == u or y == v) and max(abs(u - x), abs(v - y)) >= 1:
                            features.append((x, y, u, v))
    axes = []
    for i in (0, 1):
        lo, hi = d.outline.bounds[i::2]
        intervals = [h.bounds[i::2] for h in sh.get_parts(territory)]
        axes.append(_axis(lo, hi, intervals, [p[j] for p in features for j in (i, i + 2)], fine))
    x, y = axes
    n = (len(x) - 1) * (len(y) - 1) * len(d.layers)
    if n > 4_000_000:
        raise CandidateViolation(CandidateViolationCode.CV_COMPLEXITY, f"Thermal grid {n} cells")
    return x, y, territory


def _face_g(ka, kb, da, db, area):
    """Two half-cell resistors. Equal widths give 2*ka*kb/(ka+kb)."""
    return area * 2 / (da / ka + db / kb)


@dataclass
class Network:
    matrix: sparse.csc_matrix
    capacity: np.ndarray
    volume: np.ndarray
    source: np.ndarray
    surface: np.ndarray
    face_area: np.ndarray
    resistance: np.ndarray
    eps: np.ndarray
    area: np.ndarray
    weights: list
    fine: int
    xy: np.ndarray
    copper_area: np.ndarray


def _is_sheet_bin(x, y):
    return all(round(v * MM) % MM == MM / 2 for v in (x, y))


def _sheet_weights(d, tree, z, x, y, solid):
    """Exact point injection for user points, area projection for DC sheet bins.

    A DC bin centre can fall inside a bore, slot or outside the board edge.
    Clip its 1 mm square to solid copper first, then to the substrate only
    when the entire footprint misses copper. Never move heat across layers.
    """
    point = sh.Point(x, y)
    bore = d.bores.get(z, sh.Polygon())
    if not _is_sheet_bin(x, y) and not bore.covers(point):
        hits = tree.query(point, predicate="intersects")
        hits = hits[solid[hits]]
        if len(hits):
            return np.array([min(hits)]), np.ones(1)
    box = sh.box(x - 0.5, y - 0.5, x + 0.5, y + 0.5)
    idx = np.sort(tree.query(box))
    idx = idx[solid[idx]]
    pieces = sh.intersection(tree.geometries[idx], box)
    if bore.intersects(box):
        pieces = sh.difference(pieces, bore)
    metal = d.layers[z].metal
    areas = sh.area(pieces if metal.covers(box) else sh.intersection(pieces, metal))
    if not np.any(areas > 0):
        areas = sh.area(pieces)
    pos = areas > 0
    _require(pos.any(), f"Joule bin has no solid material on layer {d.layers[z].lid} at {x}, {y}")
    return idx[pos], areas[pos] / areas[pos].sum()


def _coverage(metal, cells, area):
    """Integrate only partial cells. Thin traces may miss every cell centre."""
    full = sh.covers(metal, cells)
    partial = ~full & sh.intersects(metal, cells)
    f = full.astype(float)
    f[partial] = sh.area(sh.intersection(metal, cells[partial])) * 1e-6 / area[partial]
    return np.clip(f, 0, 1)


def _network(d, fine=True):
    x, y, territory = _grid(d, fine)
    boxes = sh.box(x[:-1], y[:-1, None], x[1:], y[1:, None])
    rectangular = d.outline.equals(d.outline.envelope)
    if rectangular:
        active = np.ones(boxes.shape, dtype=bool)
    else:
        boxes = sh.intersection(boxes, d.outline)
        active = sh.area(boxes) > 1e-14
    iy, ix = np.nonzero(active)
    n = len(ix)
    ids = np.full(active.shape, -1)
    ids[active] = np.arange(n)
    cells = boxes[active]
    tree = sh.STRtree(cells)
    area = sh.area(cells) * 1e-6
    X, Y = (x[ix] + x[ix + 1]) / 2, (y[iy] + y[iy + 1]) / 2
    widths = [np.diff(x)[ix] * 0.001, np.diff(y)[iy] * 0.001]
    if not rectangular:
        off = ~sh.intersects_xy(d.outline, X, Y)
        X[off], Y[off] = sh.get_coordinates(sh.point_on_surface(cells[off])).T
    sh.prepare(d.outline)
    for layer in d.layers:
        sh.prepare(layer.metal)
    count = len(d.layers)
    source = np.zeros((count, n))
    surface = np.zeros((2, n))
    weights = []

    def overlap(shape, mask=None):
        idx = np.sort(tree.query(shape))
        if mask is not None:
            idx = idx[mask[idx]]
        a = sh.area(sh.intersection(cells[idx], shape))
        _require(a.sum() > 0, "Unresolved thermal contact")
        return idx, a / a.sum()

    barrel_cells = d.barrel_cells()
    barrel_power = {}
    sheet_power = []
    for z, u, v, p in d.joule:
        via = barrel_cells.get((z, u, v))
        if via is not None:
            key = (via, z)
            barrel_power[key] = barrel_power.get(key, 0.0) + p
            continue
        sheet_power.append((z, u, v, p))

    dz = np.array([s.depth * 0.001 for s in d.layers])[:, None]
    fraction = np.array([_coverage(s.metal, cells, area) for s in d.layers])
    background = np.array([s.material(False) for s in d.layers]).T[:, :, None]
    conductor = np.array([s.material(True) for s in d.layers]).T[:, :, None]
    kxy, kz, capacity = background + (conductor - background) * fraction
    barrel = np.zeros_like(kz)
    removed = np.zeros_like(kz)
    bridges = np.zeros((count - 1, n))
    for number, v in enumerate(d.vias):
        disc = v.point.buffer(v.outer, quad_segs=24)
        ring = disc.difference(v.point.buffer(v.inner, quad_segs=24)) if v.inner else disc
        idx, w = overlap(ring)
        whole, frac = overlap(disc)
        a = w * v.area * 1e-6
        full = frac * math.pi * v.outer**2 * 1e-6
        for z in range(v.first, v.last + 1):
            source[z, idx] += barrel_power.get((number, z), 0.0) * w
        span = slice(v.first, v.last + 1)
        barrel[span, idx] += a
        removed[span, whole] += full
        # Explicit wall segments in refined cells. Distant walls accumulate
        # in parallel on the same coarse face, preserving total wall area.
        for z in range(v.first, v.last):
            bridges[z, idx] += CU * a / ((dz[z, 0] + dz[z + 1, 0]) / 2)
    remain = np.maximum(0, area - removed)
    # Entirely empty bore cells have no face or mass. Keep their tensor
    # indices as algebraic placeholders, decoupled from the thermal graph.
    void = (remain + barrel) == 0
    solid = ~void
    # Contact and barrel polygons use different facet counts. Normalize
    # both heat injection and temperature sampling over solid cells only.
    for c in d.contacts:
        idx, w = overlap(c.shape, solid[-c.side])
        weights.append((idx, w))
        surface[c.side, idx] += c.watts * w
    for z, u, v, p in sheet_power:
        idx, w = _sheet_weights(d, tree, z, u, v, solid[z])
        source[z, idx] += p * w
    _require(not np.any(source[void]), "Joule heat in empty bore")
    volume = (remain + barrel) * dz
    capacity = (capacity * remain + 3.45e6 * barrel) * dz
    resistance = dz * (remain + barrel) / (2 * (kz * remain + CU * barrel).clip(min=1e-30))
    # Material-free bore cells are removed from the through-plane paths.
    links = []
    for axis, (left, right) in enumerate(((ids[:, :-1], ids[:, 1:]), (ids[:-1], ids[1:]))):
        keep = (left >= 0) & (right >= 0)
        a, b = left[keep], right[keep]
        width = widths[axis]
        face = widths[1 - axis][a]
        segments = sh.linestrings(np.stack([np.c_[X[a], Y[a]], np.c_[X[b], Y[b]]], axis=1))
        valid = sh.covers(d.outline, segments)
        for z, layer in enumerate(d.layers):
            ka, kb = kxy[z, a], kxy[z, b]
            g = _face_g(ka, kb, width[a], width[b], face * dz[z, 0])
            # A partial copper cell only contributes along faces the trace
            # actually crosses. Limit the parallel area by the metal aperture.
            partial = (
                (fraction[z, a] > 0) & (fraction[z, b] > 0) & ((fraction[z, a] < 1) | (fraction[z, b] < 1))
            )
            if partial.any():
                i, j = ix[a[partial]], iy[a[partial]]
                if axis == 0:
                    start, stop = np.c_[x[i + 1], y[j]], np.c_[x[i + 1], y[j + 1]]
                else:
                    start, stop = np.c_[x[i], y[j + 1]], np.c_[x[i + 1], y[j + 1]]
                edges = sh.linestrings(np.stack([start, stop], axis=1))
                length = sh.length(sh.intersection(layer.metal, edges)) * 0.001
                aperture = XY + (layer.kxy - XY) * length / face[partial]
                limit = _face_g(
                    aperture, aperture, width[a[partial]], width[b[partial]], face[partial] * dz[z, 0]
                )
                g[partial] = np.minimum(g[partial], limit)
                # Explicitly break copper-centre paths crossing a slit.
                i, j = a[partial], b[partial]
                cut = partial.copy()
                cut[partial] = (
                    sh.intersects_xy(layer.metal, X[i], Y[i])
                    & sh.intersects_xy(layer.metal, X[j], Y[j])
                    & ~sh.covers(layer.metal, segments[partial])
                )
                g[cut] = _face_g(XY, XY, width[a[cut]], width[b[cut]], face[cut] * dz[z, 0])
            connected = valid & ~void[z, a] & ~void[z, b]
            links.append((a[connected] + z * n, b[connected] + z * n, g[connected]))
    for z in range(count - 1):
        # The blind end cap displaces area even where there is no next wall.
        available = np.maximum(0, area - np.maximum(removed[z], removed[z + 1]))
        g = _face_g(kz[z], kz[z + 1], dz[z], dz[z + 1], available) + bridges[z]
        keep = solid[z] & solid[z + 1] & (g > 0)
        a = np.flatnonzero(keep) + z * n
        links.append((a, a + n, g[keep]))
    a, b, g = [np.concatenate(items) for items in zip(*links)]
    matrix = sparse.coo_matrix(
        (np.r_[g, g, -g, -g], (np.r_[a, b, a, b], np.r_[a, b, b, a])), shape=(n * count, n * count)
    ).tocsc()
    if void.any():
        capacity[void] = 1.0
        matrix.setdiag(matrix.diagonal() + void.ravel())
    eps = np.array([d.emissivity(i, X, Y) for i in range(2)])
    return Network(
        matrix,
        capacity.ravel(),
        volume.ravel(),
        source.ravel(),
        surface,
        (remain + barrel)[[0, -1]],
        resistance[[0, -1]],
        eps,
        area,
        weights,
        int(sh.intersects_xy(territory, X, Y).sum()),
        np.c_[X, Y] * MM,
        fraction * remain + barrel,
    )


def _law(d, side):
    """Return sink temperature, constant h (None for Dirichlet), radiation flag."""
    mode = getattr(d.bc, SIDES[side] + "_convection_mode")
    h = getattr(d.bc, SIDES[side] + "_h_mw_per_m2k")
    if mode == "cold_plate":
        _require(d.bc.cold_plate_temp_mk is not None, "Missing cold plate temperature")
        return d.bc.cold_plate_temp_mk / 1000, None if h is None else h / 1000, False
    if mode == "fixed_h":
        _require(h is not None, "Missing fixed h")
        h = h / 1000
    elif mode == "forced_flat_plate":
        _require(d.bc.air_velocity_mm_per_s > 0, "Forced convection requires air velocity")
        h = "forced"
    else:
        h = "natural"
    return d.ambient, h, d.bc.radiation_enabled


def _air_properties(film_k):
    """Dry air at 1 atm. Ideal-gas density and Sutherland transport fits."""
    _require(np.all(film_k > 0), "Invalid film temperature")
    ratio = (film_k / 300.0) ** 1.5
    density = 101325 / (287.05 * film_k)
    nu = 1.846e-5 * ratio * 410.4 / (film_k + 110.4) / density
    k_air = 0.0263 * ratio * 494 / (film_k + 194)
    alpha = k_air / (density * 1007)
    return nu, alpha, k_air, nu / alpha


def _film_h(d, side, delta):
    film = d.ambient + delta / 2
    nu, alpha, k_air, pr = _air_properties(film)
    if getattr(d.bc, SIDES[side] + "_convection_mode") == "forced_flat_plate":
        re = d.bc.air_velocity_mm_per_s * 0.001 * d.length / nu
        nusselt = np.where(re <= 5e5, 0.664 * np.sqrt(re), 0.037 * re**0.8 - 871) * pr ** (1 / 3)
        return k_air * nusselt / d.length
    vertical = d.bc.board_orientation == "vertical"
    length = d.length if vertical else 0.001 * d.outline.area / d.outline.length
    ra = 9.80665 * length**3 * np.abs(delta) / (film * nu * alpha)
    scale = k_air / length
    if vertical:
        f = 0.387 * ra ** (1 / 6) / (1 + (0.492 / pr) ** (9 / 16)) ** (8 / 27)
        return scale * (0.825 + f) ** 2
    up = delta >= 0 if side else delta < 0
    return scale * np.where(up, np.maximum(0.54 * ra**0.25, 0.15 * ra ** (1 / 3)), 0.27 * ra**0.25)


def _natural(d, side, delta):
    """Use a centred derivative to include film-property changes in the Newton tangent."""
    h = _film_h(d, side, delta)
    step = 1e-5 * np.maximum(1, np.abs(delta))
    slope = (_film_h(d, side, delta + step) - _film_h(d, side, delta - step)) / (2 * step)
    return h, h + delta * slope


def healing_halo_nm(d):
    """Parallel in-plane conductance per square divided by both exterior film coefficients."""
    sheet = 0.0
    for layer in d.layers:
        f = layer.metal.area / d.outline.area
        sheet += (layer.material(False)[0] * (1 - f) + layer.material(True)[0] * f) * layer.depth * 1e-3
    sinks = 0.0
    for side in range(2):
        _, h, rad = _law(d, side)
        if h is None:
            sinks = math.inf
            break
        # Before solving, estimate natural/forced films at a 10 K rise.
        sinks += _film_h(d, side, 10.0) if isinstance(h, str) else h
        if rad:
            sinks += 4 * SIGMA * d.ambient**3 * d.fab.soldermask_emissivity_ppm * 1e-6
    length = math.sqrt(sheet / sinks) if sinks else d.length
    return math.ceil(min(d.length, max(0.01, length)) * 1e9)


def _flux(d, side, theta, eps, law):
    sink, h, rad = law
    delta = theta + (d.ambient - sink)
    if isinstance(h, str):
        h, tangent = _natural(d, side, delta)
    else:
        tangent = h
    q = h * delta
    if rad:
        t = d.ambient + theta
        q += eps * SIGMA * theta * (t + d.ambient) * (t * t + d.ambient**2)
        tangent = tangent + 4 * eps * SIGMA * t**3
    return q, tangent


def _boundary(d, m, u, reference=0.0):
    """Outward W, diagonal tangent, surface rises, total boundary heat."""
    losses = np.zeros_like(u)
    diag = np.zeros_like(u)
    faces = []
    totals = []
    throughput = 0.0
    n = len(m.area)
    for s, sl in enumerate((slice(0, n), slice(-n, None))):
        law = _law(d, s)
        area = m.face_area[s]
        r = np.where(area > 0, m.resistance[s], 1.0)
        incoming = np.divide(m.surface[s], area, out=np.zeros_like(area), where=area > 0)
        if law[1] is None:
            theta = np.full(n, law[0] - d.ambient)
            q = (u[sl] - (theta - reference)) / r + incoming
            jac = 1 / r
        else:
            theta = u[sl] + reference
            for _ in range(30):
                q, t = _flux(d, s, theta, m.eps[s], law)
                step = (theta - (u[sl] + reference) + r * (q - incoming)) / (1 + r * t)
                if np.max(abs(step)) < 1e-11:
                    break
                theta -= step
            else:
                _require(False, "Surface Newton iteration failed")
            jac = t / (1 + r * t)
        losses[sl] += q * area - m.surface[s]
        diag[sl] += jac * area
        faces.append(theta)
        flux = q * area
        totals.append(np.sum(flux))
        throughput += np.sum(abs(flux))
    return losses, diag, np.array(faces), math.fsum(totals), throughput


def _balance(pin, pout, throughput=0.0):
    if pin == 0 and throughput == 0 and abs(pout) <= 1e-15:
        return 0.0
    residual = abs(pin - pout) / max(pin, throughput, 1e-12)
    _require(residual <= _BALANCE_TOL, f"Thermal energy imbalance {pin=} {pout=} {residual=}")
    return residual


def _factor(a):
    return splu(a.tocsc(), permc_spec="MMD_AT_PLUS_A")


def _jacobi_cg(matrix, rhs):
    diagonal = matrix.diagonal()
    _require(np.all(diagonal > 0), "Unanchored thermal cell")
    step, info = cg(matrix, rhs, M=sparse.diags(1 / diagonal), rtol=1e-11, atol=0.0, maxiter=10000)
    _require(info == 0, f"Jacobi-CG did not converge ({info})")
    return step


def _steady(d, m):
    u = np.zeros_like(m.source)
    power = d.power
    # Reference the stiff Dirichlet contact to avoid subtracting two
    # nearly equal temperatures when measuring its reaction flux.
    reference = next((sink - d.ambient for sink, h, _ in (_law(d, s) for s in range(2)) if h is None), 0.0)
    if not reference and power and any(_law(d, s)[1] == "natural" for s in range(2)):
        u.fill(1.0)
    previous = lu = None
    for _ in range(60):
        losses, diag, faces, pout, throughput = _boundary(d, m, u, reference)
        residual = m.matrix @ u + losses - m.source
        if np.max(abs(residual)) <= 1e-10 * max(1, power) and abs(pout - power) <= 1e-7 * max(
            1e-12, power, throughput
        ):
            return u + reference, faces, pout, throughput
        _require(np.any(diag > 0), "No thermal sink")
        if len(u) > 150_000:
            step = _jacobi_cg(m.matrix + sparse.diags(diag), residual)
        else:
            if not np.array_equal(diag, previous):
                try:
                    lu = _factor(m.matrix + sparse.diags(diag))
                except RuntimeError as exc:
                    raise AssumptionViolation(HypothesisId.H11, "Singular thermal system") from exc
                previous = diag
            step = lu.solve(residual)
        scale = 1.0
        while np.min(d.ambient + reference + u - scale * step) <= 0 and scale > 1e-9:
            scale *= 0.5
        u -= scale * step
        _require(np.isfinite(u).all() and np.min(d.ambient + reference + u) > 0, "Nonphysical Newton step")
    _balance(d.power, pout, throughput)
    _require(False, "Thermal Newton iteration failed")


class _ThermalBDF(BDF):
    """Keep SciPy's adaptive steps and LU reuse, change its sparse ordering."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)

        def factor(a):
            self.nlu += 1
            return _factor(a)

        self.lu = factor


def _transient(d, m):
    _require(np.all(m.capacity > 0), "Unresolved thermal mass")
    scale = sparse.diags(-1 / m.capacity)

    def rhs(_, u):
        return (m.source - m.matrix @ u - _boundary(d, m, u)[0]) / m.capacity

    def jac(_, u):
        return (scale @ (m.matrix + sparse.diags(_boundary(d, m, u)[1]))).tocsc()

    duration = d.bc.transient_duration_ms * 0.001
    result = solve_ivp(
        rhs,
        (0, duration),
        np.zeros_like(m.source),
        method=_ThermalBDF,
        jac=jac,
        rtol=1e-7,
        atol=1e-10,
        first_step=min(1e-6, duration),
    )
    _require(result.success, f"BDF failed: {result.message}")
    return d.ambient + max(
        result.y[m.volume > 0].max(), max(_boundary(d, m, u)[2][m.face_area > 0].max() for u in result.y.T)
    )


def _temperature_cells(lid, xy_nm, temps, weights):
    """Volume-weighted copper samples in 0.5 mm bins, located at copper centroids."""
    keep = weights > 0
    if not np.any(keep):
        return []
    xy, t, w = xy_nm[keep], temps[keep], weights[keep]
    bins, ids = np.unique(np.floor(xy / 500000), axis=0, return_inverse=True)
    ids = ids.ravel()
    total = np.bincount(ids, weights=w)

    def average(values):
        return np.bincount(ids, weights=w * values) / total

    coords = np.rint(np.c_[average(xy[:, 0]), average(xy[:, 1])])
    coords = np.clip(coords, bins * 500000, (bins + 1) * 500000 - 1)
    return [
        SpatialTempCell(layer_id=lid, x_nm=int(x), y_nm=int(y), temp_k=float(temp))
        for (x, y), temp in zip(coords, average(t), strict=True)
    ]


def _result(d, mode, crop, backend, peak, mean, pout, pads, numerical, notes, throughput=0.0, **extra):
    temperatures = {}
    theta = {}
    groups = {}
    for contact, temp in zip(d.contacts, pads, strict=True):
        groups.setdefault(contact.cid, []).append((contact, temp))
    for cid, group in groups.items():
        power = math.fsum(c.watts for c, _ in group)
        temp = math.fsum(c.shape.area * t for c, t in group) / math.fsum(c.shape.area for c, _ in group)
        for key in (f"comp:{cid}", group[0][0].ref):
            _require(key not in temperatures, "Ambiguous component alias")
            temperatures[key] = temp
            if power > 0:
                theta[key] = (temp - d.ambient) / power
    # Same uncalibrated fractional priors as B4 DC, applied to rise, not kelvin absolute.
    rise = max(abs(peak - d.ambient), abs(mean - d.ambient))
    parts = numerical, 0.03 * rise, 0.02 * rise, 0.02 * rise
    pin = d.power
    residual = _balance(pin, pout, throughput)
    if pin == 0 and residual == 0:
        pout = 0.0
    _require(
        pout >= -_BALANCE_TOL * max(pin, throughput, 1e-12),
        "Negative net dissipated power beyond cancellation tolerance",
    )
    return ThermalFieldExtraction(
        study_id=d.study,
        observable_key="thermal:" + d.study,
        verdict=Verdict.VERIFIED,
        fidelity_mode=mode,
        solver_backend=backend,
        ambient_temp_k=d.ambient,
        max_board_temp_k=peak,
        mean_board_temp_k=mean,
        total_input_power_w=pin,
        total_dissipated_power_w=max(0.0, pout),
        energy_balance_residual=residual,
        pad_temperatures_k=temperatures,
        r_theta_board_k_per_w=theta,
        crop_box=crop,
        temp_error_bounds=ErrorDecomposition(
            e_numerical=parts[0],
            e_model=parts[1],
            e_dimensional=parts[2],
            e_input=parts[3],
            e_total=math.hypot(*parts),
            unit="K",
        ),
        notes=notes
        + d.exclusions
        + [
            "Model/dimensional/input RSS terms are uncalibrated 3%/2%/2% rise priors.",
            "Insulated edges. Pad heat and temperatures weighted by copper contact area.",
        ],
        **extra,
    )


def extract_thermal_2d(
    board,
    canonical,
    *,
    fidelity_mode=FidelityMode.TWO_D_ONLY,
    device_power_map_w=None,
    spatial_joule_heat_map=None,
    crop_box=None,
) -> ThermalFieldExtraction:
    _require(fidelity_mode == FidelityMode.TWO_D_ONLY, "2D solver requires 2d_only")
    d = _domain(board, canonical, device_power_map_w, spatial_joule_heat_map, crop_box)

    def solve(m):
        u, faces, out, throughput = _steady(d, m)
        _balance(d.power, out, throughput)
        pads = [
            d.ambient + np.sum(faces[c.side, idx] * w)
            for c, (idx, w) in zip(d.contacts, m.weights, strict=True)
        ]
        solid = m.volume > 0
        peak = max(u[solid].max(), faces[m.face_area > 0].max())
        mean = np.average(u[solid], weights=m.volume[solid])
        return d.ambient + peak, d.ambient + mean, out, pads, throughput, u

    coarse = solve(_network(d, False))
    m = _network(d)
    peak, mean, out, pads, throughput, u = solve(m)
    temps = d.ambient + u.reshape(len(d.layers), -1)
    spatial = [
        cell
        for i, layer in enumerate(d.layers)
        if layer.copper
        for cell in _temperature_cells(layer.lid, m.xy, temps[i], m.copper_area[i])
    ]
    error = max(
        [abs(peak - coarse[0]), abs(mean - coarse[1])] + [abs(a - b) for a, b in zip(pads, coarse[3])]
    )
    transient = _transient(d, m) if d.bc.transient_duration_ms else None
    return _result(
        d,
        fidelity_mode,
        crop_box,
        "thermal_2d_territories",
        peak,
        mean,
        out,
        pads,
        error,
        [
            "Numerical term: maximum coarse/fine temperature difference.",
            f"{len(d.vias)} barrels, {len(d.joule)} Joule cells, {len(pads)} pad contacts.",
        ],
        throughput=throughput,
        spatial_temp_map_k=spatial,
        territory_fine_cells=m.fine,
        coarse_cells=len(m.area) - m.fine,
        transient_peak_temp_k=transient,
    )
