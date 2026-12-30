#!/usr/bin/env python3
"""Resumable, SHA-256-cached visual PDF reader powered by `gpt-6-luna` (ZERO `pdftotext`).

Samples component PDFs visually via rendered PNG page images (`pdftoppm`):
- Captures BOTH standalone datasheets AND intelligent case-by-case engineering guidance
  from hardware design guides / migration guides / app notes (`engineering_notes`) so
  offline RL agents have full OEM design rules with zero internet access.
- Extracts exact physical package pinouts (`pinout`: pin_number -> pin_name -> role) so
  SPICE/IBIS subcircuit terminals bind to physical package pins with zero guesswork.
- Extracts exact CAD body dimensions (L x W x H max), JEDEC 2R thermal metrics (forbidding
  R_theta_JA), electrical ratings, and catches mislabeled/wrong-package PDFs.
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import tempfile
import threading
import time
from typing import Any

from PIL import Image, ImageDraw

CODEX_BIN = os.environ.get("CODEX_BIN", "/opt/homebrew/bin/codex")
MODEL = os.environ.get("LUNA_MODEL", "gpt-6-luna")

PAGE_PICK_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["pages"],
    "properties": {
        "pages": {
            "type": "array",
            "items": {"type": "integer", "minimum": 1},
            "minItems": 1,
            "maxItems": 10,
        }
    },
}

EXTRACT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": [
        "mpn",
        "manufacturer",
        "component_type",
        "document_kind",
        "is_part_datasheet",
        "content_matches_expected",
        "mismatch_reason",
        "engineering_notes",
        "packages",
    ],
    "properties": {
        "mpn": {"type": "string"},
        "manufacturer": {"type": "string"},
        "component_type": {"type": "string"},
        "document_kind": {
            "type": "string",
            "enum": [
                "datasheet",
                "hardware_design_guide",
                "migration_guide",
                "mechanical_drawing",
                "application_note",
                "other",
            ],
        },
        "is_part_datasheet": {"type": "boolean"},
        "content_matches_expected": {"type": "boolean"},
        "mismatch_reason": {"type": ["string", "null"]},
        "engineering_notes": {
            "type": "array",
            "items": {"type": "string"},
            "maxItems": 12,
        },
        "packages": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": [
                    "package_name",
                    "pin_count",
                    "dielectric_class",
                    "body_length_mm",
                    "body_width_mm",
                    "height_max_mm",
                    "r_theta_jc_bot_k_per_w",
                    "r_theta_jc_top_k_per_w",
                    "r_theta_jb_k_per_w",
                    "psi_jt_k_per_w",
                    "psi_jb_k_per_w",
                    "tj_max_c",
                    "operating_temp_min_c",
                    "operating_temp_max_c",
                    "max_voltage_v",
                    "max_current_a",
                    "rds_on_ohm",
                    "pinout",
                    "cited_pages",
                ],
                "properties": {
                    "package_name": {"type": "string"},
                    "pin_count": {"type": ["integer", "null"]},
                    "dielectric_class": {
                        "type": "string",
                        "enum": [
                            "C0G_NP0",
                            "X5R",
                            "X7R",
                            "X7S",
                            "Y5V",
                            "polymer",
                            "tantalum",
                            "electrolytic",
                            "film",
                            "na",
                        ],
                    },
                    "body_length_mm": {"type": ["number", "null"]},
                    "body_width_mm": {"type": ["number", "null"]},
                    "height_max_mm": {"type": ["number", "null"]},
                    "r_theta_jc_bot_k_per_w": {"type": ["number", "null"]},
                    "r_theta_jc_top_k_per_w": {"type": ["number", "null"]},
                    "r_theta_jb_k_per_w": {"type": ["number", "null"]},
                    "psi_jt_k_per_w": {"type": ["number", "null"]},
                    "psi_jb_k_per_w": {"type": ["number", "null"]},
                    "tj_max_c": {"type": ["number", "null"]},
                    "operating_temp_min_c": {"type": ["number", "null"]},
                    "operating_temp_max_c": {"type": ["number", "null"]},
                    "max_voltage_v": {"type": ["number", "null"]},
                    "max_current_a": {"type": ["number", "null"]},
                    "rds_on_ohm": {"type": ["number", "null"]},
                    "pinout": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "additionalProperties": False,
                            "required": ["pin_number", "pin_name", "role", "unit_index"],
                            "properties": {
                                "pin_number": {"type": "string"},
                                "unit_index": {"type": "integer", "minimum": 1},
                                "pin_name": {"type": "string"},
                                "role": {
                                    "type": "string",
                                    "enum": [
                                        "power",
                                        "ground",
                                        "input",
                                        "output",
                                        "io",
                                        "analog",
                                        "gate",
                                        "drain",
                                        "source",
                                        "base",
                                        "collector",
                                        "emitter",
                                        "anode",
                                        "cathode",
                                        "passive",
                                        "thermal_pad",
                                        "shield",
                                        "nc",
                                        "other",
                                    ],
                                },
                            },
                        },
                        "maxItems": 1024,
                    },
                    "cited_pages": {"type": "array", "items": {"type": "integer", "minimum": 1}},
                },
            },
        },
    },
}


def _pdf_page_count(pdf_path: Path) -> int | None:
    res = subprocess.run(["pdfinfo", str(pdf_path)], capture_output=True, text=True, timeout=15)
    if res.returncode != 0:
        return None
    m = re.search(r"^Pages:\s+(\d+)", res.stdout, re.MULTILINE)
    return int(m.group(1)) if m else None


def _render_pages(pdf_path: Path, pages: list[int], dpi: int, out_dir: Path) -> list[tuple[int, Path]]:
    rendered: list[tuple[int, Path]] = []
    for p in sorted(set(pages)):
        prefix = out_dir / f"p_{dpi}_{p:04d}"
        res = subprocess.run(
            [
                "pdftoppm",
                "-png",
                "-r",
                str(dpi),
                "-f",
                str(p),
                "-l",
                str(p),
                "-singlefile",
                str(pdf_path),
                str(prefix),
            ],
            capture_output=True,
            timeout=25,
        )
        out = Path(f"{prefix}.png")
        if res.returncode == 0 and out.exists():
            rendered.append((p, out))
    return rendered


def _make_contact_sheets(pdf_path: Path, total_pages: int, out_dir: Path, max_sheets: int = 8) -> list[Path]:
    long = total_pages > 64
    limit = min(8, max_sheets) * 16
    if total_pages <= limit:
        sample_pages = list(range(1, total_pages + 1))
    else:
        # Preserve the front matter and mechanical appendices, then sample the interior.
        edge = min(24, limit // 4)
        middle = limit - 2 * edge
        sample_pages = [
            *range(1, edge + 1),
            *(edge + 1 + round(i * (total_pages - 2 * edge - 1) / (middle - 1)) for i in range(middle)),
            *range(total_pages - edge + 1, total_pages + 1),
        ]
    thumbs = _render_pages(pdf_path, sample_pages, dpi=90 if long else 45, out_dir=out_dir)
    sheets: list[Path] = []
    cell_w, cell_h = (560, 720) if long else (340, 440)
    per_sheet = 16
    for s_idx in range(0, min(len(thumbs), max_sheets * per_sheet), per_sheet):
        chunk = thumbs[s_idx : s_idx + per_sheet]
        cols = 4
        rows = math.ceil(len(chunk) / cols)
        canvas = Image.new("RGB", (cols * cell_w, rows * cell_h), (255, 255, 255))
        draw = ImageDraw.Draw(canvas)
        for idx, (pnum, ppath) in enumerate(chunk):
            r, c = divmod(idx, cols)
            with Image.open(ppath) as im:
                im.thumbnail((cell_w - 8, cell_h - 24))
                canvas.paste(im, (c * cell_w + 4, r * cell_h + 20))
            draw.rectangle([c * cell_w, r * cell_h, c * cell_w + 90, r * cell_h + 18], fill=(20, 20, 20))
            draw.text((c * cell_w + 6, r * cell_h + 3), f"PAGE {pnum}", fill=(255, 255, 0))
        sp = out_dir / f"sheet_{s_idx // per_sheet}.png"
        canvas.save(sp)
        sheets.append(sp)
    return sheets


def _call_luna(
    images: list[Path], schema: dict[str, Any], prompt: str, work_dir: Path, timeout_s: int = 240
) -> dict[str, Any]:
    schema_file = work_dir / f"schema_{abs(hash(prompt)) % 100000}.json"
    out_file = work_dir / f"out_{abs(hash(prompt)) % 100000}.json"
    schema_file.write_text(json.dumps(schema), encoding="utf-8")
    cmd = [
        CODEX_BIN,
        "exec",
        "-m",
        MODEL,
        "--ephemeral",
        "--skip-git-repo-check",
        "--sandbox",
        "read-only",
        "--config",
        'approval_policy="never"',
        "--effort",
        "low",
        "--output-schema",
        str(schema_file),
        "-o",
        str(out_file),
    ]
    for img in images:
        cmd.extend(["-i", str(img)])
    cmd.append("-")
    res = subprocess.run(
        cmd, cwd=str(work_dir), input=prompt, capture_output=True, text=True, timeout=timeout_s
    )
    if res.returncode != 0 or not out_file.exists():
        raise RuntimeError(f"codex luna rc={res.returncode}: {res.stderr[-300:]}")
    return json.loads(out_file.read_text(encoding="utf-8"))


def _to_nm(mm: float | None) -> int | None:
    if mm is None or not math.isfinite(mm) or mm <= 0:
        return None
    return round(mm * 1_000_000)


def _to_k(c: float | None) -> float | None:
    if c is None or not math.isfinite(c):
        return None
    k = round(c + 273.15, 2)
    return k if 100.0 < k < 600.0 else None


def extract_one_pdf(pdf_path: Path, expected_hint: str, sha256: str) -> dict[str, Any]:
    total_pages = _pdf_page_count(pdf_path)
    if not total_pages:
        return {
            "sha256": sha256,
            "corrupt_pdf": True,
            "mpn": expected_hint or pdf_path.stem,
            "manufacturer": "unknown",
            "component_type": "corrupt_pdf",
            "document_kind": "other",
            "is_part_datasheet": False,
            "filename_matches_content": False,
            "mismatch_reason": "pdfinfo failed: unreadable or truncated PDF",
            "engineering_notes": [],
            "total_pages": 0,
            "packages": [],
            "has_pinout_pass": True,
        }

    with tempfile.TemporaryDirectory(prefix="luna_pdf_") as td:
        tdir = Path(td)
        if total_pages <= 6:
            chosen_pages = list(range(1, total_pages + 1))
        else:
            sheets = _make_contact_sheets(pdf_path, total_pages, tdir)
            if not sheets:
                chosen_pages = [1, 2, 3, max(1, total_pages - 1), total_pages]
            else:
                pick_prompt = (
                    "Mode 2 (Researcher): Execute immediately without asking questions. "
                    f"These contact sheet images show pages (labeled 'PAGE N') of an electronic component PDF ({total_pages} pages total, expected part hint: {expected_hint}). "
                    "Select up to 10 page numbers most likely to contain: (1) cover/MPN/ordering table, (2) PINOUT diagram & pin descriptions (critical for zero-guesswork SPICE/IBIS pin binding!), "
                    "(3) Absolute Maximum Ratings (Tj_max, V_max, I_max), (4) JEDEC thermal metrics (R_theta_JC, R_theta_JB, Psi_JT, Psi_JB), "
                    "(5) Layout/keepout/decoupling design guidelines, and (6) Mechanical Package Outline CAD Drawings (body L x W x height max). Return strictly JSON."
                )
                try:
                    picked = _call_luna(sheets, PAGE_PICK_SCHEMA, pick_prompt, tdir, timeout_s=90)
                    chosen_pages = sorted({p for p in picked["pages"] if 1 <= p <= total_pages})[:10]
                except Exception:
                    chosen_pages = sorted(
                        {1, 2, 3, max(1, total_pages - 2), max(1, total_pages - 1), total_pages}
                    )[:10]
                if 1 not in chosen_pages:
                    chosen_pages = [1, *chosen_pages[-9:]]

        rendered = _render_pages(pdf_path, chosen_pages, dpi=180 if total_pages > 64 else 115, out_dir=tdir)
        if not rendered:
            return {
                "sha256": sha256,
                "corrupt_pdf": True,
                "mpn": expected_hint or pdf_path.stem,
                "manufacturer": "unknown",
                "component_type": "corrupt_pdf",
                "document_kind": "other",
                "is_part_datasheet": False,
                "filename_matches_content": False,
                "mismatch_reason": "pdftoppm failed to render PDF pages",
                "engineering_notes": [],
                "total_pages": total_pages,
                "packages": [],
                "has_pinout_pass": True,
            }

        page_list_str = ", ".join(f"Image {i + 1} = Page {p}" for i, (p, _) in enumerate(rendered))
        ext_prompt = (
            "Mode 2 (Researcher): Execute immediately without asking questions. "
            f"Visually read these {len(rendered)} rendered component PDF page images ({page_list_str}; total PDF pages = {total_pages}). "
            f"Expected part / MPN hint from catalog: {expected_hint!r}. "
            "Extract exact verified engineering specifications strictly from what you SEE on these page images:\n"
            "- mpn: actual part number / series printed on the document.\n"
            "- manufacturer: actual OEM manufacturer printed on the document (translate/include English name if Chinese).\n"
            "- component_type: concise description (e.g., '1A LDO Regulator', 'N-Channel MOSFET', '0603 Chip Resistor Series').\n"
            "- document_kind: datasheet | hardware_design_guide | migration_guide | mechanical_drawing | application_note | other.\n"
            "- is_part_datasheet: true if this document provides direct part specifications/drawings/pinouts (including hardware design guides and mechanical drawings for the part); false only if completely unrelated or purely a diff/errata with no standalone spec.\n"
            "- content_matches_expected: false ONLY if the PDF is clearly for a completely wrong/unrelated component or wrong package family compared to the expected hint; true if it matches the part or its official series family.\n"
            "- engineering_notes: up to 12 concise, high-value offline-RL engineering notes printed in the document (e.g., decoupling cap placement, thermal via/EPAD grounding, antenna keepout distance, pinout migration differences, ESD/derating rules, polarity band marking).\n"
            "- packages: list every package/case variant shown. For variable-pin connectors/headers, list the representative variant or nominal pin count shown on the drawing (NEVER omit the package if a drawing exists!).\n"
            "- pinout (CRITICAL FOR ZERO-GUESSWORK PIN BINDING): for every discrete semiconductor (diode/TVS/Zener/BJT/MOSFET) and IC/regulator/module/connector where pin numbers & functions are visible, list exact physical pin_number ('1', '2', '3', 'EPAD', etc.), pin_name ('G', 'S', 'D', 'A', 'K', 'VIN', 'GND', 'VOUT', 'IN+', 'IN-', etc.), and role! Set unit_index to 1 unless separate units are explicitly labeled, then number the units from 1 and keep shared rails on unit 1. Never infer count or pins from part type or hint. Only list complete visible pinouts. Report dielectric_class only if printed, otherwise na.\n"
            "- Use null for any numeric field genuinely not printed in the images. NEVER report board-coupled R_theta_JA in any thermal field! Use actual body dimensions (mm) and max height (mm) from mechanical drawings/tables, Tj_max in °C, operating temp min/max in °C, V_max in V, I_max in A, R_ds(on) in ohm. Cite exact page numbers in cited_pages."
        )
        raw = _call_luna([p for _, p in rendered], EXTRACT_SCHEMA, ext_prompt, tdir, timeout_s=240)

    rendered_pages = {n for n, _ in rendered}
    pkgs_out = []
    for pkg in raw.get("packages", []):
        pname = (pkg.get("package_name") or "").strip()
        if not pname:
            continue
        pcount = pkg.get("pin_count")
        pinout = [
            {
                "pin_number": str(pin["pin_number"]).strip(),
                "pin_name": str(pin["pin_name"]).strip(),
                "role": str(pin["role"]).strip(),
                "unit_index": pin.get("unit_index", 1),
            }
            for pin in (pkg.get("pinout") or [])
            if str(pin.get("pin_number", "")).strip() and str(pin.get("pin_name", "")).strip()
        ]
        if pcount is None or pcount < 1:
            pcount = len({pin["pin_number"] for pin in pinout}) or None
        entry: dict[str, Any] = {
            "package_name": pname,
            "pin_count": pcount,
            "dielectric_class": pkg.get("dielectric_class", "na"),
            "pinout": pinout,
            "page_citations": {
                "visual_luna": sorted(
                    {int(x) for x in pkg.get("cited_pages", []) if int(x) in rendered_pages}
                )
            },
        }
        if not entry["page_citations"]["visual_luna"]:
            raise ValueError(f"Missing rendered-page citations for {pname}")
        for dst_k, val in (
            ("body_length_nm", _to_nm(pkg.get("body_length_mm"))),
            ("body_width_nm", _to_nm(pkg.get("body_width_mm"))),
            ("height_nm", _to_nm(pkg.get("height_max_mm"))),
            ("r_theta_jc_bot_k_per_w", pkg.get("r_theta_jc_bot_k_per_w")),
            ("r_theta_jc_top_k_per_w", pkg.get("r_theta_jc_top_k_per_w")),
            ("r_theta_jb_k_per_w", pkg.get("r_theta_jb_k_per_w")),
            ("psi_jt_k_per_w", pkg.get("psi_jt_k_per_w")),
            ("psi_jb_k_per_w", pkg.get("psi_jb_k_per_w")),
            ("tj_max_k", _to_k(pkg.get("tj_max_c"))),
            ("operating_temp_min_k", _to_k(pkg.get("operating_temp_min_c"))),
            ("operating_temp_max_k", _to_k(pkg.get("operating_temp_max_c"))),
            ("max_voltage_v", pkg.get("max_voltage_v")),
            ("max_current_a", pkg.get("max_current_a")),
            ("rds_on_ohm", pkg.get("rds_on_ohm")),
        ):
            if val is not None:
                if isinstance(val, float) and (not math.isfinite(val) or val <= 0):
                    continue
                entry[dst_k] = val
        pkgs_out.append(entry)

    return {
        "sha256": sha256,
        "mpn": (raw.get("mpn") or expected_hint or pdf_path.stem).strip(),
        "manufacturer": (raw.get("manufacturer") or "unknown").strip(),
        "component_type": (raw.get("component_type") or "unknown").strip(),
        "document_kind": (raw.get("document_kind") or "datasheet").strip(),
        "is_part_datasheet": bool(raw.get("is_part_datasheet", True)),
        "filename_matches_content": bool(raw.get("content_matches_expected", True)),
        "mismatch_reason": raw.get("mismatch_reason"),
        "engineering_notes": [str(s).strip() for s in (raw.get("engineering_notes") or []) if str(s).strip()][
            :12
        ],
        "total_pages": total_pages,
        "packages": pkgs_out,
        "has_pinout_pass": True,
    }


def _atomic_save(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o644)
    tmp.replace(path)


def main() -> int:
    ap = argparse.ArgumentParser(
        description="Visual PDF datasheet extractor using gpt-6-luna (zero pdftotext)."
    )
    ap.add_argument("--ulgp-export", type=Path, required=True, help="Path to ulgp_sqlite_export.json")
    ap.add_argument("--assets-dir", type=Path, required=True, help="Path to pcb-data/raw_models/ulgp_assets")
    ap.add_argument("--out", type=Path, required=True, help="Output visual_metadata.json keyed by pdf sha256")
    ap.add_argument(
        "--limit", type=int, default=0, help="Top-N most-reused unique PDFs to process (0 = ALL 100%)"
    )
    ap.add_argument("--workers", type=int, default=16, help="Parallel gpt-6-luna workers")
    ap.add_argument(
        "--upgrade-missing-pinout", action="store_true", help="Re-read cached PDFs lacking has_pinout_pass"
    )
    ap.add_argument(
        "--retry-missing", action="store_true", help="Retry missing, corrupt or incomplete records"
    )
    ap.add_argument(
        "--upgrade-long-pdfs", action="store_true", help="Refresh cached documents longer than 64 pages"
    )
    args = ap.parse_args()

    export = json.loads(args.ulgp_export.read_text(encoding="utf-8"))
    parts_by_sha: dict[str, list[dict[str, Any]]] = {}
    for p in export["parts"]:
        sha = p.get("pdf_sha256")
        if sha:
            parts_by_sha.setdefault(sha, []).append(p)

    # Locate ALL local PDF files in assets_dir (including any unreferenced assets so 100% are read!)
    pdf_by_sha: dict[str, Path] = {}
    for f in sorted(args.assets_dir.rglob("*.pdf")):
        pdf_by_sha[hashlib.sha256(f.read_bytes()).hexdigest()] = f

    all_shas = sorted(
        pdf_by_sha.keys(),
        key=lambda s: (-len(parts_by_sha.get(s, [])), s),
    )

    if args.out.exists():
        state = json.loads(args.out.read_text(encoding="utf-8"))
    else:
        state = {
            "schema_version": "visual_datasheet_metadata_sha256.v2",
            "extraction_engine": f"{MODEL} (visual page-image read + pinout + RL notes, zero pdftotext)",
            "records_by_sha256": {},
        }
    if state.get("schema_version") != "visual_datasheet_metadata_sha256.v2":
        raise ValueError("Refusing to overwrite a non-v2 visual metadata file")
    state["extraction_engine"] = f"{MODEL} (visual page-image read + pinout + RL notes, zero pdftotext)"
    records: dict[str, Any] = state.setdefault("records_by_sha256", {})

    todo: list[tuple[str, Path, str, int]] = []
    for sha in all_shas:
        existing = records.get(sha)
        if existing is not None:
            retry = args.retry_missing and (
                not existing
                or existing.get("error")
                or existing.get("corrupt_pdf")
                or (existing.get("is_part_datasheet") and not existing.get("packages"))
            )
            upgrade = args.upgrade_long_pdfs and existing.get("total_pages", 0) > 64
            if not (
                retry or upgrade or (args.upgrade_missing_pinout and not existing.get("has_pinout_pass"))
            ):
                continue
        pfile = pdf_by_sha[sha]
        plist = parts_by_sha.get(sha, [])
        sample_mpns = sorted(
            {f"{x.get('mpn', '')} ({x.get('manufacturer', '')}, {x.get('package', '')})" for x in plist[:5]}
        )
        hint = "; ".join(sample_mpns) if sample_mpns else pfile.stem
        todo.append((sha, pfile, hint, len(plist)))

    if args.limit > 0:
        todo = todo[: args.limit]
    print(f"PDFs available={len(all_shas)} requested={len(todo)} workers={args.workers}", flush=True)
    lock = threading.Lock()
    done_cnt = 0
    err_cnt = 0
    t0 = time.perf_counter()

    def _run(item: tuple[str, Path, str, int]) -> tuple[str, dict[str, Any] | None, str | None, int]:
        sha, pfile, hint, nparts = item
        try:
            rec = extract_one_pdf(pfile, hint, sha)
            return sha, rec, None, nparts
        except Exception as exc:
            return sha, None, str(exc), nparts

    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as ex:
        futs = [ex.submit(_run, item) for item in todo]
        for fut in as_completed(futs):
            sha, rec, err, nparts = fut.result()
            with lock:
                if rec is not None and not rec.get("corrupt_pdf"):
                    records[sha] = rec
                    done_cnt += 1
                    if done_cnt % 5 == 0 or done_cnt == len(todo):
                        _atomic_save(args.out, state)
                    if (
                        done_cnt % 10 == 0
                        or done_cnt <= 5
                        or not rec["filename_matches_content"]
                        or done_cnt == len(todo)
                    ):
                        pins_total = sum(len(pk.get("pinout", [])) for pk in rec.get("packages", []))
                        print(
                            f"[{done_cnt}/{len(todo)}] OK {sha[:12]} ({nparts}p): "
                            f"mpn={rec['mpn']!r} mfr={rec['manufacturer']!r} pkgs={len(rec['packages'])} "
                            f"pins={pins_total} notes={len(rec['engineering_notes'])} match={rec['filename_matches_content']} ({time.perf_counter() - t0:.1f}s)",
                            flush=True,
                        )
                else:
                    if rec:
                        err = rec["mismatch_reason"]
                        records.setdefault(sha, rec)
                    err_cnt += 1
                    print(f"[ERR] {sha[:12]} ({nparts}p): {err}", flush=True)

    _atomic_save(args.out, state)
    total_covered = sum(len(parts_by_sha.get(s, [])) for s in records)
    print(
        f"attempted={len(todo)}, completed={done_cnt}, failed={err_cnt}, skipped={len(all_shas) - len(todo)}, total_cached_pdfs={len(records)}/{len(pdf_by_sha)}, parts_covered={total_covered}",
        flush=True,
    )
    return 0 if err_cnt == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
