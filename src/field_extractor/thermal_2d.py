"""Cell-centred PCB finite volumes. Geometry in mm, solver quantities in SI.

Each stack layer has its own temperature field. Exterior half cells are
eliminated locally, including the surface sources and nonlinear boundary law.
ROI cuts are adiabatic. Physical edges exchange heat with their surroundings.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import math

import numpy as np
from scipy import sparse
from scipy.integrate import BDF, solve_ivp
from scipy.sparse.linalg import LinearOperator, cg, splu
import shapely as sh
from shapely.affinity import scale

from common_primitives.pads import pad_shapely_nm, resolve_thermal_pads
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
_MAX_GRID_CELLS = 4_000_000


def _require(condition, message):
    if not condition:
        raise AssumptionViolation(HypothesisId.H11, message)


def _xy(p):
    return p.x_nm / MM, p.y_nm / MM


def _poly(p):
    return sh.Polygon(list(map(_xy, p.exterior)), [list(map(_xy, h)) for h in p.holes])


def _pad(p):
    return scale(pad_shapely_nm(p), xfact=1e-6, yfact=1e-6, origin=(0, 0))


def resolve_pad_group(board, comp):
    return resolve_thermal_pads(board, comp, require_explicit_group=True, fallback_to_non_nc=True)


def validate_thermal_inputs(board):
    """Reject unsupported thermal inputs before dispatch or solver discovery."""
    for comp in board.components:
        _require(
            comp.thermal_capacitance_uj_per_k is None,
            f"{comp.refdes}: unsupported thermal_capacitance_uj_per_k",
        )
    if board.thermal_boundary is not None:
        _require(board.thermal_boundary.ambient_max_temp_mk is None, "Unsupported ambient_max_temp_mk")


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
    radius: float | None
    inner: float | None
    first: int
    last: int
    outer_poly: sh.Geometry
    inner_poly: sh.Geometry

    @property
    def outer(self):
        # The separate Elmer mesher still extrudes cylindrical liners only.
        _require(self.radius is not None, "3D cylindrical liner cannot represent a plated slot")
        return self.radius

    @property
    def snapped_centroid(self):
        centre = self.outer_poly.centroid
        return round(centre.x, 6), round(centre.y, 6)

    @property
    def area(self):
        if self.radius is None:
            return self.outer_poly.difference(self.inner_poly).area
        return math.pi * (self.radius**2 - self.inner**2)


@dataclass
class Contact:
    cid: int
    ref: str
    side: int
    shape: sh.Geometry
    watts: float


@dataclass
class Package:
    cid: int
    side: int
    watts: float
    rb: float
    rt: float
    top_area: float
    side_area: float
    height: float
    footprint: sh.Geometry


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
    outer: sh.Geometry
    packages: list[Package]
    pad_anchors: tuple[set, set]

    def barrel_cells(self):
        # B4 DC exports via I²R at the drill centre on each end layer.
        cells = {}
        for i, v in enumerate(self.vias):
            for k in range(v.first, v.last + 1):
                cells[k, v.point.x, v.point.y] = i
                if v.radius is None:
                    # Slot centroids can differ from the declared drill origin.
                    cells.setdefault((k, *v.snapped_centroid), i)
        return cells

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


def _boundaries(metal):
    """GEOS has no boundary for a collection. Preserve its non-point leaves."""
    if isinstance(metal, sh.GeometryCollection):
        for part in metal.geoms:
            yield from _boundaries(part)
    elif not metal.is_empty and isinstance(
        metal, (sh.Polygon, sh.MultiPolygon, sh.LineString, sh.MultiLineString)
    ):
        yield metal.boundary


def _nearby(geometry, bounds):
    """Clip outside the query so artificial edges cannot affect the overlay."""
    if sh.get_num_coordinates(geometry) < 1000:
        return geometry
    x, y, right, top = bounds
    piece = sh.clip_by_rect(geometry, x - 0.001, y - 0.001, right + 0.001, top + 0.001)
    # Fast rectangle clipping can return invalid polygons.
    return piece if piece.is_valid else geometry


def _rounded_land_anchors(pad, metal, anchors):
    """Resolve the corner centres of exposed rounded lands on powered packages."""
    radius = pad.corner_radius_nm
    if radius is None:
        radius = min(pad.width_nm, pad.height_nm) / 4
    bounds = _pad(pad).bounds
    boundary = sh.union_all(list(_boundaries(_nearby(metal, bounds))))
    for axis in (0, 1):
        lo, hi = bounds[axis::2]
        a, b = lo + radius / MM, hi - radius / MM
        if b - a < 1:
            continue
        for edge in bounds[1 - axis :: 2]:
            line = sh.LineString([(a, edge), (b, edge)] if not axis else [(edge, a), (edge, b)])
            if boundary.intersection(line).length >= 1:
                anchors[axis].update((round(a, 6), round(b, 6)))
                break


def _domain(
    board,
    canonical,
    device_power_map_w=None,
    spatial_joule_heat_map=None,
    crop_box=None,
    *,
    package_escape=False,
):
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
            )
            if not metal.is_empty:
                metal = metal.intersection(outline)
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
        kind = getattr(v, "kind", "via")
        if kind in ("npth", "slot_npth"):
            continue
        plating = fab.via_plating_thickness_nm or v.plating_thickness_nm or board.stackup.plating_thickness_nm
        solid = filled.get(getattr(v, "via_template_id", None))
        if kind == "slot_pth":
            _require(len(v.slot_outline) >= 3, f"Missing slot outline {v.drill_id}")
            outer = sh.Polygon(list(map(_xy, v.slot_outline)))
            _require(outer.is_valid and outer.area > 0, f"Invalid slot outline {v.drill_id}")
            if crop_box and not outline.intersects(outer):
                continue
            _require(outline.covers(outer), f"Clipped barrel {v.drill_id}")
            _require(plating > 0, f"Invalid slot plating {v.drill_id}")
            bore = sh.Polygon() if solid else outer.buffer(-plating / MM, join_style="round")
            _require(solid or bore.area > 0, f"Slot plating closes bore {v.drill_id}")
            ring = outer.difference(bore)
            _require(ring.is_valid and ring.area > 0, f"Invalid slot wall {v.drill_id}")
            r = inner = None
        else:
            r = v.drill_diameter_nm / (2 * MM)
            if not outline.intersects(pt.buffer(r)):
                continue
            _require(outline.covers(pt.buffer(r)), f"Clipped barrel {v.drill_id}")
            inner = 0 if solid else r - plating / MM
            _require(inner >= 0, "Via plating exceeds radius")
            # Match B2's 48-gon for contacts, independently of integration resolution.
            outer = pt.buffer(r, quad_segs=12)
            bore = pt.buffer(inner, quad_segs=12)
        first, last = sorted([index[v.start_layer_id], index[v.end_layer_id]])
        vias.append(Barrel(pt, r, inner, first, last, outer, bore))

    # Remove physical bores from the contact area even for pre-drill sheets.
    # A filled via restores the copper disc in post-drill geometry.
    bores = {}
    for k, layer in enumerate(layers):
        relevant = [v for v in vias if v.first <= k <= v.last]
        if relevant:
            if layer.lid in copper_ids:
                # Match B2's 48-gon at integer nm even for post-drill-only inputs.
                walls = sh.union_all([sh.set_precision(v.outer_poly, 1e-6) for v in relevant])
                layer.metal = sh.union(layer.metal, walls, grid_size=1e-6).intersection(outline)
            holes = sh.union_all([v.inner_poly for v in relevant if not v.inner_poly.is_empty])
            sh.prepare(holes)
            bores[k] = holes
    resolved = {(p.component_id, p.pad_id): _poly(p.polygon) for p in canonical.topology.resolved_terminals}
    overrides = dict(device_power_map_w or {})
    packages = []
    legacy_contacts = None
    if not exact.post_drill_copper and not exact.pre_drill_copper:
        legacy_contacts = {
            pid
            for island in canonical.topology.components
            if island.total_area_nm2 > 0
            for pid in island.pad_ids
        }
    courtyard = {
        i for row in board.preflight_audit if row.code == "COURTYARD_FALLBACK" for i in row.affected_ids
    }
    contacts = []
    pad_anchors = (set(), set())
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
        last = len(layers) - 1
        faces = [(side, side * last)]
        if last:
            faces.append((1 - side, (1 - side) * last))
        group = resolve_pad_group(board, c)
        patches = []
        outside = 0
        for p in sorted(c.pads, key=lambda p: p.pad_id):
            pad_faces = [(s, k) for s, k in faces if layers[k].lid in p.layer_ids]
            if power and p.shape == "roundrect" and p.rotation_mdeg % 90000 == 0:
                for _, k in pad_faces:
                    _rounded_land_anchors(p, layers[k].metal, pad_anchors)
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
            # Mixed-dimensional overlays otherwise rebuild the entire sheet
            # for every pad. Keep ordinary polygon contacts at full precision.
            attached = False
            for face_side, k in pad_faces:
                metal = layers[k].metal
                if isinstance(metal, sh.GeometryCollection):
                    metal = _nearby(metal, shape.bounds)
                patch = shape.intersection(metal)
                if k in bores:
                    patch = patch.difference(bores[k])
                if patch.area > 0:
                    patches.append((face_side, patch))
                    attached = True
            _require(attached or not required, f"Unattached pad {c.refdes}:{p.pad_id}")
        if outside and required:
            _require(outside == len(group) and cid not in included, f"Clipped pad group {c.refdes}")
        if (outside and outside == len(group)) or (included and cid not in included):
            exclusions.append(f"ROI excluded {c.refdes} ({power:.12g} W)")
            continue
        area = math.fsum(p.area for _, p in patches)
        _require(not required or area > 0, f"No thermal pads for {c.refdes}")
        if package_escape and power and c.r_theta_jc_top_mk_per_w and c.r_theta_jb_mk_per_w:
            body = sh.Polygon(list(map(_xy, c.body_outline))) if len(c.body_outline) >= 3 else sh.Polygon()
            plate = getattr(bc, SIDES[side] + "_convection_mode") == "cold_plate"
            # EasyEDA currently supplies only layers 48/49 (courtyards).
            trusted = cid not in courtyard and board.source_format != "easyeda"
            if trusted and len(c.body_outline) >= 3 and c.height_nm:
                _require(body.is_valid and body.area, f"{c.refdes}: invalid package body")
            if plate or (trusted and body.area and c.height_nm):
                gb = 1000 / c.r_theta_jb_mk_per_w
                # Same positive post-drill contact condition as B5. B4
                # cannot infer JC_bot from pre-drill sheets or a via wall.
                if resolve_thermal_pads(board, c) and all(
                    p.pad_id in legacy_contacts
                    if legacy_contacts is not None
                    else any(
                        _pad(p).intersection(_poly(poly)).area > 0
                        for _, k in faces
                        if layers[k].lid in p.layer_ids
                        for sheet in exact.post_drill_copper
                        if sheet.net_id == p.net_id and sheet.layer_id == layers[k].lid
                        for poly in sheet.polygons
                    )
                    for p in group
                ):
                    _require(c.r_theta_jc_bot_mk_per_w, f"{c.refdes}: missing JC_bot")
                    gb += 1000 / c.r_theta_jc_bot_mk_per_w
                packages.append(
                    Package(
                        cid,
                        side,
                        power,
                        1 / gb,
                        c.r_theta_jc_top_mk_per_w / 1000,
                        0 if plate else body.area * 1e-6,
                        0 if plate else body.length * c.height_nm * 1e-12,
                        c.height_nm * 1e-9,
                        body if not plate else sh.Polygon(),
                    )
                )
        for face_side, patch in patches:
            contacts.append(Contact(cid, c.refdes, face_side, patch, power * patch.area / area))
    _require(not overrides, f"Unknown power map keys {list(overrides)}")
    joule = []
    drill_centres = {
        _xy(v.center) for v in drills.values() if getattr(v, "kind", "via") not in ("npth", "slot_npth")
    }
    drill_centres.update(v.snapped_centroid for v in vias if v.radius is None)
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
        sh.LineString(list(map(_xy, [*o.outer_ring, o.outer_ring[0]]))).intersection(outline),
        packages,
        pad_anchors,
    )


def _with_projections(merged, projections, spacing):
    lo, hi = merged[0], merged[-1]
    extra = []
    j = 1
    for v in sorted(projections):
        if not lo < v < hi:
            continue
        while merged[j] < v:
            j += 1
        left = max(merged[j - 1], extra[-1] if extra else lo)
        if min(v - left, merged[j] - v) >= spacing - 1e-12:
            extra.append(v)
    return sorted(merged + extra)


def _axis(lo, hi, regions, features, fine, copper=(), dense=False):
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
    # Copper is optional refinement. Never displace an anchor or introduce
    # a sliver next to one. A sparse set of pour boundaries can resolve
    # 10 um gaps without multiplying the grid across a routed board.
    spacing = (0.25 if fine else 0.5) if dense else 0.01
    merged = _with_projections(merged, copper, spacing)
    result = [lo]
    for a, b in zip(merged, merged[1:]):
        hot = any(left < (a + b) / 2 < right for left, right in regions)
        small, large = (0.25, 0.5) if hot else (1.5, 2.5)
        minimum = math.ceil((b - a) / large)
        subdivisions = max(minimum, math.floor((b - a) / small)) if fine else minimum
        result.extend(np.linspace(a, b, subdivisions + 1)[1:])
    return np.array(result)


def _grid(d, fine, notes=None):
    hot = [c.shape.envelope.buffer(1, join_style="mitre") for c in d.contacts if c.watts]
    hot.extend(sh.box(x - 1, y - 1, x + 1, y + 1) for _, x, y, _ in d.joule)
    territory = sh.union_all(hot)
    features = [c.shape.bounds for c in d.contacts if c.watts]
    rims = []
    for v in d.vias:
        if territory.covers(v.point):
            features.append(v.point.bounds)
            if v.radius is None:
                features.append(v.outer_poly.bounds)
            else:
                rims.append((v.outer_poly.bounds, v.radius))
    # Each segment constrains only its constant (normal) coordinate.
    # Include short necks meeting a heated land, even on a wider pour.
    shapes = {}
    for c in d.contacts:
        if c.watts:
            shapes.setdefault((len(d.layers) - 1) * c.side, []).append(c.shape)
    contacts = {z: sh.union_all(parts) for z, parts in shapes.items()}
    sh.prepare(territory)
    copper = [set(), set()]
    local = [set(), set()]
    for z, layer in enumerate(d.layers):
        for part in sh.get_parts(layer.metal):
            if part.geom_type != "Polygon":
                continue
            for ring in (part.exterior, *part.interiors):
                xy = sh.get_coordinates(ring)
                delta = np.abs(np.diff(xy, axis=0))
                for i in (0, 1):
                    ids = np.flatnonzero((delta[:, i] == 0) & (delta[:, 1 - i] >= 0.25))
                    if not len(ids):
                        continue
                    lines = sh.linestrings(np.stack([xy[ids], xy[ids + 1]], axis=1))
                    keep = delta[ids, 1 - i] >= 1
                    if z in contacts:
                        keep |= sh.dwithin(contacts[z], lines, 1e-6)
                    coords = np.round(xy[ids[keep], i], 6)
                    copper[i].update(coords)
                    local[i].update(coords[sh.intersects(territory, lines[keep])])
    # If projected boundaries alone exceed one per mm, use only actual
    # intersections with hot territory. Coverage still integrates all copper.
    dense = any(len(copper[i]) > d.outline.bounds[i + 2] - d.outline.bounds[i] for i in (0, 1))

    def axes(clearance=0):
        result = []
        for i in (0, 1):
            lo, hi = d.outline.bounds[i::2]
            intervals = [h.bounds[i::2] for h in sh.get_parts(territory)]
            anchors = [v for p in features for v in p[i::2]]
            edges = [round(v, 6) for bounds, _ in rims for v in bounds[i::2]]
            projections = (local[i] if dense else copper[i]) | d.pad_anchors[i]
            if clearance:
                anchors = _with_projections(sorted([lo, *anchors, hi]), edges, clearance)
            else:
                anchors.extend(edges)
            result.append(_axis(lo, hi, intervals, anchors, fine, projections, dense))
        x, y = result
        return x, y, (len(x) - 1) * (len(y) - 1) * len(d.layers)

    x, y, n = axes()
    if n > _MAX_GRID_CELLS and rims:
        # A rim projection spans the entire board. Keep every contact and
        # via centre, coalescing redundant rim lines only on oversized grids.
        # Each physical bore and wall is still integrated at its true location.
        clearance = min(radius for _, radius in rims) / (2 if fine else 1)
        original = n
        x, y, n = axes(clearance)
        if notes is not None:
            level = "fine" if fine else "coarse"
            notes.append(
                f"Via rim projections ({level}) spaced at {clearance:g} mm: {original} to {n} grid cells."
            )
    if n > _MAX_GRID_CELLS:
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
    edge_area: np.ndarray
    exposed: np.ndarray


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
        pieces = sh.difference(pieces, _nearby(bore, box.bounds))
    # A bore may consume an entire cell. GEOS cannot infer the dimension
    # of an empty polygon intersected with mixed polygon/line copper.
    solid_area = sh.area(pieces)
    keep = solid_area > 0
    idx, pieces = idx[keep], pieces[keep]
    metal = _nearby(d.layers[z].metal, box.bounds)
    # Conversely, clipping remote copper can leave an empty collection
    # opposite a mixed polygon/line cell at an outline notch.
    areas = (
        solid_area[keep]
        if metal.is_empty or metal.covers(box)
        else sh.area(sh.intersection(pieces, metal))
    )
    if not np.any(areas > 0):
        areas = solid_area[keep]
    pos = areas > 0
    _require(pos.any(), f"Joule bin has no solid material on layer {d.layers[z].lid} at {x}, {y}")
    return idx[pos], areas[pos] / areas[pos].sum()


def _local_copper(metal, x, y, ix, iy):
    """Limit polygon overlays to tiles, with a halo covering both adjacent cells."""
    if len(ix) < 10_000 or sh.get_num_coordinates(metal) < 1000:
        return np.broadcast_to(metal, ix.shape)
    stride = 16
    tiles = []
    for j in range(0, len(y) - 1, stride):
        for i in range(0, len(x) - 1, stride):
            right = x[min(i + stride + 1, len(x) - 1)]
            top = y[min(j + stride + 1, len(y) - 1)]
            tiles.append(_nearby(metal, (x[i], y[j], right, top)))
    sh.prepare(tiles)
    return np.asarray(tiles)[(iy // stride) * math.ceil((len(x) - 1) / stride) + ix // stride]


def _coverage(metal, cells, area):
    """Integrate only partial cells. Thin traces may miss every cell centre."""
    metal = np.broadcast_to(metal, cells.shape)
    full = sh.covers(metal, cells)
    partial = ~full & sh.intersects(metal, cells)
    f = full.astype(float)
    f[partial] = sh.area(sh.intersection(metal[partial], cells[partial])) * 1e-6 / area[partial]
    return np.clip(f, 0, 1)


def _network(d, fine=True, grid_notes=None):
    x, y, territory = _grid(d, fine, grid_notes)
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
    local = [_local_copper(s.metal, x, y, ix, iy) for s in d.layers]
    fraction = np.array([_coverage(metal, cells, area) for metal in local])
    background = np.array([s.material(False) for s in d.layers]).T[:, :, None]
    conductor = np.array([s.material(True) for s in d.layers]).T[:, :, None]
    kxy, kz, capacity = background + (conductor - background) * fraction
    barrel = np.zeros_like(kz)
    removed = np.zeros_like(kz)
    bridges = np.zeros((count - 1, n))
    for number, v in enumerate(d.vias):
        if v.radius is None:
            disc, bore = v.outer_poly, v.inner_poly
        else:
            disc = v.point.buffer(v.outer, quad_segs=24)
            bore = v.point.buffer(v.inner, quad_segs=24)
        ring = disc.difference(bore) if not bore.is_empty else disc
        idx, w = overlap(ring)
        whole, frac = overlap(disc)
        if v.radius is None:
            a = w * ring.area * 1e-6
            full = frac * disc.area * 1e-6
            # Avoid leaving roundoff-sized conductors in fully drilled cells.
            covered = sh.covers(disc, cells[whole])
            full[covered] = area[whole[covered]]
        else:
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
                metal = local[z][a[partial]]
                length = sh.length(sh.intersection(metal, edges)) * 0.001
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
                    & ~sh.covers(metal, segments[partial])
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
    edge = np.zeros(n)
    hits = tree.query(d.outer, predicate="intersects")
    edge[hits] = sh.length(sh.intersection(cells[hits], d.outer)) * 1e-3
    exposed = np.ones((2, n))
    for side in {p.side for p in d.packages if p.top_area}:
        cover = sh.union_all([p.footprint for p in d.packages if p.side == side])
        exposed[side] -= _coverage(cover, cells, area)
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
        (dz * edge).ravel(),
        exposed,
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


def _edge_law(d):
    # Explicit plate/insulated slab controls prescribe only through-plane flux.
    laws = [_law(d, s) for s in range(2)]
    free = [law for law in laws if isinstance(law[1], str)]
    if free:
        return free[0]
    if any(getattr(d.bc, s + "_convection_mode") == "cold_plate" for s in SIDES):
        return d.ambient, 0.0, False
    h = min(law[1] or 0.0 for law in laws)
    return d.ambient, h, any(law[2] for law in laws)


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
    edge = np.flatnonzero(m.edge_area)
    if len(edge):
        law = _edge_law(d)
        side = 1 if _law(d, 1) == law else 0
        q, t = _flux(d, side, u[edge] + reference, d.fab.fr4_emissivity_ppm * 1e-6, law)
        flux = q * m.edge_area[edge]
        losses[edge] += flux
        diag[edge] += t * m.edge_area[edge]
        totals.append(flux.sum())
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


def _aggregate(a):
    """Pair free nodes along their strongest diagonally scaled conductance."""
    n = a.shape[0]
    # Negative off-diagonals are links. The row scaling is constant within
    # each comparison. Break ties by CSR order, then match in node order.
    values = a.data / np.sqrt(a.diagonal())[a.indices]
    best = np.minimum.reduceat(values, a.indptr[:-1])
    hits = np.flatnonzero(values == np.repeat(best, np.diff(a.indptr)))
    neighbours = a.indices[hits[np.searchsorted(hits, a.indptr[:-1])]]
    labels = np.arange(n)
    taken = np.zeros(n, bool)
    for i, j in enumerate(neighbours):
        if not taken[i] and not taken[j]:
            labels[j] = i
            taken[i] = taken[j] = True
    groups = np.unique(labels, return_inverse=True)[1]
    return sparse.csr_matrix((np.ones(n), groups, np.arange(n + 1)), shape=(n, groups.max() + 1))


def _v_cycle(a):
    """Symmetric aggregation multigrid for the grounded conductance matrix."""
    diagonal = a.diagonal()
    _require(np.all(diagonal > 0), "Unanchored thermal cell")
    if a.shape[0] <= 45_000:
        return _factor(a).solve
    # Two pairings per level. Galerkin restriction sums parallel paths and
    # preserves constant temperature within each aggregate.
    p = _aggregate(a)
    coarse = (p.T @ (a @ p)).tocsr()
    _require(np.all(coarse.diagonal() > 0), "Unanchored coarse thermal cell")
    q = _aggregate(coarse)
    p = p @ q
    if p.shape[1] >= 0.9 * p.shape[0]:
        # Almost all cells are isolated (e.g. bore placeholders).
        return lambda r: r / diagonal
    restrict = p.T.tocsr()
    solve = _v_cycle((q.T @ (coarse @ q)).tocsr())
    relax = (2 / 3) / diagonal

    def cycle(r):
        x = relax * r
        x += p @ solve(restrict @ (r - a @ x))
        return x + relax * (r - a @ x)

    return cycle


def _steady(d, m):
    u = np.zeros_like(m.source)
    power = d.power
    # Reference the stiff Dirichlet contact to avoid subtracting two
    # nearly equal temperatures when measuring its reaction flux.
    reference = next((sink - d.ambient for sink, h, _ in (_law(d, s) for s in range(2)) if h is None), 0.0)
    if not reference and power and any(_law(d, s)[1] == "natural" for s in range(2)):
        u.fill(1.0)
    previous = lu = preconditioner = None
    for _ in range(60):
        losses, diag, faces, pout, throughput = _boundary(d, m, u, reference)
        residual = m.matrix @ u + losses - m.source
        if np.max(abs(residual)) <= 1e-10 * max(1, power) and abs(pout - power) <= 1e-7 * max(
            1e-12, power, throughput
        ):
            return u + reference, faces, pout, throughput
        _require(np.any(diag > 0), "No thermal sink")
        try:
            if len(u) > 60_000:
                # Only the boundary diagonal changes. Use the initial LU as
                # a preconditioner, switching to multigrid above the LU limit.
                # Always solve against the current Newton matrix.
                matrix = (m.matrix + sparse.diags(diag)).tocsr()
                if preconditioner is None:
                    apply = _v_cycle(matrix) if len(u) > 150_000 else _factor(matrix).solve
                    preconditioner = LinearOperator(matrix.shape, matvec=apply, dtype=float)
                step, info = cg(matrix, residual, M=preconditioner, rtol=1e-8, atol=0.0, maxiter=2000)
                _require(info == 0, f"Preconditioned CG did not converge ({info})")
            else:
                if not np.array_equal(diag, previous):
                    lu = _factor(m.matrix + sparse.diags(diag))
                    previous = diag
                step = lu.solve(residual)
        except RuntimeError as exc:
            raise AssumptionViolation(HypothesisId.H11, "Singular thermal system") from exc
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


def _result(
    d,
    mode,
    crop,
    backend,
    peak,
    mean,
    pout,
    pads,
    numerical,
    notes,
    throughput=0.0,
    board_watts=None,
    **extra,
):
    temperatures = {}
    theta = {}
    groups = {}
    for contact, temp in zip(d.contacts, pads, strict=True):
        groups.setdefault(contact.cid, []).append((contact, temp))
    for cid, group in groups.items():
        power = (board_watts or {}).get(cid, math.fsum(c.watts for c, _ in group))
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
        executed_fidelity_mode=mode,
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
            (
                "Physical edge convection and radiation, insulated cuts. "
                if mode == FidelityMode.TWO_D_ONLY
                else "Conjugate PCB surfaces. "
                if d.bc.enclosure
                else "Insulated edges. "
            )
            + "Pad heat and temperatures weighted by copper contact area.",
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
    validate_thermal_inputs(board)
    _require(fidelity_mode == FidelityMode.TWO_D_ONLY, "2D solver requires 2d_only")
    d = _domain(board, canonical, device_power_map_w, spatial_joule_heat_map, crop_box, package_escape=True)

    _check_enclosure(d)
    coupled = d.bc.enclosure is not None or bool(d.packages)
    _require(not (coupled and d.bc.transient_duration_ms), "Package and enclosure require steady state")

    def solve(m):
        air, notes, board_watts = None, [], {}
        if coupled:
            u, faces, out, throughput, air, notes, board_watts = _coupled(d, m)
        else:
            u, faces, out, throughput = _steady(d, m)
        _balance(d.power, out, throughput)
        pads = [
            d.ambient + np.sum(faces[c.side, idx] * w)
            for c, (idx, w) in zip(d.contacts, m.weights, strict=True)
        ]
        solid = m.volume > 0
        peak = max(u[solid].max(), faces[m.face_area > 0].max())
        mean = np.average(u[solid], weights=m.volume[solid])
        return d.ambient + peak, d.ambient + mean, out, pads, throughput, u, air, notes, board_watts

    grid_notes = []
    coarse = solve(_network(d, False, grid_notes))
    m = _network(d, grid_notes=grid_notes)
    peak, mean, out, pads, throughput, u, air, notes, board_watts = solve(m)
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
        ]
        + grid_notes
        + notes,
        enclosure_internal_air_temp_k=air,
        board_watts=board_watts,
        throughput=throughput,
        spatial_temp_map_k=spatial,
        territory_fine_cells=m.fine,
        coarse_cells=len(m.area) - m.fine,
        transient_peak_temp_k=transient,
    )


def _check_enclosure(d):
    e = d.bc.enclosure
    if e is None:
        return
    _require(
        not d.power or e.wall_h_ext_mw_per_m2k or e.vent_open_area_ppm or e.fan_velocity_mm_per_s,
        "Adiabatic sealed enclosure has no thermal sink",
    )
    _require(not e.fan_velocity_mm_per_s or e.vent_open_area_ppm, "Fan needs open vents")
    x, y, X, Y = d.outline.bounds
    _require(
        (X - x) * MM + 2 * e.side_clearance_nm <= e.length_nm + 1
        and (Y - y) * MM + 2 * e.side_clearance_nm <= e.width_nm + 1
        and sum(layer.depth for layer in d.layers) * MM + e.top_clearance_nm + e.bottom_clearance_nm
        <= e.height_nm + 1,
        "PCB exceeds specified cavity clearances",
    )
    _require(
        all(_law(d, s)[1] == "natural" for s in range(2)),
        "Enclosure replaces free-air films, incompatible with prescribed plate/film",
    )


def _cavity(e):
    dims = np.array([e.length_nm, e.width_nm, e.height_nm]) * 1e-9
    axis = "xyz".index((e.fan_axis if e.fan_velocity_mm_per_s else e.gravity_axis)[1])
    a, b = np.delete(dims, axis)
    opening = a * b * e.vent_open_area_ppm * 1e-6
    return dims[axis], 2 * a * b / (a + b), opening, 2 * (a * b + (a + b) * dims[axis] - opening)


def _cavity_h(d, side, delta, height=0.0):
    """Two half-gap films. Horizontal layer conduction/Rayleigh onset;
    vertical parallel plates use Bar-Cohen's composite Elenbaas number.
    """
    e = d.bc.enclosure
    length, dh, _, _ = _cavity(e)
    gap = (e.bottom_clearance_nm, e.top_clearance_nm, e.side_clearance_nm)[side] * 1e-9 - height
    _require(gap > 0, "Nonpositive air clearance")
    nu, alpha, k, pr = _air_properties(d.ambient)
    ra = 9.80665 * np.abs(delta) * gap**3 / (d.ambient * nu * alpha)
    if e.gravity_axis[1] == "z" and side != 2:
        unstable = (delta > 0) == (bool(side) == (e.gravity_axis == "-z"))
        # Horizontal enclosed layer, Hollands' positive-part form.
        nu_gap = np.where(
            unstable,
            1
            + 1.44 * np.maximum(0, 1 - 1708 / np.maximum(ra, 1))
            + np.maximum(0, (ra / 5830) ** (1 / 3) - 1),
            1,
        )
    else:
        vertical = {"x": e.length_nm, "y": e.width_nm, "z": e.height_nm}[e.gravity_axis[1]] * 1e-9
        el = np.maximum(ra * gap / vertical, 1e-12)
        nu_gap = np.maximum(1, (576 / el**2 + 2.873 / el**0.5) ** -0.5)
    natural = 2 * k * nu_gap / gap
    if not e.fan_velocity_mm_per_s:
        return natural
    # Thermally developing duct. Blend the entrance term with natural
    # transport continuously down to zero velocity.
    re = e.fan_velocity_mm_per_s * 1e-3 * dh / nu
    gz = re * pr * dh / length
    forced = k / dh * (3.66 * re / (1 + re) + 0.0668 * gz / (1 + 0.04 * gz ** (2 / 3)))
    return (natural**3 + forced**3) ** (1 / 3)


def _solve_free(matrix, rhs, free, box_start):
    """Eliminate the sparse board block before solving for free cavity nodes."""
    sparse_free = np.flatnonzero(free[:box_start])
    box_free = box_start + np.flatnonzero(free[box_start:])
    lu = _factor(matrix[sparse_free][:, sparse_free])
    y0 = lu.solve(rhs[sparse_free])
    if not len(box_free):
        return y0
    # The conductance matrix is symmetric. The last one or two columns
    # connect every exposed cell and must stay out of the sparse ordering.
    columns = matrix[:, box_free]
    b = columns[sparse_free]
    c = columns[box_free].toarray()
    y = lu.solve(b.toarray())
    box = np.linalg.solve(c - b.T @ y, rhs[box_free] - b.T @ y0)
    return np.concatenate((y0 - np.einsum("ij,j->i", y, box), box))


def _coupled(d, m):
    """Solve surface, case, air and wall unknowns together in temperature rises.

    Eliminate each single junction: (Rb+Rt) Qcase = Tpad - Tcase + Rb P.
    Its multiplier removes Qcase with the same area weights used to sample
    Tpad. Keeping that scalar avoids a dense clique across all the pad cells.
    """
    e = d.bc.enclosure
    n, bulk = len(m.area), len(m.source)
    first = bulk + 2 * n
    air, wall = first + 2 * len(d.packages), first + 2 * len(d.packages) + 1
    size = air + (2 if e else 0)
    rhs = np.zeros(size)
    rhs[:first] = np.r_[m.source, m.surface.ravel()]
    base = m.matrix.tocoo()
    rows = [(base.row, base.col, base.data)]
    fixed = {}
    surfaces = []

    def add(i, j, g):
        rows.append(tuple(a.ravel() for a in np.broadcast_arrays(i, j, g)))

    def link(i, j, g):
        add(i, i, g)
        if j is not None:
            add(j, j, g)
            add(i, j, -g)
            add(j, i, -g)

    for s in range(2):
        ids = np.arange(n) + bulk + s * n
        area = m.face_area[s]
        keep = area > 0
        add(ids[~keep], ids[~keep], 1.0)
        link(ids[keep], np.flatnonzero(keep) + s * (bulk - n), area[keep] / m.resistance[s, keep])
        surfaces.append((ids[keep], s, area[keep] * m.exposed[s, keep], m.eps[s, keep], 0.0))
    edge = np.flatnonzero(m.edge_area)
    surfaces.append((edge, 2, m.edge_area[edge], d.fab.fr4_emissivity_ppm * 1e-6, 0.0))
    for j, p in enumerate(d.packages):
        case = first + 2 * j
        q = case + 1
        for c, (idx, w) in zip(d.contacts, m.weights, strict=True):
            if c.cid == p.cid:
                face = bulk + c.side * n + idx
                add(face, q, w * c.watts / p.watts)
                add(q, face, w * c.watts / p.watts)
        add(q, q, -p.rb - p.rt)
        add(case, q, -1.0)
        add(q, case, -1.0)
        rhs[q] = -p.rb * p.watts
        if not p.top_area:
            fixed[case] = _law(d, p.side)[0] - d.ambient
        else:
            surfaces.extend([(case, p.side, p.top_area, 0.9, p.height), (case, 2, p.side_area, 0.9, 0.0)])
    constant = len(rows)
    if e:
        length, _, opening, area_wall = _cavity(e)
        ext = area_wall * e.wall_h_ext_mw_per_m2k / 1000
        ratio = sum(np.sum(a) for _, _, a, _, _ in surfaces) / area_wall
    u = np.full(size, 1.0 if d.power else 0.0)
    for _ in range(60):
        del rows[constant:]
        external = []
        forcing = rhs.copy()
        film = {}

        def reject(i, g, offset=0.0):
            link(i, None, g)
            forcing[i] += g * offset
            external.append((i, g, offset))

        for ids, s, area, eps, height in surfaces:
            t = u[ids] + d.ambient
            if e:
                h = _cavity_h(d, s, u[ids] - u[air], height)
                tw = d.ambient + u[wall]
                ew = e.wall_emissivity_ppm * 1e-6
                # Diffuse-gray small surface facing a common isothermal shell, F=1.
                eff = eps / (1 + eps * ratio * (1 / ew - 1)) if ew else 0.0
                hr = eff * SIGMA * (t + tw) * (t * t + tw * tw) if d.bc.radiation_enabled else 0.0
                link(ids, air, h * area)
                link(ids, wall, hr * area)
                g = (h + hr) * area
            else:
                law = _edge_law(d) if s == 2 else _law(d, s)
                sink, h, rad = law
                if h is None:
                    for i in np.atleast_1d(ids):
                        fixed[i] = sink - d.ambient
                    continue
                if isinstance(h, str):
                    side = (1 if _law(d, 1) == law else 0) if s == 2 else s
                    h = _film_h(d, side, u[ids])
                hr = eps * SIGMA * (t + d.ambient) * (t * t + d.ambient**2) if rad else 0.0
                g = (h + hr) * area
                reject(ids, g, sink - d.ambient)
            if np.isscalar(ids):
                film[ids] = film.get(ids, 0.0) + g
        if e:
            speed = e.fan_velocity_mm_per_s / 1000 or 0.62 * math.sqrt(
                9.80665 * length * abs(u[air]) / d.ambient
            )
            vent = 101325 / (287.05 * d.ambient) * 1007 * opening * speed
            link(air, wall, area_wall * _cavity_h(d, 2, u[air] - u[wall]))
            reject(air, vent)
            reject(wall, ext)
            if not d.power and not ext and not vent:
                fixed[wall] = 0.0
        i, j, v = (np.concatenate(x) for x in zip(*rows))
        matrix = sparse.coo_matrix((v, (i, j)), shape=(size, size)).tocsc()
        free = np.ones(size, bool)
        free[list(fixed)] = False
        sol = np.zeros_like(u)
        sol[list(fixed)] = list(fixed.values())
        if e:
            # Solve for the Picard correction. Evaluate A u as link differences
            # plus the row sum times u_i, so nearly isothermal, stiff copper
            # links do not lose the small net flux to cancellation.
            sol[free] = u[free]
            a = matrix.tocoo()
            flux = np.bincount(a.row, weights=a.data * (sol[a.col] - sol[a.row]), minlength=size)
            residual = forcing - (flux + sol * (matrix @ np.ones(size)))
        else:
            residual = forcing - matrix @ sol
        try:
            sol[free] += _solve_free(matrix, residual, free, air)
        except (RuntimeError, np.linalg.LinAlgError) as exc:
            raise AssumptionViolation(HypothesisId.H11, "Singular enclosure/package system") from exc
        _require(np.isfinite(sol).all(), "Nonfinite package or cavity temperature")
        if np.max(abs(sol - u)) < 1e-8 * max(1, np.max(abs(sol))):
            break
        u = 0.8 * sol + 0.2 * u
    else:
        _require(False, "Package/cavity iteration did not converge")
    reactions = (forcing - matrix @ sol)[~free]
    flux = [np.sum(g * (sol[i] - offset)) for i, g, offset in external] + list(reactions)
    notes = []
    if any(p.top_area for p in d.packages):
        notes.append("Package emissivity assumed 0.90. Covered PCB area excluded from free surface.")
    for j, p in enumerate(d.packages):
        case = first + 2 * j
        qt = sol[case + 1]
        g = film.get(case, 0.0)
        gt = 1 / p.rt if case in fixed else g / (1 + p.rt * g)
        notes.append("package.v1 " + json.dumps([p.cid, p.watts - qt, qt, d.ambient + sol[case], gt]))
    if e:
        notes.append(
            f"Wall {d.ambient + sol[wall]:.12g} K, exterior {ext * sol[wall]:.12g} W, "
            f"exhaust {vent * sol[air]:.12g} W."
        )
    return (
        sol[:bulk],
        sol[bulk:first].reshape(2, n),
        math.fsum(flux),
        sum(map(abs, flux)),
        d.ambient + sol[air] if e else None,
        notes,
        {p.cid: p.watts - sol[first + 2 * j + 1] for j, p in enumerate(d.packages)},
    )
