"""EasyEDA Pro document logs and positional JSONL, lowered offline to BoardIR."""

from __future__ import annotations

import csv
import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Mapping
from decimal import Decimal
from io import BytesIO, StringIO
from math import atan2, degrees, dist, isclose, radians, tan
from pathlib import Path
from zipfile import ZipFile, is_zipfile

import numpy as np
from shapely import (
    LineString,
    Point,
    Polygon,
    STRtree,
    box,
    get_parts,
    make_valid,
    set_precision,
    unary_union,
)

import schemas.board_ir as ir
from schemas.board_ir import BoardIR, SchematicAndTerminalContract, VoltageDomainMap
from schemas.errors import AssumptionViolation

from .preflight_audit import (
    Assembly,
    VoltageRegime,
    audit,
    circular,
    complete_layers,
    fail,
    outline,
    pad_shape,
    thermal_label,
    place,
    point,
    slot_ring,
    stack,
    xy,
)

MIL = 25400


def _archives(raw, label, sidecars=None, depth=0):
    stream = BytesIO(raw)
    if not is_zipfile(stream):
        yield label, raw.decode("utf-8-sig"), sidecars or {}
        return
    if depth >= 4:
        fail("Excessively nested EasyEDA archive")
    with ZipFile(stream) as z:
        files = sorted(n for n in z.namelist() if not n.startswith("__MACOSX/"))
        for suffix in (".epro2", ".epcb2", ".epcb", ".epru"):
            names = [n for n in files if n.lower().endswith(suffix)]
            if names:
                break
        if not names:
            fail("No EasyEDA documents in archive")
        for name in names:
            root = Path(name).parent
            if root.name.lower() == "native_project":
                root = root.parent
            nearby = dict(sidecars or {})
            for file in files:
                path = Path(file)
                if (
                    path.parent.parent == root
                    and path.parent.name.lower() == "assembly"
                    and path.suffix.lower() == ".csv"
                ):
                    nearby[path.name.lower()] = z.read(file)
            yield from _archives(z.read(name), f"{label}/{name}", nearby, depth + 1)


def _csv_rows(raw):
    return csv.DictReader(StringIO(raw.decode("utf-8-sig")))


def _projects(path):
    for label, text, files in _archives(path.read_bytes(), path.name):
        boards, fps, devices = _documents(text)
        if not boards:
            fail(f"No PCB in {label}")
        for i, rows in enumerate(boards, 1):
            name = f"PCB_{i:02d}"
            bom = {}
            for row in _csv_rows(files.get(f"bom_{name.lower()}_en.csv", b"")):
                for ref in re.split(r"[,;\s]+", row.get("Designator") or ""):
                    if ref:
                        bom[ref] = row
            pins = None
            if "connectivity_en.csv" in files:
                pins = [
                    r
                    for r in _csv_rows(files["connectivity_en.csv"])
                    if not r.get("Board") or r["Board"] == name
                ]
            yield f"{label}/{name}", rows, fps, devices, bom, pins


def _legacy(r):
    t = r[0]
    if t == "HEAD":
        return r[1]
    if t == "NET":
        return dict(name=r[1])
    if t == "LAYER":
        return dict(layerId=r[1], layerType=r[2], use=bool(r[4] & 1))
    if t == "LAYER_PHYS":
        return dict(layerId=r[1], material=r[2], thickness=r[3], permittivity=r[4], lossTangent=r[5])
    if t == "ATTR":
        return dict(parentId=r[3], key=r[7], value=r[8])
    if t == "COMPONENT":
        return dict(layerId=r[3], x=r[4], y=r[5], angle=r[6], attrs=r[7])
    if t == "FOOTPRINT_NET":
        return dict(parent=r[1], child=r[2], net=r[3])
    if t == "PAD_NET":
        return dict(parent=r[1], num=r[2], padNet=r[3], pad=r[4] if len(r) > 4 else "")
    if t == "VIA":
        return dict(netName=r[3], centerX=r[5], centerY=r[6], holeDiameter=r[7], viaDiameter=r[8])
    if t == "TEARDROP":
        return dict(netName=r[2], layerId=r[3], path=r[4])
    if t == "REGION":
        return dict(
            layerId=r[3],
            path=r[6],
            prohibitType=r[5] if isinstance(r[5], list) else [],
        )
    if t == "BOARD":
        return dict(path=r[1])
    if t == "POURED":
        return dict(parent=r[1], pourFill=[dict(path=r[5], fill=r[3], strokeWidth=r[4])])
    if t not in ("LINE", "ARC", "PAD", "FILL", "POLY", "POUR"):
        return {}
    b = dict(netName=r[3], layerId=r[4])
    if t == "PAD":
        s = r[10]
        pad = (
            dict(padType=s[0], path=s[1])
            if s[0] == "POLYGON"
            else dict(padType=s[0], width=s[1], height=s[2], radius=s[3] if len(s) > 3 else 0)
        )
        b.update(
            num=r[5],
            centerX=r[6],
            centerY=r[7],
            padAngle=r[8],
            defaultPad=pad,
            hole=dict(holeType=r[9][0], width=r[9][1], height=r[9][2]) if r[9] else None,
            padOffsetX=r[12],
            padOffsetY=r[13],
            relativeAngle=r[14],
            plated=r[15],
        )
    elif t in ("LINE", "ARC"):
        b.update(
            startX=r[5],
            startY=r[6],
            endX=r[7],
            endY=r[8],
            angle=r[9] if t == "ARC" else 0,
            width=r[10 if t == "ARC" else 9],
        )
    else:
        b.update(
            path=r[6]
            if t == "POLY"
            else r[7]
            if t == "FILL"
            else next(x for x in r[5:] if isinstance(x, list)),
            width=r[5],
        )
    if t == "FILL" and r[6] == 2:
        for seq in b["path"]:
            for i, v in enumerate(seq):
                if v == "ARC":
                    seq[i + 1] /= 10
    return b


def _documents(text):
    doc = "PCB"
    uuid = ""
    rows = []
    revisions = {}
    boards = []
    footprints = {}
    devices = {}
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("["):
            r = json.loads(line)
            t = r[0]
            if t == "DOCTYPE":
                t, b = "DOCHEAD", dict(docType=r[1])
            else:
                b = _legacy(r)
            header = {"id": str(r[1]) if len(r) > 1 else ""}
        else:
            left, right = line.split("||", 1)
            header = json.loads(left)
            t = header["type"]
            b = json.loads(right.rstrip("|") or "null")
        if t == "DOCHEAD":
            doc = b["docType"]
            uuid = b.get("uuid", "")
            rows = []
            revisions = {}
            if doc == "PCB":
                boards.append(rows)
            if doc == "FOOTPRINT" and uuid:
                footprints[uuid] = rows
            continue
        if doc == "DEVICE" and t == "META":
            devices[uuid] = b.get("attributes", {})
        if doc not in ("FOOTPRINT", "PCB"):
            continue
        if doc == "FOOTPRINT" and t == "HEAD":
            footprints[b["uuid"]] = rows
        if not boards and doc == "PCB":
            boards.append(rows)
        sid = header.get("id", "")
        if sid and not line.startswith("["):
            # A document may contain multiple revisions or a tombstone. In
            # particular, do not resurrect a cache with an older ticket.
            revision = header.get("ticket", 0)
            identity = (t, sid)
            if identity in revisions:
                if revision < revisions[identity]:
                    continue
                rows[:] = [v for v in rows if v[:2] != identity]
            revisions[identity] = revision
        if b is None or header.get("deleted"):
            rows[:] = [v for v in rows if v[:2] != (t, sid)]
            continue
        if not line.startswith("[") and sid.startswith("["):
            key = json.loads(sid)
            if t == "NET":
                b["name"] = key[1]
            if t == "FOOTPRINT_NET":
                b.update(parent=key[1], child=key[2])
            if t == "PAD_NET":
                b.update(parent=key[1], num=key[2], pad=key[3] if len(key) > 3 else "")
            if t == "POURED":
                b["parent"] = key[1]
            if t in ("LAYER_PHYS", "LAYER"):
                b["layerId"] = key[1]
        rows.append((t, sid, b, header.get("ticket", 0)))
    return boards, footprints, devices


def _arc(a, b, angle):
    if not angle or a == b:
        return [a, b]
    x, y = xy(a)
    u, v = xy(b)
    f = 0.5 / tan(radians(angle) / 2)
    return circular(a, b, ((x + u) / 2 - (v - y) * f, (y + v) / 2 + (u - x) * f), angle < 0)


def _path(seq, scale=MIL):
    def pt(x, y):
        return point(x * scale, y * scale)

    if seq[0] == "CIRCLE":
        _, x, y, r = seq[:4]
        return [pt(*p) for p in Point(x, y).buffer(r, quad_segs=16).exterior.coords]
    if seq[0] == "R":
        _, x, y, w, h, ang, *rest = seq
        r = min(rest[0] or 0, w / 2, h / 2) if rest else 0
        rect = box(r, -h + r, w - r, -r)
        if r:
            rect = rect.buffer(r, quad_segs=16)
        return [place(pt(x, y), u * scale, v * scale, ang) for u, v in rect.exterior.coords]
    result = [pt(*seq[:2])]
    i = 2
    while i < len(seq):
        if seq[i] == "L":
            i += 1
        if seq[i] == "ARC":
            result.extend(_arc(result[-1], pt(*seq[i + 2 : i + 4]), seq[i + 1])[1:])
            i += 4
        elif isinstance(seq[i], str):
            fail(f"Unsupported EasyEDA path command {seq[i]}")
        else:
            result.append(pt(*seq[i : i + 2]))
            i += 2
    return result


def _paths(b, scale=MIL):
    path = b["path"]
    return [_path(s, scale) for s in (path if isinstance(path[0], list) else [path])]


def _layers(rows, log):
    physical = {b["layerId"]: b for t, _, b, _ in rows if t == "LAYER_PHYS"}
    active = {
        b["layerId"]
        for t, _, b, _ in rows
        if t == "LAYER" and b.get("use") and 15 <= b.get("layerId", 0) <= 46
    }
    ids = [1, *sorted(i for i in active | physical.keys() if 15 <= i <= 46), 2]
    names = [{1: "F.Cu", 2: "B.Cu"}.get(i, f"In{j}.Cu") for j, i in enumerate(ids)]
    cores = sorted(
        (b for i, b in physical.items() if 361 <= i <= 392), key=lambda b: b.get("zIndex", b["layerId"])
    )
    layers = []
    for j, i in enumerate(ids):
        if j:
            lo = physical.get(ids[j - 1], {}).get("zIndex")
            hi = physical.get(i, {}).get("zIndex")
            if lo is not None and hi is not None and any("zIndex" in c for c in cores):
                gap = [c for c in cores if lo < c.get("zIndex", lo) < hi]
            else:
                gap = cores[j - 1 : j] if len(cores) == len(ids) - 1 else []
            for core in gap or [{}]:
                layers.append(
                    (
                        core.get("material") or "FR-4",
                        False,
                        round((core.get("thickness") or 0) * MIL),
                        round(core["permittivity"] * 1e6) if core.get("permittivity") else None,
                        round(core["lossTangent"] * 1e6) if core.get("lossTangent") else None,
                    )
                )
        layers.append((names[j], True, round((physical.get(i, {}).get("thickness") or 0) * MIL), None, None))
    if any(t <= 0 for _, _, t, _, _ in layers):
        audit(
            log,
            "ASSUMED_STACKUP",
            f"Incomplete {len(ids)}L stack. Assumed 35 um for missing copper and distributed missing FR-4 thickness against 1.6 mm nominal total",
        )
        layers = complete_layers(layers)
    return stack(log, layers, correct_templates=True), ids


def _pad(a, b, sid, net, origin, angle, mirror, layer):
    def nm(v):
        return round((v or 0) * MIL)

    center = place(origin, b["centerX"] * MIL, b["centerY"] * MIL, angle, mirror)
    sign = -1 if mirror else 1
    rotation = angle + sign * (b.get("padAngle") or 0)
    copper = place(center, nm(b.get("padOffsetX")), nm(b.get("padOffsetY")), rotation, mirror)
    spec = b["defaultPad"]
    poly = []
    if spec["padType"] == "POLYGON":
        pts = _paths(spec)[0]
        poly = [place(origin, *xy(p), angle, mirror) for p in pts]
        x, y, u, v = Polygon(list(map(xy, pts))).bounds
        w, h = round(u - x), round(v - y)
        shape = "polygon"
    else:
        w, h = nm(spec["width"]), nm(spec["height"])
        shape = {
            "RECT": "roundrect" if spec.get("radius") else "rect",
            "ELLIPSE": "circle" if w == h else "oval",
            "OVAL": "oval",
            "ROUND": "circle",
        }[spec["padType"]]
    hole = b.get("hole") or {}
    dw = nm(hole.get("width"))
    dh = nm(hole.get("height")) or dw
    if b["layerId"] != 12 and 0 < max(dw, dh) < 50000:
        audit(a.log, "DUMMY_SMD_DRILL", f"Stripped {dw} x {dh} nm from {sid}", a.pad_count + 1)
        dw = dh = 0
    return a.pad(
        b["num"],
        net,
        layer,
        copper,
        shape,
        w,
        h,
        rotation,
        sid,
        min(dw, dh),
        b.get("plated", True),
        slot_ring(center, dw, dh, rotation + sign * (b.get("relativeAngle") or 0)) if dw else [],
        poly,
        center,
        # Pro's "radius" is the corner diameter as a percentage of the short side.
        radius=round(
            Decimal(str(min(spec["width"], spec["height"]))) * MIL * Decimal(str(spec["radius"])) / 200
        )
        if shape == "roundrect"
        else None,
        thermal=bool(b.get("isThermalPad"))
        or thermal_label(b["num"], b.get("name"), b.get("pinName"), b.get("padType"), spec.get("name")),
    )


def _prohibitions(values):
    flags = {v.upper() for v in values or []}
    if not flags:
        return ["tracks", "vias", "pads", "copperpour"]
    aliases = {
        "tracks": {"TRACK", "TRACKS", "LINE", "ARC"},
        "vias": {"VIA", "VIAS"},
        "pads": {"PAD", "PADS"},
        "copperpour": {"COPPER", "FILL", "PLANE", "POUR", "COPPERPOUR"},
        "footprints": {"COMPONENT", "FOOTPRINT"},
    }
    return [name for name, keys in aliases.items() if keys & flags]


def _check_repair(a, code, label, poly, repaired):
    # A bowtie can have zero signed area and two nonempty lobes. Only discard lines/points.
    if poly.area == 0 and repaired.area == 0:
        audit(a.log, code, f"Dropped collapsed {label} with zero area")
        return False
    if poly.area <= 0 or not isclose(repaired.area, poly.area, rel_tol=1e-6):
        fail(f"Ambiguous {label} repair changes area from {poly.area} to {repaired.area} nm²")
    return True


def _slot(a, ring, sid, cid, edge):
    if ring and ring[0] == ring[-1]:
        ring = ring[:-1]
    if len(ring) < 3:
        audit(a.log, "SLOT_REPAIR", f"Dropped collapsed milled slot {sid} with zero area")
        return
    poly = Polygon(list(map(xy, ring)))
    if not poly.is_valid:
        fixed = make_valid(poly, method="structure", keep_collapsed=False)
        if not _check_repair(a, "SLOT_REPAIR", f"milled slot {sid}", poly, fixed):
            return
        if not isinstance(fixed, Polygon) or fixed.is_empty or fixed.interiors:
            fail(f"Ambiguous milled slot {sid}")
        ring = [point(*v) for v in fixed.exterior.coords[:-1]]
        repaired = Polygon(list(map(xy, ring)))
        _check_repair(a, "SLOT_REPAIR", f"milled slot {sid}", poly, repaired)
        audit(
            a.log,
            "SLOT_REPAIR",
            f"{sid} repaired self-crossing route, area change {repaired.area - poly.area} nm²",
        )
        poly = repaired
    if not poly.is_valid or not poly.area:
        fail(f"Invalid milled slot {sid}")
    if not edge.covers(poly):
        clipped = poly.intersection(edge, grid_size=1)
        if not clipped.area:
            fail(f"Milled slot {sid} outside board interior")
        if not isinstance(clipped, Polygon) or clipped.interiors or not clipped.is_valid:
            fail(f"Ambiguous clipped milled slot {sid}")
        audit(a.log, "SLOT_CLIPPED", f"{sid} clipped to board, area {poly.area} to {clipped.area} nm²")
        poly = clipped
        ring = [point(*v) for v in poly.exterior.coords[:-1]]
    center = point(*poly.centroid.coords[0])
    if not edge.contains(Point(*xy(center))):
        fail(f"Milled slot {sid} centroid outside board interior")
    # GEOS may set floating point flags for parallel hull edges.
    with np.errstate(divide="ignore", invalid="ignore"):
        corners = list(poly.minimum_rotated_rectangle.exterior.coords)
    width = round(min(dist(p, q) for p, q in zip(corners, corners[1:])))
    a.slot(ring, width)
    a.drill("slot_npth", center, width, 0, 0, sid, component_id=cid, slot_outline=ring)


def _fill(a, t, sid, rings, layer, net, cid):
    if len(rings) == 1 and len(rings[0]) < 3:
        audit(a.log, "SELF_INTERSECTION", f"Dropped collapsed {t} {sid} with zero area")
        return
    poly = Polygon(list(map(xy, rings[0])), [list(map(xy, r)) for r in rings[1:]])
    pieces = [rings]
    if not poly.is_valid:
        decoded = make_valid(poly)
        if not _check_repair(a, "SELF_INTERSECTION", f"{t} {sid}", poly, decoded):
            return
        valid = set_precision(decoded, 1)
        _check_repair(a, "SELF_INTERSECTION", f"{t} {sid}", poly, valid)
        if not valid.equals(decoded):
            audit(
                a.log,
                "GRID_INTERSECTION",
                f"{sid} fractional intersections snapped to 1 nm, area change {valid.area - decoded.area} nm²",
            )
        pieces = []
        for geom in get_parts(valid):
            for piece in get_parts(geom):
                if not isinstance(piece, Polygon):
                    continue
                paths = [
                    [point(x, y) for x, y in ring.coords[:-1]] for ring in (piece.exterior, *piece.interiors)
                ]
                snapped = Polygon(list(map(xy, paths[0])), [list(map(xy, h)) for h in paths[1:]])
                if not snapped.is_valid or not snapped.equals(piece):
                    fail(f"Cannot preserve {t} {sid} area on the integer nm grid")
                pieces.append(paths)
        if not pieces:
            fail(f"Degenerate {t} {sid}")
        audit(
            a.log,
            "SELF_INTERSECTION",
            f"Decomposed {t} {sid} into {len(pieces)} polygons, area {valid.area} nm²",
            *range(len(a.copper) + 1, len(a.copper) + 1 + len(pieces)),
        )
    for paths in pieces:
        a.metal(
            "fill",
            layer,
            net,
            sid,
            polygon=paths[0],
            holes=paths[1:],
            component_id=cid,
            is_teardrop=t == "TEARDROP",
        )


def _keepout_ring(a, ring, sid):
    if len(ring) < 3:
        fail(f"Degenerate keepout {sid}")
    poly = Polygon(list(map(xy, ring)))
    if poly.is_valid:
        return ring
    # A twice-traced overlap is still prohibited. Require one shell containing
    # every even-odd face, with the excess area accounted for by double coverage.
    shell = make_valid(poly, method="structure", keep_collapsed=False)
    faces = make_valid(poly)
    if (
        not isinstance(shell, Polygon)
        or shell.is_empty
        or shell.interiors
        or not shell.covers(faces)
        or not isclose(poly.area, 2 * shell.area - faces.area, rel_tol=1e-9)
    ):
        fail(f"Ambiguous keepout {sid}")
    audit(a.log, "SELF_INTERSECTION", f"Kept overlapping keepout {sid} as one shell, area {shell.area} nm²")
    return [point(*v) for v in shell.exterior.coords[:-1]]


def _draw(a, t, sid, b, layers, edge, origin=point(0, 0), angle=0, mirror=False, cid=None):
    lid = b["layerId"]
    net = a.net(b.get("netName"))
    if mirror and lid in (1, 2):
        lid = 3 - lid

    def transform(p):
        return place(origin, *xy(p), angle, mirror)

    if (lid == 12 and t == "FILL") or (cid and lid == 11 and t == "POLY"):
        for path in _paths(b):
            ring = list(map(transform, path))
            if t == "POLY" and ring[0] != ring[-1]:
                if not b.get("width"):
                    fail(f"Open footprint slot without width {sid}")
                route = LineString(list(map(xy, ring))).buffer(b["width"] * MIL / 2)
                ring = [point(*p) for p in route.exterior.coords[:-1]]
            _slot(a, ring, sid, cid, edge)
        return
    if lid not in layers and not (lid == 12 and t == "REGION"):
        return
    layer = layers.get(lid)
    if t in ("LINE", "ARC"):
        start, end = [transform(point(b[k + "X"] * MIL, b[k + "Y"] * MIL)) for k in ("start", "end")]
        arc = _arc(start, end, b.get("angle", 0) * (-1 if mirror else 1))
        a.metal(
            "arc" if len(arc) > 2 else "track",
            layer,
            net,
            sid,
            start=start,
            end=end,
            mid=arc[len(arc) // 2] if len(arc) > 2 else None,
            width_nm=round(b["width"] * MIL),
            component_id=cid,
        )
        return
    rings = [list(map(transform, path)) for path in _paths(b)]
    if t == "REGION":
        values = b.get("prohibitType") or []
        if any(not isinstance(v, str) for v in values):
            audit(
                a.log,
                "LEGACY_REGION_FLAGS",
                f"{sid} numeric restrictions {values}, assumed all copper primitives",
            )
            values = []
        prohibited = _prohibitions(values)
        if not prohibited:
            audit(a.log, "UNMAPPED_REGION", f"{sid} {b.get('prohibitType')}")
            return
        for ring in rings:
            a.keepouts.append(
                ir.KeepoutRegion(
                    keepout_id=len(a.keepouts) + 1,
                    name=b.get("name") or sid,
                    kind="mechanical_keepout" if prohibited == ["footprints"] else "copper_keepout",
                    prohibited_primitives=prohibited,
                    layer_ids=a.layers if lid == 12 else [layer],
                    polygon=_keepout_ring(a, ring, sid),
                    owner_component_id=cid,
                )
            )
    elif t == "POLY":
        for ring in rings:
            for p, q in zip(ring, ring[1:]):
                a.metal(
                    "track",
                    layer,
                    net,
                    sid,
                    start=p,
                    end=q,
                    width_nm=round(b["width"] * MIL),
                    component_id=cid,
                )
    else:
        _fill(a, t, sid, rings, layer, net, cid)


def _pours(a, rows, layers, edge):
    parents = {s: (b, ticket) for t, s, b, ticket in rows if t == "POUR"}
    caches = defaultdict(list)
    for t, s, b, ticket in rows:
        if t != "POURED":
            continue
        parent = b.get("parent", b.get("parentId"))
        if (
            parent not in parents
            or (ticket and ticket < parents[parent][1])
            or b.get("parentTicket", parents[parent][1]) != parents[parent][1]
        ):
            audit(a.log, "STALE_POURED", f"Quarantined {s}, parent {parent}, cache ticket {ticket}")
            continue
        caches[parent].extend(b["pourFill"])
    boundary = Polygon(list(map(xy, edge.outer_ring))).envelope.buffer(1000000)
    for sid, (b, _) in parents.items():
        rings = _paths(b)
        parent = Polygon(list(map(xy, rings[0]))).envelope
        if not boundary.intersects(parent):
            fail(f"Off-board POUR {sid}")
        layer = layers[b["layerId"]]
        net = a.net(b.get("netName"))
        if not caches[sid]:
            audit(
                a.log,
                "UNFILLED_POUR",
                f"{sid} design boundary only, no valid fill. Excluded from conductive metal",
            )
            continue
        for fill in caches[sid]:
            # POURED uses 10-mil canvas units. Check both parent and board.
            paths = _paths(fill, 10 * MIL)
            bounds = parent.buffer(1000000)

            def fits(paths):
                return all(bounds.covers(Point(*xy(p))) for path in paths for p in path)

            scale = 10 * MIL
            if not fits(paths):
                paths = _paths(fill, MIL)
                scale = MIL
                if not fits(paths):
                    fail(f"POURED outside parent and board bounds {sid}")
            if fill.get("fill", True):
                a.metal(
                    "pour",
                    layer,
                    net,
                    sid,
                    polygon=paths[0],
                    holes=paths[1:],
                    width_nm=round(fill.get("strokeWidth", 0) * scale) or None,
                )
            else:
                for path in paths:
                    for u, v in zip(path, path[1:]):
                        a.metal(
                            "track",
                            layer,
                            net,
                            sid,
                            start=u,
                            end=v,
                            width_nm=round(fill["strokeWidth"] * scale),
                        )


def _library(path, log):
    raw = path.read_bytes()
    (archive,) = _archives(raw, path.name)
    (rows,), fps, _ = _documents(archive[1])
    attrs = defaultdict(dict)
    nets = defaultdict(dict)
    for t, s, b, _ in rows:
        if t == "ATTR":
            attrs[b["parentId"]][b["key"]] = b["value"]
        if t == "PAD_NET":
            nets[b["parent"]][b["pad"]] = b.get("padNet")
    audit(
        log,
        "EXTERNAL_FOOTPRINTS",
        f"Missing legacy footprint definitions only from {path.name} sha256={hashlib.sha256(raw).hexdigest()}. Original placements and nets retained",
    )
    return {
        v["Designator"]: (fps[v["Footprint"]], nets[k])
        for k, v in attrs.items()
        if "Designator" in v and v.get("Footprint") in fps
    }


def _profile(edges, rows, log):
    """Resolve closed stroked profiles when separate drafting lines overrun corners."""
    trial = []
    try:
        result = outline(edges, trial)
    except AssumptionViolation:
        strokes = [
            b
            for t, _, b, _ in rows
            if t == "POLY"
            and b.get("layerId") == 11
            and b.get("polyType") in ("NORMAL", "BOARD_OUTLINE")
            and b.get("width", 0) > 0
        ]
        if len(strokes) != len(edges) or (
            len(strokes) < 3 and not any(b.get("polyType") == "BOARD_OUTLINE" for b in strokes)
        ):
            raise
        # No snap beyond 50 um. Accept only physically closed ink, and
        # require every separate piece of ink to enclose at least one loop.
        ink = unary_union(
            [LineString(list(map(xy, path))).buffer(b["width"] * MIL / 2) for path, b in zip(edges, strokes)]
        )
        loops = []
        for piece in get_parts(ink):
            if not piece.interiors:
                raise
            for loop in piece.interiors:
                widths = [
                    b["width"]
                    for path, b in zip(edges, strokes)
                    if piece.intersects(LineString(list(map(xy, path))))
                ]
                half = min(widths) * MIL / 2
                loops.append(Polygon(loop).buffer(half, join_style="mitre"))
        loops.sort(key=lambda g: -g.area)
        if any(not isinstance(g, Polygon) or not g.is_valid for g in loops):
            raise

        def coords(g):
            return [point(x, y) for x, y in g.exterior.coords[:-1]]

        panels = []
        cutouts = []
        for g in loops:
            if any(other.contains(g) for other in panels):
                cutouts.append(coords(g))
            elif any(other.intersects(g) for other in panels):
                raise
            else:
                panels.append(g)
        ring = coords(panels[0])
        if len(panels) > 1:
            fail(f"Disconnected board outlines: {len(panels)} profiles cannot share one outer ring")
        audit(
            log,
            "STROKED_PROFILE",
            "Overrunning lines with closed stroke contours. Estimated cut centerlines from interior loops and minimum local pen width",
        )
        return ir.BoardOutline(outer_ring=ring, cutouts=cutouts)
    log.extend(trial)
    return result


def import_easyeda_project_to_board_irs(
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
    library_zip: str | Path | None = None,
) -> list[BoardIR]:
    """Import every PCB in deterministic archive path and document order."""
    path = Path(path)
    projects = list(_projects(path))
    base = board_id or path.stem
    return [
        _import_board(
            *project[1:],
            voltage_domains=voltage_domains,
            explicit_voltage_mv=explicit_voltage_mv,
            voltage_regime=voltage_regime,
            selv_max_voltage_mv=selv_max_voltage_mv,
            galvanic_barriers=galvanic_barriers,
            contract=contract,
            board_id=base if len(projects) == 1 else f"{base}/{project[0]}",
            fab_process_calibration=fab_process_calibration,
            thermal_boundary=thermal_boundary,
            library_zip=library_zip,
        )
        for project in projects
    ]


def import_easyeda_to_board_ir(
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
    library_zip: str | Path | None = None,
) -> BoardIR:
    path = Path(path)
    projects = list(_projects(path))
    if len(projects) != 1:
        fail(f"Expected one PCB, found {len(projects)}. Use import_easyeda_project_to_board_irs")
    return _import_board(
        *projects[0][1:],
        voltage_domains=voltage_domains,
        explicit_voltage_mv=explicit_voltage_mv,
        voltage_regime=voltage_regime,
        selv_max_voltage_mv=selv_max_voltage_mv,
        galvanic_barriers=galvanic_barriers,
        contract=contract,
        board_id=board_id or path.stem,
        fab_process_calibration=fab_process_calibration,
        thermal_boundary=thermal_boundary,
        library_zip=library_zip,
    )


def _part(meta, bom, ref):
    for key in (
        "MPN",
        "Manufacturer Part",
        "BOM_Manufacturer Part",
        "Supplier Part",
        "LCSC",
        "Value",
        "Name",
        "Footprint",
    ):
        for source in (meta, bom):
            value = str(source.get(key) or "").strip()
            if (
                value
                and value not in ("~", "-")
                and not re.fullmatch(r"[a-fA-F0-9]{16}|[a-fA-F0-9]{32}", value)
                and not value.startswith("=")
            ):
                return value
    return ref


def _connectivity(a, rows):
    pins = defaultdict(set)
    for c in a.components:
        for pad in c.pads:
            pins[f"{c.refdes}-{pad.pin_number}"].add((c.component_id, pad.logical_pin_group_id))
    links = {}
    for row in rows:
        key = row.get("Component-Pin") or row.get("English Component-Pin")
        name = row.get("Net") or row.get("English Net")
        if not name:
            continue
        if len(pins[key]) != 1:
            audit(a.log, "UNRESOLVED_CONNECTIVITY", f"Missing or ambiguous pin {key} on {name}")
            continue
        cid, group = next(iter(pins[key]))
        links[cid, group, name] = ir.NetPinLink(
            net_id=a.net(name), component_id=cid, logical_pin_group_id=group
        )
    audit(a.log, "CONNECTIVITY_CSV", f"{len(rows)} rows, {len(links)} distinct expected links")
    return ir.SchematicAndTerminalContract(expected_net_pins=list(links.values()))


def _board_masks(rows, layers):
    # Free-standing mask artwork can expose a pad without a footprint mask primitive.
    openings = defaultdict(list)
    for kind, _, obj, _ in rows:
        lid = obj.get("layerId")
        if lid not in (5, 6) or kind not in ("FILL", "POLY", "LINE", "ARC"):
            continue
        layer = layers[lid - 4]
        if kind in ("LINE", "ARC"):
            paths = [
                _arc(
                    *[point(obj[k + "X"] * MIL, obj[k + "Y"] * MIL) for k in ("start", "end")],
                    obj.get("angle", 0),
                )
            ]
        else:
            paths = _paths(obj)
        if kind == "FILL":
            openings[layer].append(
                make_valid(Polygon(list(map(xy, paths[0])), [list(map(xy, h)) for h in paths[1:]]))
            )
        else:
            for path in paths:
                line = LineString(list(map(xy, path)))
                width = (obj.get("width") or 0) * MIL
                openings[layer].append(line.buffer(width / 2) if width else line)
    return {layer: STRtree(shapes) for layer, shapes in openings.items()}


def _mask_open(obj, defaults, mirror=False):
    lid = obj["layerId"]
    if mirror and lid in (1, 2):
        lid = 3 - lid
    for layer, expansion, default in (
        (1, obj.get("topSolderExpansion"), defaults.get("padTopExpan")),
        (
            2,
            obj.get("bottomSolderExpansion", obj.get("botSolderExpansion")),
            defaults.get("padBotExpan", defaults.get("padBottomExpan")),
        ),
    ):
        if lid not in (layer, 12):
            continue
        if expansion is None:
            expansion = default
        if expansion is None:
            continue
        spec = obj["defaultPad"]
        if spec["padType"] == "POLYGON":
            x, y, u, v = Polygon(list(map(xy, _paths(spec)[0]))).bounds
            short_side = min(u - x, v - y) / MIL
        else:
            short_side = min(spec["width"], spec["height"])
        if 2 * expansion > -short_side:
            return True
    return False


def _import_board(
    rows,
    fps,
    devices,
    bom,
    connectivity,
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
    library_zip: str | Path | None = None,
) -> BoardIR:
    lib_path = Path(library_zip) if library_zip is not None else None
    if lib_path is not None and not lib_path.is_file():
        fail(f"Missing footprint library archive: {lib_path}")
    log = []
    physical, ids = _layers(rows, log)
    a = Assembly(physical, log)
    layers = dict(zip(ids, a.layers, strict=True))
    masks = _board_masks(rows, layers)
    library = None
    attrs = defaultdict(dict)
    pins = {}
    fp_nets = {}
    solder = {}
    pin_keys = defaultdict(list)
    linked = set()
    unbound = set()
    edges = []
    board = []
    for t, s, b, _ in rows:
        if t == "NET":
            a.net(b["name"])
        elif t == "ATTR":
            attrs[b["parentId"]][b["key"]] = b.get("value")
        elif t == "RULE" and b.get("ruleState") == "DEFAULT" and "SOLDER" in s.upper():
            solder = b.get("ruleContext", {})
        elif t == "FOOTPRINT_NET":
            fp_nets[b["parent"], b["child"]] = b.get("net", b.get("netName"))
        elif t == "PAD_NET":
            if b["num"] == "" and not b.get("padNet"):
                audit(log, "NON_PAD_LINK", f"Ignored empty PAD_NET {s}")
                continue
            key = b["parent"], str(b["num"]), b["pad"]
            if key not in pins:
                pin_keys[key[:2]].append(key)
            pins[key] = b.get("padNet")
        elif t == "BOARD":
            board.extend(_paths(b))
        elif b.get("layerId") == 11:
            if t in ("POLY", "FILL"):
                edges.extend(_paths(b))
            if t in ("LINE", "ARC"):
                edges.append(
                    _arc(
                        *[point(b[k + "X"] * MIL, b[k + "Y"] * MIL) for k in ("start", "end")],
                        b.get("angle", 0),
                    )
                )
    edge = outline(board, log) if board else _profile(edges, rows, log)
    interior = Polygon(list(map(xy, edge.outer_ring)), [list(map(xy, h)) for h in edge.cutouts])
    draw = {"LINE", "ARC", "TEARDROP", "FILL", "POLY", "REGION"}
    for t, s, b, _ in rows:
        if t == "VIA":
            a.drill(
                "via",
                point(b["centerX"] * MIL, b["centerY"] * MIL),
                round(b["holeDiameter"] * MIL),
                round(b["viaDiameter"] * MIL),
                a.net(b.get("netName")),
                s,
            )
        elif t in draw:
            _draw(a, t, s, b, layers, interior)
        elif t in ("COMPONENT", "PAD"):
            loose = t == "PAD"
            origin = point(0, 0) if loose else point(b["x"] * MIL, b["y"] * MIL)
            angle = b.get("angle", 0)
            mirror = not loose and (b["layerId"] == 2 or b.get("isMirror", False))
            meta = {**(b.get("attrs") or {}), **attrs[s]}
            dev = meta.get("Device")
            meta = {**devices.get(dev, {}), **meta}
            fp = meta.get("Footprint")
            ref = meta.get("Designator") or s
            part = _part(meta, bom.get(ref, {}), ref)
            vias = []
            mask = False
            cid = len(a.components) + 1
            pads = []
            body = []
            parts = [(t, s, b, 0)] if loose else fps.get(fp)
            if parts is None:
                if library is None:
                    if lib_path is None:
                        fail(f"Missing footprint {fp} for {ref}")
                    try:
                        library = _library(lib_path, log)
                    except AssumptionViolation:
                        raise
                    except Exception as exc:
                        fail(f"Invalid footprint library archive: {lib_path}: {exc}")
                if ref not in library:
                    fail(f"Missing footprint {fp} for {ref}")
                parts, other = library[ref]
                own = defaultdict(list)
                for (parent, num, pid), net in pins.items():
                    if parent == s:
                        own[num, net].append(pid)
                remapped = []
                for kind, pid, obj, ver in parts:
                    if kind == "PAD":
                        if pid not in other:
                            fail(f"Missing footprint pin binding for {ref}.{obj['num']}")
                        matches = own[str(obj["num"]), other[pid]]
                        if not matches:
                            fail(f"Footprint pin mismatch for {ref}.{obj['num']}")
                        pid = matches.pop(0)
                    remapped.append((kind, pid, obj, ver))
                if any(own.values()):
                    fail(f"Incomplete pin coverage for {ref}")
                parts = remapped
                audit(
                    log,
                    "LIBRARY_FOOTPRINT",
                    f"{ref} {fp} matched by reference, pin and net",
                    len(a.components) + 1,
                )
            for kind, pid, obj, _ in parts:
                lid = obj.get("layerId")
                source = s if loose else f"{s}/{pid}"
                # Pro logs can address either the local ID or its instance-prefixed form.
                binding = (s, s + pid) if (s, s + pid) in fp_nets else (s, pid)
                if lid in (5, 6) and kind in draw and kind != "REGION":
                    mask = True
                if kind == "VIA":
                    key = (s, pid, pid)
                    if key in pins:
                        linked.add(key)
                    name = fp_nets.get(binding, pins.get(key) or obj.get("netName"))
                    center = place(origin, obj["centerX"] * MIL, obj["centerY"] * MIL, angle, mirror)
                    vias.append((center, obj, name, source))
                elif kind == "PAD":
                    mask |= _mask_open(obj, solder, mirror)
                    num = str(obj["num"])
                    key = (s, num, pid) if (s, num, pid) in pins else (s, num, "")
                    alternatives = pin_keys[s, num]
                    if key not in pins and len(alternatives) == 1 and num:
                        key = alternatives[0]
                        audit(
                            log,
                            "REBOUND_PAD_NET",
                            f"{ref}.{num} remapped {key[2]} to {pid} by unique pin number",
                        )
                    name = fp_nets.get(binding, pins.get(key, obj.get("netName")))
                    if key in pins:
                        linked.add(key)
                    elif not loose and num and not name:
                        unbound.add(s)
                    lids = a.layers if lid == 12 else [layers[3 - lid if mirror and lid in (1, 2) else lid]]
                    pads.append(_pad(a, obj, source, a.net(name), origin, angle, mirror, lids))
                elif kind == "POLY" and lid in (48, 49):
                    ring = _paths(obj)[0]
                    if ring[0] == ring[-1]:
                        ring = ring[:-1]
                        if len(ring) < 3 or not Polygon(list(map(xy, ring))).area:
                            audit(log, "DEGENERATE_COURTYARD", f"Ignored zero-area courtyard {source}")
                        elif len(ring) > len(body):
                            body = [place(origin, *xy(p), angle, mirror) for p in ring]
                elif kind in draw:
                    if binding in fp_nets:
                        obj = dict(obj, netName=fp_nets[binding])
                    _draw(a, kind, source, obj, layers, interior, origin, angle, mirror, cid)
            for center, obj, name, source in vias:
                net = a.net(name)
                if not net:
                    contact = Point(*xy(center)).buffer(obj["viaDiameter"] * MIL / 2)
                    matches = {p.net_id for p in pads if p.net_id and pad_shape(p).intersects(contact)}
                    if len(matches) == 1:
                        net = matches.pop()
                    else:
                        audit(log, "UNASSIGNED_VIA", f"{source} touches {len(matches)} candidate nets")
                a.drill(
                    "via",
                    center,
                    round(obj["holeDiameter"] * MIL),
                    round(obj["viaDiameter"] * MIL),
                    net,
                    source,
                    component_id=cid,
                )
            if masks and not mask:
                mask = any(
                    len(masks[layer].query(pad_shape(p), predicate="intersects")) > 0
                    for p in pads
                    for layer in p.layer_ids
                    if layer in masks
                )
            a.component(ref, part, pads[0].center if loose else origin, angle, mirror, pads, s, body, mask)
    missing = pins.keys() - linked
    for key in sorted(missing):
        if key[0] in unbound:
            fail(f"Unresolved PAD_NET {key} with unbound physical pad")
        audit(log, "STALE_PAD_NET", f"Quarantined orphan PAD_NET {key} net={pins[key]!r}")
    _pours(a, rows, layers, edge)
    if contract is None and connectivity is not None:
        contract = _connectivity(a, connectivity)
    return a.finish(
        board_id,
        "easyeda",
        edge,
        voltage_domains=voltage_domains,
        fab_process_calibration=fab_process_calibration,
        thermal_boundary=thermal_boundary,
        explicit_voltage_mv=explicit_voltage_mv,
        voltage_regime=voltage_regime,
        selv_max_voltage_mv=selv_max_voltage_mv,
        galvanic_barriers=galvanic_barriers,
        contract=contract,
    )


def export_board_ir_to_easyeda(board: BoardIR) -> str:
    """Flatten placed geometry into Pro positional PCB JSONL. No editable library dependencies."""
    ir.validate_board_ir_integrity(board)
    rows = [
        ["DOCTYPE", "PCB", "1.8"],
        ["HEAD", {"title": board.board_id}],
        ["CANVAS", 0, 0, "mm", 5, 5, 5, 5, 0.5, 0.5, 0, 0, 5],
    ]
    cu = [layer_spec for layer_spec in board.stackup.layers if layer_spec.kind == "copper"]
    layers = {layer_spec.layer_id: i for layer_spec, i in zip(cu, [1, *range(15, 13 + len(cu)), 2])}
    for layer_spec in cu:
        lid = layers[layer_spec.layer_id]
        rows.append(
            [
                "LAYER",
                lid,
                {1: "TOP", 2: "BOTTOM"}.get(lid, "INNER"),
                layer_spec.name,
                3,
                "#ff0000",
                1,
                "#7f0000",
                0.5,
            ]
        )
    rows.append(["LAYER", 11, "OUTLINE", "Board Outline Layer", 3, "#ff00ff", 1, "#7f007f", 0.5])
    core = 360
    for layer_spec in board.stackup.layers:
        if layer_spec.kind == "dielectric":
            core += 1
        rows.append(
            [
                "LAYER_PHYS",
                layers.get(layer_spec.layer_id, core),
                layer_spec.name,
                layer_spec.thickness_nm / MIL,
                (layer_spec.er_ppm or 0) / 1e6,
                (layer_spec.tan_delta_ppm or 0) / 1e6,
                1,
            ]
        )
    nets = {0: "", **{n.net_id: n.name for n in board.nets}}
    rows.extend(["NET", n, None, None, 1, None, 0, None] for n in nets.values())

    def pos(p):
        return [v / MIL for v in xy(p)]

    def ring(ps):
        points = list(ps)
        if points[-1] != points[0]:
            points.append(points[0])
        return [*pos(points[0]), "L", *(v for p in points[1:] for v in pos(p))]

    for i, poly in enumerate([board.outline.outer_ring, *board.outline.cutouts]):
        rows.append(["POLY", f"edge{i}", 0, "", 11, 1, ring(poly), 0])
    milled = set()
    for slot in board.outline.milled_slots:
        rows.append(["FILL", f"mill{slot.slot_id}", 0, "", 12, 0, 0, [ring(slot.polygon)], 0])
        milled.add(tuple(map(xy, slot.polygon)))
    for c in board.copper:
        head = [f"cu{c.primitive_id}", 0, nets[c.net_id], layers[c.layer_id]]
        if c.polygon:
            rows.append(
                ["FILL", *head, (c.width_nm or 0) / MIL, 0, [ring(poly) for poly in [c.polygon, *c.holes]], 0]
            )
        elif c.start and c.end:
            args = [*head, *pos(c.start), *pos(c.end)]
            if c.mid:
                x, y = xy(c.mid)
                a = atan2(c.start.y_nm - y, c.start.x_nm - x)
                b = atan2(c.end.y_nm - y, c.end.x_nm - x)
                rows.append(["ARC", *args, (2 * degrees(b - a)) % 720 - 360, c.width_nm / MIL, 0])
            else:
                rows.append(["LINE", *args, c.width_nm / MIL, 0])
        else:
            fail(f"Empty copper {c.primitive_id}")
    drills = {d.drill_id: d for d in board.drills}
    for comp in board.components:
        for p in comp.pads:
            d = drills.pop(p.drill_id, None)
            shape = {
                "circle": "ELLIPSE",
                "oval": "OVAL",
                "roundrect": "RECT",
                "rect": "RECT",
                "polygon": "POLYGON",
            }[p.shape]
            spec = (
                ["POLYGON", ring(p.polygon)]
                if p.polygon
                else [
                    shape,
                    p.width_nm / MIL,
                    p.height_nm / MIL,
                    200 * (p.corner_radius_nm or 0) / min(p.width_nm, p.height_nm)
                    if p.shape == "roundrect"
                    else 0,
                ]
            )
            hole = None
            offset = point(0, 0)
            relative = 0
            if d:
                offset = place(
                    point(0, 0),
                    p.center.x_nm - d.center.x_nm,
                    p.center.y_nm - d.center.y_nm,
                    -p.rotation_mdeg / 1000,
                )
                hole = ["ROUND", d.drill_diameter_nm / MIL, d.drill_diameter_nm / MIL]
                if d.slot_outline:
                    # Opposite cap tips define the major axis of a routed slot.
                    cx, cy = xy(d.center)
                    x, y = max(map(xy, d.slot_outline), key=lambda pt: dist(pt, (cx, cy)))
                    relative = (degrees(atan2(y - cy, x - cx)) - p.rotation_mdeg / 1000) % 180
                    hole = ["SLOT", 2 * dist((cx, cy), (x, y)) / MIL, d.drill_diameter_nm / MIL]
            rows.append(
                [
                    "PAD",
                    f"pad{p.pad_id}",
                    0,
                    nets[p.net_id],
                    12 if len(p.layer_ids) > 1 else layers[p.layer_ids[0]],
                    p.pin_number,
                    *pos(d.center if d else p.center),
                    p.rotation_mdeg / 1000,
                    hole,
                    spec,
                    [],
                    *pos(offset),
                    relative,
                    int(not d or "npth" not in d.kind),
                    0,
                    None,
                    None,
                    None,
                    None,
                    0,
                    None,
                    None,
                    None,
                    None,
                    [],
                ]
            )
    for d in drills.values():
        if d.slot_outline and d.kind == "slot_pth":
            cx, cy = xy(d.center)
            x, y = max(map(xy, d.slot_outline), key=lambda p: dist(p, (cx, cy)))
            length = 2 * dist((cx, cy), (x, y))
            width = max(d.pad_diameter_nm, d.drill_diameter_nm)
            rows.append(
                [
                    "PAD",
                    f"slot{d.drill_id}",
                    0,
                    nets[d.net_id],
                    12,
                    str(d.drill_id),
                    *pos(d.center),
                    degrees(atan2(y - cy, x - cx)) % 180,
                    ["SLOT", length / MIL, d.drill_diameter_nm / MIL],
                    ["OVAL", (length + width - d.drill_diameter_nm) / MIL, width / MIL],
                    [],
                    0,
                    0,
                    0,
                    1,
                    0,
                    None,
                    None,
                    None,
                    None,
                    0,
                    None,
                    None,
                    None,
                    None,
                    [],
                ]
            )
        elif "npth" in d.kind:
            if d.slot_outline and tuple(map(xy, d.slot_outline)) in milled:
                continue
            path = (
                ring(d.slot_outline)
                if d.slot_outline
                else ["CIRCLE", *pos(d.center), d.drill_diameter_nm / (2 * MIL)]
            )
            rows.append(["FILL", f"hole{d.drill_id}", 0, "", 12, 0, 0, [path], 0])
        else:
            rows.append(
                [
                    "VIA",
                    d.source_id or f"via{d.drill_id}",
                    0,
                    nets[d.net_id],
                    "",
                    *pos(d.center),
                    d.drill_diameter_nm / MIL,
                    d.pad_diameter_nm / MIL,
                    0,
                    None,
                    None,
                    0,
                    [],
                ]
            )
    return "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in rows)
