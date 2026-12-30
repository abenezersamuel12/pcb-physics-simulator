#!/usr/bin/env python3
"""Rebuild the portable raw input inventory without registering generated parts."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path

RAW_ROOTS = ("boards", "hardware_benchmarks", "raw_models", "redteam_fixtures")
IGNORED = {".DS_Store", "__pycache__", "README.md", "manifest.json", "parts_library"}
MODEL_BUCKETS = {
    "ulgp_components_2069": "ulgp_2069",
    "ibis_touchstone_corpus_409": "ibis_touchstone_409",
    "ulgp_assets": "ulgp_assets",
    "oem_fetched_pdfs": "oem_pdfs",
    "ibis_oem_extra": "ibis_extra",
}
PARTITION_NOTE = (
    "Generated parts_library/ artifacts are verified separately under "
    "parts_library/catalog_manifest.json and parts_library/quarantine_manifest.json"
)
# Match local paths even inside notes, while retaining URLs and portable origin tags.
LOCAL_PATH = re.compile(r"(?:/Users/|(?:^|[\s=(])(?:[A-Za-z]:[\\/]|\\\\|/)(?=\S)|file:/|:(?!//)/)")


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
        for entry in json.loads(source.read_text())["entries"]:
            name = entry["relpath"]
            if name in previous:
                raise ValueError(f"Duplicate provenance for {name}")
            previous[name] = entry

    entries = []
    summary = {}
    for path in raw_files(data_dir):
        name = path.relative_to(data_dir).as_posix()
        meta = provenance(name, previous.get(name, {}))
        size = path.stat().st_size
        entries.append(dict(meta, relpath=name, bytes=size, sha256=file_sha256(path)))
        totals = summary.setdefault(meta["bucket"], {"files": 0, "bytes": 0})
        totals["files"] += 1
        totals["bytes"] += size
    if not entries:
        raise ValueError(f"No raw inputs under {data_dir}")
    manifest = {
        "schema_version": "pcb-data-manifest.v1",
        "status": "verified_milestone3",
        "partition_note": PARTITION_NOTE,
        "entries": sorted(entries, key=lambda e: e["relpath"]),
        "total_files": len(entries),
        "total_bytes": sum(e["bytes"] for e in entries),
        "summary_by_bucket": summary,
    }
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    result = rebuild(args.data_dir, args.out)
    print(f"{args.out}: {result['total_files']} files, {result['total_bytes']} bytes")


if __name__ == "__main__":
    main()
