"""Milestone 3 black-box acceptance witness suite (ADR-010 & Chief Arbiter Rulings).

Strictly black-box and assumption-free: exercises ONLY the public offline
importers, strict Canonical JSON BoardIR boundary, verified parts catalog query
API, and stateless B6 `--network none` Docker supervisor (`blank-slate-pcb-sim:m3`)
across:
  M3-1: Real everyday EE thermal benches — TI AN-1520 (6 KiCad boards, 2 W)
        and National Semiconductor LM1117 TO-252 (4 KiCad boards, 1 W)
  M3-2: Real 1-6 GHz FR-4 VNA & antenna benches — gerber2ems (stub_short,
        differential, filter), hwu-ring 3.1 GHz microstrip ring resonator vs
        measured VNA .s2p harmonics, and kicad2ant TI SWRA117D IFA B2/B3 compile
  M3-3: ADR-010 & Chief Arbiter physics invariants — Q-1 voltage regime split
        (UNRATED fail-loud, SELV_NO_BARRIER exclusion, BARRIER_RATED continuous
        signed nm margins), Q-2 curved BoardOutline.analytic_arcs B2/B3 parity,
        Q-3 simultaneous multi-rail J_total = J1 + J2 cross-term heating,
        Q-5 smooth RL default error_bar_gating, and C5 M x M mutual plane PDN
        anti-cheat (bunched vs distributed decaps + mixed 0805/0603 stability)
  M3-4: Real dense/large board scaling & Q-4 256 MiB wire cap — 24+ MiB
        Canonical BoardIR end-to-end inside Docker (> 16 MiB legacy cap), real
        6-layer L6-150 (1,716 vias) + 4-layer DDR FPGA L4-120 (6,269 prims)
        inside Docker, real 24.28 MB L6-151 preflight/canonicalization +
        152-board corpus manifest accounting
  M3-5: Zero-guesswork 100% visual PDF parts library moat (at least 2,457 bundles,
        0 pdftotext, quarantine manifest, Murata official SPICE CM choke,
        TL431 10k/10k proof, dual IBIS R_on, offline RL engineering_notes,
        0 /Users/ leaks) + 3-run cold byte-identical M3 replay

Zero internal solver or hypothesis-ID imports.
"""

from __future__ import annotations

import csv
import hashlib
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
import skrf

from preflight_library.easyeda_importer import import_easyeda_to_board_ir
from preflight_library.kicad_gerber_importer import (
    import_gerber_dir_to_board_ir,
    import_kicad_pcb_to_board_ir,
)
from preflight_library.parts_query import get_part_bundle, load_catalog, query_parts
from schemas.board_ir import (
    ArcSegmentNm,
    BoardIR,
    BoardOutline,
    ComponentInstance,
    CopperPrimitive,
    DcRailContract,
    DrillHole,
    FabRuleDeck,
    GalvanicBarrierSpec,
    LayerSpec,
    NetPinLink,
    NetSpec,
    PadSpec,
    PdnPortContract,
    PointNm,
    PreFlightAuditEntry,
    SchematicAndTerminalContract,
    SiRouteContract,
    StackupSpec,
    TerminalGroupSpec,
    ThermalBoundarySpec,
    ThermalContract,
    VoltageDomainMap,
    VoltageDomainSpec,
    dumps_canonical_board_ir,
)
from schemas.errors import FidelityMode, SkipReason, Verdict
from schemas.facts_bundle import dumps_canonical_facts_bundle
from schemas.interfaces import SimulationRequestConfig
from supervisor.runner import close_shared_pools, simulate_board_bytes

ROOT = Path(__file__).resolve().parents[2]
DATA = Path(os.environ.get("PCB_DATA_DIR", ROOT / "pcb-data"))
AN1520_DIR = DATA / "hardware_benchmarks/kitherm/case_studies/ti_an1520_htssop"
LM1117_DIR = DATA / "hardware_benchmarks/kitherm/case_studies/lm1117_to252"
GERBER2EMS_DIR = DATA / "hardware_benchmarks/gerber2ems/examples"
HWU_RING_DIR = DATA / "hardware_benchmarks/rf_si_corpora/hwu-ring"
TI_IFA_PATH = DATA / "hardware_benchmarks/rf_si_corpora/kicad2ant/examples/ti_ifa/ifa.kicad_pcb"
CORPUS_152_DIR = DATA / "boards/corpus_152_en/Projects"
L6_150_ZIP = CORPUS_152_DIR / "L6-150-eVTOL ACC Control and Drive Board.zip"
L6_151_ZIP = CORPUS_152_DIR / "L6-151-Full-Bridge DC-DC Converter and Three-Phase Inverter Board.zip"
L4_120_ZIP = CORPUS_152_DIR / "L4-120-High-Speed Parallel FPGA Core Board with DDR.zip"
PARTS_DIR = DATA / "parts_library"

DOCKER_IMAGE = os.environ.get("PCB_SIM_DOCKER_IMAGE", "blank-slate-pcb-sim:m3")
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
    pytest.skip(f"Offline Docker image {DOCKER_IMAGE} not available in this environment")


def _write_receipt(tmp_path: Path, name: str, payload: dict) -> Path:
    out_dir = Path(os.environ.get("PCB_SIM_RECEIPT_DIR", str(tmp_path / "m3_receipts")))
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{name}.json"
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def _rect(x0_mm: float, y0_mm: float, x1_mm: float, y1_mm: float) -> list[PointNm]:
    x0, y0 = round(x0_mm * 1_000_000), round(y0_mm * 1_000_000)
    x1, y1 = round(x1_mm * 1_000_000), round(y1_mm * 1_000_000)
    return [
        PointNm(x_nm=x0, y_nm=y0),
        PointNm(x_nm=x1, y_nm=y0),
        PointNm(x_nm=x1, y_nm=y1),
        PointNm(x_nm=x0, y_nm=y1),
    ]


def _pt(x_mm: float, y_mm: float) -> PointNm:
    return PointNm(x_nm=round(x_mm * 1_000_000), y_nm=round(y_mm * 1_000_000))


def _selv_domains(net_ids: list[int], max_mv: int = 5_000) -> VoltageDomainMap:
    return VoltageDomainMap(
        voltage_regime="SELV_NO_BARRIER",
        domains=[
            VoltageDomainSpec(
                domain_id=1,
                name="SELV",
                net_ids=sorted(set(net_ids)),
                min_voltage_mv=0,
                max_voltage_mv=max_mv,
                nominal_voltage_mv=max_mv,
            )
        ],
    )


def _sim(board: BoardIR, cfg: SimulationRequestConfig, mode: str, host: str | None):
    return simulate_board_bytes(
        dumps_canonical_board_ir(board),
        config=cfg,
        execution_mode=mode,
        docker_image=DOCKER_IMAGE,
        docker_host=host,
    )


def _assert_closed_world_accounting(bundle) -> None:
    acc = bundle.accounting
    buckets = [acc.verified_ids, acc.failed_ids, acc.held_ids, acc.contract_excluded_ids]
    union_ids = [item for bucket in buckets for item in bucket]
    assert len(union_ids) == len(set(union_ids))
    assert set(union_ids) == set(acc.expected_ids)


# ---------------------------------------------------------------------------
# M3-1: Real Bench Thermal Validation — TI AN-1520 & LM1117 TO-252 (ADR-010 Q-7)
# ---------------------------------------------------------------------------


def _assert_2d_thermal_balance(bundle) -> None:
    tf = bundle.field_model.thermal_field
    assert tf.executed_fidelity_mode == FidelityMode.TWO_D_ONLY
    assert tf.solver_backend in {"thermal_2d_territories", "2d_thermal_territories"}
    assert tf.energy_balance_residual <= 1e-6
    assert bundle.physics_metrics.final_coupled_state.energy_balance_residual <= 1e-6
    devices = bundle.physics_metrics.device_thermals
    assert devices and all(d.r_theta_jb_k_per_w > 0 for d in devices)


def _prepare_an1520(filename: str, *, bare_copper: bool) -> BoardIR:
    board = import_kicad_pcb_to_board_ir(
        AN1520_DIR / filename,
        board_id=filename.removesuffix(".kicad_pcb"),
        voltage_regime="SELV_NO_BARRIER",
    )
    u1 = next(c for c in board.components if c.refdes == "U1")
    ep = max(u1.pads, key=lambda p: p.width_nm * p.height_nm)
    new_u1 = u1.model_copy(
        update={
            "pads": [p.model_copy(update={"is_thermal_pad": p.pad_id == ep.pad_id}) for p in u1.pads],
            "dissipation_uw": 2_000_000,  # 2.0 W per TI AN-1520 Table 2
            "r_theta_jc_bot_mk_per_w": 2_000,
            "r_theta_jb_mk_per_w": 15_000,
            "tj_max_mk": 448_150,  # 175 C
        }
    )
    return board.model_copy(
        update={
            "stackup": board.stackup.model_copy(update={"board_tg_mk": 523_150}),
            "components": [new_u1 if c.component_id == u1.component_id else c for c in board.components],
            "thermal_boundary": ThermalBoundarySpec(
                ambient_temp_mk=298_150,
                top_convection_mode="natural_churchill_chu",
                bottom_convection_mode="natural_churchill_chu",
                radiation_enabled=True,
                bare_copper_top=bare_copper,
                bare_copper_bottom=bare_copper,
            ),
            "contract": board.contract.model_copy(
                update={
                    "thermal": ThermalContract(
                        study_id="an1520",
                        monitored_component_ids=[u1.component_id],
                        couple_dc_joule_heat=False,
                        max_board_temp_mk=448_150,
                    )
                }
            ),
        }
    )


def _prepare_lm1117(filename: str) -> BoardIR:
    board = import_kicad_pcb_to_board_ir(
        LM1117_DIR / filename,
        board_id=filename.removesuffix(".kicad_pcb"),
        voltage_regime="SELV_NO_BARRIER",
    )
    u1 = next(c for c in board.components if c.refdes == "U1")
    tab = max(u1.pads, key=lambda p: p.width_nm * p.height_nm)
    new_u1 = u1.model_copy(
        update={
            "pads": [p.model_copy(update={"is_thermal_pad": p.pad_id == tab.pad_id}) for p in u1.pads],
            "dissipation_uw": 1_000_000,  # 1.0 W per LM1117 TO-252 study
            "r_theta_jc_bot_mk_per_w": 10_000,  # National Semi TO-252 theta_JC = 10 C/W
            "r_theta_jb_mk_per_w": 25_000,
            "tj_max_mk": 523_150,  # High thermal ceiling so pads-only L1 reports full quantitative rise
        }
    )
    return board.model_copy(
        update={
            "stackup": board.stackup.model_copy(update={"board_tg_mk": 523_150}),
            "components": [new_u1 if c.component_id == u1.component_id else c for c in board.components],
            "thermal_boundary": ThermalBoundarySpec(
                ambient_temp_mk=298_150,
                top_convection_mode="natural_churchill_chu",
                bottom_convection_mode="natural_churchill_chu",
                radiation_enabled=True,
            ),
            "contract": board.contract.model_copy(
                update={
                    "thermal": ThermalContract(
                        study_id="lm1117",
                        monitored_component_ids=[u1.component_id],
                        couple_dc_joule_heat=False,
                        max_board_temp_mk=523_150,
                    )
                }
            ),
        }
    )


def test_m3_1_real_bench_thermal_an1520_and_lm1117(tmp_path: Path):
    """M3-1: Real TI AN-1520 (6 boards, 2 W) and LM1117 TO-252 (4 boards, 1 W) hardware trends in Docker."""
    mode, host = _exec_mode()
    cfg = SimulationRequestConfig(fidelity_mode=FidelityMode.TWO_D_ONLY, timeout_s=180.0)

    an1520_measured = {
        key: float(json.loads((AN1520_DIR / f"an1520_{key}.thermal.json").read_text(encoding="utf-8"))["reference"]["theta_ja_measured"])
        for key in ("ideal", "real1", "real2", "real3", "jedec_mod", "old2l")
    }
    an1520_sim: dict[str, float] = {}
    an1520_ebal: dict[str, float] = {}
    for key, fname, bare in [
        ("ideal", "an1520_ideal.kicad_pcb", True),
        ("real1", "an1520_real1.kicad_pcb", True),
        ("real2", "an1520_real2.kicad_pcb", True),
        ("real3", "an1520_real3.kicad_pcb", False),  # Solder resist per TI AN-1520 Table 1
        ("jedec_mod", "an1520_jedec_mod.kicad_pcb", False),  # Bare FR-4 outer surfaces (no outer Cu)
        ("old2l", "an1520_old2l.kicad_pcb", True),
    ]:
        bundle, _ = _sim(_prepare_an1520(fname, bare_copper=bare), cfg, mode, host)
        assert not bundle.infra_events and not bundle.assumption_violations
        _assert_closed_world_accounting(bundle)
        assert "thermal:an1520" in bundle.accounting.verified_ids
        assert bundle.accounting.skip_reasons.get("build:insulation") == SkipReason.NOT_APPLICABLE_SELV
        tf = bundle.field_model.thermal_field
        _assert_2d_thermal_balance(bundle)
        u1_t = next(d for d in bundle.physics_metrics.device_thermals if d.refdes == "U1")
        an1520_sim[key] = round((u1_t.t_junction_k - 298.15) / 2.0, 3)
        an1520_ebal[key] = tf.energy_balance_residual

    # Physical trends from TI AN-1520 Table 2 & kitherm 3D Elmer reference:
    # Solder resist beats bare Cu (real3 < real2), larger dog-bone beats smaller (real2 <= real1),
    # all 4L variants beat old 2-layer board strongly, and masked 4L beats modified JEDEC.
    assert an1520_sim["real3"] < an1520_sim["real2"] <= an1520_sim["real1"]
    assert an1520_sim["real3"] < an1520_sim["jedec_mod"]
    assert 20.0 <= an1520_sim["real3"] <= 45.0
    assert an1520_sim["old2l"] > 1.5 * an1520_sim["real3"]
    for four_layer in ("ideal", "real1", "real2", "real3", "jedec_mod"):
        assert an1520_sim[four_layer] < an1520_sim["old2l"]

    lm_ref = json.loads((LM1117_DIR / "reference.json").read_text(encoding="utf-8"))["sites"]
    lm_measured = {f"L{k}": float(lm_ref[k]["theta_ja_to252"]) for k in ("1", "3", "6", "9")}
    lm_sim: dict[str, float] = {}
    lm_ebal: dict[str, float] = {}
    for key, fname in [
        ("L1", "lm1117_to252_L1.kicad_pcb"),
        ("L3", "lm1117_to252_L3.kicad_pcb"),
        ("L6", "lm1117_to252_L6.kicad_pcb"),
        ("L9", "lm1117_to252_L9.kicad_pcb"),
    ]:
        bundle, _ = _sim(_prepare_lm1117(fname), cfg, mode, host)
        assert not bundle.infra_events and not bundle.assumption_violations
        _assert_closed_world_accounting(bundle)
        assert "thermal:lm1117" in bundle.accounting.verified_ids
        tf = bundle.field_model.thermal_field
        _assert_2d_thermal_balance(bundle)
        u1_t = next(d for d in bundle.physics_metrics.device_thermals if d.refdes == "U1")
        lm_sim[key] = round(u1_t.t_junction_k - 298.15, 3)
        lm_ebal[key] = tf.energy_balance_residual

    # Exact monotone copper-area & far-side FR-4 ranking matching National Semi & 3D Elmer:
    # L6 (1.0 in^2 top) < L3 (0.3 in^2 top) < L9 (0.6 in^2 far-side no vias) < L1 (pads only)
    assert lm_sim["L6"] < lm_sim["L3"] < lm_sim["L9"] < lm_sim["L1"]
    assert 40.0 <= lm_sim["L6"] <= 85.0 and lm_sim["L1"] > 2.0 * lm_sim["L6"]

    _write_receipt(
        tmp_path,
        "m3_1_real_bench_thermal_an1520_lm1117",
        {
            "ti_an1520_sim_k_per_w": an1520_sim,
            "ti_an1520_measured_k_per_w": an1520_measured,
            "ti_an1520_max_energy_residual": max(an1520_ebal.values()),
            "lm1117_sim_k_per_w": lm_sim,
            "lm1117_measured_k_per_w": lm_measured,
            "lm1117_max_energy_residual": max(lm_ebal.values()),
        },
    )


# ---------------------------------------------------------------------------
# M3-2: Real 1-6 GHz FR-4 VNA & Antenna Benches (ADR-010 Q-7)
# ---------------------------------------------------------------------------


def test_m3_2_real_bench_rf_vna_gerber2ems_ti_ifa_and_hwu_ring(tmp_path: Path):
    """M3-2: gerber2ems VNA corpus, hwu-ring 3.1 GHz VNA harmonics vs 2D TEM phase velocity, and TI 2.4 GHz IFA."""
    mode, host = _exec_mode()
    cfg_2d = SimulationRequestConfig(fidelity_mode=FidelityMode.TWO_D_ONLY, timeout_s=180.0)

    # (a) Real gerber2ems 4L FR-4 VNA examples: stackup.json, aux-origin Excellon, ARTWORK_ONLY honesty
    g2e_summary = {}
    for ex, expected_drills in (("stub_short", 1), ("differential", 31), ("filter", 99)):
        gb = import_gerber_dir_to_board_ir(
            GERBER2EMS_DIR / ex / "fab",
            board_id=f"gerber2ems_{ex}",
            voltage_regime="SELV_NO_BARRIER",
        )
        codes = {a.code for a in gb.preflight_audit}
        assert {"STACKUP_JSON", "EXCELLON_AUX_ORIGIN_ALIGNED", "ARTWORK_ONLY"}.issubset(codes)
        assert len(gb.drills) == expected_drills
        d1 = next(layer for layer in gb.stackup.layers if layer.kind == "dielectric")
        assert d1.thickness_nm == 120_000 and d1.er_ppm == 4_180_000
        vna_path = GERBER2EMS_DIR / ex / "vna.csv"
        vna_rows = sum(1 for _ in csv.DictReader(vna_path.open(encoding="utf-8"))) if vna_path.exists() else 0
        g2e_summary[ex] = {
            "copper_primitives": len(gb.copper),
            "drills": len(gb.drills),
            "d1_thickness_nm": d1.thickness_nm,
            "d1_er_ppm": d1.er_ppm,
            "vna_rows": vna_rows,
        }
        if ex == "stub_short":
            b_stub, _ = _sim(gb, cfg_2d, mode, host)
            assert not b_stub.infra_events and not b_stub.assumption_violations
            _assert_closed_world_accounting(b_stub)
            assert "build:connectivity" in b_stub.accounting.held_ids
            assert b_stub.accounting.skip_reasons.get("build:insulation") == SkipReason.NOT_APPLICABLE_SELV

    # (b) Real hwu-ring KiCad PCB (1.51 mm FR-4 er=4.5, 3 mm microstrip, L_ring=100 mm) vs lab VNA .s2p harmonics
    ring_raw = import_kicad_pcb_to_board_ir(
        HWU_RING_DIR / "Resonator_Design/Ring_Resonator_with_solder_mask.kicad_pcb",
        board_id="hwu_ring_resonator",
        voltage_regime="SELV_NO_BARRIER",
    )
    assert len(ring_raw.copper) >= 4
    d_core = next(layer for layer in ring_raw.stackup.layers if layer.kind == "dielectric")
    assert d_core.thickness_nm == 1_510_000 and d_core.er_ppm == 4_500_000

    # Isolate one straight 30x3 mm feedline (primitive_id=1) onto net 1, the ring & opposite feedline
    # onto net 3, and the B.Cu ground plane onto net 2 for geometry-true 2D quasi-TEM SI extraction.
    ring_si = ring_raw.model_copy(
        update={
            "nets": [
                NetSpec(net_id=1, name="RING_FEED"),
                NetSpec(net_id=2, name="GND", is_ground=True),
                NetSpec(net_id=3, name="RING_BODY"),
            ],
            "voltage_domains": _selv_domains([1, 2, 3], max_mv=3_300),
            "copper": [
                prim.model_copy(
                    update={"net_id": 1 if prim.primitive_id == 1 else (3 if prim.layer_id == 1 else 2)}
                )
                for prim in ring_raw.copper
            ],
            "contract": SchematicAndTerminalContract(
                si_routes=[
                    SiRouteContract(
                        route_id="hwu_ring_feed_3mm",
                        net_id=1,
                        reference_net_ids=[2],
                        layer_id=1,
                        trace_width_nm=3_000_000,
                        length_nm=30_000_000,
                        target_z0_mohm=50_000,
                        freq_start_hz=1_000_000_000,
                        freq_stop_hz=6_000_000_000,
                        freq_points=11,
                    )
                ]
            ),
            "fab_rules": FabRuleDeck(allow_floating_copper_stubs=True),
        }
    )
    b_ring, _ = _sim(ring_si, cfg_2d, mode, host)
    assert not b_ring.infra_events and not b_ring.assumption_violations
    assert "si:hwu_ring_feed_3mm" in b_ring.accounting.verified_ids
    (si_line,) = b_ring.field_model.si_lines
    assert b_ring.receipt.requested_fidelity_mode == FidelityMode.TWO_D_ONLY
    assert si_line.executed_fidelity_mode == FidelityMode.TWO_D_ONLY
    assert si_line.verdict == Verdict.VERIFIED
    assert si_line.z0_ohm is not None and 42.0 <= si_line.z0_ohm <= 58.0
    assert si_line.l_h_per_m is not None and si_line.c_f_per_m is not None
    v_phase = 1.0 / math.sqrt(si_line.l_h_per_m * si_line.c_f_per_m)
    l_ring_m = 2.0 * math.pi * 0.01571  # Ring radius = 15.71 mm per KiCad board drawing
    f1_pred_ghz = (v_phase / l_ring_m) / 1e9
    f2_pred_ghz = 2.0 * f1_pred_ghz

    nw = skrf.Network(str(HWU_RING_DIR / "Measurements/10M_6G_soldermask.s2p"))
    s21_db = 20.0 * np.log10(np.abs(nw.s[:, 1, 0]) + 1e-15)
    m1 = (nw.f >= 0.8e9) & (nw.f <= 2.2e9)
    m2 = (nw.f >= 2.2e9) & (nw.f <= 4.0e9)
    f1_vna_ghz = float(nw.f[m1][int(np.argmax(s21_db[m1]))]) / 1e9
    f2_vna_ghz = float(nw.f[m2][int(np.argmax(s21_db[m2]))]) / 1e9
    f1_err_pct = abs(f1_pred_ghz - f1_vna_ghz) / f1_vna_ghz * 100.0
    f2_err_pct = abs(f2_pred_ghz - f2_vna_ghz) / f2_vna_ghz * 100.0
    assert f1_err_pct < 12.0 and f2_err_pct < 12.0

    # (c) Real kicad2ant TI SWRA117D 2.4 GHz Inverted-F PCB Antenna KiCad board end-to-end B2+B3 compile
    ifa_board = import_kicad_pcb_to_board_ir(
        TI_IFA_PATH,
        board_id="ti_swra117d_ifa",
        voltage_regime="SELV_NO_BARRIER",
    )
    assert len(ifa_board.drills) == 3 and any(c.refdes == "AE1" for c in ifa_board.components)
    b_ifa, _ = _sim(ifa_board, cfg_2d, mode, host)
    assert not b_ifa.infra_events and not b_ifa.assumption_violations
    _assert_closed_world_accounting(b_ifa)
    assert b_ifa.build_facts is not None

    _write_receipt(
        tmp_path,
        "m3_2_real_bench_rf_vna",
        {
            "gerber2ems": g2e_summary,
            "hwu_ring": {
                "sim_feed_z0_ohm": round(si_line.z0_ohm, 3),
                "sim_v_phase_m_per_s": round(v_phase, 1),
                "pred_f1_ghz": round(f1_pred_ghz, 4),
                "vna_f1_ghz": round(f1_vna_ghz, 4),
                "f1_err_pct": round(f1_err_pct, 2),
                "pred_f2_ghz": round(f2_pred_ghz, 4),
                "vna_f2_ghz": round(f2_vna_ghz, 4),
                "f2_err_pct": round(f2_err_pct, 2),
            },
            "ti_ifa": {
                "drills": len(ifa_board.drills),
                "copper_primitives": len(ifa_board.copper),
                "overall_verdict": b_ifa.overall_verdict.value,
                "verified_ids": list(b_ifa.accounting.verified_ids),
            },
        },
    )


# ---------------------------------------------------------------------------
# M3-3: ADR-010 Physics Invariants (Q-1, Q-2, Q-3, Q-5) & C5 PDN Anti-Cheat
# ---------------------------------------------------------------------------


def _hv_barrier_coupon(*, gap_mm: float, regime: str, unrated: bool = False) -> BoardIR:
    stackup = StackupSpec(
        layers=[
            LayerSpec(layer_id=1, name="F.Cu", kind="copper", thickness_nm=35_000, z_bottom_nm=1_635_000),
            LayerSpec(
                layer_id=2, name="Core", kind="dielectric", thickness_nm=1_600_000, z_bottom_nm=35_000, er_ppm=4_300_000
            ),
            LayerSpec(layer_id=3, name="B.Cu", kind="copper", thickness_nm=35_000, z_bottom_nm=0),
        ]
    )
    x_sec = 4.0 + gap_mm
    if unrated:
        vmap = VoltageDomainMap(
            voltage_regime="UNSPECIFIED",
            domains=[
                VoltageDomainSpec(
                    domain_id=1, name="UNRATED", net_ids=[1, 2], min_voltage_mv=0, max_voltage_mv=0, nominal_voltage_mv=0
                )
            ],
        )
    elif regime == "SELV_NO_BARRIER":
        vmap = _selv_domains([1, 2], max_mv=5_000)
    else:
        vmap = VoltageDomainMap(
            voltage_regime="BARRIER_RATED",
            domains=[
                VoltageDomainSpec(
                    domain_id=1,
                    name="PRI_HV",
                    net_ids=[1],
                    min_voltage_mv=0,
                    max_voltage_mv=400_000,
                    nominal_voltage_mv=400_000,
                    is_mains_or_hv=True,
                ),
                VoltageDomainSpec(
                    domain_id=2,
                    name="SEC_SELV",
                    net_ids=[2],
                    min_voltage_mv=0,
                    max_voltage_mv=5_000,
                    nominal_voltage_mv=5_000,
                ),
            ],
            galvanic_barriers=[
                GalvanicBarrierSpec(
                    barrier_id=1,
                    domain_a_id=1,
                    domain_b_id=2,
                    min_clearance_nm=2_000_000,  # 2.0 mm air clearance
                    min_creepage_nm=4_000_000,  # 4.0 mm creepage
                    min_dti_nm=400_000,  # 0.4 mm DTI
                    working_voltage_peak_mv=400_000,
                )
            ],
        )
    return BoardIR(
        board_id=f"q1_insulation_{regime}_{int(gap_mm * 1000)}",
        source_format="synthetic_witness",
        stackup=stackup,
        outline=BoardOutline(outer_ring=_rect(0, 0, 20, 10)),
        nets=[NetSpec(net_id=1, name="HV_PRI"), NetSpec(net_id=2, name="LV_SEC")],
        voltage_domains=vmap,
        copper=[
            CopperPrimitive(primitive_id=1, layer_id=1, net_id=1, kind="region", polygon=_rect(1.0, 2.0, 4.0, 8.0)),
            CopperPrimitive(
                primitive_id=2, layer_id=1, net_id=2, kind="region", polygon=_rect(x_sec, 2.0, x_sec + 3.0, 8.0)
            ),
        ],
        fab_rules=FabRuleDeck(allow_floating_copper_stubs=True),
    )


def _curved_outline_coupon(*, use_analytic_arc: bool, outside_chord: bool = False) -> BoardIR:
    """10x10 mm board whose top-right corner is either a straight chord (10,5)-(5,10) or a R=5 mm convex arc."""
    stackup = StackupSpec(
        layers=[
            LayerSpec(layer_id=1, name="F.Cu", kind="copper", thickness_nm=35_000, z_bottom_nm=1_635_000),
            LayerSpec(
                layer_id=2, name="Core", kind="dielectric", thickness_nm=1_600_000, z_bottom_nm=35_000, er_ppm=4_300_000
            ),
            LayerSpec(layer_id=3, name="B.Cu", kind="copper", thickness_nm=35_000, z_bottom_nm=0),
        ]
    )
    outer = [_pt(0, 0), _pt(10, 0), _pt(10, 5), _pt(5, 10), _pt(0, 10)]
    mid_arc = PointNm(
        x_nm=round((5.0 + 5.0 / math.sqrt(2.0)) * 1_000_000),
        y_nm=round((5.0 + 5.0 / math.sqrt(2.0)) * 1_000_000),
    )
    arcs = [ArcSegmentNm(start=_pt(10, 5), mid=mid_arc, end=_pt(5, 10))] if use_analytic_arc else []
    # When outside_chord=False: [7.25, 7.45]^2 sits ~71 um inside straight chord (<250 um DFM edge rule),
    # yet ~1.54 mm inside the R=5 mm analytic arc (B3 DFM parity!).
    # When outside_chord=True: [7.6, 8.0]^2 sits outside the chord (B2 rejects), yet ~0.76 mm inside the arc!
    cu_box = _rect(7.6, 7.6, 8.0, 8.0) if outside_chord else _rect(7.25, 7.25, 7.45, 7.45)
    return BoardIR(
        board_id=f"q2_curved_{'arc' if use_analytic_arc else 'chord'}_{'out' if outside_chord else 'in'}",
        source_format="synthetic_witness",
        stackup=stackup,
        outline=BoardOutline(outer_ring=outer, analytic_arcs=arcs),
        nets=[NetSpec(net_id=1, name="SIG")],
        voltage_domains=_selv_domains([1]),
        copper=[CopperPrimitive(primitive_id=1, layer_id=1, net_id=1, kind="region", polygon=cu_box)],
        fab_rules=FabRuleDeck(min_edge_clearance_nm=250_000, allow_floating_copper_stubs=True),
    )


def _multi_rail_superposition_coupon(*, opposing: bool) -> BoardIR:
    """Two 4 A rails sharing one top copper bus bar (aligned currents vs opposing currents -> +/- 2 J1.J2)."""
    stackup = StackupSpec(
        layers=[
            LayerSpec(layer_id=1, name="F.Cu", kind="copper", thickness_nm=35_000, z_bottom_nm=1_635_000),
            LayerSpec(
                layer_id=2, name="Core", kind="dielectric", thickness_nm=1_600_000, z_bottom_nm=35_000, er_ppm=4_300_000
            ),
            LayerSpec(layer_id=3, name="B.Cu", kind="copper", thickness_nm=35_000, z_bottom_nm=0),
        ]
    )
    copper = [
        # Shared narrow 2 mm copper return bar on L1 where J1 and J2 superpose
        CopperPrimitive(primitive_id=1, layer_id=1, net_id=3, kind="region", polygon=_rect(1.0, 4.0, 19.0, 6.0)),
        # Wide low-resistance supply planes on L3 for rail 1 and rail 2
        CopperPrimitive(primitive_id=2, layer_id=3, net_id=1, kind="region", polygon=_rect(1.0, 1.0, 19.0, 4.5)),
        CopperPrimitive(primitive_id=3, layer_id=3, net_id=2, kind="region", polygon=_rect(1.0, 5.5, 19.0, 9.0)),
    ]
    comps = [
        ComponentInstance(
            component_id=1,
            refdes="J_LEFT",
            part_id="TERM",
            side="top",
            center=_pt(2.0, 5.0),
            pads=[
                PadSpec(
                    pad_id=1, component_id=1, pin_id=1, logical_pin_group_id=1, pin_number="1", net_id=1,
                    layer_ids=[3], center=_pt(2.0, 2.75), shape="rect", width_nm=1_200_000, height_nm=2_000_000,
                    polygon=_rect(1.4, 1.75, 2.6, 3.75),
                ),
                PadSpec(
                    pad_id=2, component_id=1, pin_id=2, logical_pin_group_id=2, pin_number="2", net_id=2,
                    layer_ids=[3], center=_pt(2.0, 7.25), shape="rect", width_nm=1_200_000, height_nm=2_000_000,
                    polygon=_rect(1.4, 6.25, 2.6, 8.25),
                ),
                PadSpec(
                    pad_id=3, component_id=1, pin_id=3, logical_pin_group_id=3, pin_number="3", net_id=3,
                    layer_ids=[1], center=_pt(2.0, 5.0), shape="rect", width_nm=1_200_000, height_nm=1_600_000,
                    polygon=_rect(1.4, 4.2, 2.6, 5.8),
                ),
            ],
        ),
        ComponentInstance(
            component_id=2,
            refdes="J_RIGHT",
            part_id="TERM",
            side="top",
            center=_pt(18.0, 5.0),
            pads=[
                PadSpec(
                    pad_id=4, component_id=2, pin_id=1, logical_pin_group_id=1, pin_number="1", net_id=1,
                    layer_ids=[3], center=_pt(18.0, 2.75), shape="rect", width_nm=1_200_000, height_nm=2_000_000,
                    polygon=_rect(17.4, 1.75, 18.6, 3.75),
                ),
                PadSpec(
                    pad_id=5, component_id=2, pin_id=2, logical_pin_group_id=2, pin_number="2", net_id=2,
                    layer_ids=[3], center=_pt(18.0, 7.25), shape="rect", width_nm=1_200_000, height_nm=2_000_000,
                    polygon=_rect(17.4, 6.25, 18.6, 8.25),
                ),
                PadSpec(
                    pad_id=6, component_id=2, pin_id=3, logical_pin_group_id=3, pin_number="3", net_id=3,
                    layer_ids=[1], center=_pt(18.0, 5.0), shape="rect", width_nm=1_200_000, height_nm=1_600_000,
                    polygon=_rect(17.4, 4.2, 18.6, 5.8),
                ),
            ],
        ),
    ]
    terms = [
        TerminalGroupSpec(terminal_group_id=1, name="R1_L", component_id=1, logical_pin_group_id=1, net_id=1, role="source"),
        TerminalGroupSpec(terminal_group_id=2, name="R1_R", component_id=2, logical_pin_group_id=1, net_id=1, role="load"),
        TerminalGroupSpec(
            terminal_group_id=3, name="R2_L", component_id=1, logical_pin_group_id=2, net_id=2,
            role="load" if opposing else "source",
        ),
        TerminalGroupSpec(
            terminal_group_id=4, name="R2_R", component_id=2, logical_pin_group_id=2, net_id=2,
            role="source" if opposing else "load",
        ),
        TerminalGroupSpec(terminal_group_id=5, name="GND_L", component_id=1, logical_pin_group_id=3, net_id=3, role="return"),
        TerminalGroupSpec(terminal_group_id=6, name="GND_R", component_id=2, logical_pin_group_id=3, net_id=3, role="return"),
    ]
    # Rail 1 always drives left->right (return flows right->left); Rail 2 drives either left->right (aligned)
    # or right->left (opposing, canceling return current on the shared top bus bar!).
    r2_src, r2_load = ([4], [3]) if opposing else ([3], [4])
    r2_ret_src, r2_ret_load = ([6], [5]) if opposing else ([5], [6])
    return BoardIR(
        board_id=f"q3_multirail_{'opposing' if opposing else 'aligned'}",
        source_format="synthetic_witness",
        stackup=stackup,
        outline=BoardOutline(outer_ring=_rect(0, 0, 20, 10)),
        nets=[
            NetSpec(net_id=1, name="V1", is_power=True),
            NetSpec(net_id=2, name="V2", is_power=True),
            NetSpec(net_id=3, name="GND", is_ground=True),
        ],
        voltage_domains=_selv_domains([1, 2, 3]),
        copper=copper,
        components=comps,
        contract=SchematicAndTerminalContract(
            expected_net_pins=[
                NetPinLink(component_id=1, logical_pin_group_id=1, net_id=1),
                NetPinLink(component_id=2, logical_pin_group_id=1, net_id=1),
                NetPinLink(component_id=1, logical_pin_group_id=2, net_id=2),
                NetPinLink(component_id=2, logical_pin_group_id=2, net_id=2),
                NetPinLink(component_id=1, logical_pin_group_id=3, net_id=3),
                NetPinLink(component_id=2, logical_pin_group_id=3, net_id=3),
            ],
            terminals=terms,
            dc_rails=[
                DcRailContract(
                    rail_id="RAIL1",
                    supply_net_id=1,
                    return_net_id=3,
                    source_terminals=[1],
                    load_terminals=[2],
                    return_terminals=[5, 6],
                    return_source_terminals=[5],
                    return_load_terminals=[6],
                    load_current_ua=4_000_000,
                    source_voltage_mv=5_000,
                ),
                DcRailContract(
                    rail_id="RAIL2",
                    supply_net_id=2,
                    return_net_id=3,
                    source_terminals=r2_src,
                    load_terminals=r2_load,
                    return_terminals=[5, 6],
                    return_source_terminals=r2_ret_src,
                    return_load_terminals=r2_ret_load,
                    load_current_ua=4_000_000,
                    source_voltage_mv=5_000,
                ),
            ],
            thermal=ThermalContract(
                study_id="q3_superpose",
                monitored_component_ids=[],
                couple_dc_joule_heat=True,
                max_board_temp_mk=450_000,
            ),
        ),
        thermal_boundary=ThermalBoundarySpec(
            ambient_temp_mk=298_150,
            top_convection_mode="fixed_h",
            bottom_convection_mode="fixed_h",
            top_h_mw_per_m2k=20_000,
            bottom_h_mw_per_m2k=20_000,
            radiation_enabled=True,
        ),
    )


def _assert_pure_dc_limits(cfg: SimulationRequestConfig, mode: str, host: str | None) -> None:
    """Hold geometry and current fixed while varying only the rail limits and source."""
    base = _multi_rail_superposition_coupon(opposing=False)
    rail = base.contract.dc_rails[0]
    key = f"dc:{rail.rail_id}"
    for source_mv, limit_mv, expected in (
        (5_000, None, Verdict.VERIFIED),  # Powered control
        (5_000, 1, Verdict.FAILED),       # IR budget alone
        (1, None, Verdict.FAILED),        # Collapse without an explicit budget
        (0, None, Verdict.VERIFIED),      # Kelvin resistance measurement
    ):
        request = rail.model_copy(update={"source_voltage_mv": source_mv, "max_ir_drop_mv": limit_mv})
        contract = base.contract.model_copy(update={"dc_rails": [request], "thermal": None})
        board = base.model_copy(update={"contract": contract, "thermal_boundary": None})
        bundle, telemetry = _sim(board, cfg, mode, host)
        assert not bundle.infra_events and not bundle.assumption_violations
        _assert_closed_world_accounting(bundle)
        assert bundle.sealed_token.bundle_sha256 == telemetry.facts_bundle_sha256
        assert bundle.receipt.requested_fidelity_mode == FidelityMode.TWO_D_ONLY
        assert bundle.field_model.thermal_field is None
        (result,) = bundle.field_model.dc_rails
        assert result.executed_fidelity_mode == FidelityMode.TWO_D_ONLY
        assert result.rail_id == rail.rail_id
        assert result.voltage_drop_v > 0
        if limit_mv is not None:
            assert limit_mv / 1000 < result.voltage_drop_v < abs(source_mv) / 1000
        elif source_mv and expected == Verdict.FAILED:
            assert result.voltage_drop_v > abs(source_mv) / 1000
        assert result.verdict == bundle.overall_verdict == expected
        if expected == Verdict.FAILED:
            assert bundle.accounting.failed_ids == [key]
        else:
            assert key in bundle.accounting.verified_ids


def _pdn_4decap_coupon(*, bunched: bool, mixed_packages: bool = False) -> BoardIR:
    """12x12 mm 2L PDN coupon with 4 real Murata MLCC decaps (bunched vs distributed) testing C5 M x M coupling."""
    stackup = StackupSpec(
        layers=[
            LayerSpec(layer_id=1, name="F.Cu", kind="copper", thickness_nm=35_000, z_bottom_nm=235_000),
            LayerSpec(
                layer_id=2, name="Core", kind="dielectric", thickness_nm=200_000, z_bottom_nm=35_000, er_ppm=4_300_000
            ),
            LayerSpec(layer_id=3, name="B.Cu", kind="copper", thickness_nm=35_000, z_bottom_nm=0),
        ]
    )
    copper = [
        CopperPrimitive(primitive_id=1, layer_id=1, net_id=1, kind="region", polygon=_rect(1.0, 1.0, 9.0, 11.0)),
        CopperPrimitive(primitive_id=2, layer_id=3, net_id=2, kind="region", polygon=_rect(1.0, 1.0, 11.0, 11.0)),
    ]
    # 4 decap positions along the right edge of the VDD plane:
    # bunched tightly at 1.0 mm pitch vs distributed across the full 12 mm plane edge (2.8 mm pitch)
    ys = [4.5, 5.5, 6.5, 7.5] if bunched else [1.8, 4.6, 7.4, 10.2]
    drills: list[DrillHole] = []
    comps: list[ComponentInstance] = [
        ComponentInstance(
            component_id=1,
            refdes="U1",
            part_id="LOAD_IC",
            side="top",
            center=_pt(3.5, 6.0),
            pads=[
                PadSpec(
                    pad_id=1, component_id=1, pin_id=1, logical_pin_group_id=1, pin_number="1", net_id=1,
                    layer_ids=[1], center=_pt(3.5, 6.0), shape="rect", width_nm=1_000_000, height_nm=1_000_000,
                    polygon=_rect(3.0, 5.5, 4.0, 6.5),
                ),
                PadSpec(
                    pad_id=2, component_id=1, pin_id=2, logical_pin_group_id=2, pin_number="2", net_id=2,
                    layer_ids=[3], center=_pt(3.5, 6.0), shape="rect", width_nm=1_000_000, height_nm=1_000_000,
                    polygon=_rect(3.0, 5.5, 4.0, 6.5),
                ),
            ],
        )
    ]
    prim_id = 3
    pad_id = 3
    for idx, yc in enumerate(ys, start=1):
        cid = idx + 1
        # Alternate Murata 0603 100nF and 0805 10uF in mixed_packages mode
        part = (
            "alt_mlcc_grm21br61a106ke19"
            if (mixed_packages and idx % 2 == 0)
            else "alt_mlcc_grm188r71c104ka01"
        )
        # Clean 0.6x0.6 mm GND landing island on L1 at x=[9.7, 10.3] (0.7 mm clearance from L1 VDD)
        copper.append(
            CopperPrimitive(
                primitive_id=prim_id,
                layer_id=1,
                net_id=2,
                kind="region",
                polygon=_rect(9.7, yc - 0.3, 10.3, yc + 0.3),
            )
        )
        prim_id += 1
        drills.append(
            DrillHole(
                drill_id=idx,
                kind="via",
                net_id=2,
                center=_pt(10.0, yc),
                drill_diameter_nm=200_000,
                pad_diameter_nm=450_000,
                plating_thickness_nm=25_000,
                start_layer_id=1,
                end_layer_id=3,
            )
        )
        comps.append(
            ComponentInstance(
                component_id=cid,
                refdes=f"C{idx}",
                part_id=part,
                side="top",
                center=_pt(9.35, yc),
                pads=[
                    PadSpec(
                        pad_id=pad_id, component_id=cid, pin_id=1, logical_pin_group_id=1, pin_number="1", net_id=1,
                        layer_ids=[1], center=_pt(8.5, yc), shape="rect", width_nm=500_000, height_nm=500_000,
                        polygon=_rect(8.25, yc - 0.25, 8.75, yc + 0.25),
                    ),
                    PadSpec(
                        pad_id=pad_id + 1, component_id=cid, pin_id=2, logical_pin_group_id=2, pin_number="2", net_id=2,
                        layer_ids=[1], center=_pt(10.0, yc), shape="rect", width_nm=500_000, height_nm=500_000,
                        polygon=_rect(9.75, yc - 0.25, 10.25, yc + 0.25),
                    ),
                ],
            )
        )
        pad_id += 2
    return BoardIR(
        board_id=f"c5_pdn_{'bunched' if bunched else 'spread'}{'_mixed' if mixed_packages else ''}",
        source_format="synthetic_witness",
        stackup=stackup,
        outline=BoardOutline(outer_ring=_rect(0, 0, 12, 12)),
        nets=[NetSpec(net_id=1, name="VDD", is_power=True), NetSpec(net_id=2, name="GND", is_ground=True)],
        voltage_domains=_selv_domains([1, 2], max_mv=3_300),
        copper=copper,
        drills=drills,
        components=comps,
        contract=SchematicAndTerminalContract(
            expected_net_pins=[
                NetPinLink(component_id=1, logical_pin_group_id=1, net_id=1),
                NetPinLink(component_id=1, logical_pin_group_id=2, net_id=2),
                *[
                    link
                    for cid in (2, 3, 4, 5)
                    for link in (
                        NetPinLink(component_id=cid, logical_pin_group_id=1, net_id=1),
                        NetPinLink(component_id=cid, logical_pin_group_id=2, net_id=2),
                    )
                ],
            ],
            terminals=[
                TerminalGroupSpec(
                    terminal_group_id=1, name="VDD_PORT", component_id=1, logical_pin_group_id=1, net_id=1, role="source"
                ),
                TerminalGroupSpec(
                    terminal_group_id=2, name="GND_PORT", component_id=1, logical_pin_group_id=2, net_id=2, role="return"
                ),
            ],
            pdn_ports=[
                PdnPortContract(
                    port_id="VDD_BANK",
                    supply_net_id=1,
                    return_net_id=2,
                    pos_terminal=1,
                    neg_terminal=2,
                    decap_component_ids=[2, 3, 4, 5],
                    freq_start_hz=1_000_000,
                    freq_stop_hz=500_000_000,
                    freq_points=41,
                )
            ],
        ),
        fab_rules=FabRuleDeck(min_drill_spacing_nm=200_000, allow_floating_copper_stubs=True),
    )


def test_m3_3_adr010_physics_invariants_and_c5_pdn_anti_cheat(tmp_path: Path):
    """M3-3: Q-1 insulation margins, Q-2 analytic_arcs parity, Q-3 J1+J2 cross-term, Q-5 hook, C5 M x M PDN."""
    mode, host = _exec_mode()
    cfg_2d = SimulationRequestConfig(fidelity_mode=FidelityMode.TWO_D_ONLY, timeout_s=180.0)

    _assert_pure_dc_limits(cfg_2d, mode, host)

    # --- Q-1: Voltage regime split ---
    b_unrated, _ = _sim(_hv_barrier_coupon(gap_mm=5.0, regime="UNSPECIFIED", unrated=True), cfg_2d, mode, host)
    assert b_unrated.overall_verdict == Verdict.FAILED and b_unrated.assumption_violations

    b_selv, _ = _sim(_hv_barrier_coupon(gap_mm=5.0, regime="SELV_NO_BARRIER"), cfg_2d, mode, host)
    assert not b_selv.infra_events and not b_selv.assumption_violations
    assert "build:insulation" in b_selv.accounting.contract_excluded_ids
    assert b_selv.accounting.skip_reasons.get("build:insulation") == SkipReason.NOT_APPLICABLE_SELV

    b_hv_fail, _ = _sim(_hv_barrier_coupon(gap_mm=3.0, regime="BARRIER_RATED"), cfg_2d, mode, host)
    b_hv_pass, _ = _sim(_hv_barrier_coupon(gap_mm=5.0, regime="BARRIER_RATED"), cfg_2d, mode, host)
    m_fail = b_hv_fail.build_facts.insulation.measurements[0]
    m_pass = b_hv_pass.build_facts.insulation.measurements[0]
    assert m_fail.creepage_margin_nm is not None and m_fail.creepage_margin_nm < 0 and not m_fail.passed
    assert m_pass.creepage_margin_nm is not None and m_pass.creepage_margin_nm > 0 and m_pass.passed
    assert m_pass.clearance_margin_nm > m_fail.clearance_margin_nm

    # --- Q-2: Curved BoardOutline.analytic_arcs parity across BOTH B2 and B3 ---
    b_chord, _ = _sim(_curved_outline_coupon(use_analytic_arc=False, outside_chord=False), cfg_2d, mode, host)
    b_arc, _ = _sim(_curved_outline_coupon(use_analytic_arc=True, outside_chord=False), cfg_2d, mode, host)
    assert not b_chord.infra_events and not b_arc.infra_events
    assert any(v.rule_id == "min_edge_clearance" for v in b_chord.build_facts.dfm.violations)
    assert not any(v.rule_id == "min_edge_clearance" for v in b_arc.build_facts.dfm.violations)
    assert b_arc.build_facts.dfm.min_observed_edge_clearance_nm > 1_000_000

    # B2 parity: copper outside the straight chord fails B2 CV-DFM, yet compiles cleanly inside the analytic arc!
    b_chord_out, _ = _sim(_curved_outline_coupon(use_analytic_arc=False, outside_chord=True), cfg_2d, mode, host)
    b_arc_out, _ = _sim(_curved_outline_coupon(use_analytic_arc=True, outside_chord=True), cfg_2d, mode, host)
    assert b_chord_out.overall_verdict == Verdict.FAILED
    assert any(v.get("code") == "CV-DFM" for v in b_chord_out.candidate_violations)
    assert not b_arc_out.infra_events and not b_arc_out.assumption_violations
    assert b_arc_out.build_facts is not None and not b_arc_out.build_facts.dfm.violations

    # --- Q-3: Simultaneous multi-rail J_total = J1 + J2 cross-term heating & Q-5 smooth RL default ---
    b_aligned, _ = _sim(_multi_rail_superposition_coupon(opposing=False), cfg_2d, mode, host)
    b_opposing, _ = _sim(_multi_rail_superposition_coupon(opposing=True), cfg_2d, mode, host)
    for b in (b_aligned, b_opposing):
        assert not b.infra_events and not b.assumption_violations
        assert b.overall_verdict == Verdict.VERIFIED
        assert b.receipt.error_bar_gating.enabled_by_default is False
        assert b.receipt.error_bar_gating.gating_rule == "delta > 2 * e_total"
        assert b.receipt.requested_fidelity_mode == FidelityMode.TWO_D_ONLY
        for rail in b.field_model.dc_rails:
            assert rail.executed_fidelity_mode == FidelityMode.TWO_D_ONLY
            assert rail.resistance_error_bounds is not None and rail.resistance_error_bounds.e_total > 0
            assert rail.resistance_error_bounds.e_numerical >= 0
    assert b_aligned.field_model.multi_rail_cross_term_power_w > 0.0
    assert b_opposing.field_model.multi_rail_cross_term_power_w < 0.0
    t_aligned = b_aligned.field_model.thermal_field.max_board_temp_k
    t_opposing = b_opposing.field_model.thermal_field.max_board_temp_k
    assert t_aligned > t_opposing + 0.5  # Aligned +2*J1.J2 heating strictly hotter than opposing -2*J1.J2!

    # --- C5: Live 3D Palace M x M mutual plane PDN anti-cheat ---
    cfg_pdn = SimulationRequestConfig(
        fidelity_mode=FidelityMode.FULL_3D,
        domain_fidelity={"pi": FidelityMode.FULL_3D},
        parts_catalog_dir=str(PARTS_DIR),
        timeout_s=300.0,
    )
    b_bunched, _ = _sim(_pdn_4decap_coupon(bunched=True), cfg_pdn, mode, host)
    b_spread, _ = _sim(_pdn_4decap_coupon(bunched=False), cfg_pdn, mode, host)
    b_mixed, _ = _sim(_pdn_4decap_coupon(bunched=True, mixed_packages=True), cfg_pdn, mode, host)
    for b in (b_bunched, b_spread, b_mixed):
        assert not b.infra_events and not b.assumption_violations
        assert "pi:VDD_BANK" in b.accounting.verified_ids
        (pdn,) = b.field_model.pdn_ports
        assert pdn.solver_backend == "Palace 0.20"
        assert pdn.port_decap_ids == [2, 3, 4, 5]
        assert b.physics_metrics.pdn_impedances[0].attached_decap_ids == [2, 3, 4, 5]
        r_mat = np.asarray(pdn.plane_r_matrix_ohm, dtype=float)
        l_mat = np.asarray(pdn.plane_l_matrix_h, dtype=float)
        assert r_mat.shape == (4, 4) and l_mat.shape == (4, 4)
        assert np.allclose(r_mat, r_mat.T, atol=1e-12) and np.allclose(l_mat, l_mat.T, atol=1e-15)
        assert float(np.linalg.eigvalsh(r_mat).min()) >= -1e-12
        assert float(np.linalg.eigvalsh(l_mat).min()) >= -1e-15
        # Off-diagonal mutual inductance strictly positive and passive <= min(L_ii, L_jj)
        assert l_mat[0, 1] > 0.0 and l_mat[0, 1] <= min(l_mat[0, 0], l_mat[1, 1]) + 1e-15

    l_bunch = np.asarray(b_bunched.field_model.pdn_ports[0].plane_l_matrix_h, dtype=float)
    l_spread = np.asarray(b_spread.field_model.pdn_ports[0].plane_l_matrix_h, dtype=float)
    z_bunch = b_bunched.physics_metrics.pdn_impedances[0].z_peak_ohm
    z_spread = b_spread.physics_metrics.pdn_impedances[0].z_peak_ohm
    z_mixed = b_mixed.physics_metrics.pdn_impedances[0].z_peak_ohm
    # Bunched decaps have stronger mutual coupling and strictly higher peak PDN impedance than spread decaps!
    assert float(l_bunch[0, 1]) > float(l_spread[0, 1])
    assert z_bunch > z_spread
    assert math.isfinite(z_mixed) and z_mixed > 0.0

    _write_receipt(
        tmp_path,
        "m3_3_adr010_and_c5_pdn",
        {
            "q1_unrated_rejected": bool(b_unrated.assumption_violations),
            "q1_selv_excluded": b_selv.accounting.skip_reasons.get("build:insulation").value,
            "q1_hv_fail_creepage_margin_nm": m_fail.creepage_margin_nm,
            "q1_hv_pass_creepage_margin_nm": m_pass.creepage_margin_nm,
            "q2_chord_edge_violation": True,
            "q2_arc_edge_clearance_nm": b_arc.build_facts.dfm.min_observed_edge_clearance_nm,
            "q3_aligned_max_temp_k": round(t_aligned, 3),
            "q3_opposing_max_temp_k": round(t_opposing, 3),
            "q3_cross_term_delta_k": round(t_aligned - t_opposing, 3),
            "c5_bunched_l01_nh": round(float(l_bunch[0, 1]) * 1e9, 4),
            "c5_spread_l01_nh": round(float(l_spread[0, 1]) * 1e9, 4),
            "c5_bunched_z_peak_ohm": round(z_bunch, 4),
            "c5_spread_z_peak_ohm": round(z_spread, 4),
            "c5_mixed_z_peak_ohm": round(z_mixed, 4),
        },
    )


# ---------------------------------------------------------------------------
# M3-4: Real Dense/Large Board Scale — L6-151 (>24 MB) & 152-Board Corpus
# ---------------------------------------------------------------------------


def test_m3_4_dense_large_board_l6_151_and_152_corpus_preflight(tmp_path: Path):
    """M3-4: Q-4 >16 MiB wire proof + real L6-150/L4-120 Docker runs + L6-151 preflight + 152-board corpus."""
    mode, host = _exec_mode()

    # Verify all 152 EasyEDA corpus zips exist and are hashed in pcb-data/manifest.json
    zips = sorted(CORPUS_152_DIR.glob("*.zip"))
    assert len(zips) == 152
    manifest_data = json.loads((DATA / "manifest.json").read_text(encoding="utf-8"))
    manifest_paths = {e["relpath"] for e in manifest_data["entries"]}
    for zp in zips:
        rel = str(zp.relative_to(DATA))
        assert rel in manifest_paths, f"Missing corpus board from manifest.json: {rel}"

    # Stratified multi-layer preflight import verification across L1, L2, L4, L6
    stratified = [
        "L1-1",
        "L2-21",
        "L2-50",
        "L4-110",
        "L4-120",
        "L6-150",
        "L6-151",
        "L6-152",
    ]
    preflight_stats = {}
    for prefix in stratified:
        matches = [zp for zp in zips if zp.name.startswith(f"{prefix}-")]
        assert len(matches) == 1, f"Expected 1 zip for {prefix}, got {matches}"
        b = import_easyeda_to_board_ir(matches[0], board_id=prefix, voltage_regime="SELV_NO_BARRIER")
        raw = dumps_canonical_board_ir(b)
        preflight_stats[prefix] = {
            "bytes": len(raw),
            "copper_primitives": len(b.copper),
            "drills": len(b.drills),
            "vias": sum(d.kind == "via" for d in b.drills),
            "milled_slots": len(b.outline.milled_slots),
        }

    # Verify real 24.28 MB L6-151 exceeds the retired 16 MiB wire cap and canonicalizes cleanly
    b_l6_151 = import_easyeda_to_board_ir(L6_151_ZIP, board_id="L6-151", voltage_regime="SELV_NO_BARRIER")
    raw_l6_151 = dumps_canonical_board_ir(b_l6_151)
    assert len(raw_l6_151) > 16 * 1024 * 1024
    assert len(b_l6_151.copper) >= 75_000 and len(b_l6_151.drills) >= 1_500 and len(b_l6_151.outline.milled_slots) >= 30

    # 1. Q-4 256 MiB wire/JSONL pipe proof: >24 MiB Canonical BoardIR executes end-to-end inside Docker :m3!
    big_base = _multi_rail_superposition_coupon(opposing=False)
    big_board = big_base.model_copy(
        update={
            "board_id": "q4_24mib_wire_proof",
            "preflight_audit": [
                PreFlightAuditEntry(
                    category="human_texture_preserved",
                    code="Q4_24MIB_WIRE_WITNESS",
                    detail="x" * (24 * 1024 * 1024),
                )
            ],
        }
    )
    raw_24m = dumps_canonical_board_ir(big_board)
    assert len(raw_24m) > 24 * 1024 * 1024
    t_q4 = time.perf_counter()
    res_24m, _ = simulate_board_bytes(
        raw_24m,
        config=SimulationRequestConfig(fidelity_mode=FidelityMode.TWO_D_ONLY, require_canonical_bytes=True, timeout_s=180.0),
        execution_mode=mode,
        docker_image=DOCKER_IMAGE,
        docker_host=host,
    )
    q4_wall_s = time.perf_counter() - t_q4
    assert not res_24m.infra_events and not res_24m.assumption_violations
    assert res_24m.overall_verdict == Verdict.VERIFIED
    assert res_24m.receipt.orphan_processes_detected == 0
    _assert_closed_world_accounting(res_24m)

    # 2. Real dense 6-layer L6-150 (1,716 vias) and 4-layer DDR FPGA L4-120 (6,269 prims) end-to-end in Docker :m3
    dense_runs = {}
    for label, zpath in (("L6-150", L6_150_ZIP), ("L4-120", L4_120_ZIP)):
        b_dense = import_easyeda_to_board_ir(zpath, board_id=label, voltage_regime="SELV_NO_BARRIER")
        raw_dense = dumps_canonical_board_ir(b_dense)
        t0 = time.perf_counter()
        res_dense, _ = simulate_board_bytes(
            raw_dense,
            config=SimulationRequestConfig(fidelity_mode=FidelityMode.TWO_D_ONLY, timeout_s=300.0),
            execution_mode=mode,
            docker_image=DOCKER_IMAGE,
            docker_host=host,
        )
        wall_s = time.perf_counter() - t0
        assert not res_dense.infra_events and not res_dense.assumption_violations
        assert res_dense.receipt.orphan_processes_detected == 0
        _assert_closed_world_accounting(res_dense)
        assert res_dense.build_facts is not None
        assert res_dense.accounting.skip_reasons.get("build:insulation") == SkipReason.NOT_APPLICABLE_SELV
        dense_runs[label] = {
            "bytes": len(raw_dense),
            "copper_primitives": len(b_dense.copper),
            "drills": len(b_dense.drills),
            "vias": sum(d.kind == "via" for d in b_dense.drills),
            "wall_s": round(wall_s, 3),
            "overall_verdict": res_dense.overall_verdict.value,
            "verified_ids": list(res_dense.accounting.verified_ids),
            "failed_ids": list(res_dense.accounting.failed_ids),
            "excluded_ids": list(res_dense.accounting.contract_excluded_ids),
            "dfm_violations": len(res_dense.build_facts.dfm.violations),
        }

    _write_receipt(
        tmp_path,
        "m3_4_dense_boards_and_152_corpus",
        {
            "corpus_zip_count": len(zips),
            "stratified_preflight": preflight_stats,
            "l6_151_canonical_bytes": len(raw_l6_151),
            "q4_24mib_wire_bytes": len(raw_24m),
            "q4_24mib_wall_s": round(q4_wall_s, 3),
            "q4_24mib_verdict": res_24m.overall_verdict.value,
            "dense_docker_runs": dense_runs,
        },
    )


# ---------------------------------------------------------------------------
# M3-5: Zero-Guesswork Visual Parts Moat & 3-Run Cold Byte-Identical Replay
# ---------------------------------------------------------------------------


def test_variant_ratings_and_semantic_queries():
    (bridge,) = query_parts(PARTS_DIR, search="GBJ2506", verdict="verified", has_datasheet=True)
    (sheet,) = get_part_bundle(PARTS_DIR, bridge.part_id).datasheets
    assert sheet.rating_scope == "family_envelope" and sheet.max_voltage_v == 1000
    assert sheet.variant_ratings["GBJ2506"] == {"max_voltage_v": 600, "max_current_a": 25}
    assert query_parts(PARTS_DIR, mpn="ADS1115IDGSR", verdict="verified", has_ibis=True)
    (hit,) = query_parts(PARTS_DIR, mpn="TL431", verdict="verified", has_spice=True)
    (shunt,) = get_part_bundle(PARTS_DIR, hit.part_id).spice_models
    assert shunt.pin_binding_verified
    assert 4.8 <= shunt.behavioral_measurements["vout_v"] <= 5.2
    assert 2.37 <= shunt.behavioral_measurements["vout_unity_v"] <= 2.62


@pytest.mark.parametrize("mpn", ["AMS1117", "DS18B20", "MMBT3904", "S8050"])
def test_same_mpn_different_manufacturers(mpn):
    hits = [e for e in query_parts(PARTS_DIR, mpn=mpn) if e.mpn == mpn]
    assert len({e.manufacturer for e in hits}) >= 2
    assert len({e.part_id for e in hits}) == len(hits)
    with pytest.raises(KeyError):
        get_part_bundle(PARTS_DIR, mpn)


def test_m3_5_zero_guesswork_visual_parts_moat_and_cold_replay(tmp_path: Path):
    """M3-5: 100% visual PDF parts moat (at least 2,457 bundles, 0 pdftotext) + 3-run cold byte-identical M3 replay."""
    mode, host = _exec_mode()
    manifest = load_catalog(PARTS_DIR)
    assert len(manifest.entries) == manifest.total_parts >= 2_457
    assert manifest.total_parts == manifest.verified_parts + manifest.failed_parts + manifest.inconclusive_parts
    assert manifest.verified_parts >= 2_217
    assert Counter(e.overall_verdict for e in manifest.entries)[Verdict.SKIPPED] == 0

    # Audit every JSON file in parts_library/ & pcb-data/manifest.json: 0 /Users/ leaks, 0 pdftotext
    assert "/Users/" not in (ROOT / "pcb-data/manifest.json").read_text(encoding="utf-8")
    for jf in sorted(PARTS_DIR.rglob("*.json")):
        raw_txt = jf.read_text(encoding="utf-8")
        assert "/Users/" not in raw_txt, f"Personal path leaked in {jf}"
        assert "ibis_touchstone_corpus_409/models/archives/repos" not in raw_txt
        assert "pdftotext" not in raw_txt or "pdftotext retired" in raw_txt, f"Legacy pdftotext leaked in {jf}"

    ledger = (PARTS_DIR / "m3_baseline_digest_ledger.json").read_bytes()
    assert (
        hashlib.sha256(ledger).hexdigest()
        == "da03fe707a0dbcc9b4c6c109df8814a7a80ba0df4e17c3e94bcea3fe7c7a2488"
    )
    # Check evidence through public serialized artifacts, independently of the B1 builder.
    sources, verified, oem = set(), set(), set()
    methods = Counter()
    ibis_dual_eps = notes_bundles = 0
    for entry in manifest.entries:
        raw = (PARTS_DIR / entry.bundle_relpath).read_bytes()
        assert hashlib.sha256(raw).hexdigest() == entry.bundle_sha256
        data = json.loads(raw)
        notes_bundles += bool(data["engineering_notes"] or any(s["engineering_notes"] for s in data["datasheets"]))
        for ep in data["ibis_endpoints"]:
            ibis_dual_eps += bool(ep["pullup_r_on_ohm"] and ep["pulldown_r_on_ohm"])
        for ds in data["datasheets"]:
            methods[ds["extraction_method"]] += 1
            pdf = ds["pdf_provenance"]
            if pdf["source_path"].startswith("raw_models/oem_fetched_pdfs/"):
                assert pdf["source_kind"] == "official_oem" and pdf["rights_tag"] == "oem_public_unspecified"
                if ds["verdict"] == "VERIFIED":
                    oem.add(pdf["sha256"])
        for kind, field, key in (
            ("datasheet", "datasheets", "pdf_provenance"),
            ("spice", "spice_models", "model_provenance"),
            ("ibis", "ibis_endpoints", "ibis_provenance"),
            ("touchstone", "touchstones", "touchstone_provenance"),
        ):
            for spec in data[field]:
                identity = kind, spec[key]["sha256"]
                sources.add(identity)
                if spec["verdict"] == "VERIFIED":
                    verified.add(identity)
        for note in data["notes"]:
            if note.startswith("{") and '"visual_metadata_sha256"' in note:
                sources.add(("datasheet", json.loads(note)["source"]["sha256"]))
    quarantine = json.loads((PARTS_DIR / "quarantine_manifest.json").read_bytes())
    for row in quarantine["entries"]:
        sources.add((row["modality"], row["sha256"]))
    for row in json.loads(ledger)["entries"]:
        eligible = verified if row["verdict"] == "VERIFIED" else sources
        assert (row["modality"], row["source_sha256"]) in eligible, row
    assert set(methods) == {"method_b2_hybrid_vision"} and methods["method_b2_hybrid_vision"] >= 2345
    assert ibis_dual_eps >= 814 and notes_bundles >= 2264
    index = DATA / "raw_models/oem_fetched_pdfs/datasheet_source_index.json"
    indexed = {item["sha256"] for item in json.loads(index.read_bytes())}
    assert len(indexed) >= 13 and indexed <= oem

    dlw_bundle = get_part_bundle(PARTS_DIR, "dlw21sn900sq2l")
    assert dlw_bundle.overall_verdict == Verdict.VERIFIED
    cm_meas = dlw_bundle.spice_models[0].behavioral_measurements
    assert 70.0 <= cm_meas["z_cm_100mhz_ohm"] <= 120.0 and cm_meas["r_dc_ohm"] <= 0.35

    assert any("DLW21SN900SQ2.s4p" in e["source_path"] for e in quarantine["entries"])
    tl_bad = get_part_bundle(PARTS_DIR, "libv2_diode_tl431bqdbztg4_sot_23")
    assert tl_bad.overall_verdict == Verdict.FAILED

    # 3-run cold byte-identical replay on multi-rail electrothermal M3 board inside fresh Docker containers
    board = _multi_rail_superposition_coupon(opposing=False)
    raw = dumps_canonical_board_ir(board)
    cfg = SimulationRequestConfig(fidelity_mode=FidelityMode.TWO_D_ONLY, timeout_s=180.0)
    dumps = []
    shas = []
    first = None
    for _ in range(3):
        if mode == "docker":
            close_shared_pools()
        b, tel = simulate_board_bytes(raw, config=cfg, execution_mode=mode, docker_image=DOCKER_IMAGE, docker_host=host)
        if first is None:
            first = b
        assert not b.infra_events and not b.assumption_violations
        assert b.overall_verdict == Verdict.VERIFIED
        assert b.receipt.network_disabled == (mode == "docker")
        assert b.receipt.orphan_processes_detected == 0
        dumps.append(dumps_canonical_facts_bundle(b))
        shas.append(tel.facts_bundle_sha256)

    assert dumps[0] == dumps[1] == dumps[2]
    assert shas[0] == shas[1] == shas[2]

    _write_receipt(
        tmp_path,
        "m3_5_parts_moat_and_cold_replay",
        {
            "total_parts": manifest.total_parts,
            "verified_parts": manifest.verified_parts,
            "datasheet_methods": dict(methods),
            "ibis_dual_r_on_endpoints": ibis_dual_eps,
            "bundles_with_engineering_notes": notes_bundles,
            "murata_dlw21_z_cm_100mhz_ohm": cm_meas["z_cm_100mhz_ohm"],
            "quarantined_assets": len(quarantine["entries"]),
            "platform_arch": first.receipt.platform_arch,
            "container_digest": first.receipt.container_digest,
            "cold_run_shas": shas,
            "cold_replay_byte_identical": True,
        },
    )
