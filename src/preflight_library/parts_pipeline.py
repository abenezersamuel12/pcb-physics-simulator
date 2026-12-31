"""Rebuild a deterministic, source-indexed catalog without trusting saved verdicts."""

from collections import Counter
import hashlib
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from schemas.errors import InfraViolation, InfraViolationCode, ProvenanceTier, Verdict
from schemas.part_bundle import (
    PartBundle,
    PartCatalogEntry,
    PartCatalogManifest,
    SourceProvenance,
    PackagePinSpec,
)
from .datasheet_b2 import extract_datasheet, visual_sidecar
from .ibis_qualifier import qualify_ibis
from .parts_query import _read_bundle, load_catalog, unique_keys
from .spice_qualifier import qualify_spice
from .touchstone_qualifier import qualify_touchstone

_GROUPS = (
    ("spice", "spice_models", {".lib", ".cir", ".mod"}),
    ("ibis", "ibis_endpoints", {".ibs"}),
    ("touchstone", "touchstones", {f".s{n}p" for n in range(1, 13)}),
    ("datasheet", "datasheets", {".pdf"}),
)


class _PinoutEvidence(BaseModel):
    """Cite a package drawing or ordering symbol without merging manufacturer identities."""

    model_config = ConfigDict(extra="forbid", strict=True)
    source_path: str = Field(pattern=r"^(raw_models/.+\.pdf|boards/.+\.zip)$")
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    locator: str = Field(min_length=1)


class _PartMetadata(BaseModel):
    """Only fixture inputs may be overridden. Provenance and results stay immutable."""

    model_config = ConfigDict(
        extra="forbid", strict=True, allow_inf_nan=False, str_strip_whitespace=True, str_min_length=1
    )
    preserve_as_negative_control: bool = False
    mpn: str | None = None
    manufacturer: str | None = None
    package_name: str | None = None
    category: str | None = None
    target_package: str | None = None
    expected_pin_count: int | None = Field(None, gt=0)
    r_theta_jc_bot_k_per_w: float | None = Field(None, gt=0)
    r_theta_jb_k_per_w: float | None = Field(None, gt=0)
    tj_max_k: float | None = Field(None, gt=273.15, lt=600)
    supply_rails_v: list[float] | tuple[float, float] | None = None
    expected_voltage_v: float | None = Field(None, gt=0)
    vin_v: float | None = Field(None, gt=0)
    mosfet_channel: Literal["nmos", "pmos"] | None = None
    breakdown_sweep_v: float | None = Field(None, gt=1.2, le=200)
    bidirectional: bool | None = None
    entry_symbol: str | None = None
    ibis_component_name: str | None = None
    aliases: list[str] | None = None
    lcsc_code: str | None = None
    lcsc_id: str | None = None
    legacy_id: str | None = None
    package_pin_map: list[PackagePinSpec] | None = None
    pinout_evidence: list[_PinoutEvidence] | None = Field(None, min_length=1)
    pinout: list[PackagePinSpec] | None = None
    terminal_roles: dict[str, str] | None = None
    pin_count: int | None = Field(None, gt=0)
    expected_z_cm_ohm: float | None = Field(None, gt=0)
    test_freq_hz: float | None = Field(None, gt=0)
    max_r_dc_ohm: float | None = Field(None, gt=0)
    vgs_test_v: float | None = None
    rds_on_max_ohm: float | None = Field(None, gt=0)
    if_test_a: float | None = Field(None, gt=0)
    vf_max_v: float | None = Field(None, gt=0)
    beta_max: float | None = Field(None, gt=0)
    load_current_a: float | None = Field(None, gt=0)
    measurement_topology: str | None = None
    dc_bias_v: float | None = None
    temp_c: float | None = None
    dielectric_class: str | None = None

    @model_validator(mode="after")
    def validate_specs(self):
        if any(getattr(self, key) is None for key in self.model_fields_set):
            raise ValueError("Omit unspecified metadata instead of null")
        if self.vgs_test_v == 0:
            raise ValueError("vgs_test_v must be nonzero")
        if self.package_pin_map and self.pinout and self.package_pin_map != self.pinout:
            raise ValueError("Conflicting package_pin_map and pinout")
        rails = self.supply_rails_v
        if rails is not None and (len(rails) != 2 or rails[0] <= rails[1]):
            raise ValueError("supply_rails_v must be [positive rail, negative rail]")
        if self.vin_v and self.expected_voltage_v and self.vin_v <= self.expected_voltage_v:
            raise ValueError("vin_v must exceed expected_voltage_v")
        return self


def load_parts_metadata(pcb_data_dir: str | Path, parts_metadata: dict | None = None) -> dict:
    """Read a flat part_id or raw_models/... source path mapping, or an explicit replacement."""
    path = Path(pcb_data_dir) / "raw_models" / "parts_metadata.json"
    if parts_metadata is None:
        if not path.exists():
            return {}
        parts_metadata = json.loads(path.read_bytes(), object_pairs_hook=unique_keys)
    if not isinstance(parts_metadata, dict) or any(
        not isinstance(k, str) or not k.strip() for k in parts_metadata
    ):
        raise ValueError("Expected metadata keyed by part_id or source_relpath")
    return {
        k: _PartMetadata.model_validate(v).model_dump(exclude_unset=True) for k, v in parts_metadata.items()
    }


def _manifest_sources(path):
    sources = {}
    manifest = {}
    if path.is_file():
        manifest = json.loads(path.read_bytes())
        for item in manifest["entries"]:
            relpath = item["relpath"]
            if not relpath.startswith("raw_models/"):
                continue
            if relpath in sources:
                raise InfraViolation(InfraViolationCode.IV_ACCOUNTING, f"Duplicate manifest source {relpath}")
            sources[relpath] = item
    return sources, manifest.get("schema_version") == "pcb-data-manifest.v1"


def _ordering_records(root, sources, *, curated):
    """Read only identity fields, keyed by both the ordering ID and the exact model bytes."""
    records = {}
    for path in sorted(root.glob("ulgp_components_*/ulgp_sqlite_export.json")):
        rel = path.relative_to(root.parent).as_posix()
        if curated and rel not in sources:
            continue
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        if rel in sources and sources[rel]["sha256"] != digest:
            raise InfraViolation(InfraViolationCode.IV_REPLAY_DRIFT, f"Ordering metadata changed: {rel}")
        for part in json.loads(data, object_pairs_hook=unique_keys)["parts"]:
            if not part.get("spice_closure_sha256"):
                continue
            key = part["part_id"], part["spice_closure_sha256"]
            if key in records:
                raise InfraViolation(InfraViolationCode.IV_ACCOUNTING, f"Duplicate ordering record {key}")
            identity = {k: part[k] for k in ("mpn", "manufacturer", "package", "lcsc_code") if part.get(k)}
            if "package" in identity:
                identity["package"] = re.sub(r"^(SOT|SOD|SOP|TO)(?=\d)", r"\1-", identity["package"])
            records[key] = {**identity, "_ordering_source": f"{rel} sha256={digest}"}
    return records


def _inputs(root):
    sources, curated = _manifest_sources(root.parent / "manifest.json")
    orders = _ordering_records(root, sources, curated=curated)
    # A shared raw_models mount may also contain unregistered staging archives.
    # Only visit registered directories for a versioned data manifest. Standalone
    # and partial-index builds retain recursive discovery of loose models.
    if curated:
        directories = sorted({(root.parent / rel).parent for rel in sources})
        for directory in directories:
            if not directory.resolve().is_relative_to(root.resolve()):
                raise ValueError(f"Source directory outside raw_models: {directory}")
    else:
        directories = [root, *sorted(p for p in root.rglob("*") if p.is_dir() and not p.is_symlink())]
    for directory in directories:
        for kind, field, suffixes in _GROUPS:
            yield from _directory_inputs(root, directory, kind, field, suffixes, sources, orders)


_BIAS_FIELDS = (
    "expected_z_cm_ohm",
    "test_freq_hz",
    "max_r_dc_ohm",
    "vgs_test_v",
    "rds_on_max_ohm",
    "if_test_a",
    "vf_max_v",
    "beta_max",
    "load_current_a",
)


def _directory_inputs(root, directory, kind, field, suffixes, sources, orders):
    index = directory / f"{kind}_source_index.json"
    rows = {}
    if index.exists():
        for item in json.loads(index.read_bytes()):
            name = item["filename"]
            if name in rows:
                raise InfraViolation(InfraViolationCode.IV_ACCOUNTING, f"Duplicate source {name}")
            rows[name] = {
                **(item.get("ulgp_row") or item.get("sandbox_row", {})),
                **{k: v for k, v in item.items() if k not in {"ulgp_row", "sandbox_row"}},
            }
    files = {p.name: p for p in directory.iterdir() if p.is_file() and p.suffix.lower() in suffixes}
    if set(rows) - files.keys():
        raise InfraViolation(
            InfraViolationCode.IV_ACCOUNTING, f"Missing sources {sorted(rows.keys() - files.keys())}"
        )
    for name, path in sorted(files.items()):
        row = rows.get(name, {}).copy()
        if kind == "datasheet":
            sidecar = visual_sidecar(path).relative_to(root.parent).as_posix()
            row["_visual_sha256"] = sources.get(sidecar, {}).get("sha256")
        relpath = path.relative_to(root.parent).as_posix()
        if item := sources.get(relpath):
            for key in ("closure_sha256", "sha256"):
                if row.get(key) and row[key] != item["sha256"]:
                    raise InfraViolation(
                        InfraViolationCode.IV_REPLAY_DRIFT,
                        f"Source index disagrees with manifest: {relpath}",
                    )
            for key in ("mpn", "manufacturer", "package", "package_name", "part_id", "lcsc_code", "aliases"):
                if item.get(key) and not row.get(key):
                    row[key] = item[key]
            # Preserve the manifest's origin and rights, never inherit a historical pass.
            row = {
                **row,
                **{
                    key: item[key]
                    for key in ("source_kind", "rights_tag", "sha256", "source_origin", "notes")
                    if item.get(key)
                },
            }
        if kind == "spice":
            order_key = row.get("part_id"), row.get("closure_sha256") or row.get("sha256")
            for key, value in orders.get(order_key, {}).items():
                if not row.get(key):
                    row[key] = value
        yield kind, field, path, {**row, "relpath": relpath}


def _spice_category(row):
    if row.get("category") == "ic_active":
        row = {**row, "category": ""}
    if row.get("category") is not None and row["category"] != "":
        return row["category"]
    family = (row.get("bench_kind") or "").lower().split("_")[0]
    # A pin count alone does not identify a component's behavior.
    return {
        "shunt": "shunt_ref",
        "nmos": "mosfet",
        "pmos": "mosfet",
        "mosfet": "mosfet",
        "npn": "bjt",
        "pnp": "bjt",
        "bjt": "bjt",
        "ldo": "ldo_reg",
        "opamp": "opamp",
        "diode": "diode",
        "tvs": "zener_tvs",
        "zener": "zener_tvs",
    }.get(family, "")


def _source(path, row):
    archive = row.get("source_archive")
    source_kind = row.get("source_kind")
    if not source_kind:
        source_kind = (
            "official_oem"
            if row.get("source_tier") in {"oem_direct", "oem_archive"}
            else "unofficial_community"
        )
    return SourceProvenance(
        source_name=row.get("source_origin") or row.get("source_url") or archive or path.name,
        source_path=row["relpath"],
        sha256=row.get("closure_sha256")
        or row.get("sha256")
        or hashlib.sha256(path.read_bytes()).hexdigest(),
        source_kind=source_kind,
        rights_tag=row.get("rights_tag")
        or row.get("license_class")
        or ("oem_public_unspecified" if source_kind == "official_oem" else "community_unverified_license"),
        license_notes=" ".join(
            filter(
                None,
                (
                    row.get("source_tier"),
                    row.get("match_confidence"),
                    row.get("license_notes"),
                    row.get("notes"),
                ),
            )
        ),
    )


_PACKAGE = re.compile(
    r"_(?:(SOT|SOD|SOIC|SOP|SSOP|MSOP|TSSOP|TO|DO|DIP|LL|PDFN)_?(\d+[A-Z]*)"
    r"|(SM[ABC]|MBS|0603))(?:_|$)",
    re.I,
)


def _spice_identity(row):
    """Recover ordering codes from legacy IDs when the order manifest is unavailable."""
    part_id = row.get("part_id") or ""
    prefix = re.match(r"lib(?:v\d+|rev)_(?:diode|transistor|mosfet|ic_active)_", part_id, re.I)
    # Skip the first token so an ordering code like LL4148 cannot become a package.
    start = prefix.end() if prefix else 0
    package = _PACKAGE.search(part_id, start)
    if not package:
        return None, None
    label = package[3] or f"{package[1]}-{package[2]}"
    if package[1] and package[1].upper() == "SOT":
        if suffix := re.match(r"(\d+)(?:_|$)", part_id[package.end() :]):
            label += "-" + suffix[1]
    if not prefix:
        return None, label.upper()
    code = part_id[start : package.start()].upper()
    symbol = row.get("entry_symbol") or ""
    # Preserve punctuation (e.g. a decimal point) when the symbol agrees.
    mpn = symbol.upper() if re.sub(r"\W", "_", symbol.upper()) == code else code.replace("_", "-")
    return mpn, label.upper()


def _identity(kind, path, row):
    order, label = _spice_identity(row) if kind == "spice" else (None, None)
    mpn = row.get("mpn") or order or row.get("entry_symbol") or path.stem
    package = row.get("package_name") or row.get("package") or label or "unknown"
    return row.get("manufacturer") or "unknown", mpn, package


# Exact spellings only. In particular, punctuation in unknown names and
# package suffixes carries information and must not be stripped heuristically.
_MANUFACTURER_ALIASES = {
    spelling.casefold(): canonical
    for canonical, spellings in {
        "aos": ("AOS", "Alpha & Omega Semiconductor (AOS)", "Alpha & Omega Semiconductor"),
        "bourns": ("Bourns", "Bourns Inc."),
        "murata": ("Murata", "Murata Manufacturing Co., Ltd."),
        "yangjie": (
            "Yangjie",
            "YANGJIE(Yangjie)",
            "Yangzhou Yangjie Electronic Technology Co., Ltd. (Yangjie)",
        ),
        "huashuo": ("HUASHUO", "HUASHUO Semiconductor"),
        "formosa_ms": ("FMS", "Formosa MS"),
        "smc": ("SMC", "SMC Diode Solutions"),
        "gcore": (
            "Gcore",
            "Yangzhou Gcore Semiconductor Co., Ltd.",
            "Yangzhou Gcore Semiconductor Co., Ltd. (扬州国芯半导体有限公司)",
        ),
        "hgsemi": ("HGSEMI", "HGSEMI (HuaGuan Semiconductor)"),
        "umw": ("UMW", "UTD Semiconductor Co., Limited (UMW)"),
        "r_and_o": ("R+O", "Zhuhai Hongjiangcheng Technology Co., Ltd. (R+O; 宏嘉诚科技)"),
        "texas_instruments": ("TI", "Texas Instruments", "TI(Texas Instruments)"),
        "stmicroelectronics": ("ST", "STMicroelectronics"),
        "onsemi": ("ON", "onsemi", "ON Semiconductor"),
        "diodes_inc": ("Diodes", "Diodes Incorporated"),
        "vishay": ("Vishay", "Vishay Semiconductors", "Vishay Siliconix"),
        "nexperia": ("Nexperia",),
        "infineon": ("Infineon", "Infineon Technologies"),
        "espressif": ("Espressif", "Espressif Systems"),
    }.items()
    for spelling in spellings
}
_PACKAGE_ALIASES = {
    spelling.casefold(): canonical
    for canonical, spellings in {
        "to252": ("TO-252", "TO-252 (DPAK)", "DPAK (TO-252)", "DPAK"),
        "to220": ("TO-220",),
        "soic14": ("SOIC-14", "SOIC-14_L8.7-W3.9-P1.27-LS6.0-BL"),
        "dip14": ("DIP-14", "DIP-14_L19.4-W6.4-P2.54-LS7.6-BL"),
        "soic8": ("SOP8 (D suffix)", "SOP-8", "SOP8", "SOIC-8", "SOIC 8"),
        "dip8": ("DIP-8", "DIP 8"),
        "sot23": ("SOT-23", "SOT 23"),
        "sot23-5": ("SOT-23-5", "SOT23-5"),
        "sot89": ("SOT-89",),
        "do35": ("DO-35 (DO-204AH)", "DO-35"),
        "do41": ("DO-41",),
        "sod123": ("SOD-123",),
        "dlw21sn_2012": ("DLW21SN (2.0 × 1.2 mm chip case)", "FILTER-SMD_4P-L2.0-W1.2-BL_DLW21H"),
    }.items()
    for spelling in spellings
}


def _canonical_manufacturer(maker):
    name = maker.strip().casefold()
    return _MANUFACTURER_ALIASES.get(name, name)


def _canonical_package(pkg):
    name = pkg.strip().casefold()
    return _PACKAGE_ALIASES.get(name, name)


# The visually audited package record names both the order and its family.
_ORDER_ALIASES = {
    ("murata", "dlw21sn900sq2l / dlw21sn series", "dlw21sn_2012"): "dlw21sn900sq2l",
    ("hgsemi", "lm324/lm224", "dip14"): "lm324n",
    ("onsemi", "lm324", "soic14"): "lm324dr2g",
    ("texas_instruments", "opa320-q1, opa2320-q1", "vssop-8"): "opa2320aqdgkrq1",
    ("texas_instruments", "opa376, opa2376, opa4376", "sot23-5"): "opa376aidbv",
    ("umw", "opa2333/opa333", "sop-8 (opa2333)"): "opa2333aidr(umw)",
    ("stmicroelectronics", "tl072, tl072a, tl072b", "soic8"): "tl072cdt",
    ("stmicroelectronics", "tip41c / tip42c", "to220"): "tip42c",
    ("vishay general semiconductor", "ss22, ss23, ss24, ss25, ss26", "smb (do-214aa)"): "ss26-e3/52t",
}


def _key(maker, mpn, package):
    identity = _canonical_manufacturer(maker), mpn.strip().casefold(), _canonical_package(package)
    if any(s in {"", "generic", "unknown"} for s in identity):
        return None
    maker, order, pkg = identity
    return maker, _ORDER_ALIASES.get(identity, order), pkg


def _dirty(mpn, part_id, category):
    return bool(
        re.match(
            r"(?i)^(?:SOT[-_ ]?\d+(?:[-_]\d+)?[A-Z]*$|L\d+(?:\.\d+)?-W\d|libv\d+_.*unknown_|unknown$)", mpn
        )
        or re.match(r"(?i)^libv\d+_.*unknown_", part_id)
        or (
            category == "ic_active"
            and re.fullmatch(r"(?i)\d+(?:\.\d+)?\s*[pnuµ\u03bcmk]?(?:f|h|ohms?|Ω)", mpn)
        )
    )


def _bundle(kind, field, path, row):
    source = _source(path, row)
    part_id = row.get("part_id") or f"{kind}_{path.stem}"
    maker, mpn, package = _identity(kind, path, row)
    category = row.get("category") or kind
    aliases = {f"{kind}_{path.stem}", path.name, row["relpath"], *row.get("aliases", [])}
    aliases.update(row[k] for k in ("lcsc_id", "lcsc_code", "legacy_id") if row.get(k))
    pin_map = row.get("package_pin_map") or row.get("pinout") or []
    engineering_notes = []
    notes = []
    if "_ordering_source" in row:
        notes.append("Ordering identity from " + row["_ordering_source"])
    if "_metadata" in row:
        notes.append("Explicit metadata " + json.dumps(row["_metadata"], sort_keys=True))
    groups = {}
    if kind == "spice":
        # A lead-count suffix constrains coverage but never supplies a pin function.
        count = re.fullmatch(r"(?i)(?:[A-Z]{0,3}(?:SOP|QFN|QFP|DIP)|SOIC|SOT-?\d+-)[ -]?(\d{1,3})", package)
        package_count = int(count[1]) if count else None
        declared = row.get("expected_pin_count") or row.get("pin_count")
        if declared and package_count and declared != package_count:
            notes.append("Conflicting lead counts in package label and metadata")
            pin_map = []
        rails = row.get("supply_rails_v")
        bench = (row.get("bench_kind") or "").lower().split("_")
        spec = qualify_spice(
            path,
            source,
            category=_spice_category(row),
            entry_symbol=row.get("entry_symbol"),
            expected_voltage_v=row.get("expected_voltage_v"),
            supply_rails_v=rails,
            mosfet_channel=row.get("mosfet_channel"),
            breakdown_sweep_v=row.get("breakdown_sweep_v"),
            vin_v=row.get("vin_v"),
            require_explicit_rails=True,
            package_pin_map=pin_map,
            pin_count=declared or package_count,
            terminal_roles=row.get("terminal_roles"),
            **{k: row[k] for k in _BIAS_FIELDS if k in row},
            bidirectional="bidir" in bench if row.get("bidirectional") is None else row["bidirectional"],
        )
        category = spec.behavioral_fixture
        if not spec.pin_binding_verified:
            notes.append(
                f"pin_binding_unverified: {spec.subckt_name} requires unambiguous terminal roles and complete non-NC package coverage"
            )
        if category == "cm_choke" and not (row.get("expected_z_cm_ohm") and row.get("max_r_dc_ohm")):
            notes.append("Missing choke limits: expected_z_cm_ohm and max_r_dc_ohm required")
        if not row.get("mpn") and not _spice_identity(row)[0]:
            notes.append("Search key from model symbol or filename. Ordering MPN unavailable.")
        defaults = {
            "diode": ("if_test_a", "vf_max_v"),
            "mosfet": ("vgs_test_v", "rds_on_max_ohm"),
            "bjt": ("beta_max",),
            "ldo_reg": ("load_current_a",),
            "cm_choke": ("test_freq_hz",),
        }
        if missing := sorted(set(defaults.get(category, ())) - row.keys()):
            notes.append("Generic behavioral screening defaults for " + ", ".join(missing))
        if category == "opamp" and rails is None:
            notes.append("Missing supply_rails_v")
        if category in {"ldo_reg", "shunt_ref"} and row.get("expected_voltage_v") is None:
            notes.append("Missing expected_voltage_v")
        if category == "ldo_reg" and row.get("vin_v") is None:
            notes.append("Missing vin_v")
        if spec.ngspice_version not in ("ngspice-44.2", "not executed"):
            notes.append("Qualification requires ngspice-44.2")
        if category == "unknown":
            notes.append("No identified device category")
        specs = [spec]
    elif kind == "ibis":
        specs = qualify_ibis(
            path,
            source,
            mpn=row.get("mpn"),
            package_name=package,
            ibis_component_name=row.get("ibis_component_name"),
        )
        for e in specs:
            pins = groups.setdefault(f"{e.component_name}/{e.model_name}", [])
            if e.pin_name not in pins:
                pins.append(e.pin_name)
        notes.append("Typical corner, all mapped signal pins and selector choices")
    elif kind == "touchstone":
        specs = [
            qualify_touchstone(
                path,
                source,
                **{
                    k: row[k]
                    for k in ("measurement_topology", "dc_bias_v", "temp_c", "dielectric_class")
                    if k in row
                },
            )
        ]
    else:
        sheet = extract_datasheet(
            path,
            source,
            visual_metadata_sha256=row.get("_visual_sha256"),
            package_name=row["package_name"] if row.get("package_name") is not None else row.get("package"),
            pin_count=row.get("pin_count"),
            target_package=row.get("target_package"),
            expected_pin_count=row.get("expected_pin_count"),
            thermal_ratings={
                k: row[k] for k in ("r_theta_jc_bot_k_per_w", "r_theta_jb_k_per_w", "tj_max_k") if k in row
            },
        )
        if not sheet.mpn and not row.get("mpn"):
            notes.append("Filename stem used as search key. Ordering MPN unavailable.")
        overrides = row.get("_metadata", {})
        mpn = overrides.get("mpn") or sheet.mpn or mpn
        maker = overrides.get("manufacturer") or sheet.manufacturer or maker
        # Carry a document-wide read failure through package splitting, independently
        # of a failure or hold confined to a single package.
        specs = [
            spec.model_copy(update={"verdict": Verdict.FAILED}) if sheet.read_failed else spec
            for spec in sheet.specs
        ]
        package = ", ".join(sorted(sheet.packages)) or row.get("target_package") or package
        engineering_notes = [
            note for spec in specs if spec.verdict == Verdict.VERIFIED for note in spec.engineering_notes
        ]
        if len(specs) == 1 and specs[0].verdict == Verdict.VERIFIED and specs[0].pinout:
            if pin_map:
                _check_maps([specs[0].pinout, [PackagePinSpec.model_validate(p) for p in pin_map]])
            pin_map = specs[0].pinout
        notes.extend(sheet.hazards)
        notes.append(
            json.dumps(
                dict(
                    reader="visual_metadata.json"
                    if sheet.visual_metadata_sha256
                    else "manual_verified"
                    if row.get("tj_max_k") or any(k.startswith("r_theta") for k in row)
                    else "visual_metadata_missing",
                    visual_metadata_sha256=sheet.visual_metadata_sha256,
                    scores=sheet.scores,
                    package_dimensions_nm=sheet.package_dimensions_nm,
                    pages_routed=sheet.pages_routed,
                    source=source.model_dump(),
                ),
                sort_keys=True,
            )
        )
    verdicts = {sheet.verdict} if kind == "datasheet" else {s.verdict for s in specs}
    if Verdict.FAILED in verdicts:
        verdict = Verdict.FAILED
    elif verdicts == {Verdict.VERIFIED}:
        verdict = Verdict.VERIFIED
    else:
        verdict = Verdict.INCONCLUSIVE
    if _dirty(mpn, part_id, row.get("category") or category):
        notes.append(f"quarantine: non-MPN identity {mpn!r} ({part_id})")
        if verdict != Verdict.FAILED:
            verdict = Verdict.INCONCLUSIVE
    tier = ProvenanceTier.EXPLICIT_HOLD
    if verdict == Verdict.VERIFIED:
        if kind == "datasheet":
            tier = ProvenanceTier.DATASHEET_EXTRACTED
        elif source.source_kind == "official_oem":
            tier = ProvenanceTier.VENDOR_VERIFIED
        else:
            tier = ProvenanceTier.BOUNDED_FAMILY_PRIOR
    return PartBundle(
        part_id=part_id,
        mpn=mpn,
        manufacturer=maker,
        category=category,
        package_name=package,
        provenance_tier=tier,
        overall_verdict=verdict,
        notes=notes,
        aliases=sorted(aliases - {part_id}),
        package_pin_map=pin_map,
        engineering_notes=list(dict.fromkeys(engineering_notes)),
        logical_pin_groups=groups,
        **{field: specs},
    )


def _match_companions(inputs):
    """Use an indexed OEM network's ordering metadata for its unindexed sibling netlist.

    Require agreement of directory, filename token and declared subcircuit.
    Never copy source provenance, measurements or historical verdicts.
    """
    networks = {}
    for kind, _, path, row in inputs:
        if kind == "touchstone" and row.get("mpn") and row.get("manufacturer"):
            networks.setdefault((path.parent, path.stem.casefold()), []).append(row)
    for kind, _, path, row in inputs:
        if kind != "spice" or row.get("mpn") or row.get("part_id"):
            continue
        symbols = re.findall(r"(?im)^\s*\.subckt\s+(\S+)", path.read_text("latin1"))
        if not symbols:
            continue
        token = symbols[0].casefold().removesuffix("_spice")
        matches = networks.get((path.parent, token), [])
        if len(matches) != 1 or not re.fullmatch(re.escape(token) + r"(?:_.*)?", path.stem.casefold()):
            continue
        match = matches[0]
        if row.get("manufacturer") and _canonical_manufacturer(
            row["manufacturer"]
        ) != _canonical_manufacturer(match["manufacturer"]):
            continue
        for k in ("mpn", "manufacturer", "package", "package_name", "category", *_BIAS_FIELDS):
            if match.get(k) is not None:
                row.setdefault(k, match[k])
        row.setdefault("entry_symbol", symbols[0])
        legacy = "_".join(str(match.get(k, "")).lower() for k in ("manufacturer", "category", "mpn"))
        row["aliases"] = [*row.get("aliases", []), legacy + "_spice"]


def _group_key(bundle, metadata=None):
    if metadata and metadata.get("preserve_as_negative_control"):
        return "negative_control", bundle.part_id.casefold()
    return _key(bundle.manufacturer, bundle.mpn, bundle.package_name) or ("source", bundle.part_id.casefold())


def _canonical_id(key):
    slug = re.sub(r"[^\w.+-]+", "_", "_".join(key))[:96]
    return slug + "_" + hashlib.sha256(json.dumps(key).encode()).hexdigest()[:12]


def _attach_sheets(groups, sheets):
    """Isolate package ratings. Never apply another variant's pin map to an order."""
    # An ordering suffix alone is insufficient. Require corroboration from the selected IBIS component.
    components = {}
    for key, peers in groups.items():
        if len(key) == 2:
            continue
        for peer in peers:
            if peer.ibis_endpoints and peer.overall_verdict != Verdict.FAILED:
                code = peer.ibis_endpoints[0].component_name.replace("_", "").casefold()
                if peer.mpn.casefold() in (code, code + "r", code + "t"):
                    components.setdefault((_canonical_manufacturer(peer.manufacturer), code), set()).add(key)
    for b in sheets:
        if not b.datasheets:
            groups.setdefault(_group_key(b), []).append(b)
            continue
        split = len(b.datasheets) > 1
        quarantined = any(n.startswith("quarantine:") for n in b.notes)
        for spec in b.datasheets:
            package = spec.package_name
            key = _key(b.manufacturer, b.mpn, package)
            peers = components.get(
                (_canonical_manufacturer(b.manufacturer), (b.mpn + package).casefold()), set()
            )
            matched = key is not None and len(peers) == 1 and spec.verdict == Verdict.VERIFIED
            if not split and not matched:
                groups.setdefault(_group_key(b), []).append(b)
                continue

            aliases = {b.mpn, b.part_id, *b.aliases}
            if split:
                aliases = {f"{alias}:{package}" for alias in aliases}
            verdict = spec.verdict
            if quarantined and verdict != Verdict.FAILED:
                verdict = Verdict.INCONCLUSIVE
            if matched:
                key = next(iter(peers))
                order = next(peer for peer in groups[key] if peer.ibis_endpoints)
            variant = b.model_copy(
                update=dict(
                    part_id=_canonical_id(key or (b.part_id, package)) if split else b.part_id,
                    manufacturer=order.manufacturer if matched else b.manufacturer,
                    mpn=order.mpn if matched else b.mpn,
                    package_name=order.package_name if matched else package,
                    aliases=sorted(aliases),
                    datasheets=[spec],
                    overall_verdict=verdict,
                    provenance_tier=ProvenanceTier.DATASHEET_EXTRACTED
                    if verdict == Verdict.VERIFIED
                    else ProvenanceTier.EXPLICIT_HOLD,
                    package_pin_map=spec.pinout if spec.verdict == Verdict.VERIFIED else [],
                    engineering_notes=spec.engineering_notes if spec.verdict == Verdict.VERIFIED else [],
                )
            )
            if matched:
                groups[key].append(variant)
            else:
                groups.setdefault(_group_key(variant), []).append(variant)


def _check_maps(maps):
    def signature(pins):
        return frozenset((p.pin_number, p.pin_name, p.role, p.unit_index) for p in pins)

    if maps and any(signature(m) != signature(maps[0]) for m in maps):
        raise ValueError("Conflicting package pin maps for the same part")


def _package_evidence(peers, rows):
    """Collect physical evidence before qualifying any model of this order."""
    peers = [b for b in peers if b.overall_verdict != Verdict.FAILED]
    maps = [b.package_pin_map for b in peers if b.package_pin_map]
    for row in rows:
        explicit = row.get("package_pin_map") or row.get("pinout")
        if explicit:
            maps.append([PackagePinSpec.model_validate(p) for p in explicit])
    _check_maps(maps)
    counts = {row[k] for row in rows for k in ("pin_count", "expected_pin_count") if row.get(k)}
    resistances = set()
    for b in peers:
        for spec in b.datasheets:
            if spec.verdict != Verdict.VERIFIED:
                continue
            if spec.pin_count:
                counts.add(spec.pin_count)
            if spec.rds_on_ohm:
                resistances.add(spec.rds_on_ohm)
    if len(counts) > 1:
        raise ValueError("Conflicting package pin counts for the same part")
    for row in rows:
        if counts:
            row["expected_pin_count"] = next(iter(counts))
        if len(resistances) == 1:
            # This is a screening margin on typical Rds(on), never a published maximum.
            row.setdefault("rds_on_max_ohm", 2.0 * next(iter(resistances)))
        if maps:
            row["package_pin_map"] = maps[0]


def _quarantine_entry(b, empty_sources):
    # One record per source artifact, even for an IBIS file with many endpoints.
    if b.touchstones:
        spec = b.touchstones[0]
        modality, source = "touchstone", spec.touchstone_provenance
        reason = "Non-passive network" if not spec.kurokawa_passive else "Network verification failed"
    elif b.spice_models:
        spec = b.spice_models[0]
        modality, source = "spice", spec.model_provenance
        reason = f"{spec.behavioral_fixture} qualification {spec.qualification_status}"
    elif b.ibis_endpoints:
        modality, source = "ibis", b.ibis_endpoints[0].ibis_provenance
        reason = "IBIS endpoint verification failed"
    else:
        modality = "datasheet"
        source = b.datasheets[0].pdf_provenance if b.datasheets else empty_sources[b.part_id]
        reason = next((n for n in b.notes if "mismatch" in n), "Datasheet verification failed")
    return dict(
        part_id=b.part_id,
        mpn=b.mpn,
        modality=modality,
        source_path=source.source_path,
        sha256=source.sha256,
        reason=reason,
    )


def _merge(key, peers, quarantine, empty_sources):
    if len(peers) > 1 and len(key) == 2:
        raise InfraViolation(InfraViolationCode.IV_ACCOUNTING, f"Duplicate unresolved part_id {key[1]}")
    # Prefer model ordering labels for display, independent of traversal order.
    peers = sorted(peers, key=lambda b: (not b.spice_models, not b.ibis_endpoints, b.part_id))
    single = len(peers) == 1
    active = [b for b in peers if b.overall_verdict != Verdict.FAILED]
    if active and len(active) != len(peers):
        quarantine.extend(
            _quarantine_entry(b, empty_sources) for b in peers if b.overall_verdict == Verdict.FAILED
        )
        peers = active
    for field in ("spice_models", "touchstones"):
        models = [spec for b in peers for spec in getattr(b, field)]
        if len(models) > 1:
            raise ValueError(f"Ambiguous runtime {field} for {key}: {[b.part_id for b in peers]}")
    if single:
        return peers[0]
    canonical = _canonical_id(key)
    aliases = {alias for b in peers for alias in [b.part_id, b.mpn, *b.aliases]} - {canonical, peers[0].mpn}
    rank = {Verdict.FAILED: 0, Verdict.INCONCLUSIVE: 1, Verdict.VERIFIED: 2}
    verdict = min((b.overall_verdict for b in peers), key=rank.get)
    tier = ProvenanceTier.EXPLICIT_HOLD
    if verdict == Verdict.VERIFIED:
        tiers = {b.provenance_tier for b in peers}
        tier = next(
            t
            for t in (
                ProvenanceTier.BOUNDED_FAMILY_PRIOR,
                ProvenanceTier.VENDOR_VERIFIED,
                ProvenanceTier.DATASHEET_EXTRACTED,
            )
            if t in tiers
        )
    groups = {}
    for peer in peers:
        for label, pins in peer.logical_pin_groups.items():
            groups[label] = list(dict.fromkeys(groups.get(label, []) + pins))
    evidence = {}
    _package_evidence(peers, [evidence])
    return PartBundle(
        part_id=canonical,
        manufacturer=peers[0].manufacturer,
        mpn=peers[0].mpn,
        package_name=peers[0].package_name,
        category=next(
            (b.category for b in peers if b.category not in {"datasheet", "ibis", "touchstone", "unknown"}),
            peers[0].category,
        ),
        aliases=sorted(aliases),
        overall_verdict=verdict,
        provenance_tier=tier,
        logical_pin_groups=groups,
        package_pin_map=evidence.get("package_pin_map", []),
        engineering_notes=list(dict.fromkeys(n for b in peers for n in b.engineering_notes)),
        notes=[n for b in peers for n in b.notes],
        **{field: [s for b in peers for s in getattr(b, field)] for _, field, _ in _GROUPS},
    )


def _unified(inputs, quarantine, metadata_rows=()):
    empty_sources = {}
    inputs = sorted(inputs, key=lambda item: item[3]["relpath"])
    _match_companions(inputs)
    groups, sheets, pending = {}, [], []
    for item in inputs:
        if item[0] == "spice":
            pending.append(item)
            continue
        b = _bundle(*item)
        if item[3].get("preserve_as_negative_control"):
            groups.setdefault(_group_key(b, item[3]), []).append(b)
        elif item[0] == "datasheet":
            if not b.datasheets and b.overall_verdict == Verdict.FAILED:
                empty_sources[b.part_id] = _source(item[2], item[3])
            sheets.append(b)
        else:
            groups.setdefault(_group_key(b), []).append(b)
    _attach_sheets(groups, sheets)
    verified_pdfs = {
        (spec.pdf_provenance.source_path, spec.pdf_provenance.sha256)
        for sheet in sheets
        for spec in sheet.datasheets
        if spec.verdict == Verdict.VERIFIED
    }
    for row in metadata_rows:
        for citation in row.get("pinout_evidence", []):
            source = citation["source_path"]
            if source.endswith(".pdf") and (source, citation["sha256"]) not in verified_pdfs:
                raise ValueError(f"Unverified pinout evidence: {source}")
    by_order = {}
    for kind, _, path, row in pending:
        if row.get("preserve_as_negative_control"):
            if row.get("terminal_roles"):
                raise ValueError("Protected negative controls cannot override terminal_roles")
            continue
        key = _key(*_identity(kind, path, row)) or ("file", row["relpath"])
        by_order.setdefault(key, []).append(row)
    for key, rows in by_order.items():
        _package_evidence(groups.get(key, []), rows)
    for kind, field, path, row in pending:
        b = _bundle(kind, field, path, row)
        groups.setdefault(_group_key(b, row), []).append(b)
    for key, peers in groups.items():
        yield _merge(key, peers, quarantine, empty_sources)


def _write(path, model):
    data = model.model_dump(mode="json") if isinstance(model, BaseModel) else model
    raw = (json.dumps(data, sort_keys=True, indent=2, allow_nan=False) + "\n").encode()
    tmp = NamedTemporaryFile(dir=path.parent, delete=False)
    try:
        with tmp:
            tmp.write(raw)
        os.chmod(tmp.name, 0o644)
        Path(tmp.name).replace(path)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
    return hashlib.sha256(raw).hexdigest()


def _prune_stale(folder: Path, entries: list[PartCatalogEntry]) -> None:
    # APFS can preserve an older spelling of a case-insensitive filename.
    current = {Path(e.bundle_relpath).name.casefold() for e in entries}
    for path in folder.glob("*.json"):
        if path.name.casefold() not in current and (path.is_file() or path.is_symlink()):
            path.unlink()


def build_verified_parts_library(
    pcb_data_dir: str | Path, *, out_dir: str | Path | None = None, parts_metadata: dict | None = None
) -> PartCatalogManifest:
    root = Path(pcb_data_dir) / "raw_models"
    out = Path(out_dir) if out_dir is not None else root.parent / "parts_library"
    if out.resolve().is_relative_to(root.resolve()):
        raise ValueError("Raw model directory is read-only")
    if not root.is_dir():
        raise InfraViolation(InfraViolationCode.IV_OUTAGE, str(root))
    bundles = {}
    metadata = load_parts_metadata(pcb_data_dir, parts_metadata)
    # Ordering symbols can corroborate the numbering of unnumbered banded parts.
    # Check their exact archive bytes too, independently of the model manifest.
    for override in metadata.values():
        for citation in override.get("pinout_evidence", []):
            source = citation["source_path"]
            if source.startswith("boards/"):
                archive = (root.parent / source).resolve()
                if not archive.is_relative_to((root.parent / "boards").resolve()) or (
                    hashlib.sha256(archive.read_bytes()).hexdigest() != citation["sha256"]
                ):
                    raise ValueError(f"Unverified ordering symbol: {source}")
    used = set()
    inputs = []
    for kind, field, path, row in _inputs(root):
        part_id = row.get("part_id") or f"{kind}_{path.stem}"
        keys = {part_id, row["relpath"], path.relative_to(root).as_posix()} & metadata.keys()
        if len(keys) > 1 or keys & used:
            raise ValueError(f"Ambiguous metadata for {part_id}")
        if keys:
            used.update(keys)
            overrides = metadata[next(iter(keys))]
            row = {**row, **overrides, "_metadata": overrides}
        if not re.fullmatch(r"[\w.+-]+", part_id):
            raise InfraViolation(InfraViolationCode.IV_ACCOUNTING, f"Invalid part_id {part_id}")
        inputs.append((kind, field, path, row))
    quarantine = []
    for b in _unified(inputs, quarantine, metadata.values()):
        if not re.fullmatch(r"[\w.+-]+", b.part_id) or b.part_id.casefold() in bundles:
            raise InfraViolation(
                InfraViolationCode.IV_ACCOUNTING, f"Invalid or duplicate part_id {b.part_id}"
            )
        bundles[b.part_id.casefold()] = b
    if unused := metadata.keys() - used:
        raise ValueError(f"Unknown metadata keys: {sorted(unused)}")
    if not bundles:
        raise InfraViolation(InfraViolationCode.IV_ACCOUNTING, "No recognized raw models")
    folder = out / "bundles"
    if folder.is_symlink():
        raise ValueError("Refusing symlinked bundle directory")
    folder.mkdir(parents=True, exist_ok=True)
    entries = []
    for b in sorted(bundles.values(), key=lambda b: b.part_id):
        path = folder / (b.part_id + ".json")
        sha = _write(path, b)
        entries.append(
            PartCatalogEntry(
                **b.model_dump(include=PartCatalogEntry.model_fields.keys() & PartBundle.model_fields.keys()),
                has_datasheet=any(s.verdict == Verdict.VERIFIED for s in b.datasheets),
                has_behavioral_spice=any(
                    s.verdict == Verdict.VERIFIED and s.qualification_status == "pass_behavioral"
                    for s in b.spice_models
                ),
                has_verified_ibis=any(e.verdict == Verdict.VERIFIED for e in b.ibis_endpoints),
                has_verified_touchstone=any(s.verdict == Verdict.VERIFIED for s in b.touchstones),
                bundle_relpath=path.relative_to(out).as_posix(),
                bundle_sha256=sha,
            )
        )
    counts = Counter(e.overall_verdict for e in entries)
    manifest = PartCatalogManifest(
        entries=entries,
        total_parts=len(entries),
        verified_parts=counts[Verdict.VERIFIED],
        failed_parts=counts[Verdict.FAILED],
        inconclusive_parts=counts[Verdict.INCONCLUSIVE],
    )
    _write(out / "quarantine_manifest.json", dict(schema_version="part_quarantine.v1", entries=quarantine))
    _write(out / "catalog_manifest.json", manifest)
    # Publish the replacement manifest before pruning obsolete generated files.
    _prune_stale(folder, entries)
    return manifest


_PROVENANCE_FIELDS = {
    "datasheet": "pdf_provenance",
    "spice": "model_provenance",
    "ibis": "ibis_provenance",
    "touchstone": "touchstone_provenance",
}


def _digest_entries(catalog_dir: Path) -> list[dict]:
    """One row per source, modality, original bundle and verdict, not per IBIS pin."""
    rows = set()

    def record(digest, modality, owner, verdict):
        if modality not in _PROVENANCE_FIELDS or not re.fullmatch("[0-9a-f]{64}", digest):
            raise ValueError(f"Invalid {modality} source digest for {owner}: {digest}")
        rows.add((digest, modality, owner, verdict))

    for entry in load_catalog(catalog_dir).entries:
        bundle = _read_bundle(catalog_dir, entry)
        pdfs = {s.pdf_provenance.sha256 for s in bundle.datasheets}
        for modality, field, _ in _GROUPS:
            for spec in getattr(bundle, field):
                source = getattr(spec, _PROVENANCE_FIELDS[modality])
                record(source.sha256, modality, bundle.part_id, spec.verdict)
        # M3 unreadable PDFs and non-datasheet guides have no DatasheetSpec.
        # Their content-bound source survives in the visual reader's JSON note.
        for note in bundle.notes:
            if not note.startswith("{") or '"visual_metadata_sha256"' not in note:
                continue
            source = SourceProvenance.model_validate(json.loads(note)["source"])
            if source.sha256 not in pdfs:
                # A reader note alone can never prove that a verified spec survived.
                verdict = bundle.overall_verdict
                if verdict == Verdict.VERIFIED:
                    verdict = Verdict.INCONCLUSIVE
                record(source.sha256, "datasheet", bundle.part_id, verdict)
    quarantine = catalog_dir / "quarantine_manifest.json"
    if quarantine.exists():
        for item in json.loads(quarantine.read_bytes(), object_pairs_hook=unique_keys)["entries"]:
            record(item["sha256"], item["modality"], item["part_id"], Verdict.FAILED)
    return [
        dict(source_sha256=digest, modality=modality, original_part_id=owner, verdict=verdict.value)
        for digest, modality, owner, verdict in sorted(rows)
    ]


def snapshot_baseline_digest_ledger(catalog_dir: str | Path, out_path: str | Path) -> dict:
    """Freeze source evidence independently of future canonical bundle names."""
    entries = _digest_entries(Path(catalog_dir))
    if not entries:
        raise ValueError("Cannot snapshot an empty source ledger")
    ledger = dict(schema_version="m3_baseline_digest_ledger.v1", entries=entries)
    _write(Path(out_path), ledger)
    return ledger


def verify_baseline_conservation(baseline_path: str | Path, catalog_dir: str | Path) -> list[str]:
    """Allow renames, merges and promotions, but never demote verified evidence."""
    errors = []
    try:
        ledger = json.loads(Path(baseline_path).read_bytes(), object_pairs_hook=unique_keys)
        if ledger["schema_version"] != "m3_baseline_digest_ledger.v1" or not ledger["entries"]:
            return ["Invalid or empty M3 baseline digest ledger"]
        current = {}
        for row in _digest_entries(Path(catalog_dir)):
            key = row["source_sha256"], row["modality"]
            current.setdefault(key, set()).add(row["verdict"])
        for row in ledger["entries"]:
            key = row["source_sha256"], row["modality"]
            label = f"{row['original_part_id']} {key[1]} {key[0]}"
            verdict = Verdict(row["verdict"])
            if key not in current:
                errors.append(f"Missing baseline source: {label}")
            elif verdict == Verdict.VERIFIED and verdict not in current[key]:
                errors.append(f"Lost VERIFIED source: {label}, now {sorted(current[key])}")
    except (OSError, ValueError, KeyError, TypeError, InfraViolation) as exc:
        errors.append(f"Cannot verify baseline conservation: {exc}")
    return errors
