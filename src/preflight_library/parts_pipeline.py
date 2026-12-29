"""Rebuild a deterministic, source-indexed catalog without trusting saved verdicts."""

from collections import Counter
import hashlib
import json
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

from schemas.errors import InfraViolation, InfraViolationCode, ProvenanceTier, Verdict
from schemas.part_bundle import PartBundle, PartCatalogEntry, PartCatalogManifest, SourceProvenance
from .datasheet_b2 import extract_datasheet
from .ibis_qualifier import qualify_ibis
from .spice_qualifier import qualify_spice
from .touchstone_qualifier import qualify_touchstone

_GROUPS = (
    ("spice", "spice_models", {".lib", ".cir"}),
    ("ibis", "ibis_endpoints", {".ibs"}),
    ("touchstone", "touchstones", {".s1p", ".s2p", ".s3p", ".s4p"}),
    ("datasheet", "datasheets", {".pdf"}),
)


def _manifest_sources(path):
    sources = {}
    if path.is_file():
        for item in json.loads(path.read_bytes())["entries"]:
            relpath = item["relpath"]
            if not relpath.startswith("raw_models/"):
                continue
            if relpath in sources:
                raise InfraViolation(InfraViolationCode.IV_ACCOUNTING, f"Duplicate manifest source {relpath}")
            sources[relpath] = item
    return sources


def _inputs(root):
    sources = _manifest_sources(root.parent / "manifest.json")
    # Source format and adjacent indexes determine the reader, independent
    # of vendor, archive name, sample size or directory nesting.
    directories = [root, *sorted(p for p in root.rglob("*") if p.is_dir() and not p.is_symlink())]
    for directory in directories:
        for kind, field, suffixes in _GROUPS:
            yield from _directory_inputs(root, directory, kind, field, suffixes, sources)


def _directory_inputs(root, directory, kind, field, suffixes, sources):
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
        row = rows.get(name, {})
        relpath = path.relative_to(root.parent).as_posix()
        if item := sources.get(relpath):
            for key in ("closure_sha256", "sha256"):
                if row.get(key) and row[key] != item["sha256"]:
                    raise InfraViolation(
                        InfraViolationCode.IV_REPLAY_DRIFT,
                        f"Source index disagrees with manifest: {relpath}",
                    )
            # Preserve the manifest's origin and rights, never inherit a historical pass.
            row = {
                **row,
                **{
                    key: item[key]
                    for key in ("source_kind", "rights_tag", "sha256", "source_origin", "notes")
                    if item.get(key)
                },
            }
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


def _bundle(kind, field, path, row):
    source = _source(path, row)
    part_id = row.get("part_id") or f"{kind}_{path.stem}"
    mpn = row.get("mpn") or row.get("entry_symbol") or path.stem
    package = row.get("package_name") or row.get("package") or "unknown"
    category = row.get("category") or kind
    maker = row.get("manufacturer") or "unknown"
    notes = []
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
            require_explicit_rails=True,
            bidirectional="bidir" in bench if row.get("bidirectional") is None else row["bidirectional"],
        )
        category = spec.behavioral_fixture
        if not row.get("mpn"):
            notes.append("Search key from model symbol or filename. Ordering MPN unavailable.")
        if category == "opamp" and rails is None:
            notes.append("Missing supply_rails_v")
        if category in {"ldo_reg", "shunt_ref"} and row.get("expected_voltage_v") is None:
            notes.append("Missing expected_voltage_v")
        if category == "unknown":
            notes.append("No identified device category")
        specs = [spec]
    elif kind == "ibis":
        specs = qualify_ibis(path, source)
        for e in specs:
            pins = groups.setdefault(f"{e.component_name}/{e.model_name}", [])
            if e.pin_name not in pins:
                pins.append(e.pin_name)
        notes.append("Typical corner, all mapped signal pins and selector choices")
    elif kind == "touchstone":
        specs = [qualify_touchstone(path, source)]
    else:
        if not row.get("mpn"):
            notes.append("Filename stem used as search key. Ordering MPN unavailable.")
        sheet = extract_datasheet(
            path,
            source,
            package_name=row["package_name"] if row.get("package_name") is not None else row.get("package"),
            pin_count=row.get("pin_count"),
        )
        specs = sheet.specs
        package = ", ".join(sorted(sheet.packages)) or "unknown"
        notes.extend(sheet.hazards)
        notes.append(
            json.dumps(
                dict(
                    reader="pdftotext -layout -enc UTF-8",
                    scores=sheet.scores,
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
    pcb_data_dir: str | Path, *, out_dir: str | Path | None = None
) -> PartCatalogManifest:
    root = Path(pcb_data_dir) / "raw_models"
    out = Path(out_dir) if out_dir is not None else root.parent / "parts_library"
    if out.resolve().is_relative_to(root.resolve()):
        raise ValueError("Raw model directory is read-only")
    if not root.is_dir():
        raise InfraViolation(InfraViolationCode.IV_OUTAGE, str(root))
    bundles = {}
    for args in _inputs(root):
        b = _bundle(*args)
        if not re.fullmatch(r"[\w.+-]+", b.part_id) or b.part_id.casefold() in bundles:
            raise InfraViolation(
                InfraViolationCode.IV_ACCOUNTING, f"Invalid or duplicate part_id {b.part_id}"
            )
        bundles[b.part_id.casefold()] = b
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
