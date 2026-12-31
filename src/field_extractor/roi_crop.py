"""Integer ROI selection and common geometry for the two 3D adapters."""

from math import isqrt

import shapely as sh

from common_primitives.pads import pad_shapely_nm
from schemas.errors import AssumptionViolation, FidelityMode, HypothesisId
from schemas.field_model import CropBoxNm


def _require(ok):
    if not ok:
        raise AssumptionViolation(HypothesisId.H06, "Invalid or degenerate integer ROI geometry")


def _bounds(points):
    _require(points is not None)
    xy = [(p.x_nm, p.y_nm) if hasattr(p, "x_nm") else p for p in points]
    _require(
        xy
        and all(isinstance(p, (tuple, list)) and len(p) == 2 and all(type(v) is int for v in p) for p in xy)
    )
    x, y = zip(*xy)
    return min(x), min(y), max(x), max(y)


def _grow(b, r):
    return b[0] - r, b[1] - r, b[2] + r, b[3] + r


def _union(a, b):
    return min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])


def _touch(a, b):
    return all(a[i] <= b[i + 2] and b[i] <= a[i + 2] for i in (0, 1))


def _pad_bounds(p):
    if p.polygon:
        return _bounds(p.polygon)
    w, h = p.width_nm, p.height_nm
    if p.rotation_mdeg % 90000:
        w = h = isqrt(w * w + h * h) + 1
    elif p.rotation_mdeg % 180000:
        w, h = h, w
    x, y = p.center.x_nm, p.center.y_nm
    dx, dy = (w + 1) // 2, (h + 1) // 2
    return x - dx, y - dy, x + dx, y + dy


def _drill_bounds(d):
    radius = (max(d.pad_diameter_nm, d.drill_diameter_nm) + 1) // 2
    bounds = _grow(_bounds([d.center]), radius)
    return _union(bounds, _bounds(d.slot_outline)) if d.slot_outline else bounds


def _metal(p):
    if p.polygon:
        return _bounds(p.polygon)
    _require(p.start and p.end and p.width_nm)
    b = _bounds([p.start, p.end])
    if p.kind == "arc":
        # Conservative full circumcircle, rounding outwards without a float conversion.
        _require(p.mid)
        x, y = p.start.x_nm, p.start.y_nm
        u, v = p.mid.x_nm - x, p.mid.y_nm - y
        s, t = p.end.x_nm - x, p.end.y_nm - y
        d = 2 * (u * t - v * s)
        _require(d)
        a, b2 = u * u + v * v, s * s + t * t
        cx, cy = a * t - b2 * v, b2 * u - a * s
        r = isqrt(cx * cx + cy * cy) // abs(d) + 2
        b = _grow(_bounds([(x + cx // d, y + cy // d)]), r)
    return _grow(b, (p.width_nm + 1) // 2)


def compute_roi_crop_box(
    board, *, target_points_nm, halo_nm, trigger_reason, coupled_decay_nm=None
) -> CropBoxNm:
    _require(
        type(halo_nm) is int and halo_nm >= 0 and isinstance(trigger_reason, str) and trigger_reason.strip()
    )
    _require(coupled_decay_nm is None or type(coupled_decay_nm) is int and coupled_decay_nm >= 0)
    target = _bounds(target_points_nm)
    outline = _bounds(board.outline.outer_ring)
    _require(_touch(target, outline))
    crop = _grow(target, halo_nm)
    _require(crop[0] < crop[2] and crop[1] < crop[3])
    decay = halo_nm if coupled_decay_nm is None else coupled_decay_nm
    search = _grow(target, decay)
    objects = []
    pads = {}
    for comp in board.components:
        if not (comp.dissipation_uw or comp.is_shield or comp.pads):
            continue
        body = _bounds([comp.center, *comp.body_outline])
        for pad in comp.pads:
            pads[pad.pad_id] = pad
            body = _union(body, _pad_bounds(pad))
        objects.append((body, comp.component_id, [pad.net_id for pad in comp.pads], True))
    for primitive in board.copper:
        cid = primitive.component_id
        if primitive.kind == "pad" and not primitive.polygon:
            pad = pads.get(primitive.pad_id)
            _require(
                pad
                and cid in (None, pad.component_id)
                and primitive.net_id == pad.net_id
                and primitive.layer_id in pad.layer_ids
            )
            bounds = _pad_bounds(pad)
            cid = pad.component_id
        else:
            bounds = _metal(primitive)
        # Keep short stubs (up to four trace widths plus caps or one decay diameter).
        span = max(bounds[i + 2] - bounds[i] for i in (0, 1))
        local = primitive.kind == "pad" or (
            primitive.kind in ("track", "arc") and span <= max(2 * decay, 5 * (primitive.width_nm or 0))
        )
        objects.append((bounds, cid, [primitive.net_id], local))
    for bounds, _, _, local in objects:
        if local and _touch(search, bounds):
            crop = _union(crop, bounds)
    # A barrel is indivisible. Newly included slots may in turn touch another bore.
    drills = [(_drill_bounds(d), d.component_id, [d.net_id], True) for d in board.drills]
    objects.extend(drills)
    while True:
        previous = crop
        for bounds, _, _, _ in drills:
            if _touch(crop, bounds) or _touch(search, bounds):
                crop = _union(crop, bounds)
        if crop == previous:
            break
    x, y, X, Y = (f(a, b) for a, b, f in zip(crop, outline, (max, max, min, min)))
    _require(x < X and y < Y)
    components, nets = set(), set()
    for bounds, cid, ids, _ in objects:
        if _touch((x, y, X, Y), bounds):
            if cid is not None:
                components.add(cid)
            nets.update(ids)
    return CropBoxNm(
        min_x_nm=x,
        min_y_nm=y,
        max_x_nm=X,
        max_y_nm=Y,
        halo_nm=halo_nm,
        included_component_ids=sorted(components),
        included_net_ids=sorted(nets),
        clipped_to_outline=True,
        trigger_reason=trigger_reason,
    )


def polygon(p):
    def coords(r):
        return [(v.x_nm, v.y_nm) for v in r]

    return sh.Polygon(coords(p.exterior), [coords(h) for h in p.holes])


def pad_footprint(pad):
    """Physical land in nm, using the same facet counts as the fab view."""
    return pad_shapely_nm(pad)


def drill_reaches(drill, layers, lid):
    """Layer IDs need not be in stack order. Include internal barrel contacts."""
    lo, hi = sorted(layers[i].z_bottom_nm for i in (drill.start_layer_id, drill.end_layer_id))
    return lo <= layers[lid].z_bottom_nm <= hi


def sheets(canonical, *, before_drilling=False, match_barrels=False):
    view = canonical.exact_fab_view
    dc = canonical.solver_views.dc_view
    regions = view.post_drill_copper or view.pre_drill_copper
    if before_drilling:
        regions = view.pre_drill_copper
    elif match_barrels and dc.via_barrels and dc.copper_sheets:
        # These sheets are cut with precisely the same faceted bores as the barrel walls.
        regions = dc.copper_sheets
    result = {}
    for r in regions:
        result.setdefault((r.layer_id, r.net_id), []).extend(map(polygon, r.polygons))
    return {key: sh.normalize(sh.union_all(parts)) for key, parts in sorted(result.items())}


def check_geometry(board, canonical):
    if board.board_id != canonical.board_id or board.stackup != canonical.stackup:
        raise AssumptionViolation(HypothesisId.H10, "Board and canonical stackup mismatch")
    if board.drills and not canonical.exact_fab_view.post_drill_copper:
        raise AssumptionViolation(HypothesisId.H10, "Missing post-drill copper")
    view = canonical.solver_views.dc_view
    plated = {
        d.drill_id
        for d in board.drills
        if d.plating_thickness_nm and d.kind in ("via", "pth_pad", "slot_pth")
    }
    if plated and (not view.witness.passed or plated != {v.drill_id for v in view.via_barrels}):
        raise AssumptionViolation(HypothesisId.H10, "Incomplete or unwitnessed plated barrel geometry")


def loss_tangent(layer):
    """Common SI and RF prior. Callers report missing values and raise input uncertainty."""
    return 0.02 if layer.tan_delta_ppm is None else layer.tan_delta_ppm * 1e-6


def terminal_group(board, canonical, tid, net=None):
    pads = [p for p in canonical.topology.resolved_terminals if p.terminal_group_id == tid]
    spec = next((t for t in board.contract.terminals if t.terminal_group_id == tid), None)
    if not pads or len({p.net_id for p in pads}) != 1 or (net is not None and pads[0].net_id != net):
        raise AssumptionViolation(HypothesisId.H10, f"Missing, ambiguous or mismatched terminal {tid}")
    copper = sorted((s for s in board.stackup.layers if s.kind == "copper"), key=lambda s: s.z_bottom_nm)
    sides = {c.component_id: c.side for c in board.components}
    contacts = []
    for pad in sorted(pads, key=lambda p: p.pad_id):
        launch = spec.launch_layer_id if spec else None
        if launch is None:
            if len(pad.layer_ids) == 1:
                launch = pad.layer_ids[0]
            elif pad.component_id in sides and copper:
                launch = copper[-1 if sides[pad.component_id] == "top" else 0].layer_id
        if launch not in pad.layer_ids or not any(s.layer_id == launch for s in copper):
            raise AssumptionViolation(HypothesisId.H10, f"Invalid launch layer on terminal {tid}")
        contacts.append(pad.model_copy(update={"layer_ids": [launch]}))
    return contacts


def contact_pairs(groups):
    """Try the closest physical contacts first. Never place a port at a group centroid."""
    return sorted(
        ((a, b) for a in groups[0] for b in groups[1]),
        key=lambda pair: (
            polygon(pair[0].polygon).distance(polygon(pair[1].polygon)),
            pair[0].pad_id,
            pair[1].pad_id,
        ),
    )


def _pdn_window(board, pads, halo, port, reason):
    """One pass from the specified lands. Never seed growth from a neighbour."""
    components = {p.component_id for p in pads} | set(port.decap_component_ids)
    bounds = _grow(_bounds([v for p in pads for v in p.polygon.exterior]), halo)
    for comp in board.components:
        if comp.component_id in port.decap_component_ids:
            for pad in comp.pads:
                bounds = _union(bounds, _pad_bounds(pad))
    # Test every drill against the same immutable seed. A barrel cut by
    # the final fringe is rejected by the mesh gate, never a new seed.
    crop = bounds
    for drill in board.drills:
        extent = _drill_bounds(drill)
        if _touch(bounds, extent):
            crop = _union(crop, extent)
    # Use the lower-left origin and CCW order of a GEOS envelope. OCC
    # inherits ring order, which affects the Gmsh triangulation.
    mask = sh.box(*crop).envelope.intersection(sh.box(*_bounds(board.outline.outer_ring)))
    _require(mask.area > 0)
    x, y, X, Y = map(int, mask.bounds)
    return CropBoxNm(
        min_x_nm=x,
        min_y_nm=y,
        max_x_nm=X,
        max_y_nm=Y,
        halo_nm=halo,
        included_component_ids=sorted(components),
        included_net_ids=sorted({port.supply_net_id, port.return_net_id}),
        clipped_to_outline=True,
        trigger_reason=reason,
    ), mask


def domain(board, pads, mode, reason, halo, *, pdn_port=None):
    full = mode == FidelityMode.FULL_3D
    if pdn_port is not None and not full:
        crop, mask = _pdn_window(board, pads, halo, pdn_port, reason)
    else:
        points = board.outline.outer_ring if full else [v for p in pads for v in p.polygon.exterior]
        crop = compute_roi_crop_box(
            board, target_points_nm=points, halo_nm=0 if full else halo, trigger_reason=reason
        )
        mask = sh.box(crop.min_x_nm, crop.min_y_nm, crop.max_x_nm, crop.max_y_nm)
    outline = board.outline

    def ring(r):
        return [(p.x_nm, p.y_nm) for p in r]

    substrate = sh.Polygon(ring(outline.outer_ring), [ring(h) for h in outline.cutouts])
    for slot in outline.milled_slots:
        substrate = substrate.difference(sh.Polygon(ring(slot.polygon)))
    clipped = mask.intersection(substrate)
    _require(not clipped.is_empty and clipped.area > 0)
    return crop, clipped


def sheet_stack(board):
    """Anchor the first inner face and remove foil thickness from the entire z coordinate."""
    layers = sorted(board.stackup.layers, key=lambda layer: layer.z_bottom_nm)
    copper = [layer for layer in layers if layer.kind == "copper"]
    if not copper:
        raise AssumptionViolation(HypothesisId.H10, "Missing copper stack")
    z, slabs = {}, []
    cursor = layers[0].z_bottom_nm + copper[0].thickness_nm
    end = layers[0].z_bottom_nm
    for layer in layers:
        if layer.z_bottom_nm != end:
            raise AssumptionViolation(HypothesisId.H10, "Invalid or discontinuous dielectric stack")
        end += layer.thickness_nm
        if layer.kind == "copper":
            if cursor in z.values():
                raise AssumptionViolation(HypothesisId.H10, "Missing interfoil dielectric")
            z[layer.layer_id] = cursor
        else:
            slabs.append(layer.model_copy(update={"z_bottom_nm": cursor}))
            cursor += layer.thickness_nm
    if (
        not slabs
        or slabs[0].z_bottom_nm > min(z.values())
        or slabs[-1].z_bottom_nm + slabs[-1].thickness_nm < max(z.values())
    ):
        raise AssumptionViolation(HypothesisId.H10, "Incomplete dielectric stack")
    return z, slabs


def validate_landings(board, canonical, pads, metal):
    """Check uncut lands separately from the post-drill surfaces used to place contacts."""
    uncut = sheets(canonical, before_drilling=True)
    for pad in pads:
        shape = polygon(pad.polygon)
        for lid in pad.layer_ids:
            key = lid, pad.net_id
            post = metal.get(key, sh.Polygon())
            face = uncut.get(key)
            if face is None:
                face = post
                # Restore only actual interior cutouts belonging to this pad, not arbitrary
                # missing metal near the outside edge of a land.
                linked = {
                    p.drill_id for comp in board.components for p in comp.pads if p.pad_id == pad.pad_id
                }
                for drill in board.drills:
                    if drill.net_id != pad.net_id or not (
                        drill.pad_id == pad.pad_id
                        or drill.drill_id in linked
                        or shape.covers(sh.Point(drill.center.x_nm, drill.center.y_nm))
                    ):
                        continue
                    x, y = drill.center.x_nm, drill.center.y_nm
                    for part in sh.get_parts(post):
                        for hole in part.interiors:
                            bore = sh.Polygon(hole)
                            if drill.slot_outline:
                                slot = sh.Polygon([(p.x_nm, p.y_nm) for p in drill.slot_outline])
                                matches = slot.buffer(1).covers(bore) and slot.intersects(bore)
                            else:
                                radius = drill.drill_diameter_nm / 2 + 1
                                matches = bore.covers(sh.Point(x, y)) and all(
                                    (u - x) ** 2 + (v - y) ** 2 <= radius**2 for u, v in hole.coords
                                )
                            if matches:
                                face = face.union(bore)
            if not face.covers(shape) or not post.intersection(shape).area:
                raise AssumptionViolation(HypothesisId.H10, "Terminal overhangs copper")
