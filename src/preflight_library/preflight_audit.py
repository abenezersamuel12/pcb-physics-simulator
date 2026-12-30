"""Shared offline geometry, provenance and explicit H-01/H-08 policy."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Mapping
from math import atan2, ceil, cos, dist, radians, sin, tau
from typing import Literal

from shapely import LineString, Polygon, Point, box, get_parts, polygonize_full, unary_union
from shapely.affinity import rotate

import schemas.board_ir as ir
from schemas.errors import AssumptionViolation, HypothesisId, ProvenanceTier
from schemas.tokens import PreFlightBoardToken

VoltageRegime = Literal["BARRIER_RATED", "SELV_NO_BARRIER", "UNSPECIFIED"]

MM = 1_000_000
SNAP = 50_000
FIXES = {
    "SELF_INTERSECTION",
    "SLOT_REPAIR",
    "SLOT_CLIPPED",
    "S133",
    "S154",
    "DUMMY_SMD_DRILL",
    "STALE_POURED",
    "OUTLINE_SNAP",
    "AUX_ORIGIN",
    "EXCELLON_AUX_ORIGIN_ALIGNED",
    "DUPLICATE_DRILLS",
    "EXTERNAL_FOOTPRINTS",
    "STALE_PAD_NET",
    "REBOUND_PAD_NET",
}


def audit(log, code, detail, *ids):
    category = "out_of_magnitude_fixed" if code in FIXES else "human_texture_preserved"
    log.append(ir.PreFlightAuditEntry(category=category, code=code, detail=detail, affected_ids=list(ids)))


def fail(detail):
    raise AssumptionViolation(HypothesisId.H01, detail)


def point(x, y):
    return ir.PointNm(x_nm=round(x), y_nm=round(y))


def xy(p):
    return (p.x_nm, p.y_nm)


def place(origin, x, y, degrees, mirror=False):
    c, s = cos(radians(degrees)), sin(radians(degrees))
    if mirror:
        y = -y
    return point(origin.x_nm + c * x - s * y, origin.y_nm + s * x + c * y)


def circular(start, end, center, clockwise):
    x, y = center
    a = atan2(start.y_nm - y, start.x_nm - x)
    b = atan2(end.y_nm - y, end.x_nm - x)
    sign = -1 if clockwise else 1
    span = sign * (((b - a) * sign) % tau or tau)
    r = dist(xy(start), center)
    # Even count retains the exact angular midpoint. Bound sagitta near 2 um.
    n = 2 * max(2, ceil(abs(span) * max(4, (r / 16000) ** 0.5) / 2))
    if n > 20000:
        fail("Implausible arc radius")
    return (
        [start]
        + [point(x + r * cos(a + span * i / n), y + r * sin(a + span * i / n)) for i in range(1, n)]
        + [end]
    )


def outline(paths, log, arcs=()):
    """Node collinear overlaps before polygonization. Never bridge a real gap."""
    lines = [LineString(list(map(xy, p))) for p in paths if len(p) > 1]
    if not lines:
        fail("Missing board outline")
    segments = list(get_parts(unary_union(lines)))
    ends = defaultdict(list)
    for i, line in enumerate(segments):
        for j in (0, -1):
            ends[line.coords[j]].append((i, j))
    loose = {p for p, v in ends.items() if len(v) == 1}
    coords = [list(line.coords) for line in segments]
    while loose:
        a = min(loose)
        loose.remove(a)
        nearby = [b for b in loose if dist(a, b) <= SNAP]
        if len(nearby) != 1:
            fail(f"Broken or ambiguous outline near {a} nm")
        b = nearby[0]
        loose.remove(b)
        i, j = ends[b][0]
        coords[i][j] = a
        audit(log, "OUTLINE_SNAP", f"{b} to {a} nm")
    polys, *bad = polygonize_full([LineString(c) for c in coords])
    if any(not g.is_empty for g in bad) or polys.is_empty:
        fail("Invalid or open board outline")
    rings = sorted((Polygon(g.exterior) for g in polys.geoms), key=lambda g: -g.area)
    if any(not rings[0].contains(g) for g in rings[1:]):
        fail("Disconnected board outlines")

    def pts(g):
        return [point(*v) for v in g.exterior.coords[:-1]]

    return ir.BoardOutline(
        outer_ring=pts(rings[0]), cutouts=list(map(pts, rings[1:])), analytic_arcs=list(arcs)
    )


def complete_layers(layers, thickness=1_600_000):
    """Keep measured thicknesses and split the residual among unspecified cores."""
    rows = [(name, cu, t or (35000 if cu else 0), er, loss) for name, cu, t, er, loss in layers]
    count = sum(t == 0 for _, _, t, _, _ in rows)
    remaining = thickness - sum(row[2] for row in rows)
    if remaining < count and count:
        fail("Insufficient thickness for missing cores")
    for i, (name, cu, t, er, loss) in enumerate(rows):
        if not t:
            share = remaining // count
            rows[i] = (name, cu, share, er, loss)
            remaining -= share
            count -= 1
    return rows


def nominal_layers(names, thickness=1_600_000):
    rows = []
    for i, name in enumerate(names):
        if i:
            rows.append((f"FR-4 {i}", False, 0, None, None))
        rows.append((name, True, 35000, None, None))
    return complete_layers(rows, thickness)


def _fr4_default(material, er):
    return (er is None or 3_800_000 <= er <= 5_000_000) and bool(
        re.fullmatch(r"(?:fr[- ]?4|default|core|prepreg|dielectric)(?: \d+)?", material.strip(), re.I)
    )


def stack(log, layers=None, *, correct_templates=True, materials=None):
    """Top to bottom (name, copper?, thickness nm, Er ppm, loss ppm)."""
    materials = materials or {}
    if layers:
        layers = list(layers)
        total = sum(layer_spec[2] for layer_spec in layers)
        if (
            correct_templates
            and 20_000 <= total <= 80_000
            and all(layer_spec[2] < 4000 for layer_spec in layers if layer_spec[1])
        ):
            layers = [(n, c, round(t * 1000 / 25.4), e, d) for n, c, t, e, d in layers]
            audit(log, "S154", f"Converted mm misread as mil, original {total} nm")
        elif (
            correct_templates
            and len(layers) == 3
            and [row[1] for row in layers] == [True, False, True]
            and (abs(total - 320000) <= 2000 or abs(layers[1][2] - 320000) <= 2000)
        ):
            name, _, thickness, er, loss = layers[1]
            core = 1_600_000 - layers[0][2] - layers[2][2]
            material = materials.get(name) or name
            if thickness > 0 and core > 0 and _fr4_default(material, er) and loss in (None, 20_000):
                layers[1] = (name, False, core, er, loss)
                audit(
                    log,
                    "S133",
                    f"Adjusted template core to 1.6 mm total from {total} nm, retained copper and material",
                )
    else:
        audit(log, "ASSUMED_STACKUP", "No complete stackup. Assumed 1.6 mm FR-4, 35 um Cu and 25 um plating")
    if not layers:
        layers = [
            ("F.Cu", True, 35000, None, None),
            ("FR-4", False, 1530000, None, None),
            ("B.Cu", True, 35000, None, None),
        ]
    z = sum(layer_spec[2] for layer_spec in layers)
    specs = []
    for i, (name, cu, t, er, loss) in enumerate(layers, 1):
        material = materials.get(name) or name
        if not cu and (er is None or loss is None) and _fr4_default(material, er):
            defaults = []
            if er is None:
                er = 4_400_000
                defaults.append("er=4.4")
            if loss is None:
                loss = 20_000
                defaults.append("tan_delta=0.02")
            audit(log, "ASSUMED_DIELECTRIC", f"{name}: assumed {', '.join(defaults)}", i)
        elif not cu and loss is None:
            audit(log, "UNKNOWN_LOSS_TANGENT", f"{material}: er_ppm={er}, tan_delta_ppm left unset", i)
        z -= t
        specs.append(
            ir.LayerSpec(
                layer_id=i,
                name=name,
                kind="copper" if cu else "dielectric",
                thickness_nm=t,
                z_bottom_nm=z,
                er_ppm=er,
                tan_delta_ppm=loss,
            )
        )
    return ir.StackupSpec(layers=specs, provenance=ProvenanceTier.BOUNDED_FAMILY_PRIOR)


def _validate_regime(mapping: ir.VoltageDomainMap) -> ir.VoltageDomainMap:
    """Validate declared regimes before inferring one from a complete barrier map."""
    if mapping.voltage_regime == "SELV_NO_BARRIER":
        if mapping.galvanic_barriers:
            raise ValueError("SELV_NO_BARRIER conflicts with galvanic_barriers")
        # Include zero to bound both absolute voltage and rail-to-rail span.
        low = high = 0
        for domain in mapping.domains:
            if domain.name == "UNRATED" or domain.is_mains_or_hv:
                raise ValueError(f"SELV_NO_BARRIER requires rated, non-HV domains: {domain.name}")
            low = min(low, domain.min_voltage_mv, domain.nominal_voltage_mv)
            high = max(high, domain.max_voltage_mv, domain.nominal_voltage_mv)
        if high - low > 60_000:
            raise ValueError("SELV_NO_BARRIER voltage or span exceeds 60000 mV")
        return mapping

    fully_rated = bool(mapping.galvanic_barriers) and all(d.name != "UNRATED" for d in mapping.domains)
    if mapping.voltage_regime == "BARRIER_RATED" and not fully_rated:
        raise ValueError("BARRIER_RATED requires galvanic_barriers and ratings for every net")
    if mapping.voltage_regime == "UNSPECIFIED" and fully_rated:
        return mapping.model_copy(update={"voltage_regime": "BARRIER_RATED"})
    return mapping


def build_domains(
    nets: list[ir.NetSpec],
    log: list[ir.PreFlightAuditEntry],
    explicit_voltage_mv: Mapping[str, int] | None = None,
    voltage_regime: VoltageRegime = "UNSPECIFIED",
    selv_max_voltage_mv: int = 5_000,
    galvanic_barriers: list[ir.GalvanicBarrierSpec] | None = None,
) -> ir.VoltageDomainMap:
    """Group exact declarations separately from the caller's optional SELV envelope."""
    if voltage_regime not in ("BARRIER_RATED", "SELV_NO_BARRIER", "UNSPECIFIED"):
        raise ValueError("Invalid voltage_regime")
    if type(selv_max_voltage_mv) is not int or not 0 < selv_max_voltage_mv <= 60_000:
        raise ValueError("selv_max_voltage_mv must be an integer in 1..60000")
    selv = voltage_regime == "SELV_NO_BARRIER"
    if explicit_voltage_mv is not None and not isinstance(explicit_voltage_mv, Mapping):
        raise ValueError("explicit_voltage_mv must be a mapping of net names to integer millivolts")
    ratings = dict(explicit_voltage_mv) if explicit_voltage_mv is not None else {}
    for name, mv in ratings.items():
        if not isinstance(name, str) or not name:
            raise ValueError(f"Expected a non-empty net name, got {name!r}")
        if type(mv) is not int:
            raise ValueError(f"Expected integer millivolts for {name!r}")
        if selv and abs(mv) > selv_max_voltage_mv:
            raise ValueError(f"SELV_NO_BARRIER voltage for {name!r} exceeds selv_max_voltage_mv")
    unknown = set(ratings) - {net.name for net in nets}
    if unknown:
        raise ValueError(f"Unknown net names in explicit_voltage_mv: {sorted(unknown)}")
    groups: dict[int | None, list[int]] = defaultdict(list)
    for net in nets:
        groups[ratings.get(net.name)].append(net.net_id)
    result = []
    for i, (rating, ids) in enumerate(groups.items(), 1):
        if rating is None and selv:
            result.append(
                ir.VoltageDomainSpec(
                    domain_id=i,
                    name=f"SELV_{selv_max_voltage_mv}mV",
                    net_ids=ids,
                    min_voltage_mv=0,
                    max_voltage_mv=selv_max_voltage_mv,
                    nominal_voltage_mv=selv_max_voltage_mv,
                    is_mains_or_hv=False,
                )
            )
            continue
        if rating is None:
            audit(
                log,
                "UNRATED",
                "0 mV is a placeholder. Explicit voltage declarations are required before safety/HV evaluation.",
                *ids,
            )
        mv = 0 if rating is None else rating
        result.append(
            ir.VoltageDomainSpec(
                domain_id=i,
                name="UNRATED" if rating is None else f"{mv} mV",
                net_ids=ids,
                min_voltage_mv=mv,
                max_voltage_mv=mv,
                nominal_voltage_mv=mv,
            )
        )
    mapping = ir.VoltageDomainMap(
        domains=result, galvanic_barriers=galvanic_barriers or [], voltage_regime=voltage_regime
    )
    return _validate_regime(mapping)


# Preserve the original helper name for existing callers.
domains = build_domains


def thermal_label(*values):
    return any(
        re.search(
            r"(?i)(?:^|[^a-z])(?:pad_prop_heatsink|ep(?:ad)?|exposed[ _-]*pad|thermal(?:[ _-]*pad)?)(?:$|[^a-z])",
            str(v),
        )
        for v in values
    )


def pad_shape(pad):
    if pad.polygon:
        return Polygon(list(map(xy, pad.polygon)))
    x, y = xy(pad.center)
    w, h = pad.width_nm / 2, pad.height_nm / 2
    if pad.shape == "circle":
        return Point(x, y).buffer(w)
    r = min(w, h) if pad.shape == "oval" else min(w, h, pad.corner_radius_nm or 0)
    shape = box(x - w + r, y - h + r, x + w - r, y + h - r)
    if r:
        shape = shape.buffer(r)
    return rotate(shape, pad.rotation_mdeg / 1000, origin=(x, y))


def pad_contract(components):
    groups = dict.fromkeys(
        (p.net_id, c.component_id, p.logical_pin_group_id) for c in components for p in c.pads if p.net_id
    )
    return ir.SchematicAndTerminalContract(
        expected_net_pins=[
            ir.NetPinLink(net_id=n, component_id=c, logical_pin_group_id=g) for n, c, g in groups
        ]
    )


def _check_polygon(label, ring, holes=()):
    if len(ring) < 3 or any(len(h) < 3 for h in holes):
        fail(f"Degenerate polygon: {label}")
    poly = Polygon(list(map(xy, ring)), [list(map(xy, h)) for h in holes])
    if not poly.is_valid or not poly.area:
        fail(f"Invalid polygon: {label}")


def certify(board):
    edge = board.outline
    _check_polygon("board outline", edge.outer_ring)
    for ring in edge.cutouts:
        _check_polygon("cutout", ring)
    for slot in edge.milled_slots:
        _check_polygon(f"slot {slot.slot_id}", slot.polygon)
    for ko in board.keepouts:
        _check_polygon(f"keepout {ko.keepout_id}", ko.polygon)
    for obj in board.copper:
        if obj.polygon or obj.kind in ("fill", "pour", "region"):
            _check_polygon(obj.source_id, obj.polygon, obj.holes)
    for comp in board.components:
        if comp.body_outline:
            _check_polygon(f"body_outline {comp.refdes}", comp.body_outline)
        for pad in comp.pads:
            if pad.polygon or pad.shape == "polygon":
                _check_polygon(pad.source_id, pad.polygon)
    for drill in board.drills:
        if drill.slot_outline:
            _check_polygon(drill.source_id, drill.slot_outline)
    raw = ir.dumps_canonical_board_ir(board)
    _, sha = ir.loads_strict_board_ir(raw, require_canonical_bytes=True)
    fixes = sum(e.category == "out_of_magnitude_fixed" for e in board.preflight_audit)
    return board, PreFlightBoardToken(
        board_ir_sha256=sha,
        source_format=board.source_format,
        out_of_magnitude_fixes_applied=fixes,
        human_texture_flags_preserved=len(board.preflight_audit) - fixes,
    )


class Assembly:
    """Allocate stable identities once, including shared pin groups and via templates."""

    def __init__(self, stackup, log):
        self.stackup, self.log = stackup, log
        self.layers = [layer_spec.layer_id for layer_spec in stackup.layers if layer_spec.kind == "copper"]
        self.names = {}
        self.templates = {}
        self.drills = []
        self.components = []
        self.copper = []
        self.keepouts = []
        self.slots = []
        self.groups = {}
        self.pad_count = 0

    def net(self, name):
        if not name:
            return 0
        return self.names.setdefault(name, len(self.names) + 1)

    def metal(self, kind, layer, net, sid, **kw):
        self.copper.append(
            ir.CopperPrimitive(
                primitive_id=len(self.copper) + 1, kind=kind, layer_id=layer, net_id=net, source_id=sid, **kw
            )
        )

    def drill(self, kind, center, dia, pad, net, sid, span=None, **kw):
        first, last = span or (self.layers[0], self.layers[-1])
        plating = 0 if "npth" in kind else self.stackup.plating_thickness_nm
        spec = dict(
            start_layer_id=first,
            end_layer_id=last,
            drill_diameter_nm=dia,
            pad_diameter_nm=pad,
            plating_thickness_nm=plating,
        )
        tid = None
        if kind == "via":
            key = tuple(spec.values())
            if key not in self.templates:
                self.templates[key] = ir.ViaTemplateSpec(via_template_id=len(self.templates) + 1, **spec)
            tid = self.templates[key].via_template_id
        did = len(self.drills) + 1
        self.drills.append(
            ir.DrillHole(
                drill_id=did,
                kind=kind,
                center=center,
                net_id=net,
                source_id=sid,
                via_template_id=tid,
                **spec,
                **kw,
            )
        )
        return did

    def slot(self, polygon, width):
        self.slots.append(ir.MilledSlotSpec(slot_id=len(self.slots) + 1, polygon=polygon, width_nm=width))

    def pad(
        self,
        num,
        net,
        layers,
        center,
        shape,
        w,
        h,
        angle,
        sid,
        hole=0,
        plated=True,
        slot=None,
        polygon=None,
        drill_center=None,
        *,
        radius=None,
        thermal=False,
    ):
        cid = len(self.components) + 1
        self.pad_count += 1
        pid = self.pad_count
        num = str(num) if num is not None and num != "" else f"@{pid}"
        group = self.groups.setdefault((cid, num), len(self.groups) + 1)
        did = None
        if hole:
            kind = ("slot_pth" if plated else "slot_npth") if slot else ("pth_pad" if plated else "npth")
            did = self.drill(
                kind,
                drill_center or center,
                hole,
                min(w, h) if plated else 0,
                net,
                sid,
                component_id=cid,
                pad_id=pid,
                slot_outline=slot or [],
            )
        if not net:
            audit(self.log, "UNCONNECTED_PAD", f"Preserved unassigned pad {sid}", pid)
        return ir.PadSpec(
            pad_id=pid,
            component_id=cid,
            pin_id=group,
            logical_pin_group_id=group,
            pin_number=num,
            net_id=net,
            layer_ids=layers,
            center=center,
            shape=shape,
            width_nm=w,
            height_nm=h,
            rotation_mdeg=round(angle * 1000) % 360000,
            source_id=sid,
            drill_id=did,
            polygon=polygon or [],
            corner_radius_nm=radius,
            is_thermal_pad=thermal,
        )

    def component(self, ref, part, center, angle, bottom, pads, sid, body=None, mask=False):
        self.components.append(
            ir.ComponentInstance(
                component_id=len(self.components) + 1,
                refdes=ref,
                part_id=part,
                side="bottom" if bottom else "top",
                center=center,
                rotation_mdeg=round(angle * 1000) % 360000,
                pads=pads,
                is_tht=any(
                    p.drill_id and self.drills[p.drill_id - 1].kind in ("pth_pad", "slot_pth") for p in pads
                ),
                has_soldermask_opening=mask,
                thermal_pad_group_id=next((p.logical_pin_group_id for p in pads if p.is_thermal_pad), None),
                source_id=sid,
                body_outline=body or [],
            )
        )

    def finish(
        self,
        bid,
        fmt,
        edge,
        *,
        voltage_domains: ir.VoltageDomainMap | None = None,
        explicit_voltage_mv: Mapping[str, int] | None = None,
        voltage_regime: VoltageRegime = "UNSPECIFIED",
        selv_max_voltage_mv: int = 5_000,
        galvanic_barriers: list[ir.GalvanicBarrierSpec] | None = None,
        contract=None,
        fab_process_calibration: ir.FabProcessCalibration | None = None,
        thermal_boundary: ir.ThermalBoundarySpec | None = None,
    ):
        nets = [ir.NetSpec(net_id=i, name=n) for n, i in self.names.items()]
        if voltage_domains is None:
            mapping = build_domains(
                nets,
                self.log,
                explicit_voltage_mv,
                voltage_regime=voltage_regime,
                selv_max_voltage_mv=selv_max_voltage_mv,
                galvanic_barriers=galvanic_barriers,
            )
        else:
            if (
                explicit_voltage_mv is not None
                or voltage_regime != "UNSPECIFIED"
                or selv_max_voltage_mv != 5_000
                or galvanic_barriers is not None
            ):
                raise ValueError("Specify only one of voltage_domains or voltage declarations")
            mapping = _validate_regime(voltage_domains)
        flags = {
            nid: dict(
                is_ground=domain.name != "UNRATED"
                and domain.min_voltage_mv == domain.max_voltage_mv == domain.nominal_voltage_mv == 0,
                # A shared SELV envelope does not make every signal a supply.
                is_power=domain.nominal_voltage_mv != 0
                and not (mapping.voltage_regime == "SELV_NO_BARRIER" and domain.name.startswith("SELV_")),
            )
            for domain in mapping.domains
            for nid in domain.net_ids
        }
        nets = [n.model_copy(update=flags.get(n.net_id, {})) for n in nets]
        return certify(
            ir.BoardIR(
                board_id=bid,
                source_format=fmt,
                stackup=self.stackup,
                outline=edge.model_copy(update={"milled_slots": [*edge.milled_slots, *self.slots]}),
                nets=nets,
                voltage_domains=mapping,
                via_templates=list(self.templates.values()),
                copper=self.copper,
                drills=self.drills,
                components=self.components,
                keepouts=self.keepouts,
                contract=contract if contract is not None else pad_contract(self.components),
                preflight_audit=self.log,
                fab_process_calibration=fab_process_calibration,
                thermal_boundary=thermal_boundary,
            )
        )


def slot_ring(center, w, h, angle):
    if w == h:
        return []
    length = abs(w - h) / 2
    shape = LineString([(-length, 0), (length, 0)]).buffer(min(w, h) / 2, quad_segs=12)
    return [place(center, x, y, angle + (90 if h > w else 0)) for x, y in shape.exterior.coords[:-1]]


class Terminals:
    def __init__(self, board):
        self.contract = ir.SchematicAndTerminalContract()
        self.pins = defaultdict(set)
        for c in board.components:
            for p in c.pads:
                self.pins[f"{c.refdes}.{p.pin_number}"].add(
                    (c.component_id, p.logical_pin_group_id, p.net_id)
                )

    def bind(self, name, role):
        matches = self.pins[name]
        if len(matches) != 1:
            fail(f"Missing or ambiguous terminal {name}")
        cid, group, net = next(iter(matches))
        link = ir.NetPinLink(net_id=net, component_id=cid, logical_pin_group_id=group)
        if link not in self.contract.expected_net_pins:
            self.contract.expected_net_pins.append(link)
        for t in self.contract.terminals:
            if t.name == name and t.role == role:
                return t
        terminal = ir.TerminalGroupSpec(
            terminal_group_id=len(self.contract.terminals) + 1, name=name, role=role, **link.model_dump()
        )
        self.contract.terminals.append(terminal)
        return terminal
