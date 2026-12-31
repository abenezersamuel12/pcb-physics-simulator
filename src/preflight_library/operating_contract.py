"""Deterministic B1 projection of offline operating evidence onto imported BoardIR."""

from __future__ import annotations

import csv
import json
import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from decimal import Decimal
from hashlib import sha256
from io import StringIO
from pathlib import Path, PurePosixPath
from zipfile import ZipFile

import gerbonara as gn
from pydantic import ValidationError
from shapely import Point, Polygon, box

from common_primitives.pads import (
    courtyard_fallback_ids,
    has_exposed_pad_pin,
    has_trusted_package_body,
    resolve_thermal_pads,
)
from schemas import board_ir as ir
from schemas.board_ir import BoardIR, dumps_canonical_board_ir, validate_board_ir_integrity
from schemas.errors import SimulatorError, Verdict
from schemas.operating_contract import (
    CompiledContractReceipt,
    ComponentOperatingSpec,
    OperatingContract,
    StudyValidationEntry,
)
from schemas.part_bundle import DatasheetSpec, PartBundle, PartCatalogEntry

from . import easyeda_importer, parts_query
from .kicad_gerber_importer import import_gerber_dir_to_board_ir
from .preflight_audit import _validate_regime, audit, xy

type Rows = list[dict[str, str]]
type Entries = list[StudyValidationEntry]


def _entry(study: str, target: str, status: str, detail: str) -> StudyValidationEntry:
    return StudyValidationEntry(study=study, target=target, status=status, detail=detail)


def _error(target: str, detail: str) -> StudyValidationEntry:
    return _entry("structural", target, "VIOLATED", detail)


def _board_hash(board: BoardIR) -> str:
    return sha256(dumps_canonical_board_ir(board)).hexdigest()


class _Catalog:
    """One checked alias index per operation. Keep ambiguous candidates for safety review."""

    def __init__(self, root: Path | None):
        self.digest = None
        self.parts: dict[str, PartBundle] = {}
        self.entries: dict[str, PartCatalogEntry] = {}
        self.owners: dict[str, set[str]] = defaultdict(set)
        if root is None:
            return
        manifest = root / "catalog_manifest.json"
        self.digest = sha256(manifest.read_bytes()).hexdigest()
        for entry in parts_query.load_catalog(root).entries:
            part = parts_query._read_bundle(root, entry)
            self.parts[part.part_id] = part
            self.entries[part.part_id] = entry
            for key in (part.part_id, part.mpn, *part.aliases):
                self.owners[key.casefold()].add(part.part_id)
        if sha256(manifest.read_bytes()).hexdigest() != self.digest:
            raise ValueError("catalog_manifest.json changed during indexing")

    def matches(self, keys: Iterable[str]) -> list[PartBundle]:
        ids = {pid for key in keys for pid in self.owners.get(key.strip().casefold(), ())}
        return [self.parts[pid] for pid in sorted(ids)]


def _identifiers(board: BoardIR, bom: Rows) -> dict[str, set[str]]:
    keys: dict[str, set[str]] = defaultdict(set)
    for comp in board.components:
        keys[comp.refdes].add(comp.part_id)
    for row in bom:
        for ref in re.split(r"[,;\s]+", row.get("Designator") or row.get("refdes") or ""):
            if ref in keys:
                keys[ref].update(
                    row[k] for k in ("MPN", "Manufacturer Part", "Supplier Part", "Name") if row.get(k)
                )
    return keys


def _sheets(part: PartBundle | None) -> list[DatasheetSpec]:
    if part is None or part.overall_verdict != "VERIFIED":
        return []
    return [d for d in part.datasheets if d.verdict == Verdict.VERIFIED and d.document_kind == "datasheet"]


# These are contradiction signals only. Never infer a voltage domain from a label.
_VOLTAGE_NUMBER = r"(?:[1-9]\d*(?:\.\d+)?|0\.\d+)"
_VOLTS = re.compile(rf"(?<![\d.])({_VOLTAGE_NUMBER})\s*(K?)V", re.I)
_EXPLICIT_VOLTS = re.compile(rf"(?<![A-Z\d.])({_VOLTAGE_NUMBER})\s*(K?)V(?:AC|DC)?(?![A-Z\d])", re.I)
_CAPACITOR = re.compile(r"capacitor|\bCAP[-_ ]|\d\s*[µuμmn]F\b", re.I)
_MAINS = re.compile(r"(?<![A-Z0-9])(?:AC[_ -]?(?:[LN]|DC)|MAINS|HV)(?![A-Z])", re.I)
_ISOLATION = re.compile(
    r"GBJ\d|FKSI12V2A|(?<![A-Z0-9])AC[\s/_-]*DC(?![A-Z0-9])|"
    r"opto[ _-]?(?:coupler|isolator)|line[ _-]?choke|"
    r"mains|bridge[ _-]?rectifier|isolated[ _-]?converter|transformer",
    re.I,
)
_HV_ROLE = re.compile(r"bridge|rectif|bulk|capacitor|isolation|isolator|power[ _-]?module", re.I)


def _volts(text: str, pattern: re.Pattern[str] = _VOLTS) -> Decimal:
    return max((Decimal(v) * (1000 if k else 1) for v, k in pattern.findall(text)), default=Decimal(0))


def _mains_bom_row(row: dict[str, str]) -> bool:
    # Never concatenate adjacent CSV fields into a voltage (e.g. R0603, Viking).
    # Accept embedded ratings like TLS450V1200 only with capacitor evidence.
    fields = [v for v in row.values() if v]
    capacitor = any(_CAPACITOR.search(v) for v in fields)
    pattern = _VOLTS if capacitor else _EXPLICIT_VOLTS
    return any(_ISOLATION.search(v) or _volts(v, pattern) >= 200 for v in fields)


def _has_hv_rating(sheet: DatasheetSpec) -> bool:
    # Isolation withstand is a contradiction signal, never a continuous operating limit.
    highest = max(sheet.max_voltage_v or 0, sheet.withstand_voltage_v or 0)
    for rating in sheet.variant_ratings.values():
        highest = max(highest, rating.get("max_voltage_v", 0), rating.get("withstand_voltage_v", 0))
    return highest >= 200


def _safety(
    board: BoardIR, contract: OperatingContract, bom: Rows, matches: dict[str, list[PartBundle]]
) -> Entries:
    entries: Entries = []
    evidence, review = contract.supply_entry_evidence, contract.isolation_boundary_review
    refs = Counter(c.refdes for c in board.components)
    names = {n.net_id: n.name for n in board.nets}
    slots = {s.slot_id for s in board.outline.milled_slots}
    dispositions = review.slot_dispositions if review else []
    roles = review.component_dispositions if review else []

    def reject(target: str, reason: str):
        entries.append(_entry("safety", target, "VIOLATED", reason))

    if contract.status == "sealed":
        if evidence is None:
            reject("supply_entry_evidence", "Sealing requires cited supply_entry_evidence")
        if review is None:
            reject("isolation_boundary_review", "Sealing requires isolation_boundary_review")
    if evidence:
        for name in evidence.input_nets:
            if name not in names.values():
                entries.append(_error(name, "Unknown supply input net"))
    for ref in [*(evidence.input_refdes if evidence else []), *(d.refdes for d in roles)]:
        if refs[ref] != 1:
            entries.append(_error(ref, "Unknown or ambiguous evidence refdes"))
    for ref, count in Counter(d.refdes for d in roles).items():
        if count > 1:
            entries.append(_error(ref, "Repeated component disposition refdes"))
    for sid, count in Counter(d.slot_id for d in dispositions).items():
        if sid not in slots or count != 1:
            entries.append(_error(str(sid), "Unknown or repeated slot_id"))
    try:
        _validate_regime(board.voltage_domains)
    except ValueError as exc:
        reject("voltage_domains", str(exc))

    if contract.voltage_regime == "SELV_NO_BARRIER":
        if evidence and evidence.max_source_voltage_mv > 60_000:
            reject("supply_entry_evidence", "SELV source exceeds 60000 mV")
        for rail in board.contract.dc_rails:
            if abs(rail.source_voltage_mv) > 60_000:
                reject(rail.rail_id, "SELV DC rail exceeds 60000 mV")
        mechanical = {s.slot_id for s in dispositions if s.kind == "mechanical_mounting"}
        for sid in sorted(slots - mechanical):
            reject(f"slot:{sid}", "SELV requires explicit mechanical_mounting for every milled slot")
        for disp in roles:
            if disp.role != "non_isolating":
                reject(disp.refdes, f"SELV contradicted by reviewed role {disp.role}")
        for name in names.values():
            if _MAINS.search(name) or _volts(name) > 60:
                reject(name, f"SELV contradicted by mains/HV net {name}")
        for comp in board.components:
            if _mains_bom_row({"Designator": comp.refdes, "Name": comp.part_id}):
                reject(comp.refdes, f"SELV contradicted by imported part {comp.part_id}")
            if {"L", "N"} <= {names.get(p.net_id, "").upper() for p in comp.pads}:
                reject(comp.refdes, "SELV contradicted by paired L and N nets")
            for part in matches.get(comp.refdes, []):
                label = f"{part.category} {part.mpn} {part.part_id}"
                if (_ISOLATION.search(label) or _HV_ROLE.search(label)) and any(
                    _has_hv_rating(d) for d in _sheets(part)
                ):
                    reject(comp.refdes, f"SELV contradicted by verified HV part {part.part_id}")
        for i, row in enumerate(bom, 1):
            if _mains_bom_row(row):
                reject(
                    row.get("Designator") or f"BOM:{i}",
                    f"SELV contradicted by mains/isolation or HV BOM row {i}",
                )
    if not entries and evidence and review:
        entries.append(
            _entry(
                "safety",
                contract.voltage_regime,
                "VERIFIED_WITHIN_LIMIT",
                "Supply and isolation evidence present, no regime contradiction detected",
            )
        )
    return entries


def _merge(original: list, additions: list, key: str, errors: Entries) -> list:
    """Preserve order and reject attempts to redefine an existing port or terminal."""
    if not additions:
        return list(original)
    by_id = {getattr(item, key): item for item in original}
    if len(by_id) != len(original):
        errors.append(_error(key, "Ambiguous imported study identifiers"))
    seen = set()
    for item in additions:
        ident = getattr(item, key)
        if ident in seen or by_id.get(ident, item) != item:
            errors.append(_error(str(ident), f"Repeated or conflicting {key}"))
        else:
            by_id[ident] = item
        seen.add(ident)
    return list(by_id.values())


def _with_links(
    base: ir.SchematicAndTerminalContract, additions: list[ir.TerminalGroupSpec], **updates
) -> ir.SchematicAndTerminalContract:
    links = list(base.expected_net_pins)
    existing = {(p.component_id, p.logical_pin_group_id, p.net_id) for p in links}
    for t in additions:
        key = (t.component_id, t.logical_pin_group_id, t.net_id)
        if key not in existing:
            links.append(
                ir.NetPinLink(
                    component_id=t.component_id, logical_pin_group_id=t.logical_pin_group_id, net_id=t.net_id
                )
            )
            existing.add(key)
    return base.model_copy(update=dict(expected_net_pins=links, **updates))


def _project(board: BoardIR, contract: OperatingContract, errors: Entries) -> BoardIR:
    base = board.contract
    groups = {
        name: _merge(getattr(base, name), getattr(contract, name), key, errors)
        for name, key in (
            ("terminals", "terminal_group_id"),
            ("dc_rails", "rail_id"),
            ("si_routes", "route_id"),
            ("pdn_ports", "port_id"),
            ("rf_ports", "port_id"),
        )
    }
    new = [t for t in contract.terminals if t not in base.terminals]
    studies = _with_links(base, new, **groups, thermal=contract.thermal_contract or base.thermal)
    if contract.spice_component_refdes is not None:
        ids = defaultdict(list)
        for comp in board.components:
            ids[comp.refdes].append(comp.component_id)
        selected = []
        for ref in contract.spice_component_refdes:
            if len(ids[ref]) != 1:
                errors.append(_error(ref, "Unknown or ambiguous SPICE refdes"))
            else:
                selected.append(ids[ref][0])
        studies = studies.model_copy(update={"spice_component_ids": selected})
    mapping = contract.voltage_domains
    if not mapping.domains and mapping.voltage_regime == board.voltage_domains.voltage_regime:
        # An empty overlay may reuse a complete imported map, never change its regime.
        mapping = board.voltage_domains.model_copy(
            update={"galvanic_barriers": mapping.galvanic_barriers or board.voltage_domains.galvanic_barriers}
        )
    if contract.galvanic_barriers:
        mapping = mapping.model_copy(update={"galvanic_barriers": contract.galvanic_barriers})
    nets = board.nets
    if mapping != board.voltage_domains:
        flags = {
            nid: dict(
                is_ground=d.name != "UNRATED"
                and d.min_voltage_mv == d.max_voltage_mv == d.nominal_voltage_mv == 0,
                is_power=d.nominal_voltage_mv != 0
                and not (mapping.voltage_regime == "SELV_NO_BARRIER" and d.name.startswith("SELV_")),
            )
            for d in mapping.domains
            for nid in d.net_ids
        }
        nets = [n.model_copy(update=flags.get(n.net_id, {})) for n in nets]

    log = list(board.preflight_audit)
    layers = {layer.layer_id: layer for layer in board.stackup.layers}
    seen = set()
    for spec in contract.dielectric_overrides:
        layer = layers.get(spec.layer_id)
        if layer is None or layer.kind != "dielectric" or spec.layer_id in seen:
            errors.append(_error(str(spec.layer_id), "Unknown, repeated or non-dielectric layer_id"))
            continue
        seen.add(spec.layer_id)
        if (layer.er_ppm, layer.tan_delta_ppm) != (spec.er_ppm, spec.tan_delta_ppm):
            layers[spec.layer_id] = layer.model_copy(
                update=dict(er_ppm=spec.er_ppm, tan_delta_ppm=spec.tan_delta_ppm)
            )
            audit(
                log,
                "ASSUMED_DIELECTRIC",
                f"{spec.material} er_ppm={spec.er_ppm} tan_delta_ppm={spec.tan_delta_ppm} "
                f"per {spec.evidence.reference}. {spec.evidence.rationale}",
                spec.layer_id,
            )
    return board.model_copy(
        update=dict(
            contract=studies,
            nets=nets,
            voltage_domains=mapping,
            stackup=board.stackup.model_copy(update={"layers": list(layers.values())}),
            preflight_audit=log,
            thermal_boundary=contract.thermal_boundary or board.thermal_boundary,
        )
    )


def _references(board: BoardIR) -> Entries:
    """BoardIR integrity owns domain coverage, port identities, sweeps and layer types."""
    errors: Entries = []
    try:
        validate_board_ir_integrity(board)
    except SimulatorError as exc:
        errors.append(_error("BoardIR", str(exc)))
    nets = {n.net_id for n in board.nets}
    terms = {t.terminal_group_id: t for t in board.contract.terminals}
    pads = defaultdict(list)
    nc = {(p.component_id, p.logical_pin_group_id) for p in board.contract.nc_pins}
    for c in board.components:
        for p in c.pads:
            pads[c.component_id, p.logical_pin_group_id].append(p)
        if c.thermal_pad_group_id is not None:
            try:
                resolve_thermal_pads(board, c)
            except SimulatorError as exc:
                errors.append(_error(c.refdes, str(exc)))
    expected = defaultdict(set)
    for link in board.contract.expected_net_pins:
        expected[link.component_id, link.logical_pin_group_id].add(link.net_id)
    for t in terms.values():
        key = t.component_id, t.logical_pin_group_id
        if (
            key in nc
            or not pads[key]
            or expected[key] - {t.net_id}
            or any(
                p.is_nc
                or p.net_id != t.net_id
                or (t.launch_layer_id is not None and t.launch_layer_id not in p.layer_ids)
                for p in pads[key]
            )
        ):
            errors.append(_error(t.name, "Invalid terminal pad group, net or launch_layer_id"))
    for route in board.contract.si_routes:
        if set(route.reference_net_ids) - nets:
            errors.append(_error(route.route_id, "Unknown SI reference_net_id"))

    def check(target: str, net: int, ids: Iterable[int | None]):
        if net not in nets:
            errors.append(_error(target, f"Unknown net_id {net}"))
        for tid in ids:
            if tid is not None and (tid not in terms or terms[tid].net_id != net):
                errors.append(
                    _error(target, f"Unknown or mismatched terminal_group_id {tid} for net_id {net}")
                )

    for rail in board.contract.dc_rails:
        check(rail.rail_id, rail.supply_net_id, rail.source_terminals + rail.load_terminals)
        check(
            rail.rail_id,
            rail.return_net_id,
            rail.return_terminals + rail.return_source_terminals + rail.return_load_terminals,
        )
    for port in board.contract.pdn_ports:
        check(port.port_id, port.supply_net_id, [port.pos_terminal])
        check(port.port_id, port.return_net_id, [port.neg_terminal])
    for rf in board.contract.rf_ports:
        check(rf.port_id, rf.feed_net_id, [rf.feed_terminal, rf.port2_feed_terminal])
        check(rf.port_id, rf.return_net_id, [rf.return_terminal, rf.port2_return_terminal])
    return errors


def _limit(
    sheets: list[DatasheetSpec], ordering: str, field: str, scale: int, cited: int | None
) -> int | None:
    """Only a continuous ordering-specific limit can release a hold. Use the tightest citation."""
    limits = [] if cited is None else [cited]
    for sheet in sheets:
        value = sheet.variant_ratings.get(ordering, {}).get(field)
        if value is None and sheet.rating_scope == "variant_exact":
            value = getattr(sheet, field)
        if value is not None:
            if not Decimal(str(value)).is_finite() or value <= 0:
                return 0
            limits.append(int(Decimal(str(value)) * scale))
    return min(limits, default=None)


def _rating(ref: str, quantity: str, demand: int | None, limit: int | None) -> StudyValidationEntry:
    if demand is None:
        return _entry("dc", ref, "NOT_APPLICABLE", f"No declared {quantity} demand")
    if limit is None:
        return _entry("dc", ref, "MISSING_EVIDENCE_HELD", f"No exact continuous variant limit for {quantity}")
    status = "VERIFIED_WITHIN_LIMIT" if 0 < limit and demand <= limit else "VIOLATED"
    return _entry("dc", ref, status, f"{quantity} demand={demand}, continuous variant limit={limit}")


def _thermal_fields(
    board: BoardIR, comp: ir.ComponentInstance, spec: ComponentOperatingSpec | None, sheets: list[DatasheetSpec]
) -> tuple[ir.ComponentInstance, bool]:
    updates = {}
    if spec:
        for field in (
            "dissipation_uw",
            "power_temp_coeff_ppm_per_k",
            "thermal_pad_group_id",
            "thermal_model_kind",
            "height_nm",
            "tj_max_mk",
            "r_theta_jb_mk_per_w",
            "r_theta_jc_bot_mk_per_w",
            "r_theta_jc_top_mk_per_w",
        ):
            value = getattr(spec, field)
            if value is not None:
                updates[field] = value
    catalog_jb = None
    for field, source in (
        ("r_theta_jb_mk_per_w", "r_theta_jb_k_per_w"),
        ("r_theta_jc_bot_mk_per_w", "r_theta_jc_bot_k_per_w"),
        ("r_theta_jc_top_mk_per_w", "r_theta_jc_top_k_per_w"),
        ("tj_max_mk", "tj_max_k"),
        ("height_nm", "height_nm"),
    ):
        values = {getattr(d, source) for d in sheets if getattr(d, source) is not None}
        if len(values) != 1:
            continue
        value = values.pop()
        if field != "height_nm":
            value = round(Decimal(str(value)) * 1000)
            if field in updates and updates[field] != value:
                raise ValueError(f"{field}={updates[field]} conflicts with verified datasheet value {value}")
        if field == "r_theta_jb_mk_per_w":
            catalog_jb = value
        if field in updates or getattr(comp, field):
            continue
        if field == "r_theta_jc_bot_mk_per_w" and not has_exposed_pad_pin(
            board, comp.model_copy(update=updates), require_explicit_group=False
        ):
            continue
        updates[field] = value
    enriched = ir.ComponentInstance.model_validate({**dict(comp), **updates})
    backed = catalog_jb is not None and catalog_jb == enriched.r_theta_jb_mk_per_w
    return enriched, backed or bool(spec and spec.evidence.source_kind == "datasheet_pdf")


def _thermal_blockers(board: BoardIR, comp: ir.ComponentInstance, courtyards: set[int]) -> list[str]:
    exposed = has_exposed_pad_pin(board, comp, require_explicit_group=False)
    boundary = board.thermal_boundary
    cold = False
    if boundary:
        mode = boundary.top_convection_mode if comp.side == "top" else boundary.bottom_convection_mode
        cold = mode == "cold_plate"
    jb = comp.r_theta_jb_mk_per_w
    escape = comp.r_theta_jc_top_mk_per_w and (
        cold or (jb and has_trusted_package_body(board, comp, courtyard_ids=courtyards))
    )
    if comp.thermal_model_kind == "pad_surface_only":
        if comp.power_temp_coeff_ppm_per_k or exposed or escape:
            return ["pad_surface_only requires fixed power, no exposed pad and no package escape"]
        return []
    blockers = []
    if not jb and (comp.power_temp_coeff_ppm_per_k or escape or exposed):
        blockers.append("Missing r_theta_jb_mk_per_w for temperature feedback or package heat path")
    if exposed and not comp.r_theta_jc_bot_mk_per_w:
        blockers.append("Missing r_theta_jc_bot_mk_per_w for exposed pad")
    return blockers


def summarize_execution_readiness(board: BoardIR, receipt: CompiledContractReceipt) -> dict[str, object]:
    """Classify solve prerequisites independently of the compiled board's integrity seal."""
    hard = [f"{e.study} {e.target}: {e.detail}" for e in receipt.study_validations if e.status == "VIOLATED"]
    layers = sorted(board.stackup.layers, key=lambda layer: (layer.z_bottom_nm, layer.layer_id))
    outer = {layer.layer_id for layer in layers[:1] + layers[-1:] if layer.kind == "copper"}
    thermal = board.contract.thermal
    monitored = set(thermal.monitored_component_ids if thermal else [])
    courtyards = courtyard_fallback_ids(board)
    blocked = set()
    for comp in board.components:
        if not comp.dissipation_uw and comp.component_id not in monitored:
            continue
        problems = _thermal_blockers(board, comp, courtyards)
        try:
            pads = resolve_thermal_pads(board, comp, require_explicit_group=True, fallback_to_non_nc=True)
            if not pads:
                problems.append("No thermal contact pads")
            for pad in pads:
                if outer.isdisjoint(pad.layer_ids):
                    problems.append(f"Thermal pad {pad.pad_id} has no outer copper contact")
        except SimulatorError as exc:
            problems.append(str(exc))
        if problems:
            blocked.add(comp.refdes)
            hard.extend(f"thermal {comp.refdes}: {problem}" for problem in problems)
    soft = [
        f"{e.study} {e.target}: {e.detail}"
        for e in receipt.study_validations
        if e.status == "MISSING_EVIDENCE_HELD" and not (e.study == "thermal" and e.target in blocked)
    ]
    return {"ready_for_online_solve": not hard, "hard_blockers": hard, "soft_evidence_holds": soft}


def _components(
    board: BoardIR,
    contract: OperatingContract,
    catalog: _Catalog,
    catalog_dir: Path | None,
    matches: dict[str, list[PartBundle]],
    entries: Entries,
    *,
    new_thermal_study: bool,
) -> BoardIR:
    specs = {}
    refs = Counter(c.refdes for c in board.components)
    resolved: dict[str, PartBundle] = {}
    for spec in contract.component_bindings:
        if refs[spec.refdes] != 1 or spec.refdes in specs:
            entries.append(_error(spec.refdes, "Unknown, ambiguous or repeated component refdes"))
            continue
        specs[spec.refdes] = spec
        if spec.part_id:
            try:
                if catalog_dir is None:
                    raise ValueError("part_id requires catalog_dir")
                if spec.part_id not in resolved:
                    # Fast path for a unique alias, with exact canonical IDs taking precedence.
                    key = spec.part_id
                    if key not in catalog.parts:
                        owners = catalog.owners.get(key.casefold(), set())
                        if len(owners) != 1:
                            raise ValueError(f"Expected one owner, found {len(owners)}")
                        (key,) = owners
                    part = parts_query.get_part_bundle(catalog_dir, key)
                    if catalog.parts.get(part.part_id) != part:
                        raise ValueError("Part changed during lookup")
                    resolved[spec.part_id] = part
                part = resolved[spec.part_id]
                if part not in matches[spec.refdes]:
                    matches[spec.refdes].append(part)
            except (KeyError, ValueError, OSError, SimulatorError) as exc:
                entries.append(_error(spec.refdes, f"Cannot resolve part_id {spec.part_id}: {exc}"))

    thermal = board.contract.thermal
    monitored = set(thermal.monitored_component_ids if thermal else [])
    domains = {nid: d for d in board.voltage_domains.domains for nid in d.net_ids if d.name != "UNRATED"}
    terminals = {t.terminal_group_id: t.component_id for t in board.contract.terminals}
    # Use the entire declared current as a conservative bound at each endpoint.
    currents: dict[int, int] = {}
    rail_voltages: dict[int, int] = {}
    for rail in board.contract.dc_rails:
        tids = (
            rail.source_terminals
            + rail.load_terminals
            + rail.return_terminals
            + rail.return_source_terminals
            + rail.return_load_terminals
        )
        for cid in {terminals[t] for t in tids if t in terminals}:
            currents[cid] = currents.get(cid, 0) + rail.load_current_ua
            rail_voltages[cid] = max(rail_voltages.get(cid, 0), abs(rail.source_voltage_mv))

    decaps = {cid for port in board.contract.pdn_ports for cid in port.decap_component_ids}
    components = []
    courtyards = courtyard_fallback_ids(board)
    for comp in board.components:
        ref, cid = comp.refdes, comp.component_id
        spec = specs.get(ref)
        options = matches[ref]
        part = options[0] if len(options) == 1 else None
        if spec and spec.part_id:
            part = resolved.get(spec.part_id)
        sheets = _sheets(part)
        if spec or cid in currents or cid in decaps:
            # A family alias can identify the ordering even when the catalog MPN describes a range.
            ordering = part.mpn if part else comp.part_id
            for key in (spec.part_id if spec else None, comp.part_id):
                if key and any(key in d.variant_ratings for d in sheets):
                    ordering = key
                    break
            connected = [domains[p.net_id] for p in comp.pads if p.net_id in domains]
            voltage = rail_voltages.get(cid)
            if connected:
                high = max(max(d.max_voltage_mv, d.nominal_voltage_mv) for d in connected)
                low = min(min(d.min_voltage_mv, d.nominal_voltage_mv) for d in connected)
                voltage = max(voltage or 0, high - low, abs(high), abs(low))
            entries.extend(
                [
                    _rating(
                        ref,
                        "voltage_mv",
                        voltage,
                        _limit(
                            sheets,
                            ordering,
                            "max_voltage_v",
                            1000,
                            spec.variant_max_voltage_mv if spec else None,
                        ),
                    ),
                    _rating(
                        ref,
                        "current_ua",
                        currents.get(cid),
                        _limit(
                            sheets,
                            ordering,
                            "max_current_a",
                            1_000_000,
                            spec.variant_max_current_ua if spec else None,
                        ),
                    ),
                ]
            )
        if spec and spec.part_id and part:
            comp = comp.model_copy(update={"part_id": part.part_id})
        if spec or comp.dissipation_uw or cid in monitored:
            try:
                enriched, backed = _thermal_fields(board, comp, spec, sheets)
            except (ValueError, ArithmeticError) as exc:
                entries.append(_entry("thermal", ref, "VIOLATED", f"Invalid thermal data: {exc}"))
                components.append(comp)
                continue
            # Looking up a rating alone must not change an imported board on a no-op replay.
            if spec or new_thermal_study:
                comp = enriched
            if enriched.thermal_model_kind == "pad_surface_only":
                problems = _thermal_blockers(board, enriched, courtyards)
                status = "VIOLATED" if problems else "VERIFIED_WITHIN_LIMIT"
                detail = problems[0] if problems else "pad_surface_only uses board ceiling, no junction claim"
                entries.append(_entry("thermal", ref, status, detail))
            elif enriched.dissipation_uw or cid in monitored:
                jb = enriched.r_theta_jb_mk_per_w
                status = "MISSING_EVIDENCE_HELD"
                if jb is not None and jb <= 0:
                    status = "VIOLATED"
                elif jb and backed:
                    status = "VERIFIED_WITHIN_LIMIT"
                detail = f"r_theta_jb_mk_per_w={jb}. Junction temperature deferred to B5"
                entries.append(_entry("thermal", ref, status, detail))
            else:
                entries.append(_entry("thermal", ref, "NOT_APPLICABLE", "Unmonitored, no dissipation"))
        components.append(comp)
    return board.model_copy(update={"components": components})


def _evaluate(
    board: BoardIR, contract: OperatingContract, catalog_dir: Path | None, bom: Rows
) -> tuple[BoardIR, Entries]:
    entries: Entries = []
    try:
        # Frozen Pydantic models still permit unchecked model_copy(update=...).
        OperatingContract.model_validate(contract.model_dump())
        if _board_hash(board) != contract.imported_board_ir_sha256:
            entries.append(_error("imported_board_ir_sha256", "Canonical imported board SHA-256 mismatch"))
        catalog = _Catalog(catalog_dir)
    except ValidationError as exc:
        for error in exc.errors():
            loc = error["loc"]
            if loc and loc[-1] == "r_theta_jb_mk_per_w" and loc[0] == "component_bindings":
                ref = contract.component_bindings[loc[1]].refdes
                entries.append(_entry("thermal", ref, "VIOLATED", "Invalid r_theta_jb_mk_per_w"))
            else:
                entries.append(_error("inputs", f"{loc}: {error['msg']}"))
        return board, entries
    except (ValueError, OSError, SimulatorError) as exc:
        return board, [_error("inputs", str(exc))]
    if catalog.digest is not None and catalog.digest != contract.catalog_manifest_sha256:
        entries.append(_error("catalog_manifest_sha256", "Catalog manifest SHA-256 mismatch"))
    matches = {ref: catalog.matches(keys) for ref, keys in _identifiers(board, bom).items()}
    projected = _project(board, contract, entries)
    candidate = _components(
        projected,
        contract,
        catalog,
        catalog_dir,
        matches,
        entries,
        new_thermal_study=projected.contract.thermal != board.contract.thermal,
    )
    entries.extend(_references(candidate))
    # Keep imported labels alongside catalog matches added by explicit bindings.
    entries.extend(_safety(projected, contract, bom, matches))
    missing = [
        layer.layer_id
        for layer in candidate.stackup.layers
        if layer.kind == "dielectric" and layer.er_ppm is None
    ]
    for study, requests in (
        ("pi", candidate.contract.pdn_ports),
        ("si", candidate.contract.si_routes),
        ("rf", candidate.contract.rf_ports),
    ):
        if not requests:
            entries.append(_entry(study, "stackup", "NOT_APPLICABLE", "No study requested"))
        elif missing:
            entries.append(
                _entry(study, "stackup", "VIOLATED", f"Missing er_ppm on dielectric layers {missing}")
            )
        else:
            entries.append(
                _entry(study, "stackup", "VERIFIED_WITHIN_LIMIT", "All dielectric layers have er_ppm")
            )
    if not any(e.study == "structural" for e in entries):
        entries.insert(
            0, _entry("structural", "BoardIR", "VERIFIED_WITHIN_LIMIT", "Board digest and references checked")
        )
    return candidate, entries


def validate_operating_contract(
    board: BoardIR,
    contract: OperatingContract,
    *,
    catalog_dir: Path | None = None,
    bom_rows: list[dict[str, str]] | None = None,
) -> list[StudyValidationEntry]:
    """Recompute study findings from evidence. Supplied study_validations cannot waive a check."""
    return _evaluate(board, contract, catalog_dir, bom_rows or [])[1]


def compile_operating_contract(
    board: BoardIR,
    contract: OperatingContract,
    *,
    catalog_dir: Path | None = None,
    bom_rows: list[dict[str, str]] | None = None,
) -> tuple[BoardIR, CompiledContractReceipt]:
    """Validate and seal the very same projection, avoiding a second catalog lookup."""
    if contract.status != "sealed":
        raise ValueError("Operating contract must be sealed")
    candidate, entries = _evaluate(board, contract, catalog_dir, bom_rows or [])
    violations = [f"{e.study} {e.target}: {e.detail}" for e in entries if e.status == "VIOLATED"]
    if violations:
        raise ValueError("; ".join(violations))
    validate_board_ir_integrity(candidate)
    raw = json.dumps(contract.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), allow_nan=False)
    receipt = CompiledContractReceipt(
        operating_contract_sha256=sha256(raw.encode()).hexdigest(),
        imported_board_ir_sha256=contract.imported_board_ir_sha256,
        compiled_board_ir_sha256=_board_hash(candidate),
        catalog_manifest_sha256=contract.catalog_manifest_sha256,
        preserved_expected_links=len(board.contract.expected_net_pins),
        study_validations=entries,
    )
    return candidate, receipt


def _packet_part(part: PartBundle, index: PartCatalogEntry) -> dict:
    ratings = [
        d.model_dump(
            mode="json",
            include={
                "rating_scope",
                "max_voltage_v",
                "max_current_a",
                "withstand_voltage_v",
                "variant_ratings",
                "r_theta_jb_k_per_w",
                "r_theta_jc_bot_k_per_w",
                "r_theta_jc_top_k_per_w",
                "tj_max_k",
            },
        )
        for d in _sheets(part)
    ]
    return dict(
        part_id=part.part_id,
        mpn=part.mpn,
        overall_verdict=part.overall_verdict.value,
        rating_scope=ratings[0]["rating_scope"] if len(ratings) == 1 else "unspecified",
        ratings=ratings,
        has_behavioral_spice=index.has_behavioral_spice,
        has_verified_touchstone=index.has_verified_touchstone,
        has_verified_ibis=index.has_verified_ibis,
    )


def _csv(raw: bytes) -> Rows:
    return list(csv.DictReader(StringIO(raw.decode("utf-8-sig"))))


def prepare_preflight_packet(
    archive_path: str | Path,
    *,
    catalog_dir: Path | None = None,
    project_member: str | None = None,
    pcb_ordinal: int = 1,
    extract_previews_dir: Path | None = None,
) -> dict:
    """Select a one-based PCB within a single .epro2 member. Schematics are project-wide."""
    path = Path(archive_path)
    digest = sha256(path.read_bytes()).hexdigest()
    pcb = f"PCB_{pcb_ordinal:02d}"
    with ZipFile(path) as z:
        files = []
        for name in z.namelist():
            member_path = PurePosixPath(name)
            if member_path.is_absolute() or ".." in member_path.parts or "\\" in name:
                raise ValueError(f"Unsafe ZIP member path: {name!r}")
            if not name.startswith("__MACOSX/"):
                files.append(name)
        files.sort()
        boards = easyeda_importer.import_easyeda_project_to_board_irs(path)
        members = [n for n in files if n.lower().endswith(".epro2")]
        if project_member is None and len(members) == 1:
            project_member = members[0]
        if not project_member or members.count(project_member) != 1:
            raise ValueError(f"Specify a unique project_member from {members}")
        prefix = f"{path.stem}/{path.name}/{project_member}/"
        selected = [
            b
            for b in boards
            if (len(boards) == 1 and pcb_ordinal == 1)
            or (b.board_id.startswith(prefix) and b.board_id.endswith("/" + pcb))
        ]
        if len(selected) != 1:
            raise ValueError(f"Expected one PCB at {project_member} pcb_ordinal={pcb_ordinal}")
        board = selected[0]
        root = Path(project_member).parent
        if root.name.lower() == "native_project":
            root = root.parent
        assembly = root / "Assembly"
        table_paths = dict(
            bom=assembly / f"BOM_{pcb}_EN.csv",
            connectivity=assembly / "Connectivity_EN.csv",
            pick_and_place=assembly / f"PickAndPlace_{pcb}_EN.csv",
        )
        tables = {}
        for key, member in table_paths.items():
            name = member.as_posix()
            if files.count(name) > 1:
                raise ValueError(f"Ambiguous assembly member {name}")
            tables[key + "_member"] = name if name in files else None
            rows = _csv(z.read(name)) if name in files else []
            tables[key + "_rows"] = [r for r in rows if not r.get("Board") or r["Board"] == pcb]
        pages = [
            n
            for n in files
            if Path(n).is_relative_to(root) and re.fullmatch(r"Schematic_.*\.png", Path(n).name, re.I)
        ]
        if sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError("Archive changed during import")
        if extract_previews_dir is not None:
            extract_previews_dir.mkdir(parents=True, exist_ok=True)
            if len({Path(n).name.casefold() for n in pages}) != len(pages):
                raise ValueError("Ambiguous schematic preview filenames")
            for name in pages:
                dest = extract_previews_dir / Path(name).name
                raw = z.read(name)
                if dest.is_symlink() or (dest.exists() and dest.read_bytes() != raw):
                    raise ValueError(f"Refusing to replace a different preview at {dest}")
                if not dest.exists():
                    with dest.open("xb") as out:
                        out.write(raw)
    catalog = _Catalog(catalog_dir)
    keys = _identifiers(board, tables["bom_rows"])
    relpath = path.name
    for parent in path.parents:
        if parent.name == "pcb-data":
            relpath = path.relative_to(parent).as_posix()
            break
    return dict(
        archive_relpath=relpath,
        archive_sha256=digest,
        project_member=project_member,
        pcb_ordinal=pcb_ordinal,
        board_id=board.board_id,
        imported_board_ir_sha256=_board_hash(board),
        catalog_manifest_sha256=catalog.digest,
        **tables,
        schematic_members=pages,
        dielectric_layers=[
            layer.model_dump(mode="json") for layer in board.stackup.layers if layer.kind == "dielectric"
        ],
        milled_slot_ids=[s.slot_id for s in board.outline.milled_slots],
        net_names=[n.name for n in board.nets],
        nets=[n.model_dump(mode="json") for n in board.nets],
        catalog_matches={
            ref: [_packet_part(p, catalog.entries[p.part_id]) for p in catalog.matches(ids)]
            for ref, ids in keys.items()
        },
    )


def _stub_artwork(
    fab: Path, board: BoardIR, top: int, plane: int
) -> tuple[dict[str, int], list[ir.CopperPrimitive]]:
    """Use importer source IDs to bind every shape of each X2 object, including R4's two pads."""
    nets = {}
    declared = set()
    for path in sorted(fab.glob("*Cu.gbr")):
        raw = path.read_text(encoding="utf-8-sig")
        labels = set(re.findall(r"%TO\.N,([^*]*)\*%", raw))
        if not labels:
            raise ValueError(f"Missing X2 nets on {path.name}")
        if any(not label or "," in label for label in labels):
            raise ValueError(f"Ambiguous X2 net on {path.name}")
        declared.update(labels)
        if len(labels) == 1:
            # Gerbonara can lose Region attributes. Check the net at each region start.
            active = False
            for command in re.findall(r"%TO\.N,[^*]*\*%|%TD(?:\.N)?\*%|G36\*", raw):
                if command == "G36*":
                    if not active:
                        raise ValueError(f"Ambiguous X2 net on {path.name} at G36")
                else:
                    active = command.startswith("%TO.N,")
        for i, obj in enumerate(gn.GerberFile.from_string(raw).objects):
            if isinstance(obj.attrs, dict):
                if len(obj.attrs.get(".N", ())) != 1:
                    raise ValueError(f"Ambiguous X2 net on {path.name}#{i}")
                (label,) = obj.attrs[".N"]
            elif isinstance(obj, gn.graphic_objects.Region) and len(labels) == 1:
                (label,) = labels
            else:
                raise ValueError(f"Ambiguous X2 net on {path.name}#{i}")
            nets[f"{path.name}#{i}"] = label

    for p in board.copper:
        if p.source_id not in nets:
            raise ValueError(f"Unattributed Gerber X2 copper primitive {p.source_id}")
    returns = {nets[p.source_id] for p in board.copper if p.layer_id == plane}
    feeds = {nets[p.source_id] for p in board.copper if p.layer_id == top and p.kind == "track"} - returns
    if len(returns) != 1 or len(feeds) != 1 or declared != returns | feeds:
        raise ValueError("Expected one In1.Cu return and one distinct F.Cu signal net")
    ids = {next(iter(feeds)): 1, next(iter(returns)): 2}
    return ids, [p.model_copy(update={"net_id": ids[nets[p.source_id]]}) for p in board.copper]


def bind_gerber_stub_short_contract(gerber_dir: str | Path) -> BoardIR:
    """Bind stub_short only. R4 is DNP (open stub), SP2 is the 50 ohm through termination."""
    fab = Path(gerber_dir)
    if (fab / "fab").is_dir():
        fab = fab / "fab"
    board = import_gerber_dir_to_board_ir(fab)
    layers = {layer.name: layer.layer_id for layer in board.stackup.layers}
    top, plane = layers["F.Cu"], layers["In1.Cu"]
    ids, copper = _stub_artwork(fab, board, top, plane)
    tracks = [
        p
        for p in copper
        if p.net_id == 1 and p.layer_id == top and p.kind == "track" and p.start.y_nm == p.end.y_nm
    ]
    planes = [
        Polygon(list(map(xy, p.polygon)), [list(map(xy, h)) for h in p.holes])
        for p in copper
        if p.net_id == 2 and p.layer_id == plane and p.polygon
    ]
    if len(board.drills) != 1 or not any(
        p.net_id == 2
        and p.layer_id == top
        and p.polygon
        and Polygon(list(map(xy, p.polygon))).contains(Point(xy(board.drills[0].center)))
        for p in copper
    ):
        raise ValueError("Expected one grounded stub_short via")
    # KiCad placement coordinates use the auxiliary origin at the lower-left Edge.Cuts corner.
    x0 = min(p.x_nm for p in board.outline.outer_ring)
    y0 = min(p.y_nm for p in board.outline.outer_ring)
    placements = list(fab.glob("*-top-pos.csv"))
    if len(placements) != 1:
        raise ValueError("Expected exactly one *-top-pos.csv placement file")
    (positions,) = placements
    rows = _csv(positions.read_bytes())
    components, terminals = [], []
    for cid, ref in enumerate(("SP1", "SP2"), 1):
        (row,) = [r for r in rows if r["Ref"] == ref and r["Val"] == "Simulation_Port"]
        x = x0 + int(Decimal(row["PosX"]) * 1_000_000)
        y = y0 + int(Decimal(row["PosY"]) * 1_000_000)
        center = ir.PointNm(x_nm=x, y_nm=y)
        (track,) = [
            p
            for p in tracks
            if p.start.y_nm == y and min(p.start.x_nm, p.end.x_nm) < x < max(p.start.x_nm, p.end.x_nm)
        ]
        width = track.width_nm
        half = width // 2
        if not any(poly.covers(box(x - half, y - half, x + half, y + half)) for poly in planes):
            raise ValueError(f"{ref} has no In1.Cu return plane")
        pads = []
        for net, layer, role in ((1, top, "rf_port"), (2, plane, "return")):
            tid = len(terminals) + 1
            pads.append(
                ir.PadSpec(
                    pad_id=tid,
                    component_id=cid,
                    pin_id=tid,
                    logical_pin_group_id=tid,
                    pin_number=str(net),
                    net_id=net,
                    layer_ids=[layer],
                    center=center,
                    shape="rect",
                    width_nm=width,
                    height_nm=width,
                    source_id=f"{positions.name}#{ref}",
                )
            )
            terminals.append(
                ir.TerminalGroupSpec(
                    terminal_group_id=tid,
                    name=ref if net == 1 else ref + "_RETURN",
                    component_id=cid,
                    logical_pin_group_id=tid,
                    net_id=net,
                    role=role,
                    launch_layer_id=layer,
                )
            )
        components.append(
            ir.ComponentInstance(
                component_id=cid,
                refdes=ref,
                part_id=row["Val"],
                side="top",
                center=center,
                rotation_mdeg=int(Decimal(row["Rot"]) * 1000),
                pads=pads,
            )
        )
    port = ir.RfPortContract(
        port_id="stub_short",
        kind="through",
        feed_net_id=1,
        return_net_id=2,
        feed_terminal=1,
        return_terminal=2,
        port2_feed_terminal=3,
        port2_return_terminal=4,
        z0_mohm=50_000,
        freq_start_hz=200_000_000,
        freq_stop_hz=6_000_000_000,
    )
    log = list(board.preflight_audit)
    audit(
        log,
        "STUB_SHORT",
        "Bound X2 copper and SP1/SP2 vertical launches. R4 DNP (open stub), SP2 terminated in 50 ohms.",
    )
    domains = ir.VoltageDomainMap(
        domains=[
            ir.VoltageDomainSpec(
                domain_id=i,
                name="UNRATED" if i == 1 else name,
                net_ids=[i],
                min_voltage_mv=0,
                max_voltage_mv=0,
                nominal_voltage_mv=0,
            )
            for name, i in ids.items()
        ]
    )
    result = board.model_copy(
        update=dict(
            nets=[ir.NetSpec(net_id=i, name=name, is_ground=i == 2) for name, i in ids.items()],
            voltage_domains=domains,
            components=components,
            copper=copper,
            preflight_audit=log,
            drills=[d.model_copy(update={"net_id": 2}) for d in board.drills],
            contract=_with_links(board.contract, terminals, terminals=terminals, rf_ports=[port]),
        )
    )
    validate_board_ir_integrity(result)
    return result
