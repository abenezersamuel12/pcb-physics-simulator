#!/usr/bin/env python3
"""Rebuild the portable raw input inventory without registering generated parts."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path

RAW_ROOTS = ("boards", "hardware_benchmarks", "raw_models", "redteam_fixtures")
IGNORED = {".DS_Store", "__pycache__"}
STAGING_PREFIXES = (
    "raw_models/ibis_touchstone_corpus_409/",
    "raw_models/ulgp_assets/models/",
    "raw_models/ulgp_assets/superseded_duplicates/",
    "raw_models/ulgp_components_2069/",
)
ORDERING_EXPORT = "raw_models/ulgp_components_2069/ulgp_sqlite_export.json"
MODEL_BUCKETS = {
    "ulgp_components_2069": "ulgp_2069",
    "ibis_touchstone_corpus_409": "ibis_touchstone_409",
    "ulgp_assets": "ulgp_assets",
    "oem_fetched_pdfs": "oem_pdfs",
    "ibis_oem_extra": "ibis_extra",
}
PARTITION_NOTE = (
    "Only entries activate parts qualification. Uncurated archives are listed in staging_entries. "
    "Generated parts_library/ artifacts are verified separately under "
    "parts_library/catalog_manifest.json and parts_library/quarantine_manifest.json"
)
# Match local paths even inside notes, while retaining URLs and portable origin tags.
LOCAL_PATH = re.compile(r"(?:[/]Users/|(?:^|[\s=(])(?:[A-Za-z]:[\\/]|\\\\|/)(?=\S)|file:/|:(?!//)/)")


def is_staging(relpath: str) -> bool:
    return relpath != ORDERING_EXPORT and relpath.startswith(STAGING_PREFIXES)


def raw_files(data_dir: Path):
    def visit(folder):
        for path in sorted(folder.iterdir()):
            if path.name in IGNORED or path.suffix == ".pyc":
                continue
            if path.is_symlink():
                raise ValueError(f"Symlink in raw inputs: {path}")
            if path.is_dir():
                yield from visit(path)
            elif path.is_file():
                yield path
            else:
                raise ValueError(f"Unexpected raw input: {path}")

    for name in RAW_ROOTS:
        folder = data_dir / name
        if folder.is_symlink():
            raise ValueError(f"Symlink at raw root: {folder}")
        if folder.exists():
            yield from visit(folder)


def file_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def provenance(relpath: str, previous: dict) -> dict:
    root, *folders, _ = relpath.split("/")
    bucket = root
    if folders:
        sub = folders[0]
        if root == "raw_models":
            sub = MODEL_BUCKETS.get(sub, sub)
        bucket = f"{root}_{sub}"
    # Discovery alone does not establish vendor verification or redistribution rights.
    defaults = {
        "bucket": bucket,
        "provenance_tier": "explicit_hold",
        "rights_tag": "community_unverified_license",
        "source_kind": "unofficial_community",
        "source_origin": f"pcb-data:{relpath}",
        "notes": "",
    }
    # B1 also uses part identity fields and alias lists to resolve catalog lookups.
    for key in (*defaults, "mpn", "manufacturer", "package", "package_name", "part_id", "lcsc_code"):
        value = previous.get(key)
        if isinstance(value, str) and value and not LOCAL_PATH.search(value):
            defaults[key] = value
    if "aliases" in previous:
        defaults["aliases"] = [a for a in previous["aliases"] if not LOCAL_PATH.search(a)]
    return defaults


def rebuild(data_dir: Path, out: Path) -> dict:
    source = data_dir / "manifest.json"
    if not source.exists():
        source = out
    previous = {}
    if source.exists():
        old = json.loads(source.read_text())
        for entry in old["entries"] + old.get("staging_entries", []):
            name = entry["relpath"]
            if name in previous:
                raise ValueError(f"Duplicate provenance for {name}")
            previous[name] = entry

    # Only explicitly indexed, content-matched PDFs receive official provenance.
    index = data_dir / "raw_models/oem_fetched_pdfs/datasheet_source_index.json"
    previous.setdefault("raw_models/oem_fetched_pdfs/visual_metadata.json", {})["notes"] = (
        "SHA-256 visual extraction sidecar for 38 official OEM PDFs"
    )
    if index.is_file():
        previous[index.relative_to(data_dir).as_posix()] = dict(
            bucket="raw_models_datasheets",
            provenance_tier="vendor_verified",
            rights_tag="internal_metadata",
            source_kind="internal_authored",
            source_origin="internal:oem_datasheet_source_index",
            notes="Official OEM PDF download URL and SHA-256 index",
        )
        seen = set()
        for row in json.loads(index.read_bytes()):
            filename = row["filename"]
            path = index.parent / filename
            if (
                filename in seen
                or Path(filename).name != filename
                or path.suffix != ".pdf"
                or path.is_symlink()
                or file_sha256(path) != row["sha256"]
                or not row["source_origin"].startswith("https://")
                or LOCAL_PATH.search(row["source_origin"])
                or row["source_kind"] != "official_oem"
                or row["rights_tag"] != "oem_public_unspecified"
            ):
                raise ValueError(f"Invalid OEM source index entry: {filename}")
            seen.add(filename)
            previous.setdefault(path.relative_to(data_dir).as_posix(), {}).update(
                source_origin=row["source_origin"],
                source_kind=row["source_kind"],
                rights_tag=row["rights_tag"],
                provenance_tier="datasheet_extracted",
                bucket="raw_models_datasheets",
            )
    active, staging = [], []
    for path in raw_files(data_dir):
        name = path.relative_to(data_dir).as_posix()
        meta = provenance(name, previous.get(name, {}))
        size = path.stat().st_size
        entries = staging if is_staging(name) else active
        entries.append(dict(meta, relpath=name, bytes=size, sha256=file_sha256(path)))
    if not active and not staging:
        raise ValueError(f"No raw inputs under {data_dir}")
    manifest = {
        "schema_version": "pcb-data-manifest.v1",
        "status": "verified_milestone3",
        "partition_note": PARTITION_NOTE,
        "combined_total_files": len(active) + len(staging),
    }
    for prefix, entries in (("", active), ("staging_", staging)):
        summary = {}
        for entry in entries:
            totals = summary.setdefault(entry["bucket"], {"files": 0, "bytes": 0})
            totals["files"] += 1
            totals["bytes"] += entry["bytes"]
        manifest[prefix + "entries"] = sorted(entries, key=lambda e: e["relpath"])
        manifest[prefix + "total_files"] = len(entries)
        manifest[prefix + "total_bytes"] = sum(e["bytes"] for e in entries)
        manifest[prefix + "summary_by_bucket"] = summary
    manifest["combined_total_bytes"] = manifest["total_bytes"] + manifest["staging_total_bytes"]
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    result = rebuild(args.data_dir, args.out)
    print(
        f"{args.out}: {result['total_files']} active + {result['staging_total_files']} staging "
        f"= {result['combined_total_files']} files, {result['combined_total_bytes']} bytes"
    )


if __name__ == "__main__":
    main()
