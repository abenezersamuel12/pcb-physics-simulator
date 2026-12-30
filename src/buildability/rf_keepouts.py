"""Layer-specific keepouts, local launch exemptions and reference-plane coverage."""

from collections import defaultdict
from math import atan2, ceil, cos, hypot, sin, sqrt, tau

from shapely import LineString, Point, Polygon, STRtree, union_all

from schemas.board_ir import BoardIR
from schemas.build_facts import RfKeepoutFact, ViolationRecord
from schemas.canonical_board import CanonicalBoard
from schemas.errors import CandidateViolation, CandidateViolationCode as CV, Verdict

from .dfm_checker import coords, copper_polygons, pad_geometry, rounded_buffer


def _arc_path(start, mid, end):
    """Sample the owner centreline with at most 0.25 nm sagitta."""
    (x, y), (mx, my), (ex, ey) = coords([start, mid, end])
    u, v = mx - x, my - y
    w, h = ex - x, ey - y
    det = 2 * (u * h - v * w)
    if det == 0:
        return LineString(coords([start, end]))
    dx = ((u * u + v * v) * h - (w * w + h * h) * v) / det
    dy = ((w * w + h * h) * u - (u * u + v * v) * w) / det
    r = hypot(dx, dy)
    angle = atan2(-dy, -dx)
    sweep = (atan2(h - dy, w - dx) - angle) % tau
    if (atan2(v - dy, u - dx) - angle) % tau > sweep:
        sweep -= tau
    count = max(1, ceil(abs(sweep) * sqrt(r / 2)))
    angles = (angle + sweep * i / count for i in range(count + 1))
    return LineString((x + dx + r * cos(a), y + dy + r * sin(a)) for a in angles)


def _stroke(path, r):
    return rounded_buffer(path, r, launch=True)


def _pad_mask(pad):
    return pad_geometry(pad, launch=True)


def _primitive_shape(p, *, launch=False):
    if p.kind == "arc" and p.mid is None:
        raise CandidateViolation(CV.CV_SCHEMA, f"Arc {p.primitive_id} requires a midpoint")
    if p.start and p.end and p.width_nm and p.kind in ("track", "arc"):
        if p.kind == "track":
            path = LineString(coords([p.start, p.end]))
        else:
            path = _arc_path(p.start, p.mid, p.end)
        return _stroke(path, p.width_nm / 2) if launch else rounded_buffer(path, p.width_nm / 2, launch=False)
    if p.polygon:
        return Polygon(coords(p.polygon), [coords(h) for h in p.holes])
    # A pad reference without geometry is represented by its component pad.
    return None


def _launch_masks(board):
    owners = {
        k.owner_component_id
        for k in board.keepouts
        if not k.prohibited_primitives and k.owner_component_id is not None and k.exempt_owner_launch_pads
    }
    masks = defaultdict(list)
    for component in board.components:
        if component.component_id not in owners:
            continue
        for p in component.pads:
            shape = _pad_mask(p)
            for layer in p.layer_ids:
                masks[component.component_id, layer, p.net_id].append(shape)
    for p in board.copper:
        if p.component_id not in owners or p.kind not in ("track", "pad", "arc"):
            continue
        shape = _primitive_shape(p, launch=True)
        if shape is not None:
            masks[p.component_id, p.layer_id, p.net_id].append(shape)
    return {key: union_all(parts) for key, parts in masks.items()}


def _primitive_index(board, stack):
    """Preserve source kind and ownership before same-net geometry is merged."""
    wanted = {(lid, kind) for z in board.keepouts for lid in z.layer_ids for kind in z.prohibited_primitives}
    if not wanted:
        return {}
    items = defaultdict(list)
    flags = {
        "track": "tracks",
        "arc": "tracks",
        "pad": "pads",
        "pour": "copperpour",
        "fill": "copperpour",
        "region": "copperpour",
    }
    for p in board.copper:
        key = p.layer_id, flags[p.kind]
        if key in wanted and (shape := _primitive_shape(p)) is not None:
            items[key].append((shape, p.net_id, p.component_id, None))
    for c in board.components:
        if stack and c.body_outline:
            key = stack[-1 if c.side == "top" else 0], "footprints"
            if key in wanted:
                items[key].append((Polygon(coords(c.body_outline)), None, c.component_id, None))
        for pad in c.pads:
            for lid in pad.layer_ids:
                if (lid, "pads") in wanted:
                    items[lid, "pads"].append((pad_geometry(pad), pad.net_id, c.component_id, None))
    for d in board.drills:
        if d.kind != "via":
            continue
        lo, hi = sorted((stack.index(d.start_layer_id), stack.index(d.end_layer_id)))
        for lid in stack[lo : hi + 1]:
            if (lid, "vias") in wanted:
                center = Point(d.center.x_nm, d.center.y_nm)
                shape = rounded_buffer(center, max(d.drill_diameter_nm, d.pad_diameter_nm) / 2, launch=False)
                items[lid, "vias"].append((shape, d.net_id, d.component_id, d.drill_id))
    return {key: (STRtree([row[0] for row in rows]), rows) for key, rows in items.items()}


def _intrusions(index, zone, layer, footprint, references):
    for kind in sorted(set(zone.prohibited_primitives)):
        if (layer, kind) not in index:
            continue
        tree, rows = index[layer, kind]
        nets, components, drills = set(), set(), set()
        for i in tree.query(footprint, predicate="intersects"):
            shape, net, cid, did = rows[i]
            if zone.requires_ground_plane and net in references:
                continue
            if (
                cid is not None
                and cid == zone.owner_component_id
                and zone.exempt_owner_launch_pads
                and kind in ("tracks", "pads")
            ):
                continue
            if shape.touches(footprint):
                continue
            if net is not None:
                nets.add(net)
            if cid is not None:
                components.add(cid)
            if did is not None:
                drills.add(did)
        if nets or components or drills:
            yield ViolationRecord(
                code=CV.CV_KEEPOUT,
                severity="fatal",
                rule_id="keepout_intrusion",
                layer_id=layer,
                net_ids=sorted(nets),
                component_ids=sorted(components),
                drill_ids=sorted(drills),
                message=f"Prohibited {kind} in keepout {zone.keepout_id}",
            )


def check_rf_keepouts(board: BoardIR, canonical: CanonicalBoard) -> RfKeepoutFact:
    violations = []
    grounds = {n.net_id for n in board.nets if n.is_ground}
    conductors = (layer for layer in board.stackup.layers if layer.kind == "copper")
    stack = [layer.layer_id for layer in sorted(conductors, key=lambda layer: layer.z_bottom_nm)]
    index = _primitive_index(board, stack)
    explicit = {z.owner_component_id for z in board.keepouts if z.requires_ground_plane}
    patches = [c for c in board.components if c.is_ceramic_patch_antenna and c.component_id not in explicit]
    layers = defaultdict(list)
    if patches or any(z.requires_ground_plane or not z.prohibited_primitives for z in board.keepouts):
        for layer, net, shape in copper_polygons(canonical.exact_fab_view):
            layers[layer].append((net, shape))
    trees = {layer: STRtree([g for _, g in items]) for layer, items in layers.items()}
    masks = _launch_masks(board) if board.keepouts else {}
    for zone in board.keepouts:
        footprint = Polygon(coords(zone.polygon))
        owner = zone.owner_component_id
        references = set(zone.reference_net_ids) or grounds
        for layer in sorted(set(zone.layer_ids)):
            if zone.prohibited_primitives:
                violations.extend(_intrusions(index, zone, layer, footprint, references))
                if not zone.requires_ground_plane:
                    continue
            hits = sorted(trees[layer].query(footprint, predicate="intersects")) if layer in trees else []
            planes, forbidden = [], set()
            for i in hits:
                net, metal = layers[layer][i]
                if zone.requires_ground_plane and net in references:
                    planes.append(metal)
                    continue
                if zone.prohibited_primitives:
                    continue
                mask = masks.get((owner, layer, net)) if owner and zone.exempt_owner_launch_pads else None
                overlap = metal.intersection(footprint)
                if overlap.area > 0 and (mask is None or overlap.difference(mask).area > 0):
                    forbidden.add(net)
            common = dict(
                code=CV.CV_KEEPOUT, severity="fatal", layer_id=layer, component_ids=[owner] if owner else []
            )
            if zone.requires_ground_plane and not union_all(planes).covers(footprint):
                violations.append(
                    ViolationRecord(
                        **common,
                        rule_id="missing_ground_plane",
                        message=f"Keepout {zone.keepout_id} lacks full reference coverage",
                    )
                )
            if forbidden:
                violations.append(
                    ViolationRecord(
                        **common,
                        rule_id="keepout_intrusion",
                        net_ids=sorted(forbidden),
                        message=f"Foreign copper in keepout {zone.keepout_id}",
                    )
                )
    for patch in patches:
        # In the absence of a sourced zone require full coverage on one deeper layer.
        footprint = Polygon(coords(patch.body_outline))
        underlying = stack[:-1] if patch.side == "top" else stack[1:]
        if not footprint.is_empty and any(
            union_all([g for net, g in layers[lid] if net in grounds]).covers(footprint) for lid in underlying
        ):
            continue
        violations.append(
            ViolationRecord(
                code=CV.CV_KEEPOUT,
                severity="fatal",
                rule_id="missing_ground_plane",
                component_ids=[patch.component_id],
                message=f"Cannot verify an underlying reference plane for ceramic patch {patch.refdes}",
            )
        )
    return RfKeepoutFact(
        checked_keepouts=len(board.keepouts) + len(patches),
        violations=violations,
        verdict=Verdict.FAILED if violations else Verdict.VERIFIED,
    )
