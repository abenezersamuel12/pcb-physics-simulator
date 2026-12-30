"""Catalog I/O and content-checked lookups."""

from collections import Counter
import hashlib
import os
from pathlib import Path

from schemas.errors import AssumptionViolation, HypothesisId, InfraViolation, InfraViolationCode
from schemas.part_bundle import PartBundle, PartCatalogEntry, PartCatalogManifest, SourceProvenance


def unique_keys(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError(f"Duplicate metadata key {key}")
        result[key] = value
    return result


def read_source(
    path: Path,
    provenance: SourceProvenance | None,
    *,
    visual_sha256: str | None = None,
    data: bytes | None = None,
):
    if data is None:
        data = path.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if visual_sha256 is not None and digest != visual_sha256:
        raise AssumptionViolation(
            HypothesisId.H02,
            f"Visual metadata SHA-256 mismatch for {path}: expected {visual_sha256}, got {digest}",
        )
    if provenance is None:
        provenance = SourceProvenance(
            source_kind="unofficial_community",
            source_name=path.name,
            source_path=str(path),
            sha256=digest,
            rights_tag="community_unverified_license",
            license_notes="Unindexed input",
        )
    if provenance.sha256 != digest:
        raise InfraViolation(InfraViolationCode.IV_REPLAY_DRIFT, f"Source changed: {path}")
    return data, provenance


def receipt(source: SourceProvenance, suffix: str, data: bytes):
    """Optional local audit trail. Raw licensed inputs stay out of the catalog."""
    if root := os.environ.get("B1_RECEIPT_DIR"):
        target = Path(root) / source.sha256
        target.mkdir(parents=True, exist_ok=True)
        (target / suffix).write_bytes(data)


def _manifest(path):
    path = Path(path)
    return path / "catalog_manifest.json" if path.is_dir() else path


def load_catalog(catalog_path: str | Path) -> PartCatalogManifest:
    catalog = PartCatalogManifest.model_validate_json(_manifest(catalog_path).read_bytes())
    counts = Counter(e.overall_verdict for e in catalog.entries)
    if len({e.part_id for e in catalog.entries}) != len(catalog.entries) or (
        catalog.total_parts,
        catalog.verified_parts,
        catalog.failed_parts,
        catalog.inconclusive_parts,
    ) != (len(catalog.entries), counts["VERIFIED"], counts["FAILED"], counts["INCONCLUSIVE"]):
        raise InfraViolation(InfraViolationCode.IV_ACCOUNTING, "Catalog totals or IDs inconsistent")
    return catalog


def query_parts(
    catalog_path: str | Path,
    *,
    mpn: str | None = None,
    category: str | None = None,
    verdict: str | None = None,
    provenance: str | None = None,
    has_spice: bool | None = None,
    has_ibis: bool | None = None,
    has_touchstone: bool | None = None,
    has_datasheet: bool | None = None,
    search: str | None = None,
) -> list[PartCatalogEntry]:
    """MPN substring, exact category/tier/verdict, and verified capability filters."""
    return [
        e
        for e in load_catalog(catalog_path).entries
        if (not mpn or mpn.casefold() in e.mpn.casefold())
        and (
            not search
            or search.casefold()
            in " ".join((e.part_id, e.mpn, e.manufacturer, e.category, e.package_name)).casefold()
            or any(search.casefold() in a.casefold() for a in _read_bundle(catalog_path, e).aliases)
        )
        and (not category or e.category.casefold() == category.casefold())
        and (not verdict or e.overall_verdict == verdict.upper())
        and (not provenance or e.provenance_tier == provenance.lower())
        and (has_spice is None or e.has_behavioral_spice == has_spice)
        and (has_ibis is None or e.has_verified_ibis == has_ibis)
        and (has_touchstone is None or e.has_verified_touchstone == has_touchstone)
        and (has_datasheet is None or e.has_datasheet == has_datasheet)
    ]


def get_part_bundle(catalog_path: str | Path, part_id: str) -> PartBundle:
    """Prefer exact canonical IDs, then require a unique case-folded owner."""
    entries = load_catalog(catalog_path).entries
    for entry in entries:
        if entry.part_id == part_id:
            return _read_bundle(catalog_path, entry)

    key = part_id.casefold()
    matches = []
    for entry in entries:
        bundle = _read_bundle(catalog_path, entry)
        if any(name.casefold() == key for name in (bundle.part_id, bundle.mpn, *bundle.aliases)):
            matches.append(bundle)
    if len(matches) != 1:
        raise KeyError(f"Expected one match for {part_id}, found {len(matches)}")
    return matches[0]


def _read_bundle(catalog_path, entry):
    """Return the full checked pin map, notes, aliases and directional IBIS resistances."""
    root = _manifest(catalog_path).resolve().parent
    target = (root / entry.bundle_relpath).resolve()
    if not target.is_relative_to(root):
        raise ValueError("Bundle outside catalog")
    data = target.read_bytes()
    if hashlib.sha256(data).hexdigest() != entry.bundle_sha256:
        raise InfraViolation(InfraViolationCode.IV_REPLAY_DRIFT, str(target))
    bundle = PartBundle.model_validate_json(data)
    if any(
        getattr(bundle, k) != getattr(entry, k)
        for k in PartBundle.model_fields.keys() & PartCatalogEntry.model_fields.keys()
    ):
        raise InfraViolation(InfraViolationCode.IV_ACCOUNTING, str(target))
    return bundle


def catalog_stats(catalog_path: str | Path, **filters) -> dict:
    rows = query_parts(catalog_path, **filters)
    counts = Counter(e.overall_verdict for e in rows)
    return dict(
        total_parts=len(rows),
        verified_parts=counts["VERIFIED"],
        failed_parts=counts["FAILED"],
        inconclusive_parts=counts["INCONCLUSIVE"],
        skipped_parts=counts["SKIPPED"],
        by_category=dict(Counter(e.category for e in rows)),
        by_provenance=dict(Counter(e.provenance_tier for e in rows)),
        **{
            k: sum(getattr(e, k) for e in rows)
            for k in ("has_datasheet", "has_behavioral_spice", "has_verified_ibis", "has_verified_touchstone")
        },
    )
