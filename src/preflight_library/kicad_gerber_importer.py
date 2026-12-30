"""KiCad S-expressions and Gerber/Excellon artwork."""

from __future__ import annotations

import json
import re
import warnings
from collections import Counter, defaultdict
from collections.abc import Mapping
from decimal import Decimal
from itertools import groupby
from math import dist, isclose
from pathlib import Path

import gerbonara as gn
from shapely import LineString, MultiPolygon, Point, Polygon, STRtree, box, polygonize, unary_union
from shapely.affinity import rotate

import schemas.board_ir as ir
from schemas.board_ir import BoardIR, SchematicAndTerminalContract, StackupSpec, VoltageDomainMap
from schemas.errors import AssumptionViolation, CandidateViolation, CandidateViolationCode
from schemas.tokens import PreFlightBoardToken

from .preflight_audit import (
    MM,
    Assembly,
    VoltageRegime,
    audit,
    circular,
    complete_layers,
    fail,
    nominal_layers,
    outline,
    pad_shape,
    thermal_label,
    place,
    point,
    slot_ring,
    stack,
    xy,
)


class _Quoted(str):
    """Distinguish a numeric KiCad net name from a legacy integer reference."""


def _tree(text):
    # Tokenize quoted atoms before parentheses, including escaped quotes.
    frames = [[]]
    for tok in re.findall(r'"(?:[^"\\]|\\.)*"|;[^\n]*|[()]|[^\s()"]+', text):
        if tok == "(":
            frames.append([])
        elif tok == ")":
            if len(frames) == 1:
                fail("Excess closing parenthesis")
            item = frames.pop()
            frames[-1].append(item)
        elif not tok.startswith(";"):
            frames[-1].append(_Quoted(json.loads(tok)) if tok.startswith('"') else tok)
    if len(frames) != 1 or len(frames[0]) != 1 or frames[0][0][0] != "kicad_pcb":
        fail("Invalid KiCad PCB")
    return frames[0][0]


def _all(node, key):
    return (n for n in node if isinstance(n, list) and n and n[0] == key)


def _get(node, key):
    return next(_all(node, key), [])[1:]


def _value(node, key, default=None):
    return (_get(node, key) or [default])[0]


def _nm(v):
    return round(float(v) * MM)


def _at(vals):
    return point(_nm(vals[0]), -_nm(vals[1]))


def _three(a, m, b):
    x, y = xy(a)
    u, v = m.x_nm - x, m.y_nm - y
    w, h = b.x_nm - x, b.y_nm - y
    det = 2 * (u * h - v * w)
    if not det:
        fail("Collinear arc control points")
    r = u * u + v * v
    s = w * w + h * h
    return circular(a, b, (x + (r * h - s * v) / det, y + (s * u - r * w) / det), det < 0)


def _points(node):
    pts = []
    for item in _get(node, "pts"):
        if item[0] == "xy":
            pts.append(_at(item[1:]))
        elif item[0] == "arc":
            pts.extend(_three(*[_at(_get(item, k)) for k in ("start", "mid", "end")]))
    return pts


def _polygon_metal(a, kind, layer, net, sid, poly, cid=None):
    # KiCad represents holes and disconnected islands with retraced bridges.
    if not poly.is_valid:
        split = poly.buffer(0)
        expected_area = poly.area
        # An explicit out-and-back bridge to an enclosed ring encodes
        # a hole even when the exporter used the same winding on both.
        coords = list(poly.exterior.coords)
        if kind == "pour" and not isclose(split.area, expected_area, rel_tol=1e-6):
            holes = []
            shell = []
            i = 0
            while i < len(coords):
                shell.append(coords[i])
                while i + 5 < len(coords):
                    end = next((j for j in range(i + 5, len(coords)) if coords[j] == coords[i]), None)
                    if end is None or coords[i + 1] != coords[end - 1]:
                        break
                    holes.append(Polygon(coords[i + 1 : end]))
                    i = end
                i += 1
            if holes and len(shell) >= 4:
                outer = Polygon(shell)
                if outer.is_valid and all(h.is_valid and outer.contains_properly(h) for h in holes):
                    cutouts = unary_union(holes)
                    expected_area = outer.area - cutouts.area
                    split = outer.difference(cutouts)
                    audit(
                        a.log,
                        "ZONE_BRIDGE",
                        f"{sid} interpreted {len(holes)} enclosed retraced rings as cutouts",
                    )
        if (
            not isinstance(split, (Polygon, MultiPolygon))
            or split.is_empty
            or not isclose(split.area, expected_area, rel_tol=1e-6)
        ):
            fail(f"Ambiguous KiCad polygon boundary {sid}")
        poly = split

    def ring(r):
        return [point(x, y) for x, y in r.coords[:-1]]

    for piece in poly.geoms if isinstance(poly, MultiPolygon) else [poly]:
        if piece.is_empty:
            fail(f"Empty KiCad polygon {sid}")
        a.metal(
            kind,
            layer,
            net,
            sid,
            polygon=ring(piece.exterior),
            holes=[ring(r) for r in piece.interiors],
            component_id=cid,
        )


def _graphic(node, sid, a, layers, net, paths, arcs, infer, comp=None):
    layer = _value(node, "layer")
    edge = layer == "Edge.Cuts"
    body = comp is not None and layer in ("F.CrtYd", "B.CrtYd", "F.Fab", "B.Fab")
    if not edge and not body and layer not in layers:
        return
    kind = node[0][3:]
    if kind not in {"line", "rect", "circle", "arc", "poly"}:
        if edge:
            fail(f"Unsupported edge {node[0]}")
        if body:
            return
        audit(a.log, "GRAPHIC_EXCLUDED", f"{sid} {node[0]} on {layer} excluded from copper geometry")
        return

    def transform(p):
        return place(comp.center, *xy(p), comp.rotation_mdeg / 1000) if comp else p

    def local(k):
        return _at(_get(node, k))

    def world(k):
        return transform(local(k))

    if kind == "poly":
        pts = list(map(transform, _points(node)))
        if pts[-1] != pts[0]:
            pts.append(pts[0])
    elif kind == "circle":
        center, end = world("center"), world("end")
        pts = circular(end, end, xy(center), False)
    elif kind == "rect":
        u, v = local("start"), local("end")
        pts = list(map(transform, [u, point(u.x_nm, v.y_nm), v, point(v.x_nm, u.y_nm), u]))
    elif kind == "arc":
        start, mid, end = map(world, ("start", "mid", "end"))
        pts = _three(start, mid, end)
        if edge:
            arcs.append(ir.ArcSegmentNm(start=start, mid=mid, end=end))
    else:
        pts = [world("start"), world("end")]
    if body:
        return LineString(list(map(xy, pts)))
    if edge:
        paths.append(pts)
        return
    layer = layers[layer]
    cid = comp.component_id if comp else None
    width = _nm(_value(_get(node, "stroke"), "width", _value(node, "width", 0)))
    nid = net(node)
    before = len(a.copper)
    if kind in ("line", "arc"):
        if not width:
            fail(f"Missing copper stroke width {sid}")
        a.metal(
            "track" if kind == "line" else "arc",
            layer,
            nid,
            sid,
            start=pts[0],
            end=pts[-1],
            mid=mid if kind == "arc" else None,
            width_nm=width,
            component_id=cid,
        )
    else:
        coords = list(map(xy, pts))
        if _value(node, "fill") in ("yes", "solid"):
            shape = Polygon(coords)
            if width:
                shape = shape.buffer(width / 2)
        else:
            if not width:
                fail(f"Unfilled zero-width copper graphic {sid}")
            shape = LineString(coords).buffer(width / 2)
        _polygon_metal(a, "region", layer, nid, sid, shape, cid)
    if not _get(node, "net"):
        infer.update(range(before, len(a.copper)))


def _metal_shape(o):
    if o.polygon:
        return Polygon(list(map(xy, o.polygon)), [list(map(xy, h)) for h in o.holes])
    path = _three(o.start, o.mid, o.end) if o.mid else [o.start, o.end]
    return LineString(list(map(xy, path))).buffer(o.width_nm / 2)


def _infer_nets(a, infer):
    """Resolve whole touching islands per layer. Never pick one side of a net tie."""
    if not infer:
        return
    by_layer = defaultdict(list)
    for i, o in enumerate(a.copper):
        if not o.net_id and i not in infer:
            continue
        geom = _metal_shape(o)
        by_layer[o.layer_id].append((geom, i, o.net_id))
    for c in a.components:
        for pad in c.pads:
            if pad.net_id:
                for layer in pad.layer_ids:
                    by_layer[layer].append((pad_shape(pad), None, pad.net_id))
    for d in a.drills:
        if d.kind == "via" and d.net_id:
            for layer in a.layers[a.layers.index(d.start_layer_id) : a.layers.index(d.end_layer_id) + 1]:
                by_layer[layer].append((Point(*xy(d.center)).buffer(d.pad_diameter_nm / 2), None, d.net_id))
    for entries in by_layer.values():
        tree = STRtree([entry[0] for entry in entries])
        remaining = {j for j, (_, i, _) in enumerate(entries) if i in infer}
        while remaining:
            todo = [min(remaining)]
            remaining.remove(todo[0])
            island = []
            candidates = set()
            while todo:
                geom, i, _ = entries[todo.pop()]
                island.append(i)
                for j in tree.query(geom, predicate="intersects"):
                    if j in remaining:
                        remaining.remove(j)
                        todo.append(j)
                    elif entries[j][2]:
                        candidates.add(entries[j][2])
            if len(candidates) == 1:
                for i in island:
                    a.copper[i] = a.copper[i].model_copy(update={"net_id": next(iter(candidates))})
            else:
                audit(
                    a.log,
                    "GRAPHIC_MULTI_NET" if candidates else "GRAPHIC_UNASSIGNED",
                    f"Preserved unassigned artwork touching net IDs {sorted(candidates)}",
                    *(a.copper[i].primitive_id for i in sorted(island)),
                )


def _kstack(root, log):
    names = [v[1] for v in _get(root, "layers") if v[1].endswith(".Cu")] or ["F.Cu", "B.Cu"]
    specs = []
    for layer_spec in _all(_get(_get(root, "setup"), "stackup"), "layer"):
        if layer_spec[1] in names or _value(layer_spec, "type") in ("core", "prepreg"):
            cu = layer_spec[1] in names
            specs.append(
                (
                    layer_spec[1],
                    cu,
                    _nm(_value(layer_spec, "thickness", 0)),
                    _nm(_value(layer_spec, "epsilon_r"))
                    if not cu and _get(layer_spec, "epsilon_r")
                    else None,
                    _nm(_value(layer_spec, "loss_tangent"))
                    if not cu and _get(layer_spec, "loss_tangent")
                    else None,
                )
            )
    if not specs or any(row[2] <= 0 for row in specs):
        thickness = _nm(_value(_get(root, "general"), "thickness", 1.6))
        audit(
            log,
            "NOMINAL_COPPER",
            f"Incomplete KiCad stack. Nominal {thickness} nm total, 35 um copper, 25 um plating and FR-4 for missing values",
        )
        defaults = nominal_layers(names, thickness)
        if specs and len(specs) == len(defaults) and all(a[1] == b[1] for a, b in zip(specs, defaults)):
            specs = complete_layers(specs, thickness)
        else:
            specs = defaults
    return stack(log, specs)


def _enabled(node, key):
    flag = next(_all(node, key), None)
    return flag is not None and (len(flag) == 1 or flag[1] in ("yes", "true", "1"))


def _prune_rings(a, prune):
    if not prune:
        return
    # Evaluate after routes and saved zone fills, regardless of file order.
    copper = defaultdict(list)
    for o in a.copper:
        if o.net_id:
            copper[o.layer_id, o.net_id].append(_metal_shape(o))
    trees = {key: STRtree(shapes) for key, shapes in copper.items()}
    for c in a.components:
        for pad in c.pads:
            if pad.pad_id not in prune:
                continue
            ends = {pad.layer_ids[0], pad.layer_ids[-1]}
            shape = pad_shape(pad)
            keep = []
            for layer in pad.layer_ids:
                tree = trees.get((layer, pad.net_id))
                if (layer in ends and prune[pad.pad_id]) or (
                    tree is not None and len(tree.query(shape, predicate="intersects"))
                ):
                    keep.append(layer)
            if not keep:
                # PadSpec requires at least one layer, even for isolated barrels.
                audit(
                    a.log,
                    "UNRESOLVED_PAD_LAYERS",
                    f"{pad.source_id} no saved contact, retaining end layers",
                    pad.pad_id,
                )
                keep = sorted(ends)
            pad.layer_ids[:] = keep


def _body_outline(lines, bottom):
    side = "B" if bottom else "F"
    for kind in ("CrtYd", "Fab"):
        for face in (side, "F" if bottom else "B"):
            paths = lines.get(f"{face}.{kind}")
            if not paths:
                continue
            loops = polygonize(paths)
            if not loops.is_empty:
                shell = max(loops.geoms, key=lambda p: p.area)
                return [point(*v) for v in shell.exterior.coords[:-1]]
    return []


def _footprint(node, a, layers, net, sid, prune):
    at = _get(node, "at")
    origin = _at(at)
    angle = float(at[2]) if len(at) > 2 else 0
    bottom = _value(node, "layer") == "B.Cu"
    props = {p[1]: p[2] for p in _all(node, "property")}
    ref = props.get("Reference") or next((r[2] for r in _all(node, "fp_text") if r[1] == "reference"), sid)
    pads = []
    mask = False
    for i, p in enumerate(_all(node, "pad")):
        loc = _get(p, "at")
        # KiCad stores bottom footprints already reflected and pad angles absolute.
        center = place(origin, *xy(_at(loc)), angle)
        rot = float(loc[2]) if len(loc) > 2 else 0
        w, h = map(_nm, _get(p, "size"))
        ls = _get(p, "layers")
        mask |= p[2] != "np_thru_hole" and bool({"F.Mask", "B.Mask", "*.Mask"}.intersection(ls))
        lids = a.layers if "*.Cu" in ls else [layers[n] for n in ls if n in layers]
        dr = _get(p, "drill")
        if not lids and not dr:
            if (
                not p[1]
                and not _get(p, "net")
                and ls
                and all(layer.endswith((".Paste", ".Mask")) for layer in ls)
            ):
                audit(a.log, "STENCIL_APERTURE", f"{sid}/{i} on {ls} has no copper or drill")
                continue
            fail(f"Pad without a copper layer {ref}.{p[1]}")
        dw = dh = 0
        if dr:
            if dr[0] == "oval":
                dw, dh = map(_nm, dr[1:3])
            else:
                dw = dh = _nm(dr[0])
        pad_sid = _value(p, "uuid", _value(p, "tstamp", f"{sid}/{i}"))
        if not lids or p[2] == "np_thru_hole":
            if p[2] != "np_thru_hole":
                fail(f"Plated pad without copper {ref}.{p[1]}")
            slot = slot_ring(center, dw, dh, rot)
            if slot:
                a.slot(slot, min(dw, dh))
            a.drill(
                "slot_npth" if slot else "npth",
                center,
                min(dw, dh),
                0,
                0,
                pad_sid,
                component_id=len(a.components) + 1,
                slot_outline=slot,
            )
            continue
        offset = _get(dr, "offset")
        copper = place(center, *xy(_at(offset)), rot) if offset else center
        shape = p[3]
        poly = []
        radius = None
        if shape == "roundrect" and _get(p, "roundrect_rratio"):
            radius = round(min(w, h) * Decimal(_value(p, "roundrect_rratio")))
        if shape == "trapezoid":
            dx, dy = map(_nm, _get(p, "rect_delta") or [0, 0])
            # KiCad uses the opposite axis for each taper and a downward Y axis.
            poly = [
                place(copper, sx * (w + sy * dy) / 2, -sy * (h - sx * dx) / 2, rot)
                for sx, sy in ((-1, -1), (1, -1), (1, 1), (-1, 1))
            ]
            shape = "polygon"
        if shape == "custom":
            primitives = _get(p, "primitives")
            anchor = _value(_get(p, "options"), "anchor", "circle")
            pieces = [
                box(-w / 2, -h / 2, w / 2, h / 2)
                if anchor == "rect"
                else Point(0, 0).buffer(w / 2, quad_segs=32)
            ]
            for primitive in primitives:
                if primitive[0] not in ("gr_poly", "gr_rect") or _value(primitive, "fill", "yes") not in (
                    "yes",
                    "solid",
                ):
                    fail(f"Unsupported custom pad {ref}.{p[1]}")
                if primitive[0] == "gr_rect":
                    part = box(*xy(_at(_get(primitive, "start"))), *xy(_at(_get(primitive, "end"))))
                else:
                    part = Polygon(list(map(xy, _points(primitive))))
                width = _nm(_value(primitive, "width", 0))
                pieces.append(part.buffer(width / 2) if width else part)
            merged = unary_union(pieces)
            if not primitives or not isinstance(merged, Polygon) or merged.interiors:
                fail(f"Unsupported custom pad {ref}.{p[1]}")
            poly = [place(copper, x, y, rot) for x, y in merged.simplify(0.5).exterior.coords[:-1]]
            shape = "polygon"
        pads.append(
            a.pad(
                p[1],
                net(p),
                lids,
                copper,
                shape,
                w,
                h,
                rot,
                pad_sid,
                min(dw, dh),
                p[2] != "np_thru_hole",
                slot_ring(center, dw, dh, rot),
                poly,
                center,
                radius=radius,
                thermal=thermal_label(p[1], _value(p, "pinfunction"), _value(p, "property")),
            )
        )
        if len(lids) > 1 and _enabled(p, "remove_unused_layers"):
            prune[pads[-1].pad_id] = _enabled(p, "keep_end_layers")
    props.setdefault("Value", next((r[2] for r in _all(node, "fp_text") if r[1] == "value"), ""))
    part = next(
        (
            props[k]
            for k in ("Manufacturer Part", "MPN", "LCSC", "LCSC Part", "Value", "Datasheet")
            if props.get(k) and props[k] != "~"
        ),
        node[1],
    )
    a.component(ref, part, origin, angle, bottom, pads, sid, mask=mask)


def _keepout(a, zone, layers, sid, owner=None):
    flags = _get(zone, "keepout")
    prohibited = [
        key
        for key in ("tracks", "vias", "pads", "copperpour", "footprints")
        if _value(flags, key) == "not_allowed"
    ]
    ls = _get(zone, "layers") or [_value(zone, "layer")]
    lids = a.layers if "*.Cu" in ls else [layers[n] for n in ls if n in layers]
    if not lids or not prohibited:
        return
    for poly in _all(zone, "polygon"):
        a.keepouts.append(
            ir.KeepoutRegion(
                keepout_id=len(a.keepouts) + 1,
                name=sid,
                owner_component_id=owner,
                kind="mechanical_keepout" if prohibited == ["footprints"] else "copper_keepout",
                layer_ids=lids,
                polygon=_points(poly),
                prohibited_primitives=prohibited,
            )
        )


def import_kicad_pcb_to_board_ir(
    path: str | Path,
    *,
    voltage_domains: VoltageDomainMap | None = None,
    explicit_voltage_mv: Mapping[str, int] | None = None,
    voltage_regime: VoltageRegime = "UNSPECIFIED",
    selv_max_voltage_mv: int = 5_000,
    galvanic_barriers: list[ir.GalvanicBarrierSpec] | None = None,
    contract: SchematicAndTerminalContract | None = None,
    board_id: str | None = None,
    fab_process_calibration: ir.FabProcessCalibration | None = None,
    thermal_boundary: ir.ThermalBoundarySpec | None = None,
) -> tuple[BoardIR, PreFlightBoardToken]:
    path = Path(path)
    root = _tree(path.read_text(encoding="utf-8-sig"))
    log = []
    a = Assembly(_kstack(root, log), log)
    layers = {
        layer_spec.name: layer_spec.layer_id for layer_spec in a.stackup.layers if layer_spec.kind == "copper"
    }
    # Gather declarations before resolving references, including forward
    # references to IDs that only occur on a pad later in the file.
    table = {"0": ""}
    nodes = [item for item in root if isinstance(item, list)]
    for fp in _all(root, "footprint"):
        nodes.extend(item for item in fp if isinstance(item, list))
    entries = [*_all(root, "net"), *(n for node in nodes for n in _all(node, "net"))]
    for entry in entries:
        if len(entry) == 3:
            if table.setdefault(entry[1], entry[2]) != entry[2]:
                fail(f"Conflicting net {entry}")
        elif len(entry) != 2:
            fail(f"Malformed net {entry}")

    def resolve(n):
        key = n[-1]
        if len(n) == 2 and not isinstance(key, _Quoted) and key.isdigit():
            if key not in table:
                fail(f"Unresolved net number {key}")
            return table[key]
        return key

    names = {resolve(n) for n in entries}
    names.update(_value(node, "net_name", "") for node in nodes if not _get(node, "net"))
    # Preserve legacy numeric table ordering for existing terminal/domain
    # contracts. Inline-only boards and v10 use lexical net-name order.
    if int(_value(root, "version", 0)) < 20260206:
        for entry in sorted((n for n in _all(root, "net") if len(n) == 3), key=lambda n: int(n[1])):
            a.net(entry[2])
    for name in sorted(names):
        a.net(name)

    def net(node):
        entry = next(_all(node, "net"), None)
        return a.net(resolve(entry) if entry else _value(node, "net_name", ""))

    paths = []
    arcs = []
    infer = set()
    prune = {}
    for i, n in enumerate(root[1:]):
        if not isinstance(n, list):
            continue
        sid = _value(n, "uuid", _value(n, "tstamp", f"{n[0]}{i}"))
        layer = _value(n, "layer")
        if n[0].startswith("gr_"):
            _graphic(n, sid, a, layers, net, paths, arcs, infer)
        elif n[0] == "footprint":
            _footprint(n, a, layers, net, sid, prune)
            body = defaultdict(list)
            comp = a.components[-1]
            for j, item in enumerate(n):
                if isinstance(item, list) and item[0].startswith("fp_"):
                    child = _value(item, "uuid", _value(item, "tstamp", str(j)))
                    line = _graphic(item, f"{sid}/{child}", a, layers, net, paths, arcs, infer, comp)
                    if line is not None:
                        body[_value(item, "layer")].append(line)
                elif isinstance(item, list) and item[0] == "zone" and _get(item, "keepout"):
                    _keepout(a, item, layers, _value(item, "uuid", f"{sid}/{j}"), comp.component_id)
            comp.body_outline.extend(_body_outline(body, comp.side == "bottom"))
        elif n[0] in ("segment", "arc"):
            a.metal(
                "arc" if n[0] == "arc" else "track",
                layers[layer],
                net(n),
                sid,
                start=_at(_get(n, "start")),
                end=_at(_get(n, "end")),
                mid=_at(_get(n, "mid")) if n[0] == "arc" else None,
                width_nm=_nm(_value(n, "width")),
            )
        elif n[0] == "via":
            span = sorted(layers[x] for x in _get(n, "layers"))
            size = _nm(_value(n, "size"))
            drill = _value(n, "drill")
            if not drill or float(drill) <= 0:
                drill = _value(_get(root, "setup"), "via_drill")
                if not drill or float(drill) <= 0:
                    fail(f"Via {sid} has no drill diameter or setup default")
                audit(log, "VIA_DEFAULT", f"{sid} uses KiCad setup drill {drill} mm")
            a.drill("via", _at(_get(n, "at")), _nm(drill), size, net(n), sid, span)
        elif n[0] == "zone":
            ls = _get(n, "layers") or [layer]
            lids = a.layers if "*.Cu" in ls else [layers[lid] for lid in ls if lid in layers]
            fills = list(_all(n, "filled_polygon"))
            if next(_all(n, "keepout"), None):
                _keepout(a, n, layers, sid)
                continue
            elif lids and not fills:
                audit(log, "UNFILLED_ZONE", f"No saved copper in {sid}")
            for fill in fills:
                target = _value(fill, "layer", layer)
                if target not in layers:
                    continue
                _polygon_metal(a, "pour", layers[target], net(n), sid, Polygon(list(map(xy, _points(fill)))))
    _infer_nets(a, infer)
    _prune_rings(a, prune)
    return a.finish(
        board_id or path.stem,
        "kicad",
        outline(paths, log, arcs),
        voltage_domains=voltage_domains,
        fab_process_calibration=fab_process_calibration,
        thermal_boundary=thermal_boundary,
        explicit_voltage_mv=explicit_voltage_mv,
        voltage_regime=voltage_regime,
        selv_max_voltage_mv=selv_max_voltage_mv,
        galvanic_barriers=galvanic_barriers,
        contract=contract,
    )


def _artwork(path):
    from io import BytesIO
    from zipfile import ZipFile

    if path.is_dir():
        return {str(f.relative_to(path)): f.read_bytes() for f in sorted(path.rglob("*")) if f.is_file()}
    with ZipFile(path) as archive:
        nested = [n for n in archive.namelist() if n.lower().endswith("_gerber.zip")]
        if not nested:
            return {n: archive.read(n) for n in sorted(archive.namelist())}
        if len(nested) > 1:
            fail("Ambiguous Gerber archives")
        with ZipFile(BytesIO(archive.read(nested[0]))) as z:
            files = {n: z.read(n) for n in sorted(z.namelist())}
            for n in archive.namelist():
                if _sidecar(n):
                    files[n] = archive.read(n)
            return files


def _sidecar(name):
    n = Path(name).name.lower()
    return n in ("stackup.json", "flyingprobetesting.json") or n.endswith(
        (".ipc", ".d356", ".356", ".ipc356", ".ipc-d-356", ".ipc-d-356a", ".ipc356a")
    )


def _role(name, raw):
    n = name.lower()
    head = raw[:8192]
    if _sidecar(name):
        return None
    if raw.lstrip().startswith(b"M48") or re.search(rb"(?im)^;\s*TYPE=(?:NON_)?PLATED", head):
        return "drill"
    function = re.search(rb"(?i)TF\.FileFunction,([^*\r\n%]+)", head)
    if function:
        fields = function[1].lower().split(b",")
        if fields[0] == b"profile":
            return "edge"
        if fields[0] in (b"plated", b"nonplated"):
            return "drill"
        if fields[0] == b"copper":
            return {b"top": 0, b"bot": 1000}.get(
                fields[2] if len(fields) > 2 else None, int(fields[1][1:]) - 1
            )
        return None
    if n.endswith((".drl", ".xln", ".exc")):
        return "drill"
    if n.endswith((".gko", ".gm1", ".gml", ".gme")) or "edge_cuts" in n or "edge.cuts" in n:
        return "edge"
    if n.endswith(".gtl") or re.search(r"f[._-]cu\.g(?:br|er)$", n):
        return 0
    if n.endswith(".gbl") or re.search(r"b[._-]cu\.g(?:br|er)$", n):
        return 1000
    inner = re.search(r"(?:\.g[pl]?|(?:^|[./_-])(?:in|l))(\d+)(?:[._-]cu)?(?:\.g(?:br|er))?$", n)
    return int(inner[1]) if inner else None


def _fab_stack(files, inner, log):
    specs = [(n, r) for n, r, _ in files if Path(n).name.lower() == "stackup.json"]
    if not specs:
        return None
    if len(specs) > 1:
        fail("Ambiguous stackup.json sidecars")
    name, raw = specs[0]
    rows = []
    for item in json.loads(raw)["layers"]:
        kind = item["type"].lower()
        if kind not in ("copper", "core", "prepreg", "dielectric"):
            continue
        cu = kind == "copper"
        er = item.get("epsilon", item.get("epsilon_r"))
        loss = item.get("lossTangent", item.get("loss_tangent"))
        rows.append(
            (
                item["name"],
                cu,
                _nm(item.get("thickness") or 0),
                _nm(er) if not cu and er else None,
                _nm(loss) if not cu and loss is not None else None,
            )
        )
    if not rows or not rows[0][1] or not rows[-1][1] or len(rows) < 3:
        fail(f"Incomplete stackup in {name}")
    audit(log, "STACKUP_JSON", f"Imported {len(rows)} physical layers from {name} (mm)")
    count = sum(row[1] for row in rows)
    if count < 2 + len(inner):
        if rows[-1][0] == "B.Cu":
            fail(f"{name} lacks inner layers present in artwork")
        # Some exports describe only the top copper and the first reference plane.
        for i in range(count, 2 + len(inner)):
            rows.extend(
                [
                    (f"FR-4 {i}", False, 0, None, None),
                    ("B.Cu" if i == len(inner) + 1 else f"In{i}.Cu", True, 0, None, None),
                ]
            )
    if any(not row[2] for row in rows):
        audit(
            log,
            "ASSUMED_STACKUP",
            f"{name} partial stack. Retained supplied layers, completed missing values with 35 um copper and 1.6 mm nominal total",
        )
        rows = complete_layers(rows)
    return stack(log, rows, correct_templates=False)


def _net_points(name, raw, layers):
    if name.lower().endswith(".json"):
        data = json.loads(raw)
        unit = data["lengthUnit"].lower()
        scale = {"mil": 25400, "mm": MM, "inch": 25400000, "in": 25400000}.get(unit)
        if not scale:
            fail(f"Unknown probe units {unit}")
        pins = data["pins"]
        for values in pins["rows"]:
            pin = dict(zip(pins["fields"], values, strict=True))
            side = pin["LAYER"]
            targets = {"T": layers[:1], "B": layers[-1:]}.get(side, layers)
            if pin.get("HOLE_SIZE"):
                targets = layers
            yield pin["NET_NAME"], round(pin["PIN_X"] * scale), round(pin["PIN_Y"] * scale), targets
    else:
        from gerbonara.ipc356 import Netlist

        for rec in Netlist.from_string(raw.decode("utf-8-sig"), filename=name).test_records:
            if rec.x is None or rec.y is None:
                fail(f"Missing IPC-D-356 coordinates in {name}")
            index = rec.access_layer
            targets = layers[index - 1 : index] if index else layers
            yield rec.net_name, _nm(gn.MM(rec.x, rec.unit)), _nm(gn.MM(rec.y, rec.unit)), targets


def _artwork_nets(a, files):
    sources = [(n, r) for n, r, _ in files if _sidecar(n) and Path(n).name.lower() != "stackup.json"]
    if not sources:
        audit(a.log, "ARTWORK_ONLY", "No netlist supplied. Objects retain net_id 0")
        return
    shapes = [_metal_shape(o) for o in a.copper]
    tree = STRtree(shapes)
    drills = STRtree([Point(*xy(d.center)) for d in a.drills])
    contacts = defaultdict(set)
    bores = defaultdict(set)
    for name, raw in sources:
        matched = total = 0
        for net, x, y, targets in _net_points(name, raw, a.layers):
            if not net or net == "N/C":
                continue
            total += 1
            nid = a.net(net)
            pt = Point(x, y)
            found = False
            for i in tree.query(pt, predicate="intersects"):
                if a.copper[i].layer_id in targets:
                    contacts[i].add(nid)
                    found = True
            for j in drills.query(pt, predicate="dwithin", distance=REGISTRATION_NM):
                if a.drills[j].plating_thickness_nm:
                    bores[j].add(nid)
                    found = True
            matched += found
        audit(
            a.log,
            "PROBE_NETLIST",
            f"{name}: {matched}/{total} named test points matched, {total - matched} unresolved",
        )
    for objects, hits in ((a.copper, contacts), (a.drills, bores)):
        for index, nets in hits.items():
            if len(nets) > 1:
                audit(a.log, "AMBIGUOUS_PROBE", f"{objects[index].source_id} touches net IDs {sorted(nets)}")
            else:
                objects[index] = objects[index].model_copy(update={"net_id": next(iter(nets))})


def _stroke(pr):
    from gerbonara import graphic_primitives as gp

    start = point(_nm(pr.x1), _nm(pr.y1))
    end = point(_nm(pr.x2), _nm(pr.y2))
    if isinstance(pr, gp.Arc):
        return circular(start, end, (pr.cx * MM, pr.cy * MM), pr.clockwise)
    return [start, end]


def _shape(pr):
    from gerbonara import graphic_primitives as gp

    if isinstance(pr, gp.Circle):
        return Point(pr.x * MM, pr.y * MM).buffer(pr.r * MM, quad_segs=16)
    if isinstance(pr, gp.Rectangle):
        rect = box(
            (pr.x - pr.w / 2) * MM, (pr.y - pr.h / 2) * MM, (pr.x + pr.w / 2) * MM, (pr.y + pr.h / 2) * MM
        )
        return rotate(rect, pr.rotation, use_radians=True)
    if isinstance(pr, gp.ArcPoly):
        coords = pr.approximate_arcs(0.001).outline if pr.arc_centers else pr.outline
        return Polygon([(_nm(x), _nm(y)) for x, y in coords]).buffer(0)
    return LineString(list(map(xy, _stroke(pr)))).buffer(pr.width * MM / 2, quad_segs=16)


def _regions(a, layer, sid, geom):
    def pts(ring):
        return [point(x, y) for x, y in ring.coords[:-1]]

    if geom.is_empty:
        return
    if isinstance(geom, Polygon):
        a.metal("region", layer, 0, sid, polygon=pts(geom.exterior), holes=[pts(r) for r in geom.interiors])
    else:
        for piece in geom.geoms:
            _regions(a, layer, sid, piece)


REGISTRATION_NM = 25_000


def _compose(items):
    # Exposures are ordered. Batch each polarity run, retaining later dark redraws.
    result = Polygon()
    for dark, run in groupby(items, key=lambda entry: entry[1].polarity_dark):
        exposure = unary_union([_shape(pr) for _, pr in run])
        result = result.union(exposure) if dark else result.difference(exposure)
    return result


def _drill_boundary(edge):
    return Polygon(list(map(xy, edge.outer_ring)), [list(map(xy, h)) for h in edge.cutouts])


def _aux_origin(holes, flash_tree, boundary, log):
    """Try the outline minimum once, using all drill centers including slots and NPTH."""
    x0, y0 = map(round, boundary.bounds[:2])
    if not holes or (x0, y0) == (0, 0):
        return None
    outside = sum(boundary.distance(Point(x, y)) > d / 2 for x, y, d, *_ in holes)
    if outside * 5 <= 4 * len(holes):
        return None

    hits = 0
    for x, y, d, *_ in holes:
        shifted = Point(x + x0, y + y0)
        if boundary.distance(shifted) > d / 2:
            return None
        if len(flash_tree.query(shifted, predicate="dwithin", distance=REGISTRATION_NM)):
            hits += 1
    if hits * 5 < 4 * len(holes):
        return None
    audit(
        log,
        "EXCELLON_AUX_ORIGIN_ALIGNED",
        f"Applied {(x0, y0)} nm once to {len(holes)} drills, {outside} outside before, {hits} on pads after",
    )
    return x0, y0


def _alignment(centers, flashes, edge, log, *, require_flash=True, radii=None):
    """Vote on translation against copper flashes, then verify every drill."""

    area = _drill_boundary(edge)

    def inside(delta):
        x, y = delta
        return all(area.distance(Point(u + x, v + y)) <= (radii or {}).get((u, v), 0) for u, v in centers)

    if not centers:
        return (0, 0)
    if not flashes:
        if not inside((0, 0)):
            fail("Excellon outside outline, no registration flashes")
        audit(log, "NO_REGISTRATION", "No flashes. Drill registration checked against outline only")
        return (0, 0)
    sample = sorted(set(centers))
    if len(sample) > 50:
        sample = sample[:: len(sample) // 50][:50]

    index = STRtree([Point(p) for p in flashes])

    def score(delta):
        dx, dy = delta
        return sum(
            bool(len(index.query(Point(x + dx, y + dy), predicate="dwithin", distance=REGISTRATION_NM)))
            for x, y in sample
        )

    zero = score((0, 0))
    if zero >= 0.9 * len(sample) and inside((0, 0)):
        return (0, 0)
    votes = Counter((round((u - x) / 1000), round((v - y) / 1000)) for x, y in sample for u, v in flashes)
    candidates = [(x * 1000, y * 1000) for (x, y), count in votes.most_common(12) if count >= 2]
    ranked = sorted(((score(delta), delta) for delta in candidates if inside(delta)), reverse=True)
    if ranked and ranked[0][0] >= max(2, 0.85 * len(sample)) and ranked[0][0] > zero:
        hits, delta = ranked[0]
        if any(n == hits and dist(delta, d) > 10000 for n, d in ranked[1:]):
            fail("Ambiguous Excellon offset")
        audit(
            log,
            "AUX_ORIGIN",
            f"Applied {delta} nm offset matching {hits}/{len(sample)} sampled drill centers",
        )
        return delta
    # Edge-plated holes can have clipped lands instead of concentric flashes.
    # Only waive a missing match if the bore itself reaches the profile.
    registered = zero
    if radii and require_flash and zero < 0.75 * len(sample):
        registered += sum(
            area.exterior.distance(Point(x, y)) <= radii[x, y]
            and not len(index.query(Point(x, y), predicate="dwithin", distance=REGISTRATION_NM))
            for x, y in sample
        )
    if not inside((0, 0)) or (require_flash and registered < 0.75 * len(sample)):
        fail(f"Excellon registration unresolved ({zero}/{len(sample)} flash matches)")
    return (0, 0)


def import_gerber_dir_to_board_ir(
    gerber_dir: str | Path,
    *,
    stackup: StackupSpec | None = None,
    voltage_domains: VoltageDomainMap | None = None,
    explicit_voltage_mv: Mapping[str, int] | None = None,
    voltage_regime: VoltageRegime = "UNSPECIFIED",
    selv_max_voltage_mv: int = 5_000,
    galvanic_barriers: list[ir.GalvanicBarrierSpec] | None = None,
    board_id: str | None = None,
    fab_process_calibration: ir.FabProcessCalibration | None = None,
    thermal_boundary: ir.ThermalBoundarySpec | None = None,
) -> tuple[BoardIR, PreFlightBoardToken]:
    from gerbonara import graphic_primitives as gp
    from gerbonara.graphic_objects import Flash

    path = Path(gerber_dir)
    log = []
    files = [(name, raw, _role(name, raw)) for name, raw in _artwork(path).items()]
    inner = sorted({role for _, _, role in files if isinstance(role, int) and 0 < role < 1000})
    if stackup is None:
        stackup = _fab_stack(files, inner, log)
    if stackup is None and inner:
        names = ["F.Cu", *(f"In{i}.Cu" for i in inner), "B.Cu"]
        audit(
            log,
            "ASSUMED_STACKUP",
            f"Artwork indicates {len(names)} copper layers. Assumed 1.6 mm FR-4, 35 um copper and 25 um plating",
        )
        stackup = stack(log, nominal_layers(names))
    a = Assembly(stackup if stackup is not None else stack(log), log)
    if len(inner) > len(a.layers) - 2:
        fail("Stackup missing inner copper")
    film_layers = {0: a.layers[0], 1000: a.layers[-1], **dict(zip(inner, a.layers[1:-1]))}
    edges = []
    arcs = []
    flashes = {}
    holes = {}
    repeats = 0
    seen = set()
    priority = {".gko": 0, ".gme": 2, ".gm1": 3}
    files.sort(key=lambda item: priority.get(Path(item[0]).suffix.lower(), 1) if item[2] == "edge" else 1)
    for name, raw, role in files:
        if role is None or (role == "edge" and edges):
            continue
        if role == "drill":
            with warnings.catch_warnings(record=True) as notices:
                warnings.simplefilter("always", SyntaxWarning)
                f = gn.ExcellonFile.from_string(raw.decode("utf-8-sig"))
            for notice in notices:
                if "G90 header statement found after end of header" not in str(notice.message):
                    fail(f"Excellon parse warning in {name}: {notice.message}")
                audit(
                    log,
                    "EXCELLON_G90",
                    f"{name} {notice.message}. Absolute coordinates checked against copper flashes",
                )
            if not f.objects and re.search(rb"(?m)^X[-+0-9]", raw):
                fail(f"Unparsed drills in {name}")
            types = set(re.findall(rb"(?m)^;\s*TYPE=(PLATED|NON_PLATED)", raw.upper()))
            for i, obj in enumerate(f.objects):
                (pr,) = obj.to_primitives(unit=gn.MM)
                if isinstance(pr, gp.Circle):
                    x, y, dia = _nm(pr.x), _nm(pr.y), _nm(pr.r * 2)
                    slot = ()
                else:
                    line = _stroke(pr)
                    x, y = map(round, LineString(list(map(xy, line))).centroid.coords[0])
                    dia = _nm(pr.width)
                    slot = tuple(map(xy, line))
                plated = (b"PLATED" in types) if len(types) == 1 else obj.aperture.plated
                if plated is None:
                    plated = "npth" not in name.lower()
                key = x, y, dia, slot, plated
                tag = "via" in name.lower()
                if key in holes:
                    repeats += 1
                    if not tag:
                        continue
                holes[key] = (f"{name}#{i}", tag)
            continue
        f = gn.GerberFile.from_string(raw.decode("utf-8-sig"))
        items = [(f"{name}#{i}", p) for i, obj in enumerate(f.objects) for p in obj.to_primitives(unit=gn.MM)]
        if role == "edge":
            for _, pr in items:
                if isinstance(pr, (gp.Line, gp.Arc)):
                    pts = _stroke(pr)
                    edges.append(pts)
                    if len(pts) > 2:
                        arcs.append(ir.ArcSegmentNm(start=pts[0], mid=pts[len(pts) // 2], end=pts[-1]))
                elif isinstance(pr, gp.ArcPoly):
                    edges.append([point(*p) for p in _shape(pr).exterior.coords])
            if not edges:
                audit(log, "EMPTY_PROFILE", f"{name} contains no profile draws")
            continue
        layer = film_layers[role]
        seen.add(layer)
        for o in f.objects:
            if isinstance(o, Flash) and o.polarity_dark:
                (x, y), (u, v) = o.bounding_box(unit=gn.MM)
                key = layer, _nm((x + u) / 2), _nm((y + v) / 2)
                flashes[key] = max(flashes.get(key, 0), _nm(min(u - x, v - y)))
        if any(not p.polarity_dark for _, p in items):
            _regions(a, layer, name, _compose(items))
        else:
            for sid, pr in items:
                if isinstance(pr, (gp.Line, gp.Arc)) and pr.width > 0:
                    pts = _stroke(pr)
                    a.metal(
                        "arc" if len(pts) > 2 else "track",
                        layer,
                        0,
                        sid,
                        start=pts[0],
                        end=pts[-1],
                        mid=pts[len(pts) // 2] if len(pts) > 2 else None,
                        width_nm=_nm(pr.width),
                    )
                else:
                    _regions(a, layer, sid, _shape(pr))
    if not seen:
        fail("No copper artwork found")
    edge = outline(edges, log, arcs)
    if repeats:
        audit(
            log,
            "DUPLICATE_DRILLS",
            f"Matched {repeats} duplicate Excellon hits by position, diameter, path and plating",
        )
    if not holes:
        audit(log, "NO_DRILLS", "No Excellon hits supplied")
    plated_centers = [(x, y) for x, y, _, slot, pl in holes if pl and not slot]
    centers = plated_centers or [(x, y) for x, y, *_ in holes]
    centers_by_layer = [(x, y) for _, x, y in flashes]
    flash_tree = STRtree([Point(p) for p in centers_by_layer])
    radii = {}
    for x, y, d, *_ in holes:
        radii[x, y] = min(radii.get((x, y), d / 2), d / 2)
    boundary = _drill_boundary(edge)
    offset = _aux_origin(holes, flash_tree, boundary, log)
    if offset is None:
        try:
            offset = _alignment(
                centers,
                sorted(set(centers_by_layer)),
                edge,
                log,
                require_flash=bool(plated_centers),
                radii=radii,
            )
        except AssumptionViolation as exc:
            raise CandidateViolation(CandidateViolationCode.CV_SCHEMA, exc.message) from exc
    dx, dy = offset
    diameters = list(flashes.values())
    for (x, y, d, slot, plated), (sid, via) in holes.items():
        center = point(x + dx, y + dy)
        if boundary.distance(Point(*xy(center))) > d / 2:
            raise CandidateViolation(CandidateViolationCode.CV_SCHEMA, f"Drill {sid} outside board")
        kind = (
            ("slot_pth" if plated else "slot_npth")
            if slot
            else ("via" if via else "pth_pad")
            if plated
            else "npth"
        )
        ring = []
        if slot:
            poly = LineString(slot).buffer(d / 2, quad_segs=12)
            ring = [point(u + dx, v + dy) for u, v in poly.exterior.coords[:-1]]
        diameter = 0
        if plated:
            matches = flash_tree.query_nearest(Point(*xy(center)), max_distance=REGISTRATION_NM)
            diameter = max((diameters[j] for j in matches), default=0)
            if kind == "via" and not diameter and boundary.exterior.distance(Point(*xy(center))) > d / 2:
                fail(f"Plated via {sid} has no matching flash within {REGISTRATION_NM} nm")
            if not diameter:
                audit(
                    log,
                    "NO_PAD_FLASH",
                    f"{sid} has no matching flash. Retained drill without inferred annulus",
                )
        a.drill(kind, center, d, diameter, 0, sid, slot_outline=ring)
    _artwork_nets(a, files)
    return a.finish(
        board_id or path.stem,
        "gerber",
        edge,
        voltage_domains=voltage_domains,
        fab_process_calibration=fab_process_calibration,
        thermal_boundary=thermal_boundary,
        explicit_voltage_mv=explicit_voltage_mv,
        voltage_regime=voltage_regime,
        selv_max_voltage_mv=selv_max_voltage_mv,
        galvanic_barriers=galvanic_barriers,
    )
