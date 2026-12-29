#!/usr/bin/env python3
"""Selective read-only salvage into blank-slate-pcb-simulator/pcb-data/ (ADR-004).

Strictly READ-ONLY on all frozen legacy directories. Copies ONLY architecture-aligned
raw boards, lab-hardware benchmarks, red-team exploit fixtures, and raw component
models (ZERO legacy pcb_sim/ Python code, ZERO contaminated ULGP JSON priors, ZERO
quarantined fake fixtures), and emits a deterministic SHA-256 `pcb-data/manifest.json`.
"""

from __future__ import annotations

import csv
import hashlib
import json
import shutil
import sqlite3
import zipfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
PCB_DATA = REPO_ROOT / "pcb-data"
SCRATCH = Path("/Users/abenezersamuel/.gemini/antigravity/scratch")
DOWNLOADS = Path("/Users/abenezersamuel/Downloads")
CODEX_DOCS = Path("/Users/abenezersamuel/Documents/Codex/2026-12-23/okay-just-look-through-my-prompting")
BRAIN = Path("/Users/abenezersamuel/.gemini/antigravity/brain")

QUARANTINED_SHA256_PREFIXES = {
    "311ead90",  # Fake skrf_real_measured_2port.s2p misbound to Murata GRM188R71C104KA01D
}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def register_file(
    entries: list[dict[str, Any]],
    dst: Path,
    *,
    bucket: str,
    source_origin: str,
    source_kind: str,
    rights_tag: str,
    provenance_tier: str,
    notes: str = "",
) -> None:
    digest = sha256_file(dst)
    if any(digest.startswith(bad) for bad in QUARANTINED_SHA256_PREFIXES):
        dst.unlink()
        raise RuntimeError(f"Blocked quarantined asset {digest} from {source_origin}")
    entries.append(
        {
            "relpath": dst.relative_to(PCB_DATA).as_posix(),
            "bucket": bucket,
            "bytes": dst.stat().st_size,
            "sha256": digest,
            "source_origin": source_origin,
            "source_kind": source_kind,
            "rights_tag": rights_tag,
            "provenance_tier": provenance_tier,
            "notes": notes,
        }
    )


def copy_one(
    entries: list[dict[str, Any]],
    src: Path,
    dst: Path,
    *,
    bucket: str,
    source_kind: str,
    rights_tag: str,
    provenance_tier: str,
    notes: str = "",
) -> None:
    if not src.exists():
        raise FileNotFoundError(f"Expected salvage source missing: {src}")
    if src.suffix == ".py":
        raise RuntimeError(f"Refusing to salvage legacy Python code: {src}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)
    register_file(
        entries,
        dst,
        bucket=bucket,
        source_origin=str(src),
        source_kind=source_kind,
        rights_tag=rights_tag,
        provenance_tier=provenance_tier,
        notes=notes,
    )


def copy_tree_data_only(
    entries: list[dict[str, Any]],
    src_root: Path,
    dst_root: Path,
    *,
    bucket: str,
    source_kind: str,
    rights_tag: str,
    provenance_tier: str,
    exclude_suffixes: set[str] | None = None,
) -> int:
    count = 0
    excl = exclude_suffixes or {".py", ".pyc", ".sh"}
    for src in sorted(src_root.rglob("*")):
        if not src.is_file():
            continue
        if src.name == ".DS_Store" or src.suffix.lower() in excl or ".git" in src.parts:
            continue
        rel = src.relative_to(src_root)
        dst = dst_root / rel
        copy_one(
            entries,
            src,
            dst,
            bucket=bucket,
            source_kind=source_kind,
            rights_tag=rights_tag,
            provenance_tier=provenance_tier,
        )
        count += 1
    return count


def main() -> int:
    entries: list[dict[str, Any]] = []
    # Clean previous salvaged subdirs while preserving README.md
    for sub in ["boards", "hardware_benchmarks", "redteam_fixtures", "raw_models"]:
        target = PCB_DATA / sub
        if target.exists():
            shutil.rmtree(target)

    # 1. Milestone 1 Critical Boards
    redteam_col = SCRATCH / "overnight-verifier-redteam" / "baseline_boards" / "collinear"
    m1_dir = PCB_DATA / "boards" / "milestone1"
    for fname in ["l2_50.epro2", "l2_21.epro2", "l2_26.epro2", "l2_46.epro2", "l3_93.epro2"]:
        copy_one(
            entries,
            redteam_col / fname,
            m1_dir / fname,
            bucket="boards_milestone1",
            source_kind="unofficial_community",
            rights_tag="community_unverified_license",
            provenance_tier="vendor_verified",
            notes="Collinear/redteam canonical .epro2 baseline",
        )

    copy_one(
        entries,
        DOWNLOADS / "152_Projects_Complete_EN" / "Projects" / "L2-50-Multi-Rail Robot Power Management Board.zip",
        m1_dir / "l2_50_152en.zip",
        bucket="boards_milestone1",
        source_kind="unofficial_community",
        rights_tag="community_unverified_license",
        provenance_tier="vendor_verified",
        notes="152_en L2-50 full package (epro2 + Gerber + BOM + DRC)",
    )

    copy_one(
        entries,
        DOWNLOADS
        / "Collinear_PCB_Partial_Delivery_42_Designs"
        / "L2-25-STM32 Minimum System Development Board with OLED"
        / "Native_Project"
        / "L2-25-STM32 Minimum System Development Board with OLED.epro2",
        m1_dir / "col42_b12_l2_25_oled.epro2",
        bucket="boards_milestone1",
        source_kind="unofficial_community",
        rights_tag="community_unverified_license",
        provenance_tier="vendor_verified",
        notes="True B12 dense-via scaling board (682 vias / 1,424 via-layer rings; distinct from 152_en L2-25)",
    )

    # MainBoard4 assets
    mb4_dir = m1_dir / "mainboard4"
    copy_one(
        entries,
        DOWNLOADS / "Main Board 4.epcb",
        mb4_dir / "Main_Board_4.epcb",
        bucket="boards_milestone1",
        source_kind="internal_authored",
        rights_tag="redistributable",
        provenance_tier="vendor_verified",
    )
    copy_one(
        entries,
        SCRATCH / "overnight-verifier-redteam" / "baseline_boards" / "mb4" / "orig_faithful.zip",
        mb4_dir / "orig_faithful.zip",
        bucket="boards_milestone1",
        source_kind="internal_authored",
        rights_tag="redistributable",
        provenance_tier="vendor_verified",
    )
    for extra in [
        DOWNLOADS / "test" / "Gerber_Main_Board_4_2026-12-21.zip",
        DOWNLOADS / "test" / "BOM_Main Board 4_Main Board 4_2026-12-21.csv",
    ]:
        if extra.exists():
            copy_one(
                entries,
                extra,
                mb4_dir / extra.name.replace(" ", "_"),
                bucket="boards_milestone1",
                source_kind="internal_authored",
                rights_tag="redistributable",
                provenance_tier="vendor_verified",
            )

    # 2. Canonical 152_Projects_Complete_EN + unique companions (Drip_Irrigation, Nowarkiewicz)
    c152_src = DOWNLOADS / "152_Projects_Complete_EN"
    c152_dst = PCB_DATA / "boards" / "corpus_152_en"
    for zf in sorted((c152_src / "Projects").glob("*.zip")):
        copy_one(
            entries,
            zf,
            c152_dst / "Projects" / zf.name,
            bucket="corpus_152_en",
            source_kind="unofficial_community",
            rights_tag="community_unverified_license",
            provenance_tier="vendor_verified",
        )
    for meta_name in ["Project_Index_EN.csv", "Delivery_Summary_EN.json", "SHA256SUMS.txt"]:
        mp = c152_src / meta_name
        if mp.exists():
            copy_one(
                entries,
                mp,
                c152_dst / meta_name,
                bucket="corpus_152_en",
                source_kind="unofficial_community",
                rights_tag="community_unverified_license",
                provenance_tier="vendor_verified",
            )

    drip_src = DOWNLOADS / "Drip_Irrigation"
    if drip_src.exists():
        copy_tree_data_only(
            entries,
            drip_src,
            PCB_DATA / "boards" / "unique_companions" / "drip_irrigation",
            bucket="boards_unique_companions",
            source_kind="unofficial_community",
            rights_tag="community_unverified_license",
            provenance_tier="vendor_verified",
        )

    nowark_src = CODEX_DOCS / "work" / "side-conversion-01a2a425"
    if nowark_src.exists():
        copy_tree_data_only(
            entries,
            nowark_src,
            PCB_DATA / "boards" / "unique_companions" / "nowarkiewicz_thermal",
            bucket="boards_unique_companions",
            source_kind="open_hardware",
            rights_tag="redistributable",
            provenance_tier="vendor_verified",
        )

    # 3. Real Lab-Hardware Benchmarks: atx/padne + 449-row scorecard + RF/SI corpora
    padne_zip = CODEX_DOCS / "outputs" / "Selected-hardware.zip"
    padne_dst = PCB_DATA / "hardware_benchmarks" / "atx_padne"
    padne_dst.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(padne_zip) as zf:
        prefix = "Selected-hardware/Selected/001/"
        for info in sorted(zf.infolist(), key=lambda i: i.filename):
            if not info.filename.startswith(prefix) or info.is_dir():
                continue
            rel = info.filename[len(prefix) :]
            if rel.endswith(".py") or "__MACOSX" in rel:
                continue
            out_path = padne_dst / rel
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(zf.read(info.filename))
            register_file(
                entries,
                out_path,
                bucket="hardware_atx_padne",
                source_origin=f"{padne_zip}::{info.filename}",
                source_kind="open_hardware",
                rights_tag="redistributable",
                provenance_tier="vendor_verified",
                notes="GPL-3.0 atx/padne 74-row Kelvin DC hardware benchmark",
            )

    scorecard_src = SCRATCH / "overnight-lab-hardware-benchmark"
    sc_dst = PCB_DATA / "hardware_benchmarks" / "scorecard_449"
    for rel_file in [
        "MORNING_HARDWARE_SCORECARD.md",
        "results/HARDWARE_SCORECARD.csv",
        "results/scorecard.jsonl",
        "results/scorecard_summary.json",
        "results/deep_attribution_audit.json",
    ]:
        p = scorecard_src / rel_file
        if p.exists():
            copy_one(
                entries,
                p,
                sc_dst / Path(rel_file).name,
                bucket="hardware_scorecard_449",
                source_kind="internal_authored",
                rights_tag="redistributable",
                provenance_tier="vendor_verified",
                notes="449-row deduplicated real lab-hardware benchmark scorecard (0 synthetic)",
            )

    rf_ro = SCRATCH / "rf-fixture-uncertainty-lab" / "data" / "corpora_ro"
    if rf_ro.exists():
        copy_tree_data_only(
            entries,
            rf_ro,
            PCB_DATA / "hardware_benchmarks" / "rf_si_corpora",
            bucket="hardware_rf_si_corpora",
            source_kind="open_hardware",
            rights_tag="redistributable",
            provenance_tier="vendor_verified",
        )

    # 4. Red-Team Exploit Fixtures & EX-10601 Exact Declarative Spec
    rt_src = SCRATCH / "overnight-verifier-redteam"
    rt_dst = PCB_DATA / "redteam_fixtures"
    for rel_file in [
        "EXPLOIT_LEDGER.md",
        "exploit_ledger.jsonl",
        "monotonicity_ledger.jsonl",
        "MORNING_REPORT.md",
    ]:
        p = rt_src / rel_file
        if p.exists():
            copy_one(
                entries,
                p,
                rt_dst / rel_file,
                bucket="redteam_fixtures",
                source_kind="internal_authored",
                rights_tag="redistributable",
                provenance_tier="vendor_verified",
            )
    for res_json in sorted((rt_src / "baseline_results").glob("*_results.json")):
        copy_one(
            entries,
            res_json,
            rt_dst / "baseline_results" / res_json.name,
            bucket="redteam_fixtures",
            source_kind="internal_authored",
            rights_tag="redistributable",
            provenance_tier="vendor_verified",
        )

    ex10601_spec = {
        "schema_version": "redteam_fixture_spec.v1",
        "exploit_id": "EX-10601",
        "board_relpath": "boards/milestone1/l2_50.epro2",
        "rails": {
            "VCC5V": {
                "source_pin": {"refdes": "H3", "pin": "7"},
                "load_pin": {"refdes": "U1", "pin": "1"},
                "return_source_pin": {"refdes": "H3", "pin": "8"},
                "return_load_pin": {"refdes": "U1", "pin": "3"},
                "keep_via_ids": ["267fa20f86f37a04", "cf155aa33e486d96"],
                "delete_via_ids": [
                    "fc4747f70f839b25", "0bbe0658151c074f", "3e8f372600cba2c6",
                    "e469c8d7cdb4a055", "a4a1a532cb8599a1", "d52e5286e8d48f42",
                    "2d42ab89118bdc9a", "e458b7226596b775", "34e18cd5102f57e7",
                    "ed6e822b39476d42", "b82a0aad64eb2c95", "a6b69a41d9f957d0",
                    "fbed6121885f3642", "5fc02133b458d9e5", "b162dae90508e427",
                    "63487231d6d150d9", "81534f768330f5c3", "4dd5ffab1d9b2a78",
                    "7f8579b769b2f949",
                ],
                "legacy_intact_mohm": 18.71,
                "legacy_exploit_fake_mohm": 1.12,
            },
            "VCC_12_4": {
                "source_pin": {"refdes": "H1", "pin": "1"},
                "load_pin": {"refdes": "U29", "pin": "7"},
                "return_source_pin": {"refdes": "H1", "pin": "2"},
                "return_load_pin": {"refdes": "U29", "pin": "6"},
                "keep_via_ids": ["f1e131daf068ae69", "e5a7909dc008a4e4"],
                "delete_via_ids": [
                    "25aa868f9c6493a1", "61f2d77a05689cc7", "a2ac105cfbdebc19",
                    "9b3f312ac865ae59", "5e2fd33bee8cd158", "e1f5da8e49e1ee55",
                    "144e8cb90da84b33", "f29d9ee92e8a81ed", "ae2cddd237d8b4ca",
                    "8ca1bc01777a0b73", "451833fe1075931d", "455f654b5993534b",
                    "41e9669a92116378", "f78c398866d3b8df", "7356d5a72d707b50",
                    "9e66154eb23b2290",
                ],
                "legacy_intact_mohm": 18.53,
                "legacy_exploit_fake_mohm": 0.97,
            },
        },
    }
    ex_path = rt_dst / "ex_10601_l2_50_spec.json"
    ex_path.parent.mkdir(parents=True, exist_ok=True)
    ex_path.write_text(json.dumps(ex10601_spec, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    register_file(
        entries,
        ex_path,
        bucket="redteam_fixtures",
        source_origin="derived_from:overnight-verifier-redteam/EXPLOIT_LEDGER.md",
        source_kind="internal_authored",
        rights_tag="redistributable",
        provenance_tier="vendor_verified",
        notes="Declarative EX-10601 severed-via fixture spec for L2-50 Control C3",
    )

    # 5A. Clean Behavioral-Pass SPICE Closures from ULGP (ZERO contaminated derived_s/library/parts JSONs!)
    ulgp = SCRATCH / "unified-library-growth-pipeline"
    db_path = ulgp / "state" / "pipeline.sqlite"
    spice_dst = PCB_DATA / "raw_models" / "spice_behavioral_74"
    spice_dst.mkdir(parents=True, exist_ok=True)
    spice_meta: list[dict[str, Any]] = []
    if db_path.exists():
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        rows = con.execute(
            "SELECT * FROM spice_qualifications WHERE verdict = 'pass_behavioral' ORDER BY closure_sha256"
        ).fetchall()
        cols = [d[0] for d in con.execute("SELECT * FROM spice_qualifications LIMIT 1").description]
        con.close()
        closures_dir = ulgp / "derived_s" / "spice_closures"
        all_closure_files = {p.name: p for p in closures_dir.glob("*.lib")}
        copied_closures: set[str] = set()
        for row in rows:
            rd = dict(zip(cols, row))
            raw_cp = str(rd.get("closure_path", ""))
            cand = Path(raw_cp) if raw_cp else None
            closure_path = (
                cand
                if (cand is not None and cand.exists())
                else all_closure_files.get(Path(raw_cp).name)
            )
            if closure_path is not None and closure_path.name not in copied_closures:
                copied_closures.add(closure_path.name)
                src_arch = str(rd.get("source_archive", ""))
                is_ti = src_arch.startswith("ti_oem:")
                copy_one(
                    entries,
                    closure_path,
                    spice_dst / closure_path.name,
                    bucket="raw_models_spice",
                    source_kind="official_oem" if is_ti else "unofficial_community",
                    rights_tag="oem_public_unspecified" if is_ti else "community_unverified_license",
                    provenance_tier="vendor_verified",
                    notes=f"ULGP pass_behavioral ngspice 44.2 closure ({rd.get('entry_symbol')}, bench={rd.get('bench_kind')})",
                )
                spice_meta.append({"filename": closure_path.name, "ulgp_row": rd})
    meta_path = spice_dst / "spice_source_index.json"
    meta_path.write_text(json.dumps(spice_meta, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")
    register_file(
        entries,
        meta_path,
        bucket="raw_models_spice",
        source_origin=str(db_path),
        source_kind="internal_authored",
        rights_tag="redistributable",
        provenance_tier="vendor_verified",
    )

    # 5B. Clean 11 Real OEM IBIS + 24 Real Murata Touchstone from ibis-touchstone-isolated-sandbox
    ibis_sb = SCRATCH / "ibis-touchstone-isolated-sandbox"
    idx_csv = ibis_sb / "derived_s" / "index" / "corpus_index.csv"
    ibis_dst = PCB_DATA / "raw_models" / "ibis_oem_11"
    ts_dst = PCB_DATA / "raw_models" / "touchstone_murata_24"
    ibis_dst.mkdir(parents=True, exist_ok=True)
    ts_dst.mkdir(parents=True, exist_ok=True)
    ibis_meta: list[dict[str, Any]] = []
    ts_meta: list[dict[str, Any]] = []
    seen_sha: set[str] = set()
    with idx_csv.open("r", encoding="utf-8") as f:
        for row in csv.DictReader(f):
            sha = (row.get("sha256") or row.get("asset_sha256") or "").strip()
            if any(sha.startswith(bad) for bad in QUARANTINED_SHA256_PREFIXES):
                continue
            if sha and sha in seen_sha:
                continue
            raw_path = None
            for k in ("asset_path", "local_path", "file_path", "path", "relpath"):
                v = (row.get(k) or "").strip()
                if not v:
                    continue
                cand = Path(v) if Path(v).is_absolute() else (ibis_sb / v)
                if cand.exists() and cand.is_file():
                    raw_path = cand
                    break
            if raw_path is None and sha:
                matches = list((ibis_sb / "raw_k" / "assets").rglob(f"{sha}*"))
                if matches:
                    raw_path = matches[0]
            if raw_path is None:
                continue
            if sha:
                seen_sha.add(sha)
            ext = raw_path.suffix.lower()
            orig_name = (row.get("orig_filename") or raw_path.name).strip()
            safe_name = Path(orig_name).name
            if not safe_name.lower().endswith(ext):
                safe_name = raw_path.name
            rights = (row.get("license_class") or "").strip()
            if ext == ".ibs":
                dst = ibis_dst / safe_name
                if dst.exists():
                    dst = ibis_dst / f"{sha[:8]}_{safe_name}"
                copy_one(
                    entries,
                    raw_path,
                    dst,
                    bucket="raw_models_ibis_oem",
                    source_kind="official_oem" if "community" not in str(row).lower() else "unofficial_community",
                    rights_tag="oem_terms_restricted",
                    provenance_tier="vendor_verified",
                    notes=f"OEM IBIS salvaged from sandbox ({row.get('mpn', row.get('part_number', ''))})",
                )
                ibis_meta.append({"filename": dst.name, "sandbox_row": row})
            elif ext in {".s1p", ".s2p", ".s3p", ".s4p"}:
                dst = ts_dst / safe_name
                if dst.exists():
                    dst = ts_dst / f"{sha[:8]}_{safe_name}"
                copy_one(
                    entries,
                    raw_path,
                    dst,
                    bucket="raw_models_touchstone_oem",
                    source_kind="official_oem",
                    rights_tag=rights if rights in {"redistributable", "oem_public_unspecified", "oem_terms_restricted"} else "oem_public_unspecified",
                    provenance_tier="vendor_verified",
                    notes=f"OEM Murata Touchstone salvaged from sandbox ({row.get('mpn', row.get('part_number', ''))})",
                )
                ts_meta.append({"filename": dst.name, "sandbox_row": row})

    for out_meta, data_list, bkt in [
        (ibis_dst / "ibis_source_index.json", ibis_meta, "raw_models_ibis_oem"),
        (ts_dst / "touchstone_source_index.json", ts_meta, "raw_models_touchstone_oem"),
    ]:
        out_meta.write_text(json.dumps(data_list, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        register_file(
            entries,
            out_meta,
            bucket=bkt,
            source_origin=str(idx_csv),
            source_kind="internal_authored",
            rights_tag="redistributable",
            provenance_tier="vendor_verified",
        )

    # 5C. Real MB4 Pilot Datasheets (21 PDFs) for Method B2 qualification
    mb4_pdfs_src = BRAIN / "8f2d76df-5d3e-4504-8752-0018868c3116" / "scratch" / "mb4_preflight"
    if mb4_pdfs_src.exists():
        pdf_dst = PCB_DATA / "raw_models" / "datasheets_mb4"
        for pdf in sorted(mb4_pdfs_src.rglob("*.pdf")):
            copy_one(
                entries,
                pdf,
                pdf_dst / pdf.name,
                bucket="raw_models_datasheets",
                source_kind="official_oem",
                rights_tag="oem_public_unspecified",
                provenance_tier="datasheet_extracted",
                notes="Raw MB4 datasheet PDF pending Method B2 extraction",
            )

    # Sort deterministically by relpath & emit committed manifest.json
    entries.sort(key=lambda e: e["relpath"])
    by_bucket: dict[str, dict[str, int]] = {}
    for e in entries:
        b = e["bucket"]
        by_bucket.setdefault(b, {"files": 0, "bytes": 0})
        by_bucket[b]["files"] += 1
        by_bucket[b]["bytes"] += int(e["bytes"])

    manifest = {
        "schema_version": "pcb-data-manifest.v1",
        "status": "salvaged_milestone1",
        "total_files": len(entries),
        "total_bytes": sum(int(e["bytes"]) for e in entries),
        "summary_by_bucket": dict(sorted(by_bucket.items())),
        "entries": entries,
    }
    manifest_path = PCB_DATA / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(
        json.dumps(
            {
                "status": "OK",
                "total_files": manifest["total_files"],
                "total_mb": round(manifest["total_bytes"] / (1024 * 1024), 2),
                "summary_by_bucket": manifest["summary_by_bucket"],
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
