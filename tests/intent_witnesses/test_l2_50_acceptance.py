"""Milestone 1 black-box acceptance witness suite (SPEC_L2_50_ACCEPTANCE.md).

Strictly black-box and assumption-free: exercises ONLY the public offline
importers, strict Canonical JSON BoardIR boundary, and stateless B6 Docker
supervisor against real boards (L2-50, B12, atx/padne) and the verified parts
library. Zero internal solver or hypothesis-ID imports.
"""

from __future__ import annotations

import ast
import json
import math
import os
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

import numpy as np
import pytest

from preflight_library.easyeda_importer import import_easyeda_to_board_ir
from preflight_library.kicad_gerber_importer import import_kicad_pcb_to_board_ir
from preflight_library.parts_query import load_catalog, query_parts
from preflight_library.preflight_audit import Terminals
from schemas.board_ir import (
    BoardIR,
    CopperPrimitive,
    DcRailContract,
    PointNm,
    SensePairSpec,
    dumps_canonical_board_ir,
)
from schemas.errors import SkipReason, Verdict
from schemas.interfaces import SimulationRequestConfig
from supervisor.runner import simulate_board_bytes
from supervisor.worker_pool import shared_pool

ROOT = Path(__file__).resolve().parents[2]
DATA = ROOT / "pcb-data"
L2_50_PATH = DATA / "boards/milestone1/l2_50.epro2"
B12_PATH = DATA / "boards/milestone1/col42_b12_l2_25_oled.epro2"
EX_10601_SPEC = DATA / "redteam_fixtures/ex_10601_l2_50_spec.json"
PADNE_DIR = DATA / "hardware_benchmarks/atx_padne/pilot"
PARTS_DIR = DATA / "parts_library"

DOCKER_IMAGE = os.environ.get("PCB_SIM_DOCKER_IMAGE", "blank-slate-pcb-sim:m1")
COLIMA_SOCK = Path.home() / ".colima/pcb-verifier/docker.sock"


def _docker_host() -> str | None:
    explicit = os.environ.get("PCB_SIM_DOCKER_HOST")
    if explicit is not None:
        return explicit or None
    if os.environ.get("DOCKER_HOST"):
        return os.environ["DOCKER_HOST"]
    if sys.platform == "darwin" and COLIMA_SOCK.exists():
        return f"unix://{COLIMA_SOCK}"
    return None


def _docker_available() -> bool:
    env = dict(os.environ)
    host = _docker_host()
    if host:
        env["DOCKER_HOST"] = host
    try:
        res = subprocess.run(
            ["docker", "image", "inspect", DOCKER_IMAGE, "--format", "{{.Id}}"],
            capture_output=True,
            timeout=5,
            env=env,
        )
        return res.returncode == 0
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False


def _exec_mode() -> tuple[str, str | None]:
    forced = os.environ.get("PCB_SIM_EXEC_MODE")
    host = _docker_host()
    if forced:
        return forced, host if forced == "docker" else None
    if _docker_available():
        return "docker", host
    pytest.skip("Offline Docker image blank-slate-pcb-sim:m1 not available in this environment")


def _receipt_dir(tmp_path: Path) -> Path:
    env_dir = os.environ.get("PCB_SIM_RECEIPT_DIR")
    out = Path(env_dir) if env_dir else tmp_path
    out.mkdir(parents=True, exist_ok=True)
    return out


def _write_receipt(tmp_path: Path, name: str, payload: dict) -> None:
    out = _receipt_dir(tmp_path) / f"{name}.json"
    out.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _build_l2_50_board() -> BoardIR:
    spec = json.loads(EX_10601_SPEC.read_text(encoding="utf-8"))
    board, _ = import_easyeda_to_board_ir(
        L2_50_PATH,
        board_id="L2-50",
        explicit_voltage_mv={"GND": 0, "VCC5V": 5000, "VCC_12_4": 12000},
        voltage_regime="SELV_NO_BARRIER",
        selv_max_voltage_mv=12_000,
    )
    ports = Terminals(board)
    for rail_id, mv in (("VCC5V", 5000), ("VCC_12_4", 12000)):
        r = spec["rails"][rail_id]
        src = ports.bind(f"{r['source_pin']['refdes']}.{r['source_pin']['pin']}", "source")
        load = ports.bind(f"{r['load_pin']['refdes']}.{r['load_pin']['pin']}", "load")
        r1 = ports.bind(f"{r['return_source_pin']['refdes']}.{r['return_source_pin']['pin']}", "return")
        r2 = ports.bind(f"{r['return_load_pin']['refdes']}.{r['return_load_pin']['pin']}", "return")
        ports.contract.dc_rails.append(
            DcRailContract(
                rail_id=rail_id,
                supply_net_id=src.net_id,
                return_net_id=r1.net_id,
                source_terminals=[src.terminal_group_id],
                load_terminals=[load.terminal_group_id],
                return_terminals=[r1.terminal_group_id, r2.terminal_group_id],
                load_current_ua=1_000_000,
                source_voltage_mv=mv,
            )
        )
    return board.model_copy(update={"contract": ports.contract})


def _build_b12_board() -> BoardIR:
    board, _ = import_easyeda_to_board_ir(
        B12_PATH,
        board_id="B12-OLED",
        explicit_voltage_mv={"GND": 0, "3.3V": 3300},
        voltage_regime="SELV_NO_BARRIER",
    )
    net_names = {n.net_id: n.name for n in board.nets}
    gnd_id = next(nid for nid, name in net_names.items() if name.upper() == "GND")
    pwr_id = next(nid for nid, name in net_names.items() if name == "3.3V")

    def farthest_pins(nid: int) -> tuple[str, str]:
        pts = []
        for comp in board.components:
            seen_pins: set[str] = set()
            for pad in comp.pads:
                if pad.net_id == nid and pad.pin_number not in seen_pins:
                    seen_pins.add(pad.pin_number)
                    pts.append((f"{comp.refdes}.{pad.pin_number}", pad.center.x_nm, pad.center.y_nm))
        _, pin_a, pin_b = max(
            (math.hypot(a[1] - b[1], a[2] - b[2]), a[0], b[0])
            for i, a in enumerate(pts)
            for b in pts[i + 1 :]
        )
        return pin_a, pin_b

    ps, pl = farthest_pins(pwr_id)
    gr1, gr2 = farthest_pins(gnd_id)
    ports = Terminals(board)
    ts = ports.bind(ps, "source")
    tl = ports.bind(pl, "load")
    tr1 = ports.bind(gr1, "return")
    tr2 = ports.bind(gr2, "return")
    ports.contract.dc_rails.append(
        DcRailContract(
            rail_id="3.3V",
            supply_net_id=pwr_id,
            return_net_id=gnd_id,
            source_terminals=[ts.terminal_group_id],
            load_terminals=[tl.terminal_group_id],
            return_terminals=[tr1.terminal_group_id, tr2.terminal_group_id],
            load_current_ua=500_000,
            source_voltage_mv=3300,
        )
    )
    return board.model_copy(update={"contract": ports.contract})


def _parse_padne_readings(path: Path) -> dict[str, list[dict]]:
    text = path.read_text(encoding="utf-8")
    # Standard atx/padne test_set_1 port-to-testpoint mapping.
    ports_by_tp = {
        "TP61": 2,
        "TP63": 3,
        "TP65": 4,
        "TP67": 5,
        "TP34": 6,
        "TP36": 6,
        "TP30": 7,
        "TP32": 7,
        "TP26": 8,
        "TP28": 8,
        "TP22": 9,
        "TP24": 9,
        "TP18": 10,
        "TP20": 10,
        "TP14": 11,
        "TP16": 11,
        "TP10": 12,
        "TP12": 12,
        "TP3": 13,
        "TP4": 13,
        "TP6": 13,
        "TP8": 13,
        "TP38": 14,
        "TP40": 14,
        "TP41": 14,
        "TP42": 14,
        "TP44": 16,
        "TP45": 16,
        "TP46": 17,
        "TP47": 17,
        "TP59": 17,
        "TP48": 18,
        "TP49": 18,
        "TP58": 18,
        "TP50": 19,
        "TP51": 19,
        "TP57": 19,
        "TP52": 20,
        "TP53": 20,
        "TP54": 21,
        "TP56": 21,
    }
    tree = ast.parse(text)
    out: dict[str, list[dict]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values):
                if isinstance(k, ast.Constant) and isinstance(k.value, str) and k.value.startswith("test_set_1_"):
                    fab = k.value.removeprefix("test_set_1_")
                    rows = []
                    for sub in ast.walk(v):
                        if isinstance(sub, ast.Call) and getattr(sub.func, "id", None) in ("M", "Measurement"):
                            pos = ast.literal_eval(sub.args[0])
                            neg = ast.literal_eval(sub.args[1])
                            kw = {a.arg: ast.literal_eval(a.value) for a in sub.keywords}
                            val = kw.get("measured_v", ast.literal_eval(sub.args[2]) if len(sub.args) > 2 else None)
                            port = ports_by_tp[pos]
                            rows.append(
                                {
                                    "port": port,
                                    "tp_pos": pos,
                                    "tp_neg": neg,
                                    "measured_v": float(val),
                                    "via_cal": bool(kw.get("via_cal", False)),
                                    "is_resistor_chain": port >= 17,
                                }
                            )
                    if rows:
                        out[fab] = rows
    assert set(out) == {"aisler", "eurocircuits"}
    assert sum(len(v) for v in out.values()) == 74
    return out


def _build_padne_pure_copper_board(readings: dict[str, list[dict]]) -> BoardIR:
    board, _ = import_kicad_pcb_to_board_ir(
        PADNE_DIR / "design/test_set_1/test_set_1.kicad_pcb",
        board_id="atx_padne_pure_copper",
        explicit_voltage_mv={"GND": 0},
        voltage_regime="SELV_NO_BARRIER",
    )
    ports = Terminals(board)
    pure_ports = sorted({r["port"] for r in readings["aisler"] if not r["is_resistor_chain"]})
    for port in pure_ports:
        src = ports.bind(f"J4.{port}", "source")
        sink = ports.bind("J1.2", "load")
        ret = ports.bind("J1.2", "return")
        pairs = [
            SensePairSpec(
                label=f"{row['tp_pos']}-{row['tp_neg']}",
                pos_terminal_group_id=ports.bind(f"{row['tp_pos']}.1", "sense_pos").terminal_group_id,
                neg_terminal_group_id=ports.bind(f"{row['tp_neg']}.1", "sense_neg").terminal_group_id,
            )
            for row in readings["aisler"]
            if row["port"] == port
        ]
        ports.contract.dc_rails.append(
            DcRailContract(
                rail_id=f"J4.{port}",
                supply_net_id=src.net_id,
                return_net_id=ret.net_id,
                source_terminals=[src.terminal_group_id],
                load_terminals=[sink.terminal_group_id],
                return_terminals=[ret.terminal_group_id],
                sense_pairs=pairs,
                load_current_ua=1_000_000,
                source_voltage_mv=0,
            )
        )
    return board.model_copy(update={"contract": ports.contract})


def test_c1_intact_l2_50_and_3run_cold_replay(tmp_path: Path):
    """C1: Intact L2-50 verified connected, KCL/Joule <= 1e-7, E_total, render, 3-run cold 0.00000000 drift."""
    mode, host = _exec_mode()
    board = _build_l2_50_board()
    raw = dumps_canonical_board_ir(board)
    render_dir = _receipt_dir(tmp_path) / "l2_50_render"
    render_dir.mkdir(parents=True, exist_ok=True)

    cold_shas = []
    cold_dumps = []
    cold_rails = []
    cold_png_bytes = []
    first_bundle = None
    for run_idx in range(3):
        # Tear down any warm container so every run is a 100% cold container start.
        if mode == "docker":
            shared_pool(mode, DOCKER_IMAGE, host).close()
        run_render_dir = render_dir if run_idx == 0 else tmp_path / f"l2_50_render_cold_{run_idx}"
        run_render_dir.mkdir(parents=True, exist_ok=True)
        cfg = SimulationRequestConfig(
            via_polygon_sides=12,
            adaptive_max_passes=3,
            convergence_tol=1e-2,
            timeout_s=120.0,
            render_out_dir=str(run_render_dir),
        )
        bundle, tel = simulate_board_bytes(
            raw, config=cfg, execution_mode=mode, docker_image=DOCKER_IMAGE, docker_host=host
        )
        if first_bundle is None:
            first_bundle = bundle
        assert not bundle.infra_events
        assert not bundle.assumption_violations
        assert bundle.supervisor_token.network_disabled == (mode == "docker")
        assert bundle.supervisor_token.orphan_processes_detected == 0
        assert "build:connectivity" in bundle.accounting.verified_ids
        assert "build:insulation" in bundle.accounting.contract_excluded_ids
        assert bundle.accounting.skip_reasons.get("build:insulation") == SkipReason.NOT_APPLICABLE_SELV
        assert "dc:VCC5V" in bundle.accounting.verified_ids
        assert "dc:VCC_12_4" in bundle.accounting.verified_ids
        assert bundle.field_model is not None

        rail_summary = {}
        for r in bundle.field_model.dc_rails:
            assert r.verdict == Verdict.VERIFIED
            assert r.kcl_residual <= 1e-7
            assert r.joule_residual <= 1e-7
            assert r.loop_resistance_ohm > 0
            assert r.max_via_current_density_a_per_mm2 > 0
            assert len(r.via_currents) >= 800
            assert r.resistance_error_bounds is not None and r.resistance_error_bounds.e_total > 0
            assert r.voltage_drop_error_bounds is not None and r.voltage_drop_error_bounds.e_total > 0
            rail_summary[r.rail_id] = {
                "loop_resistance_ohm": r.loop_resistance_ohm,
                "supply_resistance_ohm": r.supply_resistance_ohm,
                "return_resistance_ohm": r.return_resistance_ohm,
                "voltage_drop_v": r.voltage_drop_v,
                "kcl_residual": r.kcl_residual,
                "joule_residual": r.joule_residual,
                "via_count": len(r.via_currents),
                "max_via_current_density_a_per_mm2": r.max_via_current_density_a_per_mm2,
                "e_numerical": r.resistance_error_bounds.e_numerical,
                "e_total": r.resistance_error_bounds.e_total,
            }
        cold_dumps.append(json.dumps(bundle.model_dump(mode="json"), sort_keys=True, separators=(",", ":")))
        cold_shas.append(tel.facts_bundle_sha256)
        cold_rails.append(rail_summary)
        cold_png_bytes.append((run_render_dir / "L2-50_board.png").read_bytes())

    # Exact 0.00000000 byte-identical replay across all 3 cold runs (including sealed SHA & PNG render).
    assert cold_dumps[0] == cold_dumps[1] == cold_dumps[2]
    assert cold_shas[0] == cold_shas[1] == cold_shas[2]
    assert cold_png_bytes[0] == cold_png_bytes[1] == cold_png_bytes[2]
    assert (render_dir / "L2-50_board.png").stat().st_size > 10_000
    assert (render_dir / "L2-50_board.html").stat().st_size > 1_000

    _write_receipt(
        tmp_path,
        "c1_intact_l2_50",
        {
            "platform_arch": first_bundle.receipt.platform_arch,
            "container_digest": first_bundle.receipt.container_digest,
            "board_ir_sha256": first_bundle.receipt.board_ir_sha256,
            "overall_verdict": first_bundle.overall_verdict.value,
            "verified_ids": list(first_bundle.accounting.verified_ids),
            "failed_ids": list(first_bundle.accounting.failed_ids),
            "held_ids": list(first_bundle.accounting.held_ids),
            "contract_excluded_ids": list(first_bundle.accounting.contract_excluded_ids),
            "cold_run_shas": cold_shas,
            "cold_replay_byte_identical": cold_dumps[0] == cold_dumps[1] == cold_dumps[2],
            "rails": cold_rails[0],
            "render_files": sorted(p.name for p in render_dir.iterdir()),
        },
    )


def test_c2_harmless_geometric_rewrite_l2_50(tmp_path: Path):
    """C2: Collinear track split + cyclic pour vertex rotation preserves topology and R within E_numerical."""
    mode, host = _exec_mode()
    base = _build_l2_50_board()
    cfg = SimulationRequestConfig(via_polygon_sides=12, adaptive_max_passes=3, convergence_tol=1e-2, timeout_s=120.0)
    b0, _ = simulate_board_bytes(
        dumps_canonical_board_ir(base), config=cfg, execution_mode=mode, docker_image=DOCKER_IMAGE, docker_host=host
    )

    # Rewrite intact L2-50: split collinear tracks at exact integer midpoints and rotate polygon rings.
    rewritten_copper: list[CopperPrimitive] = []
    next_id = max(c.primitive_id for c in base.copper) + 1
    tracks_split = 0
    polygons_rotated = 0
    for prim in base.copper:
        if prim.kind == "track" and prim.start is not None and prim.end is not None:
            dx = prim.end.x_nm - prim.start.x_nm
            dy = prim.end.y_nm - prim.start.y_nm
            if dx % 2 == 0 and dy % 2 == 0 and (dx != 0 or dy != 0) and tracks_split < 50:
                mid = PointNm(x_nm=prim.start.x_nm + dx // 2, y_nm=prim.start.y_nm + dy // 2)
                rewritten_copper.append(prim.model_copy(update={"end": mid}))
                rewritten_copper.append(prim.model_copy(update={"primitive_id": next_id, "start": mid}))
                next_id += 1
                tracks_split += 1
                continue
        if prim.polygon and len(prim.polygon) >= 4:
            shift = 1
            rewritten_copper.append(prim.model_copy(update={"polygon": prim.polygon[shift:] + prim.polygon[:shift]}))
            polygons_rotated += 1
            continue
        rewritten_copper.append(prim)

    assert tracks_split >= 20
    assert polygons_rotated >= 2
    rewritten = base.model_copy(update={"copper": rewritten_copper})
    b1, _ = simulate_board_bytes(
        dumps_canonical_board_ir(rewritten),
        config=cfg,
        execution_mode=mode,
        docker_image=DOCKER_IMAGE,
        docker_host=host,
    )

    assert not b1.infra_events and not b1.assumption_violations
    assert b0.accounting.verified_ids == b1.accounting.verified_ids
    assert b0.accounting.failed_ids == b1.accounting.failed_ids
    assert b0.build_facts.connectivity.verdict == b1.build_facts.connectivity.verdict == Verdict.VERIFIED
    assert len(b0.build_facts.dfm.violations) == len(b1.build_facts.dfm.violations)

    deltas = {}
    r0_map = {r.rail_id: r for r in b0.field_model.dc_rails}
    r1_map = {r.rail_id: r for r in b1.field_model.dc_rails}
    for rail_id, r0 in r0_map.items():
        r1 = r1_map[rail_id]
        diff = abs(r1.loop_resistance_ohm - r0.loop_resistance_ohm)
        e_num = r0.resistance_error_bounds.e_numerical
        assert diff <= e_num, f"{rail_id}: rewrite drift {diff} > E_numerical {e_num}"
        deltas[rail_id] = {"base_ohm": r0.loop_resistance_ohm, "rewritten_ohm": r1.loop_resistance_ohm, "abs_diff_ohm": diff, "e_numerical_ohm": e_num}

    _write_receipt(
        tmp_path,
        "c2_harmless_rewrite",
        {"tracks_split": tracks_split, "polygons_rotated": polygons_rotated, "deltas": deltas},
    )


@pytest.mark.parametrize("severed_rail", ["VCC_12_4", "VCC5V"])
def test_c3_ex_10601_severed_rail_vias(tmp_path: Path, severed_rail: str):
    """C3: Deleting EX-10601 vias triggers fatal CV-OPEN and SKIPPED_BY_CONNECTIVITY_FAILURE."""
    mode, host = _exec_mode()
    spec = json.loads(EX_10601_SPEC.read_text(encoding="utf-8"))
    delete_ids = set(spec["rails"][severed_rail]["delete_via_ids"])
    sibling_rail = "VCC5V" if severed_rail == "VCC_12_4" else "VCC_12_4"

    base = _build_l2_50_board()
    kept_drills = [d for d in base.drills if d.source_id not in delete_ids]
    assert len(base.drills) - len(kept_drills) == len(delete_ids)
    severed = base.model_copy(update={"drills": kept_drills})

    cfg = SimulationRequestConfig(via_polygon_sides=12, adaptive_max_passes=3, convergence_tol=1e-2, timeout_s=120.0)
    bundle, _ = simulate_board_bytes(
        dumps_canonical_board_ir(severed),
        config=cfg,
        execution_mode=mode,
        docker_image=DOCKER_IMAGE,
        docker_host=host,
    )

    assert not bundle.infra_events
    assert not bundle.assumption_violations
    assert bundle.overall_verdict == Verdict.FAILED
    assert "build:connectivity" in bundle.accounting.failed_ids
    assert f"dc:{severed_rail}" not in bundle.accounting.verified_ids
    assert bundle.accounting.skip_reasons[f"dc:{severed_rail}"] == SkipReason.SKIPPED_BY_CONNECTIVITY_FAILURE
    assert f"dc:{sibling_rail}" in bundle.accounting.verified_ids

    statuses = {s.rail_id: s for s in bundle.build_facts.connectivity.rail_statuses}
    assert statuses[severed_rail].verdict == Verdict.FAILED
    assert not statuses[severed_rail].source_to_load_connected
    assert statuses[severed_rail].disconnected_terminal_group_ids
    assert any(v["code"] == "CV-OPEN" and v["severity"] == "fatal" for v in bundle.candidate_violations)
    assert statuses[sibling_rail].verdict == Verdict.VERIFIED

    _write_receipt(
        tmp_path,
        f"c3_ex_10601_{severed_rail}",
        {
            "severed_rail": severed_rail,
            "vias_deleted": len(delete_ids),
            "overall_verdict": bundle.overall_verdict.value,
            "skip_reasons": {k: v.value for k, v in bundle.accounting.skip_reasons.items()},
            "verified_ids": bundle.accounting.verified_ids,
            "disconnected_terminals": statuses[severed_rail].disconnected_terminal_group_ids,
        },
    )


def test_c4_forced_native_hang_and_outage(tmp_path: Path):
    """C4: Forced hang and unavailable solver killed cleanly with 0 zombies and explicit IV-OUTAGE."""
    mode, host = _exec_mode()
    raw = dumps_canonical_board_ir(_build_l2_50_board())

    # 1. Forced hang -> external OS kill switch + 0 zombies + IV-OUTAGE
    cfg_hang = SimulationRequestConfig(timeout_s=0.6, fault_injection="hang_dc_2d")
    t0 = time.perf_counter()
    b_hang, _ = simulate_board_bytes(
        raw, config=cfg_hang, execution_mode=mode, docker_image=DOCKER_IMAGE, docker_host=host
    )
    hang_wall_s = time.perf_counter() - t0
    assert b_hang.overall_verdict == Verdict.FAILED
    assert b_hang.supervisor_token.orphan_processes_detected == 0
    assert any(e.code == "IV-OUTAGE" and e.worker_killed_cleanly and e.zombies_remaining == 0 for e in b_hang.infra_events)
    assert b_hang.accounting.skip_reasons["dc:VCC5V"] == SkipReason.INFRA_OUTAGE
    assert b_hang.accounting.skip_reasons["dc:VCC_12_4"] == SkipReason.INFRA_OUTAGE
    assert not b_hang.metrics

    # 2. Forced unavailable DC solver -> IV-OUTAGE, zero fake metrics
    cfg_unavail = SimulationRequestConfig(timeout_s=15.0, fault_injection="unavailable_dc_2d")
    b_unavail, _ = simulate_board_bytes(
        raw, config=cfg_unavail, execution_mode=mode, docker_image=DOCKER_IMAGE, docker_host=host
    )
    assert b_unavail.overall_verdict == Verdict.FAILED
    assert any(e.code == "IV-OUTAGE" for e in b_unavail.infra_events)
    assert b_unavail.accounting.skip_reasons["dc:VCC5V"] == SkipReason.INFRA_OUTAGE
    assert not b_unavail.metrics

    _write_receipt(
        tmp_path,
        "c4_hang_and_outage",
        {
            "hang_wall_s": round(hang_wall_s, 3),
            "hang_zombies": b_hang.supervisor_token.orphan_processes_detected,
            "hang_events": [e.model_dump(mode="json") for e in b_hang.infra_events],
            "unavail_events": [e.model_dump(mode="json") for e in b_unavail.infra_events],
        },
    )


def test_c5_malformed_non_canonical_inputs_rejected_fast(tmp_path: Path):
    """C5: Float coord, unknown field, duplicate key, duplicate net ID, missing domain rejected <= 200 ms."""
    mode, host = _exec_mode()
    valid_dict = {
        "schema_version": "board_ir.v1",
        "board_id": "c5-base",
        "source_format": "synthetic",
        "stackup": {
            "layers": [
                {"layer_id": 1, "name": "Top", "kind": "copper", "thickness_nm": 35000, "z_bottom_nm": 1565000},
                {"layer_id": 2, "name": "Core", "kind": "dielectric", "thickness_nm": 1530000, "z_bottom_nm": 35000},
                {"layer_id": 3, "name": "Bot", "kind": "copper", "thickness_nm": 35000, "z_bottom_nm": 0},
            ]
        },
        "outline": {
            "outer_ring": [
                {"x_nm": 0, "y_nm": 0},
                {"x_nm": 10000000, "y_nm": 0},
                {"x_nm": 10000000, "y_nm": 10000000},
                {"x_nm": 0, "y_nm": 10000000},
            ]
        },
        "nets": [{"net_id": 1, "name": "VCC"}],
        "voltage_domains": {
            "voltage_regime": "SELV_NO_BARRIER",
            "domains": [
                {
                    "domain_id": 1,
                    "name": "3V3",
                    "net_ids": [1],
                    "min_voltage_mv": 0,
                    "max_voltage_mv": 3300,
                    "nominal_voltage_mv": 3300,
                }
            ]
        },
    }

    def canon(d: dict) -> bytes:
        return json.dumps(d, sort_keys=True, separators=(",", ":")).encode("utf-8")

    # 1. Float coordinate
    d_float = json.loads(canon(valid_dict))
    d_float["outline"]["outer_ring"][1]["x_nm"] = 10000000.5
    # 2. Unknown field
    d_unknown = json.loads(canon(valid_dict))
    d_unknown["unexpected_extra_field"] = 42
    # 3. Duplicate JSON key
    raw_dup_key = b'{"board_id":"dup","board_id":"dup2","schema_version":"board_ir.v1"}'
    # 4. Duplicate net ID
    d_dup_id = json.loads(canon(valid_dict))
    d_dup_id["nets"].append({"net_id": 1, "name": "VCC_DUP"})
    # 5. Missing voltage domain for net 1
    d_missing_dom = json.loads(canon(valid_dict))
    d_missing_dom["voltage_domains"]["domains"] = []

    cases = [
        ("float_coord", canon(d_float), "CV-SCHEMA"),
        ("unknown_field", canon(d_unknown), "CV-SCHEMA"),
        ("duplicate_json_key", raw_dup_key, "CV-SCHEMA"),
        ("duplicate_net_id", canon(d_dup_id), "CV-SCHEMA"),
        ("missing_voltage_domain", canon(d_missing_dom), "ASSUMPTION"),
    ]

    # Warm the container first so we measure true per-request decode rejection latency.
    cfg = SimulationRequestConfig(require_canonical_bytes=True, timeout_s=15.0)
    simulate_board_bytes(
        raw_dup_key, config=cfg, execution_mode=mode, docker_image=DOCKER_IMAGE, docker_host=host
    )

    timings_ms = {}
    for label, payload, expected_kind in cases:
        t0 = time.perf_counter()
        bundle, _ = simulate_board_bytes(
            payload, config=cfg, execution_mode=mode, docker_image=DOCKER_IMAGE, docker_host=host
        )
        ms = (time.perf_counter() - t0) * 1000.0
        timings_ms[label] = round(ms, 2)
        assert bundle.overall_verdict == Verdict.FAILED
        assert not bundle.metrics
        if expected_kind == "CV-SCHEMA":
            assert any(v["code"] == "CV-SCHEMA" for v in bundle.candidate_violations), f"{label}: {bundle}"
        else:
            assert bundle.assumption_violations, f"{label}: {bundle}"
        assert ms <= 200.0, f"{label} took {ms:.1f} ms > 200 ms"

    _write_receipt(tmp_path, "c5_malformed_rejection_ms", timings_ms)


def test_c6_dense_via_scaling_b12(tmp_path: Path):
    """C6: Dense-via B12 (682 vias / 1,424 per-layer rings) solves cleanly with 0 hangs and complete via table."""
    mode, host = _exec_mode()
    board = _build_b12_board()
    assert len(board.drills) >= 700
    assert sum(d.kind == "via" for d in board.drills) == 682

    cfg = SimulationRequestConfig(via_polygon_sides=12, adaptive_max_passes=3, convergence_tol=1e-2, timeout_s=120.0)
    t0 = time.perf_counter()
    bundle, _ = simulate_board_bytes(
        dumps_canonical_board_ir(board), config=cfg, execution_mode=mode, docker_image=DOCKER_IMAGE, docker_host=host
    )
    wall_s = time.perf_counter() - t0
    assert not bundle.infra_events
    assert not bundle.assumption_violations
    assert "dc:3.3V" in bundle.accounting.verified_ids
    (r,) = bundle.field_model.dc_rails
    assert r.verdict == Verdict.VERIFIED
    assert r.kcl_residual <= 1e-7 and r.joule_residual <= 1e-7
    assert len(r.via_currents) >= 600
    assert r.resistance_error_bounds is not None and r.resistance_error_bounds.e_total > 0

    _write_receipt(
        tmp_path,
        "c6_b12_dense_via",
        {
            "wall_s": round(wall_s, 3),
            "drills": len(board.drills),
            "vias": sum(d.kind == "via" for d in board.drills),
            "rail_id": r.rail_id,
            "loop_resistance_ohm": r.loop_resistance_ohm,
            "kcl_residual": r.kcl_residual,
            "joule_residual": r.joule_residual,
            "via_currents_count": len(r.via_currents),
            "max_via_current_density_a_per_mm2": r.max_via_current_density_a_per_mm2,
            "e_total": r.resistance_error_bounds.e_total,
        },
    )


def test_hardware_atx_padne_74_kelvin_rows(tmp_path: Path):
    """Real lab-hardware check: all 56 pure-copper Kelvin readings + 18 resistor-chain accounted (74/74)."""
    mode, host = _exec_mode()
    readings = _parse_padne_readings(PADNE_DIR / "replay/readings.txt")
    protocol = json.loads((PADNE_DIR / "protocol/padne-v1.json").read_text(encoding="utf-8"))
    board = _build_padne_pure_copper_board(readings)

    cfg = SimulationRequestConfig(via_polygon_sides=12, adaptive_max_passes=5, convergence_tol=1e-2, timeout_s=600.0)
    t0 = time.perf_counter()
    bundle, _ = simulate_board_bytes(
        dumps_canonical_board_ir(board), config=cfg, execution_mode=mode, docker_image=DOCKER_IMAGE, docker_host=host
    )
    wall_s = time.perf_counter() - t0
    assert not bundle.infra_events
    assert not bundle.assumption_violations
    assert "build:connectivity" in bundle.accounting.verified_ids
    assert bundle.field_model is not None and len(bundle.field_model.dc_rails) == 14

    sim_v: dict[tuple[str, str], float] = {}
    max_kcl = max_joule = 0.0
    for rail in bundle.field_model.dc_rails:
        assert rail.verdict == Verdict.VERIFIED
        assert rail.kcl_residual <= 1e-7 and rail.joule_residual <= 1e-7
        max_kcl = max(max_kcl, rail.kcl_residual)
        max_joule = max(max_joule, rail.joule_residual)
        for sv in rail.sense_voltages:
            sim_v[(rail.rail_id, sv.label)] = abs(sv.voltage_diff_v)
    assert len(sim_v) == 28

    fab_summary = {}
    total_pure = total_resistor = 0
    for fab in ("aisler", "eurocircuits"):
        pure = [r for r in readings[fab] if not r["is_resistor_chain"]]
        res_rows = [r for r in readings[fab] if r["is_resistor_chain"]]
        total_pure += len(pure)
        total_resistor += len(res_rows)
        pairs = [(r, sim_v[(f"J4.{r['port']}", f"{r['tp_pos']}-{r['tp_neg']}")]) for r in pure]
        ct4_ratios = [r["measured_v"] / sv for r, sv in pairs if r["port"] <= 5 and sv > 0]
        scale = float(np.median(ct4_ratios))
        errs = [abs(sv * scale - r["measured_v"]) / r["measured_v"] * 100.0 for r, sv in pairs]
        via_errs = [abs(sv * scale - r["measured_v"]) / r["measured_v"] * 100.0 for r, sv in pairs if r["via_cal"]]

        # Verify native_port=12 (J4.12) threshold classification (50 mV +/- 1 mV guard)
        native_rows = [(r, sv * scale) for r, sv in pairs if r["port"] == protocol["native_port"]]
        native_classes = [
            "pass"
            if pred < protocol["maximum_V"] - protocol["guard_V"]
            else "fail"
            if pred > protocol["maximum_V"] + protocol["guard_V"]
            else "hold"
            for _, pred in native_rows
        ]
        assert native_classes == protocol["native_expected"][fab]
        assert float(np.median(errs)) < 10.0

        fab_summary[fab] = {
            "pure_copper_evaluated": len(pure),
            "resistor_chain_classified": len(res_rows),
            "ct4_scale": round(scale, 5),
            "median_rel_err_pct": round(float(np.median(errs)), 2),
            "max_rel_err_pct": round(float(np.max(errs)), 2),
            "via_cal_median_rel_err_pct": round(float(np.median(via_errs)), 2),
            "native_port_12_classes": native_classes,
            "native_port_12_pred_mv": [round(pred * 1e3, 3) for _, pred in native_rows],
            "native_port_12_meas_mv": [round(r["measured_v"] * 1e3, 3) for r, _ in native_rows],
        }

    assert total_pure == 56 and total_resistor == 18 and total_pure + total_resistor == 74
    _write_receipt(
        tmp_path,
        "hardware_atx_padne_74",
        {
            "wall_s": round(wall_s, 3),
            "max_kcl_residual": max_kcl,
            "max_joule_residual": max_joule,
            "total_accounted": total_pure + total_resistor,
            "pure_copper_evaluated": total_pure,
            "resistor_chain_classified": total_resistor,
            "fabricators": fab_summary,
        },
    )


def test_verified_parts_library_and_query_cli(tmp_path: Path):
    """Track B: Verify offline-built zero-guesswork parts library (0 skipped, 0 vector_fit.py) and CLI."""
    assert not list((ROOT / "src").rglob("*vector_fit*"))
    if not (PARTS_DIR / "catalog_manifest.json").is_file():
        pytest.skip("Pre-built pcb-data/parts_library/catalog_manifest.json not staged in this environment")
    manifest = load_catalog(PARTS_DIR)
    assert manifest.total_parts >= 2_400
    assert manifest.verified_parts >= 2_200
    assert manifest.failed_parts >= 1
    assert manifest.verified_parts + manifest.failed_parts + manifest.inconclusive_parts == manifest.total_parts
    counts = Counter(e.overall_verdict for e in manifest.entries)
    assert counts[Verdict.SKIPPED] == 0

    # Official Murata DLW21SN900SQ2L SPICE CM choke is VERIFIED while non-passive .s4p is quarantined.
    dlw_hits = query_parts(PARTS_DIR, search="DLW21SN900SQ2L")
    assert any(h.overall_verdict == Verdict.VERIFIED and h.has_behavioral_spice for h in dlw_hits)
    quarantine = json.loads((PARTS_DIR / "quarantine_manifest.json").read_text(encoding="utf-8"))
    assert any(
        "DLW21SN900SQ2.s4p" in entry["source_path"] and "Non-passive" in entry["reason"]
        for entry in quarantine["entries"]
    )
    # Defective reversed TL431 SPICE subcircuit must remain FAILED in catalog search.
    bad_tl431 = query_parts(PARTS_DIR, search="TL431BQDBZTG4")
    assert any(h.part_id == "libv2_diode_tl431bqdbztg4_sot_23" and h.overall_verdict == Verdict.FAILED for h in bad_tl431)

    res = subprocess.run(
        [sys.executable, "-m", "preflight_library.parts_query_cli", "--catalog", str(PARTS_DIR), "stats"],
        capture_output=True,
        text=True,
        check=True,
    )
    stats = json.loads(res.stdout)
    assert stats["total_parts"] >= 2_400 and stats["verified_parts"] >= 2_200 and stats["skipped_parts"] == 0
    _write_receipt(tmp_path, "parts_library_stats", stats)
