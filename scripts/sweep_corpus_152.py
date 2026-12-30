"""Inventory the English EasyEDA corpus and run strict B1/B2/B3 in disposable processes."""

from __future__ import annotations

import argparse
import importlib.metadata
import csv
import io
import json
import os
import platform
import re
import resource
import subprocess
import sys
import time
import traceback
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from hashlib import sha256
from pathlib import Path
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "src")]
STAGES = ("B1", "B2", "B3")
# Broad screening by reference family. Keep raw fields for ambiguous identities.
FAMILIES = {
    "active": "U IC MCU ADC DAC DSP CPU FPGA PC M N OLED LCD",
    "power": "Q D T BR IPM F K RLY MOS ZD VD V TVS LED BAT BT DC",
    "pdn": "C CY CX CE CB CD CS EC L FB BEAD FL R RN RP RV",
    "rf": "RF ANT AE X Y XTAL OSC",
}
PREFIX = {p: family for family, names in FAMILIES.items() for p in names.split()}
FIELDS = ("Manufacturer Part", "Name", "Value")


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def rows(raw):
    return list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))))


def parts_inventory(bom, catalog):
    """An exact identifier hit is not proof of a package or model match."""
    candidates = {}
    unresolved = []
    excluded = []
    for row in bom:
        ref = row["Designator"]
        family = PREFIX.get(re.split(r"\d", ref.upper())[0])
        fields = {k: row.get(k, "").strip() for k in FIELDS}
        evidence = dict(ref=ref, fields=fields, footprint=row.get("Footprint"), family=family)
        values = {
            k: v.upper()
            for k, v in fields.items()
            if v and v.upper() not in {"~", "-", "NC", "DNP", "N/A"} and not v.startswith("=")
        }
        hits = {v for v in values.values() if v in catalog}
        evidence["catalog_hits_by_field"] = {k: v for k, v in values.items() if v in hits}
        if not family:
            excluded.append(evidence)
            continue
        # Values like 10uF and 0402 are not manufacturer identifiers.
        key = next(
            (
                v
                for field, v in values.items()
                if v in hits
                or (field == "Manufacturer Part" and re.search(r"\d", v) and re.search(r"[A-Z]", v))
                or re.fullmatch(r"(?:[A-Z]+[A-Z0-9./+_-]*\d|[12]N\d)[A-Z0-9./+_-]+", v)
            ),
            None,
        )
        if not key:
            unresolved.append(evidence)
            continue
        candidates.setdefault(key, []).append(evidence)
    return dict(mpn_candidates=candidates, unresolved=unresolved, outside_screen=excluded)


def native_metadata(raw):
    """Read PCB-level records even when B1 rejects the design. No footprint expansion."""
    boards = []
    current = None
    for line in raw.decode("utf-8-sig").splitlines():
        if not line.strip():
            continue
        header, payload = line.strip().split("||", 1)
        h = json.loads(header)
        kind = h["type"]
        if kind == "DOCHEAD":
            current = None
            if json.loads(payload.rstrip("|"))["docType"] == "PCB":
                current = {}
                boards.append(current)
        elif current is not None and kind in {
            "LAYER",
            "LAYER_PHYS",
            "VIA",
            "PAD",
            "LINE",
            "ARC",
            "FILL",
            "POLY",
            "POUR",
            "POURED",
            "TEARDROP",
        }:
            key = kind, h.get("id") or len(current)
            ticket = h.get("ticket", 0)
            if key not in current or ticket >= current[key][0]:
                body = None if h.get("deleted") else json.loads(payload.rstrip("|") or "null")
                current[key] = ticket, body
    for doc in boards:
        enabled, dielectric = set(), {}
        records = Counter()
        for (kind, sid), (_, body) in doc.items():
            if body is None:
                continue
            records[kind] += 1
            if kind in ("LAYER", "LAYER_PHYS"):
                lid = json.loads(sid)[1]
                if (lid in (1, 2) or 15 <= lid <= 46) and (kind == "LAYER_PHYS" or body.get("use")):
                    enabled.add(lid)
                if kind == "LAYER_PHYS" and 361 <= lid <= 392:
                    er = body.get("permittivity")
                    dielectric[str(lid)] = round(er * 1e6) if er else None
            elif kind == "PAD" and body.get("hole"):
                records["drilled_pad"] += 1
            elif kind == "FILL" and body.get("layerId") == 12:
                records["slot_fill"] += 1
        yield dict(
            copper_layer_ids=sorted(enabled),
            er_ppm_by_layer=dielectric,
            vias=records["VIA"],
            pcb_records=records,
        )


def inventory(data, catalog):
    """Count independent PCB exports before B1 so a failed import cannot shrink the denominator."""
    directory = data / "boards/corpus_152_en"
    index = {r["Archive"]: r for r in rows((directory / "Project_Index_EN.csv").read_bytes())}
    tasks = []
    for path in sorted(directory.rglob("*.zip")):
        entry = index[path.relative_to(directory).as_posix()]
        source = dict(archive_relpath=path.relative_to(data).as_posix(), archive_sha256=digest(path))
        if source["archive_sha256"] != entry["SHA256"]:
            raise ValueError(f"Archive digest mismatch: {path}")
        with ZipFile(path) as z:
            files = sorted(z.namelist())
            projects = [f for f in files if f.lower().endswith(".epro2")]
            boards = []
            for member in projects:
                with ZipFile(io.BytesIO(z.read(member))) as project:
                    (document,) = [n for n in project.namelist() if n.lower().endswith(".epru")]
                    native = list(native_metadata(project.read(document)))
                root = Path(member).parent.parent
                exports = [
                    f
                    for f in files
                    if Path(f).parent == root / "Native_Project/pcb" and f.lower().endswith(".epcb2")
                ]
                if len(native) != len(exports):
                    raise ValueError(f"PCB document/export disagreement: {member}")
                pages = [
                    f
                    for f in files
                    if Path(f).is_relative_to(root) and re.fullmatch(r"Schematic_.*\.png", Path(f).name)
                ]
                conn = str(root / "Assembly/Connectivity_EN.csv")
                links = rows(z.read(conn)) if conn in files else None
                for ordinal, export in enumerate(exports, 1):
                    pcb = f"PCB_{ordinal:02d}"
                    bom_path = str(root / f"Assembly/BOM_{pcb}_EN.csv")
                    bom = rows(z.read(bom_path)) if bom_path in files else None
                    selected = [r for r in links or [] if not r.get("Board") or r["Board"] == pcb]
                    boards.append(
                        dict(
                            **source,
                            project_member=member,
                            document=document,
                            pcb_ordinal=ordinal,
                            pcb_export=export,
                            native_pcb=native[ordinal - 1],
                            project_index=entry,
                            schematic_png_count=len(pages),
                            schematic_members=pages,
                            connectivity_member=conn if links is not None else None,
                            connectivity_links=len(selected) if links is not None else None,
                            bom_member=bom_path if bom is not None else None,
                            bom_rows=len(bom) if bom is not None else None,
                            **parts_inventory(bom or [], catalog),
                        )
                    )
            if len(boards) != int(entry["PCBs"]):
                raise ValueError(f"Index/export count disagreement: {path}")
            for i, board in enumerate(boards):
                board.update(import_index=i, archive_pcb_count=len(boards))
                tasks.append(board)
    return tasks


def b1_metadata(board):
    assumed = {
        i
        for a in board.preflight_audit
        if a.code == "ASSUMED_DIELECTRIC" and "er=" in a.detail
        for i in a.affected_ids
    }
    layers = board.stackup.layers
    dielectric = [
        dict(
            layer_id=layer.layer_id,
            er_ppm=layer.er_ppm,
            assumed=layer.layer_id in assumed,
            tan_delta_ppm=layer.tan_delta_ppm,
        )
        for layer in layers
        if layer.kind == "dielectric"
    ]
    return dict(
        board_id=board.board_id,
        active_copper_layers=sum(layer.kind == "copper" for layer in layers),
        dielectric=dielectric,
        er_ppm_present=bool(dielectric) and all(d["er_ppm"] for d in dielectric),
        er_ppm_assumed=bool(assumed),
        milled_slots=len(board.outline.milled_slots),
        drills=len(board.drills),
        vias=sum(d.kind == "via" for d in board.drills),
        copper_primitives=len(board.copper),
        components=len(board.components),
        expected_links=len(board.contract.expected_net_pins),
        audit=[a.model_dump() for a in board.preflight_audit],
        fab_rules=board.fab_rules.model_dump(),
    )


def unrated_diagnostics(board, canonical, error):
    """Preserve H-08 and collect independent findings without making a voltage declaration."""
    from buildability.connectivity import check_connectivity
    from buildability.dfm_checker import check_dfm
    from buildability.rf_keepouts import check_rf_keepouts

    findings = {"insulation": dict(verdict="INCONCLUSIVE", error=error.to_dict())}
    for domain, check in (
        ("connectivity", check_connectivity),
        ("dfm", check_dfm),
        ("rf_keepouts", check_rf_keepouts),
    ):
        try:
            findings[domain] = check(board, canonical).model_dump()
        except Exception as exc:
            findings[domain] = dict(
                verdict="INCONCLUSIVE",
                exception=type(exc).__name__,
                error=str(exc),
                traceback=traceback.format_exc(),
            )
    return findings


def child(path, task):
    """Emit each completed phase immediately, including evidence preceding a timeout or native crash."""
    from buildability.checker import check_buildability
    from geometry_compiler.compiler import compile_board, decode_board_ir
    from preflight_library.easyeda_importer import import_easyeda_project_to_board_irs
    from schemas.board_ir import dumps_canonical_board_ir
    from schemas.errors import AssumptionViolation, CandidateViolation, HypothesisId, SimulatorError

    def emit(**fields):
        high = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        print(
            json.dumps(
                dict(
                    stage=stage,
                    wall_s=time.monotonic() - start,
                    peak_rss_bytes=high if sys.platform == "darwin" else high * 1024,
                    **fields,
                ),
                default=str,
            ),
            flush=True,
        )

    stage = "B1"
    start = time.monotonic()
    try:
        boards = import_easyeda_project_to_board_irs(path)
        if len(boards) != task["archive_pcb_count"]:
            raise ValueError(f"Importer returned {len(boards)} PCBs")
        board = boards[task["import_index"]]
        if len(boards) > 1:
            expected = f"{path.stem}/{path.name}/{task['project_member']}/{task['document']}/PCB_{task['pcb_ordinal']:02d}"
            if board.board_id != expected:
                raise ValueError(f"Importer order mismatch: {board.board_id} vs {expected}")
        raw = dumps_canonical_board_ir(board)
        emit(verdict="VERIFIED", ir_sha256=sha256(raw).hexdigest(), ir_bytes=len(raw), **b1_metadata(board))
        del board, boards
        stage = "B2"
        start = time.monotonic()
        board = decode_board_ir(raw)
        del raw
        canonical = compile_board(board)
        emit(
            verdict="VERIFIED",
            cw=canonical.topology.cw_h1_witness.model_dump(),
            dc=canonical.solver_views.dc_view.witness.model_dump(),
        )
        stage = "B3"
        start = time.monotonic()
        try:
            facts = check_buildability(board, canonical)
        except AssumptionViolation as exc:
            if exc.hypothesis_id != HypothesisId.H08:
                raise
            hold = dict(verdict="INCONCLUSIVE", exception=type(exc).__name__, error=exc.to_dict())
            emit(**hold)
            emit(**hold, independent_checks=True, facts=unrated_diagnostics(board, canonical, exc))
            return
        emit(verdict=facts.overall_verdict, facts=facts.model_dump(exclude={"all_violations"}))
    except Exception as exc:
        emit(
            verdict="FAILED" if isinstance(exc, CandidateViolation) else "INCONCLUSIVE",
            exception=type(exc).__name__,
            error=exc.to_dict() if isinstance(exc, SimulatorError) else str(exc),
            traceback=traceback.format_exc(),
        )


def isolated(data, task, timeout):
    # A Future timeout alone cannot stop a GEOS call or isolate an OOM from the pool.
    keys = ("project_member", "document", "pcb_ordinal", "import_index", "archive_pcb_count")
    args = [
        sys.executable,
        __file__,
        "--child",
        str(data / task["archive_relpath"]),
        json.dumps({k: task[k] for k in keys}),
    ]
    start = time.monotonic()
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    timed_out = False
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        proc.kill()
        stdout, stderr = proc.communicate()
    result = dict(elapsed_s=time.monotonic() - start, returncode=proc.returncode)
    if stderr:
        result["stderr"] = stderr.decode(errors="replace")
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
            result[event.pop("stage")] = event
        except (ValueError, KeyError):
            result["invalid_output"] = line.decode(errors="replace")
    interrupted = "B3" not in result and not any("exception" in result.get(s, {}) for s in STAGES)
    if timed_out or proc.returncode or "invalid_output" in result or interrupted:
        stage = next((s for s in STAGES if s not in result), "worker")
        result[stage] = dict(verdict="INCONCLUSIVE", exception="timeout" if timed_out else "worker_exit")
    return result


def summarize(boards, catalog):
    counts = Counter(b["bucket"] for b in boards)
    worker_errors = sum(
        b["B1"]["verdict"] != "SKIPPED" and (b.get("returncode") != 0 or "worker" in b) for b in boards
    )
    by_stage = {}
    for stage in STAGES:
        events = [b[stage] for b in boards]
        skipped = sum(e["verdict"] == "SKIPPED" for e in events)
        errors = sum("exception" in e for e in events)
        by_stage[stage] = dict(
            requested=len(events),
            attempted=len(events) - skipped,
            completed=len(events) - skipped - errors,
            failed=errors,
            skipped=skipped,
            verdicts=Counter(e["verdict"] for e in events),
        )
    ids = sorted({m for b in boards for m in b["mpn_candidates"]})
    field_hits = {
        hit
        for b in boards
        for items in b["mpn_candidates"].values()
        for row in items
        for hit in row["catalog_hits_by_field"].values()
    }
    imported = [b["B1"] for b in boards if "dielectric" in b["B1"]]
    rules = Counter(
        v["rule_id"]
        for b in boards
        for domain in ("connectivity", "insulation", "rf_keepouts", "dfm")
        for v in b["B3"].get("facts", {}).get(domain, {}).get("violations", [])
    )
    return dict(
        total=len(boards),
        verified=counts["verified"],
        failed=counts["failed"],
        quarantined=counts["quarantined"],
        stages=by_stage,
        native_pcb_count=sum("native_pcb" in b for b in boards),
        native_er_record_present=sum(any(b["native_pcb"]["er_ppm_by_layer"].values()) for b in boards),
        geometry_counts_unavailable=len(boards) - len(imported),
        board_coverage=dict(
            requested=len(boards),
            attempted=by_stage["B1"]["attempted"],
            completed=by_stage["B1"]["attempted"] - worker_errors,
            failed=worker_errors,
            skipped=by_stage["B1"]["skipped"],
        ),
        exceptions=Counter(
            e["exception"] for b in boards for s in (*STAGES, "worker") if "exception" in (e := b.get(s, {}))
        ),
        domain_verdicts={
            domain: Counter(
                b["B3"].get("facts", {}).get(domain, {}).get("verdict", "SKIPPED") for b in boards
            )
            for domain in ("connectivity", "insulation", "dfm", "rf_keepouts")
        },
        assumed_or_missing_er=sum(b["er_ppm_assumed"] or not b["er_ppm_present"] for b in imported),
        bom_rows=sum(b["bom_rows"] or 0 for b in boards),
        excluded_rows=sum(len(b["outside_screen"]) for b in boards),
        unresolved_rows=sum(len(b["unresolved"]) for b in boards),
        catalog_hits_all_fields=sorted(field_hits),
        critical_families={
            family: sorted(
                {
                    key
                    for b in boards
                    for key, items in b["mpn_candidates"].items()
                    if any(row["family"] == family for row in items)
                }
            )
            for family in FAMILIES
        },
        named_boards={
            code: [
                dict(
                    key=[
                        b[k] for k in ("archive_relpath", "archive_sha256", "project_member", "pcb_ordinal")
                    ],
                    verdict=b["verdict"],
                    bucket=b["bucket"],
                )
                for b in boards
                if Path(b["archive_relpath"]).name.startswith(code + "-")
            ]
            for code in ("L2-21", "L2-50", "L4-110", "L4-120", "L6-150", "L6-151")
        },
        violation_instances=rules,
        diagnostic_holds=sum(b["B3"].get("independent_checks", False) for b in boards),
        error_codes=Counter(
            event["error"]["code"]
            for b in boards
            for stage in STAGES
            if isinstance((event := b[stage]).get("error"), dict)
        ),
        unique_mpn_candidates=len(ids),
        catalog_matches={m: catalog[m] for m in ids if m in catalog},
        missing_candidates=[m for m in ids if m not in catalog],
        bom_present=sum(b["bom_rows"] is not None for b in boards),
        dielectric_coverage=len(imported),
        er_ppm_present=sum(b["er_ppm_present"] for b in imported),
        er_ppm_assumed=sum(b["er_ppm_assumed"] for b in imported),
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--workers", type=int, choices=range(1, 5), default=4)
    parser.add_argument("--timeout", type=int, default=1800)
    args = parser.parse_args()
    data = args.data_dir.resolve()
    manifest = data / "parts_library/catalog_manifest.json"
    catalog = defaultdict(list)
    for entry in json.loads(manifest.read_bytes())["entries"]:
        catalog[entry["mpn"].strip().upper()].append(entry)
    tasks = inventory(data, catalog)
    identity = ("archive_relpath", "archive_sha256", "project_member", "pcb_ordinal")
    if (
        len({t["archive_relpath"] for t in tasks}) != 152
        or len(tasks) != 155
        or len({tuple(t[k] for k in identity) for t in tasks}) != len(tasks)
    ):
        raise ValueError("Expected 152 ZIPs and 155 distinct PCB keys")
    git = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    sources = {
        str(p.relative_to(ROOT)): digest(p)
        for folder in (
            "schemas",
            "src/geometry_compiler",
            "src/common_primitives",
            "src/preflight_library",
            "src/buildability",
        )
        for p in sorted((ROOT / folder).rglob("*.py"))
    }
    sources["scripts/sweep_corpus_152.py"] = digest(Path(__file__))
    common = Path(
        subprocess.check_output(
            ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=ROOT, text=True
        ).strip()
    ).parent
    native = next(
        (
            p
            for p in (
                [Path(os.environ["CLIPPER2_LIB_PATH"])]
                if os.environ.get("CLIPPER2_LIB_PATH")
                else [Path("/opt/clipper2/libclipper2_nm.so")]
                + [
                    root / f".local/native/libclipper2_nm.{ext}"
                    for root in (ROOT, common)
                    for ext in ("so", "dylib")
                ]
            )
            if p.is_file()
        ),
        None,
    )
    report = dict(
        native_path=str(native),
        native_sha256=digest(native) if native else None,
        packages={pkg: importlib.metadata.version(pkg) for pkg in ("pydantic", "numpy", "shapely", "scipy")},
        data_dir=str(data),
        output=str(args.out.resolve()),
        git=git,
        worktree_changes=subprocess.check_output(
            ["git", "status", "--short"], cwd=ROOT, text=True
        ).splitlines(),
        source_sha256=sources,
        host=platform.platform(),
        python=sys.version,
        workers=args.workers,
        timeout_s=args.timeout,
        config="B1 defaults (UNSPECIFIED), strict decode, compile_board defaults (12 sides, H-05 required), B3 defaults",
        identity=identity,
        archives=152,
        manifest=str(manifest),
        ordinal_base=1,
        manifest_sha256=digest(manifest),
        project_index_sha256=digest(data / "boards/corpus_152_en/Project_Index_EN.csv"),
        families=FAMILIES,
        thread_limits={"OPENBLAS_NUM_THREADS": 1, "OMP_NUM_THREADS": 1, "MKL_NUM_THREADS": 1},
        duplicate_rule="One record per distinct source key. One candidate per screened BOM row, deduplicated by uppercase identifier within and across boards.",
        schematic_scope="Project pages shared by its PCBs. Connectivity rows filtered by PCB ordinal or blank Board.",
        verdict_rule="Candidate errors or verified negative findings in any B3 domain are failed. Otherwise exceptions and B3 INCONCLUSIVE are quarantined. H-08 never certifies insulation.",
        match="Trimmed uppercase exact MPN; Name/Value fallback candidates need review. No package inference.",
        accounting="Board coverage counts returned worker records. Stage failed counts exceptions, completed includes negative findings. Independent diagnostic checks preserve the original H-08 hold.",
        native_scope="Latest PCB document records per type and ID. Excludes footprint expansion. Only B1 provides physical totals for milled slots, drills and copper primitives. Missing physical counts are unknown.",
    )
    os.environ.update(OPENBLAS_NUM_THREADS="1", OMP_NUM_THREADS="1", MKL_NUM_THREADS="1")
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(isolated, data, task, args.timeout): task for task in reversed(tasks)}
        for i, future in enumerate(as_completed(futures), 1):
            task = futures[future]
            try:
                task.update(future.result())
            except Exception:
                task["worker"] = dict(verdict="INCONCLUSIVE", exception="pool", error=traceback.format_exc())
            verdict = "INCONCLUSIVE"
            for stage in STAGES:
                if stage in task:
                    verdict = task[stage]["verdict"]
                else:
                    task[stage] = dict(verdict="SKIPPED")
            if task["B3"].get("independent_checks") and any(
                fact["verdict"] == "FAILED" for fact in task["B3"]["facts"].values()
            ):
                verdict = "FAILED"
            task["verdict"] = "INCONCLUSIVE" if "worker" in task else verdict
            task["bucket"] = {"VERIFIED": "verified", "FAILED": "failed"}.get(task["verdict"], "quarantined")
            print(i, task["archive_relpath"], task["pcb_ordinal"], task["verdict"], flush=True)
    report.update(summary=summarize(tasks, catalog), boards=tasks)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    if sys.argv[1:2] == ["--child"]:
        child(Path(sys.argv[2]), json.loads(sys.argv[3]))
    else:
        main()
