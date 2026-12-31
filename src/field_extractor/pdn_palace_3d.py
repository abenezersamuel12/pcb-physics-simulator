"""Differential plane estimates and single-loop Palace static extraction."""

from concurrent.futures import ThreadPoolExecutor
from itertools import combinations, pairwise
import json
import math
import os
from pathlib import Path
import subprocess
import tempfile

import numpy as np
import shapely as sh
from shapely.ops import split
from scipy.constants import epsilon_0, mu_0

from field_extractor.gmsh_mesher import GMSH_LOCKS
from field_extractor.roi_crop import (
    check_geometry,
    domain,
    drill_reaches,
    pad_footprint,
    polygon,
    sheets,
    terminal_group,
    contact_pairs,
    sheet_stack,
    validate_landings,
)
from schemas.errors import (
    AssumptionViolation,
    CandidateViolation,
    FidelityMode,
    HypothesisId,
    InfraViolation,
    Verdict,
)
from schemas.field_model import ErrorDecomposition, PdnExtraction

PALACE_BACKEND = "Palace 0.20"
THREADS = {"OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1", "MKL_NUM_THREADS": "1"}
OPTIONS = {
    **GMSH_LOCKS,
    "Mesh.RandomFactor": 1e-9,
    "Mesh.MshFileVersion": 2.2,
    "General.Terminal": 0,
}


def _check(ok, why):
    if not ok:
        raise AssumptionViolation(HypothesisId.H10, why)


def _budget(n):
    if n > 6000:
        raise CandidateViolation("CV-COMPLEXITY", f"{n} OCC vertices exceed 6000")


def _plane_paths(board, metal, nets, layers):
    """Adjacent parallel plates, accounting for dielectric layers in series."""
    ordered = sorted(layers.values(), key=lambda layer: layer.z_bottom_nm)
    cap = 0.0
    paths = []
    for lower, upper in zip(ordered, ordered[1:]):
        a = lower.z_bottom_nm + lower.thickness_nm
        b = upper.z_bottom_nm
        for n, m in (nets, nets[::-1]):
            first = metal.get((lower.layer_id, n))
            second = metal.get((upper.layer_id, m))
            if first is None or second is None:
                continue
            area = first.intersection(second).area
            if not area:
                continue
            thickness = electrical = 0.0
            for d in board.stackup.layers:
                if d.kind != "dielectric":
                    continue
                h = max(0, min(d.z_bottom_nm + d.thickness_nm, b) - max(a, d.z_bottom_nm))
                if h:
                    _check(d.er_ppm, "Missing dielectric permittivity")
                    thickness += h
                    electrical += h / (d.er_ppm * 1e-6)
            _check(thickness == b - a and electrical > 0, "Incomplete dielectric stack")
            cap += epsilon_0 * area * 1e-9 / electrical
            # Retain rail identity even when the supply is above the return.
            targets = (lower, upper) if n == nets[0] else (upper, lower)
            paths.append((area, b - a, targets))
    return cap, paths


def _partial(length, radius):
    return mu_0 / (2 * math.pi) * (length * math.asinh(length / radius) - math.hypot(length, radius) + radius)


def _via_pair(board, layers, paths):
    """Use only the current-carrying barrel for self L, mutual L and DC resistance."""
    vias = [v for v, _, _ in paths]
    spans = [sorted((layers[start].z_bottom_nm, layers[end].z_bottom_nm)) for _, start, end in paths]
    lengths = [(hi - lo) * 1e-9 for lo, hi in spans]
    radii = [v.drill_diameter_nm * 0.5e-9 for v in vias]
    inductance = sum(map(_partial, lengths, radii))
    if len(vias) == 2:
        a, b = [v.center for v in vias]
        spacing = math.hypot(a.x_nm - b.x_nm, a.y_nm - b.y_nm) * 1e-9
        _check(spacing > sum(radii), "Overlapping PDN vias")
        overlap = max(0, min(s[1] for s in spans) - max(s[0] for s in spans))
        inductance -= 2 * _partial(overlap * 1e-9, spacing)
    rho = (board.stackup.via_plating_rho_pohm_m or board.stackup.default_copper_rho_pohm_m) * 1e-12
    calibration = board.fab_process_calibration
    plating = calibration.via_plating_thickness_nm if calibration else None
    resistance = 0.0
    for length, r, v in zip(lengths, radii, vias):
        inner = max(0.0, r - (plating or v.plating_thickness_nm) * 1e-9)
        resistance += rho * length / (math.pi * (r * r - inner * inner))
    return inductance, resistance


def _plates(board, metal, nets, pads, layers):
    cap, paths = _plane_paths(board, metal, nets, layers)
    _check(paths, "No adjacent supply/return overlap for parallel plate model")
    area, h, targets = max(paths, key=lambda item: item[0])
    p, q = [pad.center for pad in pads]
    length = max(math.hypot(p.x_nm - q.x_nm, p.y_nm - q.y_nm), math.sqrt(area))
    squares = length**2 / area
    rho = board.stackup.default_copper_rho_pohm_m * 1e-12
    resistance = (
        sum(
            (layer.copper_rho_pohm_m * 1e-12 if layer.copper_rho_pohm_m else rho)
            / (layer.thickness_nm * 1e-9)
            for layer in targets
        )
        * squares
    )
    loop = mu_0 * h * 1e-9 * squares
    vias = []
    decaps = {cid for port in board.contract.pdn_ports for cid in port.decap_component_ids}
    for net, pad, plane in zip(nets, pads, targets):
        launch, target = pad.layer_ids[0], plane.layer_id
        candidates = [
            v
            for v in board.drills
            if v.net_id == net
            and v.plating_thickness_nm > 0
            and v.component_id not in decaps
            and drill_reaches(v, layers, launch)
            and drill_reaches(v, layers, target)
        ]
        if candidates:
            via = min(candidates, key=lambda v: (math.dist(_point(v), _point(pad)), v.drill_id))
            # The two-foil port model represents a full opposing via pair.
            if len(layers) == 2:
                launch, target = via.start_layer_id, via.end_layer_id
            vias.append((via, launch, target))
    if len(vias) == 2:
        via_l, via_r = _via_pair(board, layers, vias)
        loop += via_l
        resistance += via_r
    return cap, loop, resistance


def _port_center(pads):
    """Midpoint of the selected supply and return contacts, in nm."""
    return np.mean([_point(pad) for pad in pads], axis=0)


def _plane_coupling(offsets, ic_radius):
    """Unit-diagonal logarithmic Gram matrix for paths from the IC to each decap.

    For r_i = |p_i - p_0| and a = 2 * IC radius, the kernel is
    log((a + r_i + r_j) / (a + d_ij)). It integrates the Schur complement
    exp(-t d_ij) - exp(-t r_i) exp(-t r_j) of the 2D exponential kernel at
    p_0 with positive weight exp(-a t) / t. Thus it is PSD, including when
    opposite paths share nothing (d_ij = r_i + r_j).
    """
    xy = np.asarray(offsets)
    radii = np.linalg.norm(xy, axis=1)
    distances = np.linalg.norm(xy[:, None] - xy[None, :], axis=2)
    shared = np.maximum(0, np.add.outer(radii, radii) - distances)
    gram = np.log1p(shared / (2 * ic_radius + distances))
    norms = np.sqrt(np.outer(gram.diagonal(), gram.diagonal()))
    # Centered ports can still have finite pad pitch. They share only with
    # each other, forming a separate all-ones block at zero radial distance.
    coupling = np.divide(gram, norms, out=np.zeros_like(gram), where=norms > 0)
    coupling[distances == 0] = 1.0
    # Enforce bitwise reciprocity even if vectorized log1p rounds differently.
    return (coupling + coupling.T) * 0.5


def _plane_matrix(coupling, diagonal, *, total_diagonal=None):
    """Couple only the sheet terms, then restore exact totals including private barrels."""
    diag = np.asarray(diagonal, dtype=float)
    coupling = np.asarray(coupling, dtype=float)
    _check(np.isfinite(coupling).all() and np.isfinite(diag).all(), "Non-finite plane matrix input")
    _check(np.array_equal(coupling, coupling.T), "Asymmetric plane coupling")
    _check(bool(np.all((coupling >= 0.0) & (coupling <= 1.0))), "Out-of-range plane coupling")
    _check(bool(np.all(diag >= 0.0)), "Negative plane spreading diagonal")
    total = diag
    if total_diagonal is not None:
        total = np.asarray(total_diagonal, dtype=float)
        _check(np.isfinite(total).all(), "Non-finite plane total diagonal")
        _check(bool(np.all(total >= diag)), "Plane total below spreading diagonal")
    _check(np.linalg.eigvalsh(coupling)[0] >= -1e-14 * len(diag), "Indefinite plane coupling")

    # min(d_i, d_j) is the Gram matrix of interval indicators on [0, d_i].
    # Its Schur product with the coupling stays PSD and shares at most the shorter path.
    matrix = coupling * np.minimum.outer(diag, diag)
    np.fill_diagonal(matrix, total)
    _check(np.array_equal(matrix, matrix.T), "Asymmetric plane spreading matrix")
    _check(
        np.linalg.eigvalsh(matrix)[0] >= -1e-14 * max(float(np.trace(matrix)), 1e-30),
        "Indefinite plane spreading matrix",
    )
    return matrix.tolist()


def _decap_paths(board, port, pads, metal, layers, notes):
    """Radial plane spreading between finite contacts plus local pad and via partial L."""
    mounting, resistance, sheet_resistance, spreading = {}, {}, {}, {}
    nets = (port.supply_net_id, port.return_net_id)
    ids = sorted(port.decap_component_ids)
    offsets = []
    if ids:
        origin = _port_center(pads)
        ic_radius = min(math.sqrt(polygon(p.polygon).area / math.pi) for p in pads)
        _, paths = _plane_paths(board, metal, nets, layers)
        if paths:
            _, height, targets = max(paths, key=lambda item: item[0])
        else:
            targets = [layers[p.layer_ids[0]] for p in pads]
            height = math.dist(_point(pads[0]), _point(pads[1]))
            _check(height > 0, "No plane separation or coplanar port pitch")
            notes.append("No overlapping PDN planes. Spreading estimate uses coplanar port pitch.")
        scale = (
            board.fab_process_calibration.copper_thickness_scale_ppm * 1e-6
            if board.fab_process_calibration
            else 1
        )
        sheet_r = sum(
            (foil.copper_rho_pohm_m or board.stackup.default_copper_rho_pohm_m)
            * 1e-12
            / (foil.thickness_nm * 1e-9 * scale)
            for foil in targets
        )
        notes.append("Decap estimates use radial plane spreading and pad, fanout and via partial L.")
        notes.append("Plane R and L use logarithmic coupling between pad-pair midpoints relative to the IC.")
    components = {c.component_id: c for c in board.components}
    for cid in ids:
        _check(cid in components and cid not in mounting, f"Missing or duplicate decap {cid}")
        comp = components[cid]
        lands = []
        vias = []
        lead_l = 0.0
        for net, ic in zip(nets, pads):
            choices = [p for p in comp.pads if p.net_id == net and not p.is_nc]
            _check(choices, f"No decap {cid} pad on net {net}")
            pad = min(choices, key=lambda p: (math.dist(_point(ic), _point(p)), p.pad_id))
            lands.append(pad)
        offsets.append(_port_center(lands) - origin)
        pitch = math.dist(_point(lands[0]), _point(lands[1]))
        for net, pad, plane in zip(nets, lands, targets):
            target = plane.layer_id
            launch = (max if comp.side == "top" else min)(
                pad.layer_ids, key=lambda lid: layers[lid].z_bottom_nm
            )
            direct = (
                target in pad.layer_ids
                and metal.get((target, net), sh.Polygon()).intersection(pad_footprint(pad)).area > 0
            )
            candidates = []
            for v in board.drills:
                if (
                    v.net_id != net
                    or not v.plating_thickness_nm
                    or v.kind not in ("via", "pth_pad")
                    or v.component_id not in (None, cid)
                    or not drill_reaches(v, layers, launch)
                    or not drill_reaches(v, layers, target)
                ):
                    continue
                distance = math.dist(_point(v), _point(pad))
                linked = v.drill_id == pad.drill_id or v.pad_id == pad.pad_id
                owned = v.component_id == cid
                if not owned and (distance > max(3_000_000, 2 * pitch) or (direct and not linked)):
                    continue
                candidates.append((not linked, not owned, distance, v.drill_id, v))
            if candidates:
                _, _, distance, _, via = min(candidates)
                vias.append((via, launch, target))
                # A via-in-pad has no exposed lateral lead.
                radius = min(pad.width_nm, pad.height_nm) / 2
                lead_l += _partial(max(0, distance - radius) * 1e-9, radius * 1e-9)
        # Each end contributes one radial sheet integral dr/(2*pi*r).
        # A finite injection radius regularizes coincident ports.
        distance = math.fsum(math.dist(_point(a), _point(b)) for a, b in zip(lands, pads)) / 2
        radius = min(min(p.width_nm, p.height_nm) for p in lands) / 2
        squares = (math.log1p(distance / radius) + math.log1p(distance / ic_radius)) / (2 * math.pi)
        via_l, via_r = _via_pair(board, layers, vias)
        mounting[cid] = via_l + lead_l + _partial(pitch * 1e-9, radius * 1e-9)
        spreading[cid] = mu_0 * height * 1e-9 * squares
        sheet_resistance[cid] = sheet_r * squares
        resistance[cid] = sheet_resistance[cid] + via_r
        notes.append(
            f"Decap {cid}: mean pad distance {distance:.9g} nm, active drill paths (id, pad layer, plane layer) "
            f"{[(v.drill_id, start, end) for v, start, end in vias]}, spreading R includes barrel resistance."
        )
    plane_r, plane_l = [], []
    if ids:
        coupling = _plane_coupling(offsets, ic_radius)
        plane_r = _plane_matrix(
            coupling,
            [sheet_resistance[cid] for cid in ids],
            total_diagonal=[resistance[cid] for cid in ids],
        )
        plane_l = _plane_matrix(coupling, [spreading[cid] for cid in ids])
    return dict(
        port_decap_ids=ids,
        plane_r_matrix_ohm=plane_r,
        plane_l_matrix_h=plane_l,
        decap_mounting_inductance_h=mounting,
        decap_spreading_resistance_ohm=resistance,
        decap_spreading_inductance_h=spreading,
    )


def _point(item):
    return item.center.x_nm, item.center.y_nm


def _vertical_clear(line, za, zb, z, metal):
    low, high = sorted((za, zb))
    return not any(line.intersects(shape) for (lid, _), shape in metal.items() if low < z[lid] < high)


def _vertical(line, za, zb, z, metal):
    _check(_vertical_clear(line, za, zb, z, metal), "Vertical bridge obstructed by inner copper")
    return [
        (*pt, level) for level, points in ((za, line.coords), (zb, list(line.coords)[::-1])) for pt in points
    ]


def _segments(g):
    if g.geom_type == "LineString" and g.length:
        yield g
    elif hasattr(g, "geoms"):
        for item in g.geoms:
            yield from _segments(item)


def _slice(shape, axis, value):
    a, b = shape.bounds[1 - axis :: 2]
    points = [(value, v) if axis == 0 else (v, value) for v in (a, b)]
    return list(_segments(shape.intersection(sh.LineString(points))))


def _rim_strip(left, right, axis):
    """Trim a constant-width current strip to both faceted pad rims, excluding bore islands."""
    transverse = 1 - axis
    lo = max(left.bounds[transverse], right.bounds[transverse])
    hi = min(left.bounds[transverse + 2], right.bounds[transverse + 2])
    _check(lo < hi, "No transverse pad overlap")

    def xy(u, v):
        return (u, v) if axis == 0 else (v, u)

    start, stop = left.bounds[axis + 2], right.bounds[axis]
    middle = sh.Point(xy((start + stop) / 2, (lo + hi) / 2))

    # Palace 0.20 requires the mean length (area / width) to agree with
    # the axial extent to within 5%. Keep the widest compliant trial strip.
    # Prefer shared facet vertices to avoid splitting a rim into tiny edges.
    def levels(land):
        return {p[transverse] for g in sh.get_parts(land) if g.area for p in g.exterior.coords}

    shared = sorted(levels(left) & levels(right))
    width = 0.6 * (hi - lo)
    while width >= 1:
        low, high = (lo + hi - width) / 2, (lo + hi + width) / 2
        if shared:
            u, v = (min(shared, key=lambda y: abs(y - bound)) for bound in (low, high))
            if max(abs(u - low), abs(v - high)) < width / 8:
                low, high = u, v
        strip = sh.box(
            *xy((left.bounds[axis] + start) / 2, low), *xy((stop + right.bounds[axis + 2]) / 2, high)
        )
        parts = strip.difference(left).difference(right)
        gap = next((g for g in sh.get_parts(parts) if g.contains(middle)), None)
        _check(gap is not None and gap.geom_type == "Polygon" and not gap.interiors, "Invalid trimmed port")
        if gap.area >= 0.955 * gap.envelope.area:
            break
        width /= 2
    else:
        _check(False, "No uniform curved-rim current strip")
    # Every edge carrying normal current must terminate on copper. Allow only
    # floating point roundoff at intersections between a facet and the strip.
    rims = left.boundary.union(right.boundary).buffer(1e-5)
    for a, b in zip(gap.exterior.coords, list(gap.exterior.coords)[1:]):
        if a[transverse] != b[transverse]:
            _check(rims.covers(sh.LineString([a, b])), "Open side transverse to SurfaceCurrent")
    return gap


def _pour_drive(pads, metal, axis, low, high):
    """Trim a coplanar source to the actual exposed edges of poured lands."""
    lid = pads[0].layer_ids[0]
    left, right = sorted(pads, key=lambda p: _point(p)[axis])
    # Avoid a drill on the pad centre line. Test both sides symmetrically.
    fractions = (0.5, 0.6, 0.4, 0.7, 0.3)
    for fraction in fractions:
        center = low + (high - low) * fraction
        try:
            return _pour_section(left, right, lid, metal, axis, low, high, center)
        except AssumptionViolation:
            if fraction == fractions[-1]:
                raise


def _pour_section(left, right, lid, metal, axis, low, high, center):
    def xy(u, v):
        return (u, v) if axis == 0 else (v, u)

    along = 1 - axis
    edges = []
    for p, side in [(left, 2), (right, 0)]:
        land = polygon(p.polygon)
        foil = metal[lid, p.net_id]
        segments = [s for s in _slice(foil, along, center) if s.intersection(land).length]
        _check(segments, "Missing pour contact")
        edge = (max if side else min)(s.bounds[axis + side] for s in segments)
        face = next(
            (line for line in _slice(foil.boundary, axis, edge) if line.covers(sh.Point(xy(edge, center)))),
            None,
        )
        _check(face is not None, "No aligned pour edge")
        low, high = max(low, face.bounds[along]), min(high, face.bounds[along + 2])
        edges.append(edge)
    _check(edges[0] < edges[1] and low < center < high, "No separated pour contacts")
    half = 0.6 * min(center - low, high - center)
    gap = sh.box(*xy(edges[0], center - half), *xy(edges[1], center + half))
    _check(
        all(not g.intersection(gap).area for (layer, _), g in metal.items() if layer == lid),
        "Bridge crosses copper",
    )
    return list(gap.exterior.coords)[:-1]


def _drive(pads, z, metal):
    """Unit surface current from return to supply, with contacts on surviving metal."""
    a, b = [polygon(p.polygon).intersection(metal[p.layer_ids[0], p.net_id]) for p in pads]
    za, zb = [z[p.layer_ids[0]] for p in pads]
    if za != zb:
        overlap = a.intersection(b)
        _check(overlap.area > 0, "Opposing pads require overlapping lands")
        x = overlap.representative_point().x
        section = max(_slice(overlap, 0, x), key=lambda g: g.length)
        line = sh.LineString([section.interpolate(t, normalized=True) for t in (0.2, 0.8)])
        _check(a.covers(line) and b.covers(line), "Vertical contact overhang")
        return _vertical(line, za, zb, z, metal), [0, 0, 1 if za > zb else -1]
    for axis in (0, 1):
        left, right = sorted((a, b), key=lambda p: p.bounds[axis])
        start, stop = left.bounds[axis + 2], right.bounds[axis]
        if stop <= start:
            continue
        direction = [0, 0, 0]
        direction[axis] = 1 if right is a else -1
        left_edges = _slice(left, axis, start)
        right_edges = _slice(right, axis, stop)
        if not left_edges or not right_edges:
            gap = _rim_strip(left, right, axis)
            _check(
                all(gap.intersection(g).area < 1e-3 for (lid, _), g in metal.items() if z[lid] == za),
                "Bridge crosses copper",
            )
            return [(*pt, za) for pt in list(gap.exterior.coords)[:-1]], direction
        for e in left_edges:
            for f in right_edges:
                i = 1 - axis
                lo = max(e.bounds[i], f.bounds[i])
                hi = min(e.bounds[i + 2], f.bounds[i + 2])
                if hi <= lo:
                    continue
                contacts = []
                for edge in (start, stop):
                    pts = [lo + (hi - lo) * s for s in (0.2, 0.8)]
                    contacts.append([(edge, v, za) if axis == 0 else (v, edge, za) for v in pts])
                points = contacts[0] + contacts[1][::-1]
                gap = sh.Polygon([pt[:2] for pt in points])
                if any(gap.intersection(g).area for (lid, _), g in metal.items() if z[lid] == za):
                    points = [(*pt, za) for pt in _pour_drive(pads, metal, axis, lo, hi)]
                return points, direction
    _check(False, "No aligned, separated port edges")


def _faceted_bore(part, hole, via, sides):
    """Match the post-drill area with a regular, concentric PEC wall."""
    x, y = _point(via)
    r = via.drill_diameter_nm / 2
    _check(
        all(abs(math.hypot(a - x, b - y) - r) <= 1 for a, b in hole.exterior.coords),
        "Noncircular Palace bore contact",
    )
    angle = 2 * math.pi / sides
    radius = math.sqrt(2 * hole.area / (sides * math.sin(angle)))
    replacement = sh.Polygon(
        [(x + radius * math.cos(i * angle), y + radius * math.sin(i * angle)) for i in range(sides)]
    )
    # The swept annulus must lie inside solid copper plus the
    # original hole. No other edge, spoke or clearance may move.
    _check(
        part.union(hole).contains_properly(replacement)
        and math.isclose(replacement.area, hole.area, rel_tol=1e-9),
        "Palace bore would change clearance or thermal relief",
    )
    return replacement.exterior


def _mesh_foil(part, holes, key, exact, pads):
    lid, net = key
    exterior = part.exterior
    if exterior.minimum_clearance < 1000:
        # Submicron fragments of imported curves can invalidate OCC
        # volume meshing. Keep every bore and the surrounding spokes.
        simple = sh.Polygon(exterior).simplify(1000)
        original = sh.Polygon(exterior)
        delta = original.symmetric_difference(simple)
        _check(
            delta.area < 0.001 * part.area
            and all(delta.disjoint(sh.Polygon(h)) for h in holes)
            and all(delta.disjoint(polygon(p.polygon)) for p in pads)
            and all(delta.disjoint(other) for (layer, n), other in exact.items() if layer == lid and n != net)
            and len(sh.get_parts(original.buffer(-1000))) == len(sh.get_parts(simple.buffer(-1000))),
            "Palace foil cleanup changes connectivity or clearance",
        )
        exterior = simple.exterior
    updated = sh.Polygon(exterior, holes)
    _check(
        updated.is_valid and len(updated.interiors) == len(part.interiors),
        "Palace mesh changed foil connectivity",
    )
    return updated


def _mesh_geometry(canonical, mask, exact, pads, nets, z, notes):
    """Build local OCC faces without editing the canonical solver or fab views."""
    dc = canonical.solver_views.dc_view
    _check(8 <= dc.via_polygon_sides <= 16, "Invalid via faceting")
    vias = [v for v in dc.via_barrels if mask.intersects(polygon(v.outer_disc_polygon))]
    sides = min(12, dc.via_polygon_sides)
    by_center = {}
    rims = {}
    for v in vias:
        disc = polygon(v.outer_disc_polygon)
        _check(mask.covers(disc), "ROI cuts via")
        r = v.drill_diameter_nm / 2
        x, y = _point(v)
        if all(abs(math.hypot(a - x, b - y) - r) <= 1 for a, b in disc.exterior.coords):
            lo, hi = sorted((z[v.start_layer_id], z[v.end_layer_id]))
            by_center.setdefault((x, y), []).append((lo, hi, v))
    plates = sh.union_all([g for (lid, n), g in exact.items() if n in nets])
    metal = {}
    removed = 0
    for key, g in exact.items():
        lid, net = key
        parts = []
        for part in sh.get_parts(g):
            if not part.area:
                continue
            if (
                net not in nets
                and part.disjoint(plates)
                and not any(v.net_id == net and part.intersects(polygon(v.outer_disc_polygon)) for v in vias)
            ):
                removed += 1
                continue
            holes = []
            for ring in part.interiors:
                hole = sh.Polygon(ring)
                center = hole.centroid
                stack = by_center.get((round(center.x), round(center.y)), ())
                for lo, hi, via in stack:
                    if not (lo <= z[lid] <= hi and net == via.net_id and len(ring.coords) > sides + 1):
                        continue
                    replacement = _faceted_bore(part, hole, via, sides)
                    rim = rims.setdefault(via.drill_id, replacement)
                    _check(rim.equals(replacement), "Inconsistent bore across Palace foils")
                    ring = rim
                holes.append(ring)
            updated = _mesh_foil(part, holes, key, exact, pads)
            parts.append(updated)
        if parts:
            metal[key] = parts[0] if len(parts) == 1 else sh.MultiPolygon(parts)
            _check(metal[key].is_valid, "Palace mesh joins disconnected foil islands")
    for v in vias:
        if v.drill_id not in rims:
            continue
        lo, hi = sorted((z[v.start_layer_id], z[v.end_layer_id]))
        old = _barrel_rim(v, z, exact)
        new = rims[v.drill_id]
        for (lid, n), g in metal.items():
            if not lo <= z[lid] <= hi:
                continue
            if n == v.net_id:
                contact = g.intersection(new).length
                _check(
                    math.isclose(contact, new.length, rel_tol=1e-6)
                    if exact[lid, n].intersection(old).length > 0
                    else contact == 0,
                    "Palace barrel connectivity changed",
                )
            else:
                _check(g.disjoint(sh.Polygon(new)), "Palace barrel clearance lost")
    for p in pads:
        key = p.layer_ids[0], p.net_id
        land = polygon(p.polygon)
        before = exact[key].intersection(land).area
        after = metal[key].intersection(land).area
        _check(before and abs(after / before - 1) < 0.01, "Palace port contact area changed")
    notes.append(
        f"Barrels retained {len(vias)}, excluded {len(dc.via_barrels) - len(vias)}, "
        f"refaceted {len(rims)} at {sides} sides. Foil islands retained "
        f"{sum(len(sh.get_parts(g)) for g in metal.values())}, excluded {removed} outside plates."
    )
    return metal, vias, rims


def _barrel_rim(via, z, metal):
    """Use the cut boundary itself if only higher-resolution fab sheets are available."""
    rim = sh.normalize(polygon(via.barrel_ring_polygon)).exterior
    low, high = sorted((z[via.start_layer_id], z[via.end_layer_id]))
    point = sh.Point(via.center.x_nm, via.center.y_nm)
    for (lid, net), foil in metal.items():
        if (
            net != via.net_id
            or not low <= z[lid] <= high
            or foil.distance(point) > via.drill_diameter_nm / 2 + 1
        ):
            continue
        if foil.intersection(rim).length:
            continue
        for part in sh.get_parts(foil):
            if not part.area:
                continue
            for hole in part.interiors:
                if sh.Polygon(hole).covers(point) and all(
                    abs(math.hypot(x - point.x, y - point.y) - via.drill_diameter_nm / 2) <= 1
                    for x, y in hole.coords
                ):
                    rim = sh.normalize(sh.Polygon(hole)).exterior
                    break
    return rim


def _reachable(pad, z, metal, vias, contacts, rims):
    """Only return foil islands connected to the drive, including plated layer transitions."""
    islands = [
        (lid, g)
        for (lid, net), shape in metal.items()
        if net == pad.net_id
        for g in sh.get_parts(shape)
        if g.area
    ]
    active = {
        i
        for i, (lid, g) in enumerate(islands)
        if lid == pad.layer_ids[0]
        and any(
            g.buffer(1e-5).covers(edge) and g.intersection(polygon(pad.polygon)).area for edge in contacts
        )
    }
    _check(active, "Drive does not land on a connected solver foil")
    links = []
    for via in vias:
        if via.net_id != pad.net_id:
            continue
        rim = rims.get(via.drill_id) or _barrel_rim(via, z, metal)
        low, high = sorted((z[via.start_layer_id], z[via.end_layer_id]))
        links.append(
            {i for i, (lid, g) in enumerate(islands) if low <= z[lid] <= high and g.intersection(rim).length}
        )
    while True:
        n = len(active)
        for link in links:
            if active & link:
                active.update(link)
        if len(active) == n:
            return [islands[i] for i in sorted(active)]


def _launch_halo(pads, z):
    # Five launch-to-adjacent-foil spacings localize the fringing field
    # without charging every port for unrelated deep layers.
    _check(len(set(z.values())) >= 2, "Missing PDN reference layer")
    return 5 * min(abs(z[p.layer_ids[0]] - h) for p in pads for h in z.values() if h != z[p.layer_ids[0]])


def _port(pads, z, metal, *, exact=None, vias=(), anchor_nm=None, rims=None):
    """Close the loop across a remote rail cross section, never across the driven lands."""
    drive, direction = _drive(pads, z, metal if exact is None else exact)
    # Curved contacts can span many edges, in either winding and starting at any vertex.
    transverse = 1 if direction[0] else 0
    contacts = [
        sh.LineString([a[:2], b[:2]])
        for a, b in zip(drive, drive[1:] + drive[:1])
        if a[2] == b[2] and (direction[2] or a[transverse] != b[transverse])
    ]
    if anchor_nm is None:
        anchor_nm = _launch_halo(pads, z)
    if math.isfinite(anchor_nm):
        window = sh.union_all([polygon(p.polygon) for p in pads]).envelope.buffer(anchor_nm, join_style=2)
        metal = {key: g.intersection(window) for key, g in metal.items() if g.intersects(window)}
    rails = [_reachable(p, z, metal, vias, contacts, rims or {}) for p in pads]
    lands = sh.union_all([polygon(p.polygon) for p in pads])
    candidates = []
    for la, a in rails[0]:
        for lb, b in rails[1]:
            if la != lb:
                # The farthest usable edge of the overlapping rail pair models a shorted load.
                for part in sh.get_parts(a.intersection(b)):
                    if not part.area:
                        continue
                    for axis in (0, 1):
                        for value in part.bounds[axis::2]:
                            for segment in _slice(part, axis, value):
                                line = sh.LineString([segment.coords[0], segment.coords[-1]])
                                if not a.covers(line) or not b.covers(line):
                                    continue
                                distance = line.distance(lands)
                                if distance > 0 and _vertical_clear(line, z[la], z[lb], z, metal):
                                    candidates.append((distance, line.length, la, lb, line))
            elif direction[2] == 0:
                # Parallel coplanar rails: close the gap at their remote common end.
                axis = 0 if direction[0] else 1
                along = 1 - axis
                low = max(a.bounds[along], b.bounds[along])
                high = min(a.bounds[along + 2], b.bounds[along + 2])
                width = min(float(np.ptp([p[along] for p in drive])), (high - low) / 4)
                if width <= 0:
                    continue
                for middle in (low + width / 2, high - width / 2):
                    for u in _slice(a, along, middle):
                        for v in _slice(b, along, middle):
                            left, right = sorted((u, v), key=lambda g: g.bounds[axis])
                            ends = left.bounds[axis + 2], right.bounds[axis]
                            if ends[0] >= ends[1]:
                                continue
                            contacts = [
                                sh.LineString(
                                    [
                                        (x, y) if axis == 0 else (y, x)
                                        for y in (middle - width / 2, middle + width / 2)
                                    ]
                                )
                                for x in ends
                            ]
                            if not all(a.covers(e) or b.covers(e) for e in contacts):
                                continue
                            gap = sh.Polygon([*contacts[0].coords, *list(contacts[1].coords)[::-1]])
                            distance = gap.distance(lands)
                            if distance > 0 and all(
                                not g.intersection(gap).area for (lid, _), g in metal.items() if lid == la
                            ):
                                candidates.append((distance, width, la, lb, gap))
    _check(candidates, "No remote supply/return termination on connected rails")
    _, _, la, lb, shape = max(candidates, key=lambda item: item[:4])
    if la == lb:
        closure = [(*pt, z[la]) for pt in list(shape.exterior.coords)[:-1]]
    else:
        closure = _vertical(shape, z[la], z[lb], z, metal)
    return closure, drive, direction


def _contact_lines(contacts, tol=1e-6):
    """Group straight spans, using the longest baseline to test all endpoints."""

    def baseline(points):
        return max(combinations(points, 2), key=lambda pair: math.dist(*pair))

    groups = sorted(sorted(c.coords) for c in contacts)
    # Restart after a merge: a longer baseline can make another group fit.
    while True:
        for i, j in combinations(range(len(groups)), 2):
            points = sorted(set(groups[i]) | set(groups[j]))
            a, b = baseline(points)
            dx, dy = b[0] - a[0], b[1] - a[1]
            limit = tol * math.hypot(dx, dy)
            if all(abs(dx * (y - a[1]) - dy * (x - a[0])) <= limit for x, y in points):
                groups[i] = points
                del groups[j]
                break
        else:
            return sorted(baseline(points) for points in groups)


def _foil_cut(part, points):
    xmin, ymin, xmax, ymax = part.bounds
    (x0, y0), (x1, y1) = points
    margin = max(1.0, 0.01 * max(xmax - xmin, ymax - ymin))
    if x0 == x1:
        return sh.LineString([(x0, ymin - margin), (x0, ymax + margin)])
    if y0 == y1:
        return sh.LineString([(xmin - margin, y0), (xmax + margin, y0)])

    dist = math.dist(*points)
    ux, uy = (x1 - x0) / dist, (y1 - y0) / dist
    mx, my = (x0 + x1) / 2, (y0 + y1) / 2
    half = 2.0 * (math.hypot(xmax - xmin, ymax - ymin) + 1.0)
    return sh.LineString([(mx - half * ux, my - half * uy), (mx + half * ux, my + half * uy)])


def _trim_corner_roundoff(cut, bounds, roundoff):
    # Extending a diagonal can move its intersection a few ULPs off a box
    # corner. End the cut there to avoid a microscopic exterior edge. Never
    # insert intermediate vertices or move a cut towards a hole.
    a, b = cut.coords
    if a[0] == b[0] or a[1] == b[1]:
        return cut
    xmin, ymin, xmax, ymax = bounds
    if a[1] > b[1]:
        ymin, ymax = ymax, ymin
    left, right = (xmin, ymin), (xmax, ymax)
    return sh.LineString(
        [
            left if cut.distance(sh.Point(left)) <= roundoff else a,
            right if cut.distance(sh.Point(right)) <= roundoff else b,
        ]
    )


def _covered_by_rings(contact, rings, tol):
    """Cover a straight contact by intervals within Euclidean distance tol of ring edges."""
    (ax, ay), (bx, by) = contact.coords
    length = math.hypot(bx - ax, by - ay)
    ux, uy = (bx - ax) / length, (by - ay) / length

    def local(point):
        x, y = point[0] - ax, point[1] - ay
        return x * ux + y * uy, y * ux - x * uy

    def reach(d):
        return math.sqrt(max(0.0, tol * tol - d * d))

    intervals = []
    for ring in rings:
        for (sp, dp), (sq, dq) in pairwise(map(local, ring.coords)):
            if sp > sq:
                sp, sq, dp, dq = sq, sp, dq, dp
            ds, dd = sq - sp, dq - dp
            if dd == 0:
                if abs(dp) > tol:
                    continue
                lo, hi = sp - reach(dp), sq + reach(dq)
            else:
                t0, t1 = sorted(((-tol - dp) / dd, (tol - dp) / dd))
                t0, t1 = max(0.0, t0), min(1.0, t1)
                if t0 > t1:
                    continue
                # On an oblique edge the extreme disks can touch the contact
                # inside the clipped span. Clamp both tangencies to its ends.
                tangent = math.copysign(tol * ds / math.hypot(ds, dd), dd)
                left = min(t1, max(t0, (-tangent - dp) / dd))
                right = min(t1, max(t0, (tangent - dp) / dd))
                lo = sp + left * ds - reach(dp + left * dd)
                hi = sp + right * ds + reach(dp + right * dd)
            if hi >= 0 and lo <= length:
                intervals.append((max(0.0, lo), min(length, hi)))

    covered = 0.0
    for lo, hi in sorted(intervals):
        if lo > covered:
            return False
        covered = max(covered, hi)
        if covered >= length:
            return True
    return False


def _edge_distance(point, a, b):
    """Distance to a finite edge in coordinates relative to its first vertex."""
    x, y = point[0] - a[0], point[1] - a[1]
    dx, dy = b[0] - a[0], b[1] - a[1]
    dot = x * dx + y * dy
    if dot <= 0:
        return math.hypot(x, y)
    if dot >= dx * dx + dy * dy:
        return math.dist(point, b)
    return abs(x * dy - y * dx) / math.hypot(dx, dy)


def _has_sliver(faces, tol):
    return any(2.0 * p.area <= max(1e-6, 4.0 * tol) * p.length for p in faces)


def _check_foil_coverage(part, faces, tol):
    """Require a conformal partition with no missing copper."""
    _check(
        all(p.geom_type == "Polygon" and p.is_valid and p.area > 0 for p in faces),
        "Invalid Palace foil face",
    )
    _check(sh.coverage_is_valid(faces), "Missing or nonconformal Palace foil split")
    # A valid coverage can still omit a polygon discarded by the splitter.
    try:
        merged = sh.coverage_union_all(faces)
    except sh.errors.GEOSException as exc:
        raise AssumptionViolation(HypothesisId.H10, "Invalid Palace foil coverage union") from exc
    _check(
        isinstance(merged, sh.Polygon) and merged.is_valid and len(merged.interiors) == len(part.interiors),
        "Palace foil split changed copper area or topology",
    )
    if not merged.equals(part):
        # Only new intersections can have moved. Original vertices have
        # distance zero by construction, even on a highly faceted rim.
        ulp = math.ulp(max(1.0, *map(abs, part.bounds)))
        part_verts = set(map(tuple, sh.get_coordinates(part)))
        merged_verts = set(map(tuple, sh.get_coordinates(merged)))
        edges = [edge for ring in (part.exterior, *part.interiors) for edge in pairwise(ring.coords)]
        _check(
            part_verts <= merged_verts
            and all(
                any(_edge_distance(v, a, b) <= 4 * ulp for a, b in edges) for v in merged_verts - part_verts
            )
            and part.symmetric_difference(merged).area <= max(1e-12, 4 * ulp * part.length),
            "Palace foil split changed copper area",
        )
    _check(len(faces) > 1, "Missing Palace foil split")
    _check(not _has_sliver(faces, tol), "Palace foil split created a sliver")


def _common_seam(part, contacts, tol, roundoff):
    """Try one centered seam when extending nearly collinear spans creates a sliver."""
    points = sorted({p for contact in contacts for p in contact.coords})
    a, b = max(combinations(points, 2), key=lambda pair: math.dist(*pair))
    length = math.dist(a, b)
    nx, ny = (a[1] - b[1]) / length, (b[0] - a[0]) / length
    offsets = [(x - a[0]) * nx + (y - a[1]) * ny for x, y in points]
    # The projection subtracts terms as large as the baseline. Allow one
    # ULP there, but never widen the band a single seam can cover.
    low, high = min(offsets), max(offsets)
    if max(-low, high) > tol + math.ulp(length) or high - low > 2 * tol:
        return None
    shift = (low + high) / 2
    cut = _foil_cut(part, [(x + shift * nx, y + shift * ny) for x, y in (a, b)])
    # Only snap corners if the resulting segment still leaves room for
    # noding. The final face checks always use the original contacts.
    trimmed = _trim_corner_roundoff(cut, part.bounds, roundoff)
    if all(_edge_distance(p, *trimmed.coords) <= tol - roundoff for p in points):
        return trimmed
    return cut


def _split_foil(part, contacts):
    scale = max(1.0, max(map(abs, part.bounds)))
    tol = max(1e-6, 64.0 * math.ulp(scale))
    _check(all(c.length > 0 for c in contacts), "Underflow in Palace foil contact length")
    rim = [part.exterior, *part.interiors]
    active = [c for c in contacts if not _covered_by_rings(c, rim, tol)]
    if not active:
        return [part.normalize()]
    merge_tol = 0.5 * tol  # Reserve the rest for extension, corner trimming and noding.
    roundoff = 4.0 * math.ulp(scale)
    cuts = [
        _trim_corner_roundoff(_foil_cut(part, points), part.bounds, roundoff)
        for points in _contact_lines(active, merge_tol)
    ]
    # Node both cuts and the foil boundary together, even in hole-free regions.
    faces = list(split(part, sh.MultiLineString(cuts)).geoms)
    if len(cuts) > 1 and _has_sliver(faces, tol):
        common = _common_seam(part, active, tol, roundoff)
        if common is not None:
            faces = list(split(part, common).geoms)
    _check_foil_coverage(part, faces, tol)

    boundaries = [[face.exterior, *face.interiors] for face in faces]
    rings = [ring for boundary in boundaries for ring in boundary]
    for contact in active:
        _check(_covered_by_rings(contact, rings, tol), "Embedded or uncovered Palace foil contact")
        for face, boundary in zip(faces, boundaries, strict=True):
            if face.relate_pattern(contact, "T********"):
                _check(
                    all(
                        _covered_by_rings(sh.LineString([a, b]), boundary, tol)
                        for line in _segments(face.intersection(contact))
                        for a, b in pairwise(line.coords)
                        if a != b
                    ),
                    "Embedded Palace foil contact",
                )
    return sh.normalize(sh.GeometryCollection(faces)).geoms


def _foil_faces(shape, height, bridges):
    """Make vertical closure and drive contacts explicit seams on perforated foils.

    OCC can otherwise leave a duplicate face over an embedded contact edge.
    """
    contacts = []
    for bridge in bridges:
        levels = {pt[2] for pt in bridge}
        if len(levels) == 2 and height in levels:
            ends = [pt[:2] for pt in bridge if pt[2] == height]
            if len(ends) == 2 and ends[0] != ends[1]:
                contacts.append(sh.LineString(ends))

    for part in sh.get_parts(sh.normalize(shape)):
        if not part.area:
            continue
        # contains excludes contacts lying entirely on an existing boundary.
        # Clipping at the fixed window can put a contact endpoint a few
        # ULPs beyond a sloped edge of the original, larger foil.
        active = (
            [
                c
                for c in contacts
                if part.contains(c)
                or (part.contains(c.interpolate(0.5, normalized=True)) and part.buffer(1e-5).covers(c))
            ]
            if part.interiors
            else []
        )
        if not active:
            yield part
            continue
        yield from _split_foil(part, active)


def _mesh(
    gmsh, folder, board, mask, metal, z, nets, bridges, size, canonical, *, domain_scale=1.0, rims=None
):
    """Conformal sheet PEC model in mm. Attribute 2 encloses the surrounding air."""
    model = gmsh.model
    occ = model.occ

    def curve(coords):
        ids = [occ.addPoint(*(v * 1e-6 for v in xyz)) for xyz in coords]
        return occ.addCurveLoop([occ.addLine(a, b) for a, b in zip(ids, ids[1:] + ids[:1])])

    def face(poly, height):
        return occ.addPlaneSurface(
            [
                curve([(x, y, height) for x, y in list(r.coords)[:-1]])
                for r in (poly.exterior, *poly.interiors)
            ]
        )

    gmsh.initialize()
    try:
        model.add("pdn")
        for k, v in OPTIONS.items():
            gmsh.option.setNumber(k, v)
        x, y, X, Y = np.array(mask.bounds) * 1e-6
        margin = max(X - x, Y - y)
        air = occ.addBox(
            x - margin,
            y - margin,
            min(z.values()) * 1e-6 - margin,
            X - x + 2 * margin,
            Y - y + 2 * margin,
            (max(z.values()) - min(z.values())) * 1e-6 + 2 * margin,
        )
        tools = []
        roles = []
        materials = {1: 1.0}
        for layer in sheet_stack(board)[1]:
            _check(layer.er_ppm, "Missing Palace dielectric")
            attr = 10 + layer.layer_id
            materials[attr] = layer.er_ppm * 1e-6
            for part in sh.get_parts(mask):
                if not part.area:
                    continue
                base = face(part, layer.z_bottom_nm)
                solids = occ.extrude([(2, base)], 0, 0, layer.thickness_nm * 1e-6)
                tools.append(next(s for s in solids if s[0] == 3))
                roles.append(attr)

        def sheet(tag, net):
            tools.append((2, tag))
            roles.append(3 + nets.index(net) if net in nets else 7)

        for via in canonical.solver_views.dc_view.via_barrels:
            ring = sh.normalize(polygon(via.barrel_ring_polygon))
            if not mask.intersects(ring):
                continue
            _check(mask.covers(ring), "ROI cuts via")
            coords = list(((rims or {}).get(via.drill_id) or _barrel_rim(via, z, metal)).coords)
            for a, b in zip(coords, coords[1:]):
                sheet(
                    occ.addPlaneSurface(
                        [
                            curve(
                                [
                                    (*p, z[lid])
                                    for lid, pair in [
                                        (via.start_layer_id, (a, b)),
                                        (via.end_layer_id, (b, a)),
                                    ]
                                    for p in pair
                                ]
                            )
                        ]
                    ),
                    via.net_id,
                )
        # First partition the dielectric stack along the continuous barrels.
        # Coincident hole loops and wall faces in one OCC boolean can produce
        # overlapping copies of the same dielectric volume.
        _budget(len(occ.getEntities(0)))
        _, mapping = occ.fragment([(3, air)], tools)
        entities = sorted({entity for group in mapping for entity in group})
        tools = []
        for (lid, net), shape in metal.items():
            for part in _foil_faces(shape, z[lid], bridges):
                sheet(face(part, z[lid]), net)
        for i, bridge in enumerate(bridges):
            tools.append((2, occ.addPlaneSurface([curve(bridge)])))
            roles.append(5 + i)
        _budget(len(occ.getEntities(0)))
        _, final = occ.fragment(entities, tools)
        remap = dict(zip(entities, final[: len(entities)], strict=True))
        mapping = [[child for parent in group for child in remap.get(parent, [parent])] for group in mapping]
        mapping.extend(final[len(entities) :])
        occ.synchronize()
        expected_volume = (
            (X - x + 2 * margin)
            * (Y - y + 2 * margin)
            * ((max(z.values()) - min(z.values())) * 1e-6 + 2 * margin)
        )
        _check(
            math.isclose(
                sum(occ.getMass(3, t) for _, t in model.getEntities(3)), expected_volume, rel_tol=1e-8
            ),
            "Overlapping or missing Palace volume",
        )
        _budget(len(model.getEntities(0)))
        groups = {}
        for attr, parts in zip(roles, mapping[1:], strict=True):
            _check(parts, "Lost OCC region")
            groups.setdefault(attr, set()).update(parts)
        volumes = set(mapping[0])
        outer = model.getBoundary(sorted(volumes), oriented=False)
        groups[2] = set(outer)
        groups[1] = volumes.difference(*(groups[a] for a in materials if a != 1))
        for attr, parts in groups.items():
            model.addPhysicalGroup(3 if attr in materials else 2, sorted(tag for _, tag in parts), attr)
            if 3 <= attr <= 7:
                model.mesh.setSize(model.getBoundary(sorted(parts), combined=False, recursive=True), size)
        gmsh.option.setNumber("Mesh.MeshSizeMax", margin / 3)
        gmsh.option.setNumber("Mesh.MeshSizeFactor", domain_scale)
        if rims:
            # Local edge lengths on the via walls need not propagate into
            # the entire air volume. Bound dielectric spacing independently.
            gmsh.option.setNumber("Mesh.MeshSizeExtendFromBoundary", 0)
            field = model.mesh.field.add("Box")
            for key, value in dict(
                XMin=x,
                XMax=X,
                YMin=y,
                YMax=Y,
                ZMin=min(z.values()) * 1e-6,
                ZMax=max(z.values()) * 1e-6,
                VIn=size,
                VOut=margin / 3,
                Thickness=size,
            ).items():
                model.mesh.field.setNumber(field, key, value)
            model.mesh.field.setAsBackgroundMesh(field)
        try:
            model.mesh.generate(3)
        except Exception as exc:
            raise AssumptionViolation(HypothesisId.H10, "Palace volume meshing failed") from exc
        # Reject orphan conductor triangles before MFEM reads the mesh.
        if rims:
            nodes = {node for block in model.mesh.getElements(3)[2] for node in block}
            for attr, parts in groups.items():
                if 3 <= attr <= 7:
                    for _, tag in parts:
                        triangles = model.mesh.getElements(2, tag)[2]
                        _check(
                            len(triangles) and all(nodes.issuperset(ids) for ids in triangles),
                            "Detached Palace foil mesh",
                        )
        # Meshing may split a port, but cannot change its total current-carrying area.
        for role, vertices in enumerate(bridges, 5):
            points = np.array(vertices) * 1e-6
            # Vector area of a planar polygon, independent of orientation and vertex count.
            points -= points[0]
            expected = 0.5 * np.linalg.norm(np.cross(points, np.roll(points, -1, axis=0)).sum(axis=0))
            actual = sum(occ.getMass(2, tag) for _, tag in groups[role])
            _check(expected > 0 and math.isclose(actual, expected, rel_tol=1e-7), "Invalid fragmented port")
        try:
            gmsh.write(str(folder / "case.msh"))
        except Exception as exc:  # Gmsh raises a plain Exception containing the absolute path.
            raise InfraViolation("IV-OUTAGE", "Palace mesh export failed") from exc
        return materials, 7 in groups
    finally:
        gmsh.finalize()


def _matrix(folder, key, n):
    file = folder / "postpro" / f"terminal-{key}.csv"
    unit = "H" if key == "M" else "F"
    _check(file.exists(), f"Missing {file.name}")
    lines = file.read_text().splitlines()
    _check(len(lines) >= n + 1, f"Truncated {file.name}")
    header = lines[0].replace(" ", "")
    _check(
        header == "i," + ",".join(f"{key}[i][{i}]({unit})" for i in range(1, n + 1)), "Wrong units or indices"
    )
    try:
        raw = np.loadtxt(file, delimiter=",", skiprows=1, ndmin=2)
    except ValueError as exc:
        raise AssumptionViolation(HypothesisId.H10, f"Malformed {file.name}") from exc
    _check(raw.shape == (n, n + 1) and np.array_equal(raw[:, 0], np.arange(1, n + 1)), "Wrong matrix rows")
    mat = raw[:, 1:]
    _check(
        np.isfinite(mat).all()
        and np.allclose(mat, mat.T, rtol=1e-6, atol=0)
        and np.linalg.eigvalsh(mat).min() > 0,
        "Nonreciprocal or indefinite Palace matrix",
    )
    if key == "M":
        return float(mat[0, 0])
    _check(mat[0, 1] <= 0 and min(mat.sum(axis=1)) >= -1e-9 * max(mat.diagonal()), "Invalid Maxwell matrix")
    d = np.array([1.0, -1.0])
    return float(1 / (d @ np.linalg.solve(mat, d)))


def _run(binary, folder, materials, other, direction, magnetic, order):
    kind = "Magnetostatic" if magnetic else "Electrostatic"
    ground = [2]  # Attribute 7 is unrelated metal, never a PDN reference.
    if magnetic:
        bc = dict(
            PEC=dict(Attributes=ground + [3, 4, 5]),
            SurfaceCurrent=[dict(Index=1, Attributes=[6], Direction=direction)],
        )
    else:
        bc = dict(
            Ground=dict(Attributes=ground), Terminal=[dict(Index=i, Attributes=[2 + i]) for i in (1, 2)]
        )
    prop = "Permeability" if magnetic else "Permittivity"
    config = dict(
        Problem=dict(Type=kind, Output="postpro", Verbose=2),
        Model=dict(Mesh="case.msh", L0=0.001),
        Domains=dict(
            Materials=[{"Attributes": [k], prop: 1.0 if magnetic else v} for k, v in materials.items()]
        ),
        Boundaries=bc,
        Solver=dict(
            Order=order,
            # Full assembly for low-order CPU systems avoids applying
            # repeated element kernels throughout the Krylov iteration.
            PartialAssemblyOrder=3,
            Device="CPU",
            Linear=dict(Type="AMS" if magnetic else "BoomerAMG", KSPType="CG", Tol=1e-9, MaxIts=500),
            **{kind: dict(InactivePorts="Open") if magnetic else {}},
        ),
    )
    (folder / "case.json").write_text(json.dumps(config, sort_keys=True))
    proc = subprocess.run(
        [str(binary), "case.json"],
        cwd=folder,
        env={**os.environ, **THREADS},
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    (folder / "palace.log").write_text(proc.stdout)
    count = 1 if magnetic else 2
    _check(
        proc.returncode == 0
        and proc.stdout.count("PCG solver converged in ") >= count
        and "failed to converge" not in proc.stdout.lower(),
        f"Palace convergence failure in {folder.name}",
    )
    return _matrix(folder, "M" if magnetic else "C", count)


def _extract(board, canonical, port, mode, *, halo_scale=1.0):
    mode = FidelityMode(mode)
    nets = (port.supply_net_id, port.return_net_id)
    _check(nets[0] != nets[1], "Identical PDN rails")
    groups = [
        terminal_group(board, canonical, t, n) for t, n in zip((port.pos_terminal, port.neg_terminal), nets)
    ]
    landings = [pad for group in groups for pad in group]
    candidates = contact_pairs(groups)
    pads = candidates[0]
    full_metal = metal = sheets(canonical)
    layers = {layer.layer_id: layer for layer in board.stackup.layers if layer.kind == "copper"}
    validate_landings(board, canonical, landings, metal)
    crop = None
    delta = 0.0
    notes = ["Estimated errors in percent."]
    if mode == FidelityMode.TWO_D_ONLY:
        cap, loop, resistance = _plates(board, metal, nets, pads, layers)
        backend = "Parallel plates and partial via inductance"
        notes.append("Equivalent plane squares, nearest supply and return vias, no fringing.")
    else:
        check_geometry(board, canonical)
        z, _ = sheet_stack(board)
        _check(math.isfinite(halo_scale) and halo_scale >= 1, "Invalid PDN halo scale")
        halo = _launch_halo(landings, z)
        crop, mask = domain(
            board, landings, mode, "PDN " + port.port_id, math.ceil(halo * halo_scale), pdn_port=port
        )
        exact = {k: g.intersection(mask) for k, g in metal.items() if g.intersects(mask)}
        metal, vias, rims = _mesh_geometry(canonical, mask, exact, landings, nets, z, notes)
        crop = crop.model_copy(update={"included_net_ids": sorted({n for _, n in metal})})
        _budget(
            sum(
                sum(
                    len(r.coords) - 1
                    for part in sh.get_parts(g)
                    if part.area
                    for r in (part.exterior, *part.interiors)
                )
                for g in metal.values()
            )
        )
        for pads in candidates:
            try:
                closure, drive, direction = _port(
                    pads,
                    z,
                    metal,
                    exact=exact,
                    vias=vias,
                    rims=rims,
                    anchor_nm=halo if mode != FidelityMode.FULL_3D else math.inf,
                )
            except AssumptionViolation:
                if pads == candidates[-1]:
                    raise
                continue
            break
        try:
            import palace_solver
            import gmsh

            binary = Path(palace_solver.binary_path()).absolute()
            if not os.access(binary, os.X_OK):
                raise FileNotFoundError(binary)
        except (ImportError, OSError, RuntimeError) as exc:
            raise InfraViolation("IV-OUTAGE", "Missing Palace/Gmsh") from exc
        notes.append(
            f"Remote PEC load closure at {closure} nm. "
            "Unrelated metal has no PEC or ground constraint. PEC sheets omit DC loss."
        )
        backend = PALACE_BACKEND
        resistance = None
        size = min(math.sqrt(polygon(p.polygon).area) for p in pads) * 1e-6 / 4
        if not direction[2]:
            # A curved rim can limit the current strip to a small fraction
            # of the pad diameter. Resolve the strip on the first mesh.
            size = min(size, min(np.ptp(np.asarray(drive)[:, :2], axis=0)) * 1e-6)
        previous = None
        # First raise polynomial order, then refine the conductor mesh. If
        # either observable still drifts, halve the spacing throughout the
        # dielectric and air as well, then refine the conductors once more.
        # Effective conductor size factors are 1, 1, .65, .5 and .325.
        refinements = (
            (1, 1.0, 1.0),
            (2, 1.0, 1.0),
            (2, 0.65, 1.0),
            (2, 1.0, 0.5),
            (2, 0.65, 0.5),
        )
        if rims and mode != FidelityMode.FULL_3D:
            # On perforated boards the geometry already resolves the bore
            # walls. Compare quadratic solutions on independent h meshes.
            spans = np.ptp(np.asarray(drive), axis=0)
            size = min(0.35, min(spans[spans > 0]) * 1e-6)
            refinements = [(2, 0.75**i, 1.0) for i in range(4)]
        try:
            # Gmsh uses process-global state. Mesh serially on the main
            # thread, overlapping only the independent, single-rank solves
            # in separate directories within the worker's two CPU limit.
            with (
                tempfile.TemporaryDirectory(prefix="palace-") as tmp,
                ThreadPoolExecutor(max_workers=2 if rims else 1) as pool,
            ):
                root = Path(tmp)
                for step, (order, scale, domain_scale) in enumerate(refinements):
                    solves = []
                    for magnetic in (False, True):
                        folder = root / f"{step}-{'M' if magnetic else 'C'}"
                        folder.mkdir()
                        materials, other = _mesh(
                            gmsh,
                            folder,
                            board,
                            mask,
                            metal,
                            z,
                            nets,
                            [closure, drive] if magnetic else [],
                            size * scale,
                            canonical,
                            domain_scale=domain_scale,
                            rims=rims,
                        )
                        solves.append(
                            pool.submit(_run, binary, folder, materials, other, direction, magnetic, order)
                        )
                    values = [solve.result() for solve in solves]
                    cap, loop = values
                    if previous:
                        delta = 100 * max(abs(a / b - 1) for a, b in zip(previous, values))
                        if delta < 1:
                            break
                    previous = values
        except OSError as exc:
            raise InfraViolation("IV-OUTAGE", "Palace workspace I/O failed") from exc
        _check(delta < 1, f"Palace refinement shift {delta:.4g}%")
        notes.append(f"Maximum capacitance/inductance shift {delta:.6g}% across final refinements.")
    dim = 50.0 if crop is None else 5.0
    num = delta if crop else 5.0
    assumed = any(a.code == "ASSUMED_DIELECTRIC" for a in board.preflight_audit)
    e_input = 10.0 if assumed else 5.0
    if assumed:
        notes.append("ASSUMED_DIELECTRIC from offline input. Estimated input uncertainty doubled.")
    return PdnExtraction(
        port_id=port.port_id,
        observable_key=f"pdn:{port.port_id}",
        supply_net_id=nets[0],
        return_net_id=nets[1],
        verdict=Verdict.VERIFIED if crop else Verdict.INCONCLUSIVE,
        fidelity_mode=mode,
        executed_fidelity_mode=mode,
        solver_backend=backend,
        l_loop_h=loop,
        c_diff_f=cap,
        r_dc_ohm=resistance,
        **_decap_paths(board, port, pads, full_metal, layers, notes),
        ports_clipped_div_js_zero=bool(crop),
        mpi_threads_per_rank=1,
        convergence_delta_pct=delta,
        crop_box=crop,
        notes=notes,
        impedance_error_bounds=ErrorDecomposition(
            e_numerical=num,
            e_model=10.0,
            e_dimensional=dim,
            e_input=e_input,
            e_total=math.hypot(num, 10, dim, e_input),
            unit="%",
        ),
    )


def extract_pdn_ports(
    board, canonical, *, fidelity_mode=FidelityMode.TWO_D_PLUS_3D_ROI, halo_scale=1.0
) -> list[PdnExtraction]:
    """Scale the outer ROI for sensitivity checks without moving the remote load."""
    return [
        _extract(board, canonical, p, fidelity_mode, halo_scale=halo_scale) for p in board.contract.pdn_ports
    ]
