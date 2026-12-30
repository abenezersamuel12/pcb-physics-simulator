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
from schemas.part_bundle import PartBundle, PartCatalogEntry, PartCatalogManifest, SourceProvenance
from .datasheet_b2 import extract_datasheet
from .ibis_qualifier import qualify_ibis
from .parts_query import unique_keys
from .spice_qualifier import qualify_spice
from .touchstone_qualifier import qualify_touchstone

_GROUPS = (
    ("spice", "spice_models", {".lib", ".cir", ".mod"}),
    ("ibis", "ibis_endpoints", {".ibs"}),
    ("touchstone", "touchstones", {".s1p", ".s2p", ".s3p", ".s4p"}),
    ("datasheet", "datasheets", {".pdf"}),
)


class _PartMetadata(BaseModel):
    """Only fixture inputs may be overridden. Provenance and results stay immutable."""

    model_config = ConfigDict(
        extra="forbid", strict=True, allow_inf_nan=False, str_strip_whitespace=True, str_min_length=1
    )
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

    @model_validator(mode="after")
    def validate_specs(self):
        if any(getattr(self, key) is None for key in self.model_fields_set):
            raise ValueError("Omit unspecified metadata instead of null")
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
        k: _PartMetadata.model_validate(v).model_dump(exclude_none=True) for k, v in parts_metadata.items()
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
            identity = {k: part[k] for k in ("mpn", "manufacturer", "package") if part.get(k)}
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


# The OEM netlist is distributed alongside the separately qualified S-parameters.
_SPICE_FIXTURES = {
    "DLW21SN900SQ2_murata_official.mod": dict(
        part_id="murata_cm_choke_dlw21sn900sq2l_spice",
        mpn="DLW21SN900SQ2L",
        manufacturer="Murata",
        package_name="FILTER-SMD_4P-L2.0-W1.2-BL_DLW21H",
        category="cm_choke",
        entry_symbol="DLW21SN900SQ2_spice",
    )
}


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
        row = {**_SPICE_FIXTURES.get(name, {}), **rows.get(name, {})}
        if kind == "datasheet":
            sidecar = path.with_name("visual_metadata.json").relative_to(root.parent).as_posix()
            row["_visual_sha256"] = sources.get(sidecar, {}).get("sha256")
        relpath = path.relative_to(root.parent).as_posix()
        if item := sources.get(relpath):
            for key in ("closure_sha256", "sha256"):
                if row.get(key) and row[key] != item["sha256"]:
                    raise InfraViolation(
                        InfraViolationCode.IV_REPLAY_DRIFT,
                        f"Source index disagrees with manifest: {relpath}",
                    )
            for key in ("mpn", "manufacturer", "package", "package_name", "part_id"):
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


def _bundle(kind, field, path, row):
    source = _source(path, row)
    part_id = row.get("part_id") or f"{kind}_{path.stem}"
    order, label = _spice_identity(row) if kind == "spice" else (None, None)
    mpn = row.get("mpn") or order or row.get("entry_symbol") or path.stem
    package = row.get("package_name") or row.get("package") or label or "unknown"
    category = row.get("category") or kind
    maker = row.get("manufacturer") or "unknown"
    notes = []
    if "_ordering_source" in row:
        notes.append("Ordering identity from " + row["_ordering_source"])
    if "_metadata" in row:
        notes.append("Explicit metadata " + json.dumps(row["_metadata"], sort_keys=True))
    groups = {}
    if kind == "spice":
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
            bidirectional="bidir" in bench if row.get("bidirectional") is None else row["bidirectional"],
        )
        category = spec.behavioral_fixture
        if not row.get("mpn") and not order:
            notes.append("Search key from model symbol or filename. Ordering MPN unavailable.")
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
        specs = qualify_ibis(path, source, mpn=row.get("mpn"), package_name=package)
        for e in specs:
            pins = groups.setdefault(f"{e.component_name}/{e.model_name}", [])
            if e.pin_name not in pins:
                pins.append(e.pin_name)
        notes.append("Typical corner, all mapped signal pins and selector choices")
    elif kind == "touchstone":
        specs = [qualify_touchstone(path, source)]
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
        specs = sheet.specs
        package = ", ".join(sorted(sheet.packages)) or "unknown"
        notes.extend(sheet.hazards)
        notes.append(
            json.dumps(
                dict(
                    reader="visual_metadata.json"
                    if sheet.visual_metadata_sha256
                    else "pdftotext -layout -enc UTF-8",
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
        logical_pin_groups=groups,
        **{field: specs},
    )


def _write(path, model):
    raw = (
        json.dumps(model.model_dump(mode="json"), sort_keys=True, indent=2, allow_nan=False) + "\n"
    ).encode()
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
    used = set()
    for kind, field, path, row in _inputs(root):
        part_id = row.get("part_id") or f"{kind}_{path.stem}"
        keys = {part_id, row["relpath"], path.relative_to(root).as_posix()} & metadata.keys()
        if len(keys) > 1 or keys & used:
            raise ValueError(f"Ambiguous metadata for {part_id}")
        if keys:
            used.update(keys)
            overrides = metadata[next(iter(keys))]
            row = {**row, **overrides, "_metadata": overrides}
        b = _bundle(kind, field, path, row)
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
    _write(out / "catalog_manifest.json", manifest)
    # Publish the replacement manifest before pruning obsolete generated files.
    _prune_stale(folder, entries)
    return manifest
