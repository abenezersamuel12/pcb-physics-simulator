"""Layer-specific keepouts, local launch exemptions and reference-plane coverage."""

from collections import defaultdict
from math import atan2, ceil, cos, hypot, sin, sqrt, tau

from shapely import LineString, Polygon, STRtree, union_all

from schemas.board_ir import BoardIR
from schemas.build_facts import RfKeepoutFact, ViolationRecord
from schemas.canonical_board import CanonicalBoard
from schemas.errors import CandidateViolationCode as CV, Verdict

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


def _launch_masks(board):
    owners = {
        k.owner_component_id
        for k in board.keepouts
        if k.owner_component_id is not None and k.exempt_owner_launch_pads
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
        if p.polygon:
            shape = Polygon(coords(p.polygon), [coords(h) for h in p.holes])
        elif p.kind == "track" and p.start and p.end and p.width_nm:
            shape = _stroke(LineString(coords([p.start, p.end])), p.width_nm / 2)
        elif p.kind == "arc" and p.start and p.mid and p.end and p.width_nm:
            path = _arc_path(p.start, p.mid, p.end)
            shape = _stroke(path, p.width_nm / 2)
        else:
            continue
        masks[p.component_id, p.layer_id, p.net_id].append(shape)
    return {key: union_all(parts) for key, parts in masks.items()}


def check_rf_keepouts(board: BoardIR, canonical: CanonicalBoard) -> RfKeepoutFact:
    violations = []
    grounds = {n.net_id for n in board.nets if n.is_ground}
    layers = defaultdict(list)
    if board.keepouts:
        for layer, net, shape in copper_polygons(canonical.exact_fab_view):
            layers[layer].append((net, shape))
    trees = {layer: STRtree([g for _, g in items]) for layer, items in layers.items()}
    masks = _launch_masks(board) if board.keepouts else {}
    for zone in board.keepouts:
        footprint = Polygon(coords(zone.polygon))
        owner = zone.owner_component_id
        for layer in sorted(set(zone.layer_ids)):
            hits = sorted(trees[layer].query(footprint, predicate="intersects")) if layer in trees else []
            planes, forbidden = [], set()
            for i in hits:
                net, metal = layers[layer][i]
                if zone.requires_ground_plane and net in grounds:
                    planes.append(metal)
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
    return RfKeepoutFact(
        checked_keepouts=len(board.keepouts),
        violations=violations,
        verdict=Verdict.FAILED if violations else Verdict.VERIFIED,
    )
