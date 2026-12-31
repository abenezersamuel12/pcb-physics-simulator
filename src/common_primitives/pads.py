"""Canonical integer-nm pad geometry and thermal contact selection."""

from functools import lru_cache
from math import ceil, cos, pi, radians, sin, tau

from shapely import Polygon

from schemas.board_ir import BoardIR, ComponentInstance, PadSpec, PointNm
from schemas.canonical_board import IntPolygonNm
from schemas.errors import AssumptionViolation, HypothesisId

from .outline import _invalid, check_precision, point, xy


@lru_cache(maxsize=32)
def _unit_circle(n):
    return tuple((cos(tau * i / n), sin(tau * i / n)) for i in range(n))


@lru_cache(maxsize=512)
def unit_circle_offsets(radius: float, n: int) -> tuple[tuple[int, int], ...]:
    """Return unique snapped circle offsets, starting at the lexicographic minimum."""
    offsets = tuple(dict.fromkeys((round(radius * x), round(radius * y)) for x, y in _unit_circle(n)))
    if len(offsets) < 3:
        _invalid("Degenerate path")
    start = offsets.index(min(offsets))
    return offsets[start:] + offsets[:start]


def disc_points(center: PointNm, radius: float, sides: int = 48) -> list[PointNm]:
    """Return the unclosed disc ring, snapping offsets before translating the centre."""
    if radius < 1:
        _invalid("Disc radius below 1 nm")
    check_precision([center], ceil(radius))
    x, y = xy(center)
    return [point(x + dx, y + dy) for dx, dy in unit_circle_offsets(radius, sides)]


def _checked_exterior(points: list[PointNm]) -> IntPolygonNm:
    """Match B2's counterclockwise, lexicographically minimal exterior without Clipper."""
    check_precision(points)
    if points and points[0] == points[-1]:
        points = points[:-1]
    area2 = sum(a.x_nm * b.y_nm - a.y_nm * b.x_nm for a, b in zip(points, points[1:] + points[:1]))
    if not area2:
        _invalid("Degenerate polygon ring")
    if area2 < 0:
        points = points[::-1]
    keys = tuple(map(xy, points))
    low = min(keys)
    starts = [i for i, key in enumerate(keys) if key == low]
    start = starts[0] if len(starts) == 1 else min(starts, key=lambda i: keys[i:] + keys[:i])
    if not Polygon(keys).is_valid:
        _invalid("Invalid copper, pad, drill or outline polygon")
    return IntPolygonNm(exterior=points[start:] + points[:start])


def pad_polygon_nm(pad: PadSpec) -> IntPolygonNm:
    x, y = xy(pad.center)
    w, h = pad.width_nm, pad.height_nm
    theta = radians((pad.rotation_mdeg % 360000) / 1000)
    c, s = cos(theta), sin(theta)

    def rotate(dx, dy):
        return point(x + round(dx * c - dy * s), y + round(dx * s + dy * c))

    if pad.shape == "roundrect" and pad.corner_radius_nm is not None:
        if not 0 <= 2 * pad.corner_radius_nm <= min(w, h):
            _invalid(f"Invalid corner_radius_nm for pad {pad.pad_id}")
    if pad.polygon:
        return _checked_exterior(pad.polygon)
    if pad.shape == "polygon":
        _invalid(f"Missing polygon for pad {pad.pad_id}")
    if pad.shape == "circle" or (pad.shape == "oval" and w == h):
        if w != h:
            _invalid("Circle pad has unequal diameters")
        return IntPolygonNm(exterior=disc_points(pad.center, w / 2))
    if pad.shape == "roundrect":
        r = min(w, h) / 4 if pad.corner_radius_nm is None else pad.corner_radius_nm
    else:
        r = min(w, h) / 2 if pad.shape == "oval" else 0
    n = 10 if r else 0
    vertices = []
    for k, (sx, sy) in enumerate(((1, 1), (-1, 1), (-1, -1), (1, -1))):
        for j in range(n + 1):
            angle = (k + j / max(1, n)) * pi / 2
            vertices.append(rotate(sx * (w / 2 - r) + r * cos(angle), sy * (h / 2 - r) + r * sin(angle)))
    return _checked_exterior(list(dict.fromkeys(vertices)))


def pad_shapely_nm(pad: PadSpec) -> Polygon:
    """Build the base pad polygon in nm without launch-specific expansion."""
    poly = pad_polygon_nm(pad)
    return Polygon(map(xy, poly.exterior), [map(xy, ring) for ring in poly.holes])


def resolve_thermal_pads(
    board_or_terminals: BoardIR | dict[tuple[int, int], int],
    comp: ComponentInstance,
    *,
    require_explicit_group: bool = True,
    fallback_to_non_nc: bool = False,
) -> list[PadSpec]:
    """An explicit group takes precedence over thermal flags and any fallback."""
    pads = sorted((p for p in comp.pads if not p.is_nc), key=lambda p: p.pad_id)
    group = comp.thermal_pad_group_id
    if group is None:
        thermal = [p for p in pads if p.is_thermal_pad]
        return pads if fallback_to_non_nc and not thermal else thermal

    if isinstance(board_or_terminals, BoardIR):
        terminals = {
            (t.component_id, t.terminal_group_id): t.logical_pin_group_id
            for t in board_or_terminals.contract.terminals
        }
    else:
        terminals = board_or_terminals
    logical = terminals.get((comp.component_id, group), group)
    selected = [p for p in pads if p.logical_pin_group_id == logical]
    if not selected and require_explicit_group:
        raise AssumptionViolation(HypothesisId.H11, f"{comp.refdes}: unresolved thermal pad group {group}")
    return selected


def has_exposed_pad_pin(
    board_or_terminals: BoardIR | dict[tuple[int, int], int],
    comp: ComponentInstance,
    *,
    require_explicit_group: bool = True,
) -> bool:
    """Only a resolved thermal group or marked non-NC pad establishes an exposed pad."""
    return bool(resolve_thermal_pads(board_or_terminals, comp, require_explicit_group=require_explicit_group))


def courtyard_fallback_ids(board: BoardIR) -> set[int]:
    """Collect components whose outlines came from courtyards rather than package bodies."""
    return {
        cid
        for entry in board.preflight_audit
        if entry.code == "COURTYARD_FALLBACK"
        for cid in entry.affected_ids
    }


def has_trusted_package_body(
    board: BoardIR, comp: ComponentInstance, *, courtyard_ids: set[int] | None = None
) -> bool:
    """Check body provenance and dimensions. Polygon validity remains a geometry check."""
    if board.source_format == "easyeda" or len(comp.body_outline) < 3 or comp.height_nm <= 0:
        return False
    if courtyard_ids is None:
        courtyard_ids = courtyard_fallback_ids(board)
    return comp.component_id not in courtyard_ids


def outer_copper_layer_ids(board: BoardIR) -> tuple[int, int]:
    """Return bottom and top copper IDs, coincident for a single copper layer."""
    copper = sorted(
        (layer.z_bottom_nm, layer.layer_id) for layer in board.stackup.layers if layer.kind == "copper"
    )
    if not copper:
        raise AssumptionViolation(HypothesisId.H11, "Thermal contact requires at least one copper layer")
    return copper[0][1], copper[-1][1]
