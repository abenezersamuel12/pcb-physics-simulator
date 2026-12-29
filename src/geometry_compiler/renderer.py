"""Local, deterministic inspection views of the compiled physical objects."""

from __future__ import annotations

from html import escape
from math import floor, log10
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from schemas.board_ir import BoardIR
from schemas.canonical_board import CanonicalBoard
from schemas.errors import CandidateViolation, CandidateViolationCode

from .lowerer import bore, outline_polygons, pad_polygon, xy

_BG = "#09131e"
_PANEL = "#101f2e"
_FG = "#e3eff6"
_DIM = "#97b1c6"
_GOLD = "#ffbe64"
_BLUE = "#59d6fa"
_LAYERS = ("#64d6b1", "#ba9efa", "#f38fa2", "#89bafa", "#b3d871", "#e4936f")


def render_board_views(board: BoardIR, canonical: CanonicalBoard, out_dir: str | Path) -> list[str]:
    if (
        board.board_id in {".", ".."}
        or board.board_id != Path(board.board_id).name
        or "\\" in board.board_id
        or "\x00" in board.board_id
    ):
        raise CandidateViolation(CandidateViolationCode.CV_SCHEMA, "Board ID must be a single file name")
    folder = Path(out_dir)
    folder.mkdir(parents=True, exist_ok=True)
    png, html = [folder / f"{board.board_id}_board.{ext}" for ext in ("png", "html")]
    fab = canonical.exact_fab_view
    mask = outline_polygons(fab.outline)
    xs, ys = zip(*(xy(p) for poly in mask for p in poly.exterior))
    scale = min(1180 / (max(xs) - min(xs)), 850 / (max(ys) - min(ys)))

    def project(p):
        return (
            round(675 + scale * (p.x_nm - (minx + maxx) / 2)),
            round(595 - scale * (p.y_nm - (miny + maxy) / 2)),
        )

    minx, maxx, miny, maxy = min(xs), max(xs), min(ys), max(ys)
    layers = [layer for layer in board.stackup.layers if layer.kind == "copper"]
    layers.sort(key=lambda layer: (layer.z_bottom_nm, layer.layer_id))
    terms = {t.terminal_group_id: t for t in board.contract.terminals}
    supply = {r.supply_net_id for r in board.contract.dc_rails} | {n.net_id for n in board.nets if n.is_power}
    returns = {r.return_net_id for r in board.contract.dc_rails} | {
        n.net_id for n in board.nets if n.is_ground
    }
    supply.update(t.net_id for t in terms.values() if t.role in {"source", "load"})
    returns.update(t.net_id for t in terms.values() if t.role == "return")
    width, height = 1800, max(1180, 570 + 40 * (len(layers) + len(terms)))
    canvas = Image.new("RGB", (width, height), _BG)
    draw = ImageDraw.Draw(canvas)
    draw.rectangle((1350, 0, width, height), fill=_PANEL)
    svg = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" font-family="system-ui,sans-serif">',
        f'<rect width="100%" height="100%" fill="{_BG}"/><rect x="1350" width="450" height="100%" fill="{_PANEL}"/>',
    ]
    controls = []

    def label(x, y, value, size=22, color=_FG):
        font = ImageFont.load_default(size=size)
        draw.text((x, y), value, font=font, fill=color, anchor="lm")
        svg.append(
            f'<text x="{x}" y="{y}" dominant-baseline="middle" font-size="{size}" fill="{color}">{escape(value)}</text>'
        )

    def dot(x, y, r, color):
        draw.ellipse((x - r, y - r, x + r, y + r), fill=color)
        svg.append(f'<circle cx="{x}" cy="{y}" r="{r}" fill="{color}"/>')

    def polygon(poly, color, alpha=255, stroke=None):
        rings = [list(map(project, ring)) for ring in [poly.exterior, *poly.holes]]
        path = "".join("M" + "L".join(f"{x} {y}" for x, y in ring) + "Z" for ring in rings)
        svg.append(
            f'<path fill-rule="evenodd" d="{path}" fill="{color}" fill-opacity="{alpha / 255:.4f}" stroke="{stroke or "none"}" stroke-width="2"/>'
        )
        # A local mask lets underlying layers show through holes.
        ax, ay = zip(*rings[0])
        x, y = min(ax), min(ay)
        w, h = max(ax) - x + 1, max(ay) - y + 1
        if x >= width or y >= height or x + w <= 0 or y + h <= 0:
            return
        x, y = max(0, x), max(0, y)
        w, h = min(width, max(ax) + 1) - x, min(height, max(ay) + 1) - y
        tile = Image.new("L", (w, h))
        brush = ImageDraw.Draw(tile)
        for i, ring in enumerate(rings):
            brush.polygon([(a - x, b - y) for a, b in ring], fill=0 if i else alpha)
        canvas.paste(color, (x, y, x + w, y + h), tile)
        if stroke:
            for ring in rings:
                draw.line(ring + ring[:1], fill=stroke, width=2)

    label(56, 53, "PCB    /    PHYSICAL LAYOUT", 20, _DIM)
    label(56, 103, board.board_id[:52], 34)
    label(1390, 61, "BOARD INSPECTOR", 24)
    drill_label = "drill" if len(board.drills) == 1 else "drills"
    layer_label = "layer" if len(layers) == 1 else "layers"
    label(
        1390, 103, f"{len(layers)} copper {layer_label}    /    {len(board.drills)} {drill_label}", 19, _DIM
    )
    label(1390, 170, "CONDUCTORS", 18, _DIM)
    legend_y = 214
    for name, color in (("DC supply", _GOLD), ("DC return", _BLUE), ("Pads and plated barrels", "#f3dfae")):
        dot(1400, legend_y, 8, color)
        label(1424, legend_y, name)
        legend_y += 40
    for poly in mask:
        polygon(poly, "#193c40", stroke="#9cd4cc")
    legend_y += 35
    label(1390, legend_y, "COPPER LAYERS", 18, _DIM)
    for i, layer in enumerate(layers):
        lid = layer.layer_id
        color = _LAYERS[i % len(_LAYERS)]
        legend_y += 40
        dot(1400, legend_y, 8, color)
        label(1424, legend_y, layer.name[:24])
        controls.append(
            f'<label><input type="checkbox" checked data-layer="layer-{lid}"> {escape(layer.name)}</label>'
        )
        svg.append(f'<g id="layer-{lid}">')
        for reg in fab.post_drill_copper:
            if reg.layer_id == lid:
                tint = _GOLD if reg.net_id in supply else _BLUE if reg.net_id in returns else color
                for poly in reg.polygons:
                    polygon(poly, tint, 170)
        for comp in board.components:
            for pad in comp.pads:
                if lid in pad.layer_ids:
                    polygon(pad_polygon(pad), "#f3dfae", 175)
        svg.append("</g>")

    def overlay(points, kind, color):
        ring = list(map(project, points))
        if len(ring) < 3:
            return
        draw.line(ring + ring[:1], fill=color, width=3)
        coords = " ".join(f"{x},{y}" for x, y in ring)
        svg.append(
            f'<polygon class="{kind}" points="{coords}" fill="none" stroke="{color}" stroke-width="3"/>'
        )

    for zone in board.keepouts:
        overlay(zone.polygon, "keepout", "#ff8298")
    for component in board.components:
        if component.is_shield:
            overlay(component.body_outline, "shield", "#d9d4ff")
    if board.keepouts:
        label(60, 1058, "Keepout", 18, "#ff8298")
    if any(c.is_shield for c in board.components):
        label(184, 1058, "Shield", 18, "#d9d4ff")
    barrels = {b.drill_id: b for b in canonical.solver_views.dc_view.via_barrels}
    for d in board.drills:
        wall = barrels.get(d.drill_id)
        polygon(
            wall.outer_disc_polygon if wall else bore(d, canonical.solver_views.dc_view.via_polygon_sides),
            _BG,
        )
        if wall:
            polygon(wall.barrel_ring_polygon, "#f3dfae")
    legend_y += 75
    label(1390, legend_y, "TERMINALS", 18, _DIM)
    for i, (tid, t) in enumerate(sorted(terms.items()), 1):
        legend_y += 40
        color = _BLUE if t.role == "return" else _GOLD
        label(1390, legend_y, f"{i:02}   {t.role.upper()}   {t.name[:18]}", 19, color)
        for pad in canonical.topology.resolved_terminals:
            if pad.terminal_group_id == tid:
                x, y = project(pad.center)
                dot(x, y, 17, color)
                dot(x, y, 14, _BG)
                label(x - 10, y, f"{i:02}", 16, color)
    units = 190 / (scale * 1e6)
    base = 10 ** floor(log10(units))
    mm = max((m * base for m in (1, 2, 5) if m * base <= units), default=base)
    end = 60 + round(mm * scale * 1e6)
    draw.line([(60, 1100), (60, 1110), (end, 1110), (end, 1100)], width=3, fill=_FG)
    svg.append(f'<path d="M60 1100V1110H{end}V1100" fill="none" stroke="{_FG}" stroke-width="3"/>')
    label(end + 18, 1108, f"{mm:g} mm", 20)
    label(925, 1108, f"{(maxx - minx) / 1e6:g} x {(maxy - miny) / 1e6:g} mm", 21, _DIM)
    svg.append("</svg>")
    canvas.save(png)
    html.write_text(
        '<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{escape(board.board_id)} | Board inspector</title>"
        "<style>body{margin:0;background:#09131e;color:#e3eff6;font:16px system-ui}nav{display:flex;flex-wrap:wrap;gap:22px;padding:18px 3%;background:#101f2e}label{cursor:pointer}input{accent-color:#64d6b1}svg{display:block;width:100%;max-height:92vh}</style>"
        "<nav>Visible layers"
        + "".join(controls)
        + "</nav>"
        + "".join(svg)
        + '<script>for(const box of document.querySelectorAll("[data-layer]")){box.onchange=()=>{document.getElementById(box.dataset.layer).style.display=box.checked?"":"none"}}</script></html>',
        encoding="utf-8",
    )
    return [str(png), str(html)]
