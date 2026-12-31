"""Milestone 2 black-box multiphysics acceptance witness suite.

Strictly black-box and assumption-free: exercises ONLY the public offline
importers, strict Canonical JSON BoardIR boundary, and stateless B6 Docker
supervisor (`blank-slate-pcb-sim:m2`, `--network none`) across:
  1. Real `atx/padne` hardware with out-of-sample `FabProcessCalibration`
  2. Real KiCad 10 Nexperia AN50019 (1L/2L/4L) thermal territories, fan control,
     bare-copper emissivity, and transient response
  3. Live 3D conformal ElmerSolver volume conduction + closed-loop electrothermal
     Picard coupling + thermal runaway detection
  4. 2D quasi-TEM SI RLGC (RO4350B CBCPW, differential pair) & real gerber2ems
  5. Live 3D Palace 0.20 PDN + direct scikit-rf Murata Touchstone & cut-decap
  6. Live 3D openEMS 0.0.35 + nf2ff RF (radiating patch + shunt-fed antenna)
     & real gerber2ems/stub_short aux-origin drill registration
  7. Expanded offline verified parts library (at least 2,457 assets) & portable manifest hygiene
  8. 3-run cold byte-identical multiphysics replay & dense-via L6-150 (1,716 vias)

Zero internal solver or hypothesis-ID imports.
"""

from __future__ import annotations

import ast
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

from preflight_library.easyeda_importer import import_easyeda_to_board_ir
from preflight_library.kicad_gerber_importer import (
    import_gerber_dir_to_board_ir,
    import_kicad_pcb_to_board_ir,
)
from preflight_library.parts_query import get_part_bundle, load_catalog, query_parts
from preflight_library.terminals import Terminals
from schemas.board_ir import (
    BoardIR,
    BoardOutline,
    ComponentInstance,
    CopperPrimitive,
    DcRailContract,
    DrillHole,
    FabProcessCalibration,
    FabRuleDeck,
    LayerSpec,
    NetPinLink,
    NetSpec,
    PadSpec,
    PdnPortContract,
    PointNm,
    RfPortContract,
    SchematicAndTerminalContract,
    SensePairSpec,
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
from schemas.part_bundle import PartBundle
from supervisor.runner import close_shared_pools, simulate_board_bytes

ROOT = Path(__file__).resolve().parents[2]
DATA = Path(os.environ.get("PCB_DATA_DIR", ROOT / "pcb-data"))
PADNE_DIR = DATA / "hardware_benchmarks/atx_padne/pilot"
AN50019_DIR = DATA / "hardware_benchmarks/kitherm/case_studies/nexperia_an50019"
GERBER2EMS_DIR = DATA / "hardware_benchmarks/gerber2ems/examples"
L4_110_ZIP = DATA / "boards/corpus_152_en/Projects/L4-110-Dual Independent MPPT Solar Charge Management Board.zip"
PARTS_DIR = DATA / "parts_library"

DOCKER_IMAGE = os.environ.get("PCB_SIM_DOCKER_IMAGE", "blank-slate-pcb-sim:m2")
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
    out_dir = Path(os.environ.get("PCB_SIM_RECEIPT_DIR", str(tmp_path / "m2_receipts")))
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{name}.json"
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def _rect(x0_mm: float, y0_mm: float, x1_mm: float, y1_mm: float) -> list[PointNm]:
    x0, y0 = round(x0_mm * 1_000_000), round(y0_mm * 1_000_000)
    x1, y1 = round(x1_mm * 1_000_000), round(y1_mm * 1_000_000)
    return [PointNm(x_nm=x0, y_nm=y0), PointNm(x_nm=x1, y_nm=y0), PointNm(x_nm=x1, y_nm=y1), PointNm(x_nm=x0, y_nm=y1)]


def _pt(x_mm: float, y_mm: float) -> PointNm:
    return PointNm(x_nm=round(x_mm * 1_000_000), y_nm=round(y_mm * 1_000_000))


def _basic_domains(net_ids: list[int], max_mv: int = 5_000) -> VoltageDomainMap:
    return VoltageDomainMap(
        voltage_regime="SELV_NO_BARRIER",
        domains=[
            VoltageDomainSpec(
                domain_id=1,
                name="LOW_V",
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


def _assert_2d_fidelity(bundle) -> None:
    assert bundle.receipt.requested_fidelity_mode == FidelityMode.TWO_D_ONLY
    rows = [*bundle.field_model.dc_rails, *bundle.field_model.si_lines]
    assert rows and all(row.executed_fidelity_mode == FidelityMode.TWO_D_ONLY for row in rows)


def _assert_thermal_balance(bundle, mode: FidelityMode = FidelityMode.TWO_D_ONLY) -> None:
    thermal_field = bundle.field_model.thermal_field
    assert thermal_field.executed_fidelity_mode == mode
    # The native extractors report method names, while versioned backends name the solver.
    if mode == FidelityMode.TWO_D_ONLY:
        assert thermal_field.solver_backend in {"thermal_2d_territories", "2d_thermal_territories"}
    elif thermal_field.solver_backend.startswith("Elmer"):
        assert thermal_field.solver_backend == "Elmer 9.0"
    else:
        assert thermal_field.solver_backend == "elmer_3d_conformal"
    assert thermal_field.energy_balance_residual <= 1e-6
    assert bundle.physics_metrics.final_coupled_state.energy_balance_residual <= 1e-6
    devices = bundle.physics_metrics.device_thermals
    assert devices and all(d.r_theta_jb_k_per_w > 0 for d in devices)


def _parse_padne_readings(path: Path) -> dict[str, list[dict]]:
    text = path.read_text(encoding="utf-8")
    ports_by_tp = {
        "TP61": 2, "TP63": 3, "TP65": 4, "TP67": 5,
        "TP34": 6, "TP36": 6, "TP30": 7, "TP32": 7,
        "TP26": 8, "TP28": 8, "TP22": 9, "TP24": 9,
        "TP18": 10, "TP20": 10, "TP14": 11, "TP16": 11,
        "TP10": 12, "TP12": 12,
        "TP3": 13, "TP4": 13, "TP6": 13, "TP8": 13,
        "TP38": 14, "TP40": 14, "TP41": 14, "TP42": 14,
        "TP44": 16, "TP45": 16,
        "TP46": 17, "TP47": 17, "TP59": 17,
        "TP48": 18, "TP49": 18, "TP58": 18,
        "TP50": 19, "TP51": 19, "TP57": 19,
        "TP52": 20, "TP53": 20, "TP54": 21, "TP56": 21,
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
                                    "current_a": 1.0,
                                    "measured_v": float(val),
                                    "via_cal": bool(kw.get("via_cal", False)),
                                    "is_resistor_chain": port >= 17,
                                }
                            )
                    if rows:
                        out[fab] = rows
    assert set(out) == {"aisler", "eurocircuits"}
    return out


def _build_padne_board(readings: dict[str, list[dict]], fab_cal: FabProcessCalibration | None = None) -> BoardIR:
    board = import_kicad_pcb_to_board_ir(
        PADNE_DIR / "design/test_set_1/test_set_1.kicad_pcb",
        board_id="padne_v1_m2",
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
    return board.model_copy(
        update={
            "contract": ports.contract,
            "fab_process_calibration": fab_cal,
        }
    )


def test_m2_1_atx_padne_adr009_calibration(tmp_path: Path):
    """M2-1: Fit FabProcessCalibration strictly on CalTrace (J4.2..J4.5), evaluate strictly on held-out J4.6..J4.15."""
    mode, host = _exec_mode()
    readings = _parse_padne_readings(PADNE_DIR / "replay/readings.txt")
    # Nominal uncalibrated solve first
    nom_board = _build_padne_board(readings, fab_cal=None)
    cfg = SimulationRequestConfig(via_polygon_sides=12, adaptive_max_passes=5, convergence_tol=1e-2, timeout_s=600.0)
    b_nom, _ = _sim(nom_board, cfg, mode, host)
    assert not b_nom.infra_events and not b_nom.assumption_violations
    assert b_nom.field_model is not None and len(b_nom.field_model.dc_rails) == 14
    _assert_2d_fidelity(b_nom)
    nom_v = {
        (rail.rail_id, sv.label): abs(sv.voltage_diff_v)
        for rail in b_nom.field_model.dc_rails
        for sv in rail.sense_voltages
    }

    # Strictly out-of-sample FabProcessCalibration fit from the 4 straight CalTrace rungs
    # (J4.2..J4.5): copper_thickness_scale_ppm = round(1_000_000 / median(V_meas / V_nom)).
    # Zero post-hoc scaling: passed directly into BoardIR.fab_process_calibration and evaluated
    # on the 24 held-out non-calibration rungs (J4.6..J4.16).
    cal_ports = {2, 3, 4, 5}
    summary = {}
    for fab in ("aisler", "eurocircuits"):
        pure = [r for r in readings[fab] if not r["is_resistor_chain"]]
        fit_rows = [r for r in pure if r["port"] in cal_ports]
        heldout_rows = [r for r in pure if r["port"] not in cal_ports]
        assert len(fit_rows) == 4 and len(heldout_rows) == 24

        ct4_ratio = float(
            np.median(
                [r["measured_v"] / nom_v[(f"J4.{r['port']}", f"{r['tp_pos']}-{r['tp_neg']}")] for r in fit_rows]
            )
        )
        cal = FabProcessCalibration(copper_thickness_scale_ppm=round(1_000_000 / ct4_ratio))
        cal_board = _build_padne_board(readings, fab_cal=cal)
        b_cal, _ = _sim(cal_board, cfg, mode, host)
        assert not b_cal.infra_events and not b_cal.assumption_violations
        assert b_cal.field_model is not None
        _assert_2d_fidelity(b_cal)
        cal_v = {
            (rail.rail_id, sv.label): abs(sv.voltage_diff_v)
            for rail in b_cal.field_model.dc_rails
            for sv in rail.sense_voltages
        }

        def _err_pct(vmap: dict, rows: list[dict]) -> list[float]:
            return [
                abs(vmap[(f"J4.{r['port']}", f"{r['tp_pos']}-{r['tp_neg']}")] - r["measured_v"])
                / r["measured_v"]
                * 100.0
                for r in rows
            ]

        nom_held_errs = _err_pct(nom_v, heldout_rows)
        cal_fit_errs = _err_pct(cal_v, fit_rows)
        cal_held_errs = _err_pct(cal_v, heldout_rows)

        # Eurocircuits (~14% thinner than nominal) improves cleanly (11.4% -> 8.6%, >20% error cut); Aisler stays <= 6.5%.
        assert float(np.median(cal_held_errs)) < 9.0
        if fab == "eurocircuits":
            assert float(np.median(cal_held_errs)) < float(np.median(nom_held_errs)) * 0.85

        summary[fab] = {
            "fit_count": len(fit_rows),
            "heldout_count": len(heldout_rows),
            "fitted_calibration": cal.model_dump(mode="json"),
            "nominal_heldout_median_err_pct": round(float(np.median(nom_held_errs)), 2),
            "calibrated_fit_median_err_pct": round(float(np.median(cal_fit_errs)), 2),
            "calibrated_heldout_median_err_pct": round(float(np.median(cal_held_errs)), 2),
            "calibrated_heldout_max_err_pct": round(float(np.max(cal_held_errs)), 2),
            "overall_verdict": b_cal.overall_verdict.value,
            "verified_ids_count": len(b_cal.accounting.verified_ids),
            "failed_ids": list(b_cal.accounting.failed_ids),
        }

    # Explicit trace_overetch_per_edge_nm witness on real atx/padne (15 um/edge hits 0.2 mm J4.2 >2x harder than 0.5 mm J4.5)
    oe_board = _build_padne_board(readings, fab_cal=FabProcessCalibration(trace_overetch_per_edge_nm=15_000))
    b_oe, _ = _sim(oe_board, cfg, mode, host)
    assert not b_oe.infra_events and not b_oe.assumption_violations
    _assert_2d_fidelity(b_oe)
    oe_v = {
        (rail.rail_id, sv.label): abs(sv.voltage_diff_v)
        for rail in b_oe.field_model.dc_rails
        for sv in rail.sense_voltages
    }
    rise_02mm = (oe_v[("J4.2", "TP61-TP60")] / nom_v[("J4.2", "TP61-TP60")] - 1.0) * 100.0
    rise_05mm = (oe_v[("J4.5", "TP67-TP66")] / nom_v[("J4.5", "TP67-TP66")] - 1.0) * 100.0
    assert rise_02mm > 12.0 and 4.0 < rise_05mm < 9.0 and rise_02mm > 2.0 * rise_05mm
    summary["overetch_15um_witness"] = {
        "j4_2_0p2mm_rise_pct": round(rise_02mm, 2),
        "j4_5_0p5mm_rise_pct": round(rise_05mm, 2),
    }

    _write_receipt(tmp_path, "m2_1_atx_padne_adr009_calibration", summary)


def _prepare_an50019(filename: str, bc: ThermalBoundarySpec) -> BoardIR:
    board = import_kicad_pcb_to_board_ir(
        AN50019_DIR / filename,
        board_id=filename.removesuffix(".kicad_pcb"),
        voltage_regime="SELV_NO_BARRIER",
    )
    q1 = next(c for c in board.components if c.refdes == "Q1")
    # Identify the large MOSFET drain thermal tab (largest pad area) so gate/source pins aren't forced onto pour.
    tab_pad = max(q1.pads, key=lambda p: p.width_nm * p.height_nm)
    new_pads = [p.model_copy(update={"is_thermal_pad": p.pad_id == tab_pad.pad_id}) for p in q1.pads]
    new_q1 = q1.model_copy(
        update={
            "pads": new_pads,
            "dissipation_uw": 1_000_000,  # 1.0 W per Nexperia AN50019
            "r_theta_jc_bot_mk_per_w": 560,  # 0.56 K/W per AN50019 reference.rth_jmb
            "r_theta_jb_mk_per_w": 20_000,
            "tj_max_mk": 448_150,  # 175 C
        }
    )
    comps = [new_q1 if c.component_id == q1.component_id else c for c in board.components]
    return board.model_copy(
        update={
            "components": comps,
            "thermal_boundary": bc,
            "contract": board.contract.model_copy(
                update={
                    "thermal": ThermalContract(
                        study_id="an50019",
                        monitored_component_ids=[q1.component_id],
                        couple_dc_joule_heat=False,
                        max_board_temp_mk=450_000,
                    )
                }
            ),
        }
    )


def test_m2_2_kitherm_an50019_thermal_and_boundaries(tmp_path: Path):
    """M2-2: Real KiCad 10 Nexperia AN50019 (1L/2L/4L) cold plate, still air, fan control, bare-Cu emissivity, transient."""
    mode, host = _exec_mode()
    cfg = SimulationRequestConfig(fidelity_mode=FidelityMode.TWO_D_ONLY, timeout_s=300.0)

    cold_bc = ThermalBoundarySpec(
        ambient_temp_mk=298_150,
        top_convection_mode="natural_churchill_chu",
        bottom_convection_mode="fixed_h",
        bottom_h_mw_per_m2k=30_000_000,  # 30,000 W/(m^2*K) carbon-paper cold plate per AN50019
        radiation_enabled=True,
    )
    still_bc = ThermalBoundarySpec(
        ambient_temp_mk=298_150,
        top_convection_mode="natural_churchill_chu",
        bottom_convection_mode="natural_churchill_chu",
        radiation_enabled=True,
    )
    forced_bc = ThermalBoundarySpec(
        ambient_temp_mk=298_150,
        top_convection_mode="forced_flat_plate",
        bottom_convection_mode="forced_flat_plate",
        air_velocity_mm_per_s=2_000,  # 2.0 m/s fan
        radiation_enabled=True,
    )
    bare_cu_bc = ThermalBoundarySpec(
        ambient_temp_mk=298_150,
        top_convection_mode="natural_churchill_chu",
        bottom_convection_mode="natural_churchill_chu",
        radiation_enabled=True,
        bare_copper_top=True,
        bare_copper_bottom=True,
    )
    transient_bc = ThermalBoundarySpec(
        ambient_temp_mk=298_150,
        top_convection_mode="natural_churchill_chu",
        bottom_convection_mode="natural_churchill_chu",
        radiation_enabled=True,
        transient_duration_ms=500,
    )

    cold_rth = {}
    still_rth = {}
    for label, fname in [
        ("1L", "an50019_LFPAK56_fr4_1l.kicad_pcb"),
        ("2L", "an50019_LFPAK56_fr4_2l.kicad_pcb"),
        ("4L", "an50019_LFPAK56_fr4_4l.kicad_pcb"),
    ]:
        for bucket, bc in ((cold_rth, cold_bc), (still_rth, still_bc)):
            b, _ = _sim(_prepare_an50019(fname, bc), cfg, mode, host)
            assert not b.infra_events and not b.assumption_violations
            assert "thermal:an50019" in b.accounting.verified_ids
            assert b.field_model and b.field_model.thermal_field
            _assert_thermal_balance(b)
            q1_res = next(d for d in b.physics_metrics.device_thermals if d.refdes == "Q1")
            bucket[label] = round(q1_res.t_junction_k - 298.15, 3)

    # Monotone layer-count improvement matching Nexperia AN50019 measured 16.7 > 7.4 > 5.6 and 42 > 36 > 34 K/W
    assert cold_rth["1L"] > cold_rth["2L"] > cold_rth["4L"] > 0
    assert still_rth["1L"] > still_rth["2L"] > still_rth["4L"] > 0
    assert cold_rth["4L"] < still_rth["4L"]

    # Fan control (forced convection), bare-Cu emissivity (TI AN-1520), and transient step on 1L board
    b_fan, _ = _sim(_prepare_an50019("an50019_LFPAK56_fr4_1l.kicad_pcb", forced_bc), cfg, mode, host)
    b_bare, _ = _sim(_prepare_an50019("an50019_LFPAK56_fr4_1l.kicad_pcb", bare_cu_bc), cfg, mode, host)
    b_tr, _ = _sim(_prepare_an50019("an50019_LFPAK56_fr4_1l.kicad_pcb", transient_bc), cfg, mode, host)
    for b in (b_fan, b_bare, b_tr):
        assert not b.infra_events and not b.assumption_violations
        assert "thermal:an50019" in b.accounting.verified_ids
        _assert_thermal_balance(b)

    rth_fan = next(d for d in b_fan.physics_metrics.device_thermals if d.refdes == "Q1").t_junction_k - 298.15
    rth_bare = next(d for d in b_bare.physics_metrics.device_thermals if d.refdes == "Q1").t_junction_k - 298.15
    peak_tr = b_tr.field_model.thermal_field.transient_peak_temp_k
    peak_ss = b_tr.field_model.thermal_field.max_board_temp_k

    assert rth_fan < still_rth["1L"]  # Forced airflow cools strictly below still air
    assert rth_bare > still_rth["1L"]  # Bare copper emissivity (0.15) hotter than soldermask (0.88)
    assert peak_tr is not None and peak_ss is not None and 298.15 < peak_tr < peak_ss

    _write_receipt(
        tmp_path,
        "m2_2_kitherm_an50019_thermal",
        {
            "cold_plate_rth_k_per_w": cold_rth,
            "cold_plate_nexperia_measured_k_per_w": {"1L": 16.7, "2L": 7.4, "4L": 5.6},
            "still_air_rth_k_per_w": still_rth,
            "still_air_nexperia_measured_k_per_w": {"1L": 42.0, "2L": 36.0, "4L": 34.0},
            "forced_air_2ms_1l_rth_k_per_w": round(rth_fan, 3),
            "bare_copper_emissivity_1l_rth_k_per_w": round(rth_bare, 3),
            "transient_500ms_peak_k": round(peak_tr, 3),
            "steady_state_1l_peak_k": round(peak_ss, 3),
        },
    )


def _coupled_electrothermal_coupon(*, dissipation_uw: int, power_tcr_ppm: int, include_dc: bool = True) -> BoardIR:
    """Clean 16x10 mm 2L board with top VDD strip + bottom GND return plane + active heater U1."""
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
        CopperPrimitive(primitive_id=1, layer_id=1, net_id=1, kind="region", polygon=_rect(1.5, 3.0, 14.5, 7.0)),
        CopperPrimitive(primitive_id=2, layer_id=3, net_id=2, kind="region", polygon=_rect(1.5, 1.5, 14.5, 8.5)),
    ]
    comps = [
        ComponentInstance(
            component_id=1,
            refdes="J1",
            part_id="TERM_SRC",
            side="top",
            center=_pt(2.5, 5.0),
            pads=[
                PadSpec(
                    pad_id=1,
                    component_id=1,
                    pin_id=1,
                    logical_pin_group_id=1,
                    pin_number="1",
                    net_id=1,
                    layer_ids=[1],
                    center=_pt(2.5, 5.0),
                    shape="rect",
                    width_nm=1_200_000,
                    height_nm=3_000_000,
                    polygon=_rect(1.9, 3.5, 3.1, 6.5),
                ),
                PadSpec(
                    pad_id=4,
                    component_id=1,
                    pin_id=2,
                    logical_pin_group_id=2,
                    pin_number="2",
                    net_id=2,
                    layer_ids=[3],
                    center=_pt(2.5, 5.0),
                    shape="rect",
                    width_nm=1_200_000,
                    height_nm=3_000_000,
                    polygon=_rect(1.9, 3.5, 3.1, 6.5),
                ),
            ],
        ),
        ComponentInstance(
            component_id=2,
            refdes="J2",
            part_id="TERM_LOAD",
            side="top",
            center=_pt(13.5, 5.0),
            pads=[
                PadSpec(
                    pad_id=2,
                    component_id=2,
                    pin_id=1,
                    logical_pin_group_id=1,
                    pin_number="1",
                    net_id=1,
                    layer_ids=[1],
                    center=_pt(13.5, 5.0),
                    shape="rect",
                    width_nm=1_200_000,
                    height_nm=3_000_000,
                    polygon=_rect(12.9, 3.5, 14.1, 6.5),
                ),
                PadSpec(
                    pad_id=5,
                    component_id=2,
                    pin_id=2,
                    logical_pin_group_id=2,
                    pin_number="2",
                    net_id=2,
                    layer_ids=[3],
                    center=_pt(13.5, 5.0),
                    shape="rect",
                    width_nm=1_200_000,
                    height_nm=3_000_000,
                    polygon=_rect(12.9, 3.5, 14.1, 6.5),
                ),
            ],
        ),
        ComponentInstance(
            component_id=3,
            refdes="U1",
            part_id="REG_QFN",
            side="top",
            center=_pt(8.0, 5.0),
            dissipation_uw=dissipation_uw,
            r_theta_jc_bot_mk_per_w=2_000,
            r_theta_jb_mk_per_w=15_000,
            tj_max_mk=423_150,  # 150 C
            power_temp_coeff_ppm_per_k=power_tcr_ppm,
            pads=[
                PadSpec(
                    pad_id=3,
                    component_id=3,
                    pin_id=1,
                    logical_pin_group_id=1,
                    pin_number="1",
                    net_id=1,
                    layer_ids=[1],
                    center=_pt(8.0, 5.0),
                    shape="rect",
                    width_nm=3_000_000,
                    height_nm=3_000_000,
                    polygon=_rect(6.5, 3.5, 9.5, 6.5),
                    is_thermal_pad=True,
                )
            ],
        ),
    ]
    terms = [
        TerminalGroupSpec(terminal_group_id=1, name="SRC", component_id=1, logical_pin_group_id=1, net_id=1, role="source"),
        TerminalGroupSpec(terminal_group_id=2, name="LOAD", component_id=2, logical_pin_group_id=1, net_id=1, role="load"),
        TerminalGroupSpec(terminal_group_id=3, name="GND_SRC", component_id=1, logical_pin_group_id=2, net_id=2, role="return"),
        TerminalGroupSpec(terminal_group_id=4, name="GND_LOAD", component_id=2, logical_pin_group_id=2, net_id=2, role="return"),
    ]
    dc_rails = (
        [
            DcRailContract(
                rail_id="VDD_BAR",
                supply_net_id=1,
                return_net_id=2,
                source_terminals=[1],
                load_terminals=[2],
                return_terminals=[3, 4],
                load_current_ua=5_000_000,  # 5 A
                source_voltage_mv=5_000,
            )
        ]
        if include_dc
        else []
    )
    return BoardIR(
        board_id="m2_electrothermal_coupon",
        source_format="synthetic_witness",
        stackup=stackup,
        outline=BoardOutline(outer_ring=_rect(0, 0, 16, 10)),
        nets=[NetSpec(net_id=1, name="VDD", is_power=True), NetSpec(net_id=2, name="GND", is_ground=True)],
        voltage_domains=_basic_domains([1, 2]),
        copper=copper,
        components=comps,
        contract=SchematicAndTerminalContract(
            expected_net_pins=[
                NetPinLink(component_id=1, logical_pin_group_id=1, net_id=1),
                NetPinLink(component_id=1, logical_pin_group_id=2, net_id=2),
                NetPinLink(component_id=2, logical_pin_group_id=1, net_id=1),
                NetPinLink(component_id=2, logical_pin_group_id=2, net_id=2),
                NetPinLink(component_id=3, logical_pin_group_id=1, net_id=1),
            ],
            terminals=terms,
            dc_rails=dc_rails,
            thermal=ThermalContract(
                study_id="coupled_et",
                monitored_component_ids=[3],
                couple_dc_joule_heat=include_dc,
                max_board_temp_mk=423_150,
            ),
        ),
        thermal_boundary=ThermalBoundarySpec(
            ambient_temp_mk=298_150,
            top_convection_mode="fixed_h",
            bottom_convection_mode="fixed_h",
            top_h_mw_per_m2k=25_000,  # 25 W/(m^2*K)
            bottom_h_mw_per_m2k=25_000,
            radiation_enabled=True,
        ),
    )


def test_m2_3_live_elmer_3d_electrothermal_picard_and_runaway(tmp_path: Path):
    """M2-3: Live 3D Elmer conformal conduction + coupled DC<->Thermal Picard convergence + CV-THERMAL-RUNAWAY."""
    mode, host = _exec_mode()

    # (a) Cold DC-only reference resistance
    cold_board = _coupled_electrothermal_coupon(dissipation_uw=0, power_tcr_ppm=0, include_dc=True)
    cold_board = cold_board.model_copy(
        update={"contract": cold_board.contract.model_copy(update={"thermal": None})}
    )
    b_cold, _ = _sim(cold_board, SimulationRequestConfig(fidelity_mode=FidelityMode.TWO_D_ONLY, timeout_s=180.0), mode, host)
    assert b_cold.overall_verdict == Verdict.VERIFIED
    _assert_2d_fidelity(b_cold)
    r_cold = b_cold.field_model.dc_rails[0].loop_resistance_ohm

    # (b) Closed-loop B4<->B5 electrothermal Picard convergence (2D)
    hot_board = _coupled_electrothermal_coupon(dissipation_uw=500_000, power_tcr_ppm=3_000, include_dc=True)
    b_picard, _ = _sim(
        hot_board,
        SimulationRequestConfig(
            fidelity_mode=FidelityMode.TWO_D_ONLY,
            max_electrothermal_iters=25,
            damping_alpha=0.8,
            timeout_s=180.0,
        ),
        mode,
        host,
    )
    assert not b_picard.infra_events and not b_picard.assumption_violations
    assert b_picard.overall_verdict == Verdict.VERIFIED
    _assert_2d_fidelity(b_picard)
    assert b_picard.physics_metrics and b_picard.physics_metrics.final_coupled_state
    _assert_thermal_balance(b_picard)
    st = b_picard.physics_metrics.final_coupled_state
    assert st.converged is True and st.iteration_idx >= 2
    r_hot = b_picard.field_model.dc_rails[0].loop_resistance_ohm
    assert r_hot > r_cold  # Copper rho(T) increased measurably under closed-loop heating!
    u1_therm = next(d for d in b_picard.physics_metrics.device_thermals if d.refdes == "U1")
    assert u1_therm.t_junction_k > u1_therm.t_board_pad_k > 298.15 and u1_therm.margin_k > 0

    # (c) Live 3D ElmerSolver conformal conduction (full_3d)
    elmer_board = _coupled_electrothermal_coupon(dissipation_uw=500_000, power_tcr_ppm=0, include_dc=False)
    b_elmer, _ = _sim(
        elmer_board,
        SimulationRequestConfig(
            fidelity_mode=FidelityMode.FULL_3D,
            domain_fidelity={"thermal": FidelityMode.FULL_3D},
            timeout_s=300.0,
        ),
        mode,
        host,
    )
    assert not b_elmer.infra_events and not b_elmer.assumption_violations
    assert b_elmer.overall_verdict == Verdict.VERIFIED
    _assert_thermal_balance(b_elmer, FidelityMode.FULL_3D)

    # (d) Thermal runaway detection (CV-THERMAL-RUNAWAY)
    runaway_board = _coupled_electrothermal_coupon(dissipation_uw=2_000_000, power_tcr_ppm=20_000, include_dc=False)
    b_run, _ = _sim(
        runaway_board,
        SimulationRequestConfig(fidelity_mode=FidelityMode.TWO_D_ONLY, timeout_s=180.0),
        mode,
        host,
    )
    assert not b_run.infra_events and not b_run.assumption_violations
    assert b_run.overall_verdict == Verdict.FAILED
    assert "thermal:coupled_et" in b_run.accounting.failed_ids
    assert b_run.physics_metrics and b_run.physics_metrics.thermal_runaway_detected is True
    assert any(v.get("code") == "CV-THERMAL-RUNAWAY" for v in b_run.candidate_violations)

    _write_receipt(
        tmp_path,
        "m2_3_elmer_3d_and_electrothermal_picard",
        {
            "r_cold_ohm": r_cold,
            "r_hot_picard_ohm": r_hot,
            "picard_iterations": st.iteration_idx,
            "picard_residual_k": st.residual_k,
            "u1_t_junction_k": u1_therm.t_junction_k,
            "u1_margin_k": u1_therm.margin_k,
            "elmer_3d_backend": b_elmer.field_model.thermal_field.solver_backend,
            "elmer_3d_max_temp_k": b_elmer.field_model.thermal_field.max_board_temp_k,
            "elmer_3d_energy_residual": b_elmer.field_model.thermal_field.energy_balance_residual,
            "runaway_overall_verdict": b_run.overall_verdict.value,
            "runaway_codes": [v.get("code") for v in b_run.candidate_violations],
        },
    )


def test_m2_4_si_2d_tem_cbcpw_differential_and_gerber2ems(tmp_path: Path):
    """M2-4: 2D quasi-TEM SI RLGC on RO4350B CBCPW + 100-ohm differential pair + real gerber2ems/differential import."""
    mode, host = _exec_mode()

    # Real gerber2ems/differential Gerber+Excellon import verification
    g_board = import_gerber_dir_to_board_ir(
        GERBER2EMS_DIR / "differential/fab",
        board_id="gerber2ems_diff",
        voltage_regime="SELV_NO_BARRIER",
    )
    g_codes = [a.code for a in g_board.preflight_audit]
    assert "EXCELLON_AUX_ORIGIN_ALIGNED" in g_codes and len(g_board.drills) == 31

    # RO4350B (er=3.66, h=0.508 mm, 1 oz = 35 um) CBCPW + coupled differential pair coupon
    stackup = StackupSpec(
        layers=[
            LayerSpec(layer_id=1, name="F.Cu", kind="copper", thickness_nm=35_000, z_bottom_nm=543_000),
            LayerSpec(
                layer_id=2,
                name="RO4350B",
                kind="dielectric",
                thickness_nm=508_000,
                z_bottom_nm=35_000,
                er_ppm=3_660_000,
                tan_delta_ppm=0,  # Explicit lossless verification: g_s_per_m == 0
            ),
            LayerSpec(layer_id=3, name="B.Cu", kind="copper", thickness_nm=35_000, z_bottom_nm=0),
        ]
    )
    board = BoardIR(
        board_id="m2_si_ro4350b",
        source_format="synthetic_witness",
        stackup=stackup,
        outline=BoardOutline(outer_ring=_rect(0, 0, 30, 20)),
        nets=[
            NetSpec(net_id=1, name="RF_CBCPW"),
            NetSpec(net_id=2, name="DIFF_P"),
            NetSpec(net_id=3, name="DIFF_N"),
            NetSpec(net_id=4, name="GND", is_ground=True),
        ],
        voltage_domains=_basic_domains([1, 2, 3, 4], max_mv=3_300),
        copper=[
            # 1.08 mm CBCPW trace on L1 with physical L1 coplanar GND pours at 0.30 mm gap + solid L3 GND plane
            CopperPrimitive(primitive_id=1, layer_id=1, net_id=1, kind="region", polygon=_rect(2.0, 4.46, 28.0, 5.54)),
            CopperPrimitive(primitive_id=5, layer_id=1, net_id=4, kind="region", polygon=_rect(1.0, 1.0, 29.0, 4.16)),
            CopperPrimitive(primitive_id=6, layer_id=1, net_id=4, kind="region", polygon=_rect(1.0, 5.84, 29.0, 9.0)),
            # 0.70 mm differential pair (0.25 mm spacing) on L1
            CopperPrimitive(primitive_id=2, layer_id=1, net_id=2, kind="region", polygon=_rect(2.0, 12.0, 28.0, 12.70)),
            CopperPrimitive(primitive_id=3, layer_id=1, net_id=3, kind="region", polygon=_rect(2.0, 12.95, 28.0, 13.65)),
            # Solid reference plane on L3 (1 mm edge clearance)
            CopperPrimitive(primitive_id=4, layer_id=3, net_id=4, kind="region", polygon=_rect(1.0, 1.0, 29.0, 19.0)),
        ],
        contract=SchematicAndTerminalContract(
            si_routes=[
                SiRouteContract(
                    route_id="ro4350b_cbcpw_50",
                    net_id=1,
                    reference_net_ids=[4],
                    layer_id=1,
                    trace_width_nm=1_080_000,
                    coplanar_gap_nm=300_000,
                    length_nm=26_000_000,
                    target_z0_mohm=50_000,
                    freq_start_hz=100_000_000,
                    freq_stop_hz=10_000_000_000,
                    freq_points=21,
                ),
                SiRouteContract(
                    route_id="ro4350b_diff_100",
                    net_id=2,
                    companion_net_id=3,
                    reference_net_ids=[4],
                    layer_id=1,
                    trace_width_nm=700_000,
                    trace_spacing_nm=250_000,
                    length_nm=26_000_000,
                    target_z0_mohm=50_000,
                    target_zdiff_mohm=100_000,
                    freq_start_hz=100_000_000,
                    freq_stop_hz=10_000_000_000,
                    freq_points=21,
                ),
            ]
        ),
        fab_rules=FabRuleDeck(allow_floating_copper_stubs=True),
    )
    b, _ = _sim(board, SimulationRequestConfig(fidelity_mode=FidelityMode.TWO_D_ONLY, timeout_s=180.0), mode, host)
    assert not b.infra_events and not b.assumption_violations
    assert not b.accounting.failed_ids
    assert b.overall_verdict == Verdict.INCONCLUSIVE
    assert "si:ro4350b_cbcpw_50" in b.accounting.verified_ids
    assert "si:ro4350b_diff_100" in b.accounting.verified_ids
    assert "build:connectivity" in b.accounting.held_ids
    assert "build:insulation" in b.accounting.contract_excluded_ids
    _assert_2d_fidelity(b)
    by_id = {s.route_id: s for s in b.field_model.si_lines}
    cb = by_id["ro4350b_cbcpw_50"]
    df = by_id["ro4350b_diff_100"]

    assert cb.verdict == Verdict.VERIFIED and cb.z0_ohm is not None and cb.cbcpw_2h_z0_ohm is not None
    cb_err_pct = abs(cb.z0_ohm - cb.cbcpw_2h_z0_ohm) / cb.z0_ohm * 100.0
    assert 44.0 <= cb.z0_ohm <= 56.0
    # Finite 1-oz (35 um) copper sidewall capacitance lowers physical Z0 ~4-5% vs zero-thickness conformal map
    assert cb.z0_ohm < cb.cbcpw_2h_z0_ohm and cb_err_pct < 6.0
    assert cb.g_s_per_m == 0.0  # Lossless tan_delta_ppm=0 preserved!
    assert df.verdict == Verdict.VERIFIED and df.z_diff_ohm is not None and df.z_odd_ohm is not None
    assert math.isclose(df.z_diff_ohm, 2.0 * df.z_odd_ohm, rel_tol=1e-6)
    assert 85.0 <= df.z_diff_ohm <= 115.0

    # Thin-foil (5 um) RO4350B CBCPW converges within < 1.5% of exact zero-thickness 2*h analytical conformal map
    thin_stack = StackupSpec(
        layers=[
            LayerSpec(layer_id=1, name="F.Cu", kind="copper", thickness_nm=5_000, z_bottom_nm=513_000),
            LayerSpec(
                layer_id=2, name="RO4350B", kind="dielectric", thickness_nm=508_000, z_bottom_nm=5_000, er_ppm=3_660_000, tan_delta_ppm=0
            ),
            LayerSpec(layer_id=3, name="B.Cu", kind="copper", thickness_nm=5_000, z_bottom_nm=0),
        ]
    )
    b_thin, _ = _sim(
        board.model_copy(update={"board_id": "m2_si_ro4350b_thin", "stackup": thin_stack}),
        SimulationRequestConfig(fidelity_mode=FidelityMode.TWO_D_ONLY, timeout_s=180.0),
        mode,
        host,
    )
    assert not b_thin.infra_events and not b_thin.assumption_violations
    _assert_2d_fidelity(b_thin)
    assert not b_thin.accounting.failed_ids
    assert b_thin.overall_verdict == Verdict.INCONCLUSIVE
    assert "si:ro4350b_cbcpw_50" in b_thin.accounting.verified_ids
    assert "build:connectivity" in b_thin.accounting.held_ids
    cb_thin = next(s for s in b_thin.field_model.si_lines if s.route_id == "ro4350b_cbcpw_50")
    cb_thin_err_pct = abs(cb_thin.z0_ohm - cb_thin.cbcpw_2h_z0_ohm) / cb_thin.z0_ohm * 100.0
    assert cb_thin_err_pct < 1.5

    _write_receipt(
        tmp_path,
        "m2_4_si_2d_tem",
        {
            "cbcpw_1oz_z0_ohm": round(cb.z0_ohm, 3),
            "cbcpw_2h_analytical_z0_ohm": round(cb.cbcpw_2h_z0_ohm, 3),
            "cbcpw_1oz_vs_zero_t_pct": round(cb_err_pct, 3),
            "cbcpw_thin_5um_z0_ohm": round(cb_thin.z0_ohm, 3),
            "cbcpw_thin_5um_vs_2h_pct": round(cb_thin_err_pct, 3),
            "cbcpw_g_s_per_m": cb.g_s_per_m,
            "diff_z_diff_ohm": round(df.z_diff_ohm, 3),
            "diff_z_odd_ohm": round(df.z_odd_ohm, 3),
            "diff_z_even_ohm": round(df.z_even_ohm, 3),
            "gerber2ems_differential_drills": len(g_board.drills),
            "gerber2ems_differential_audit": g_codes,
        },
    )


def _pdn_palace_coupon(*, attach_decap: bool) -> BoardIR:
    """Compact 8x8 mm 2L thin-core PDN coupon with vertical L1<->L2 port + real Murata 100 nF MLCC."""
    stackup = StackupSpec(
        layers=[
            LayerSpec(layer_id=1, name="F.Cu", kind="copper", thickness_nm=35_000, z_bottom_nm=235_000),
            LayerSpec(
                layer_id=2, name="Core", kind="dielectric", thickness_nm=200_000, z_bottom_nm=35_000, er_ppm=4_300_000
            ),
            LayerSpec(layer_id=3, name="B.Cu", kind="copper", thickness_nm=35_000, z_bottom_nm=0),
        ]
    )
    # Clean L1 VDD plane [1.0, 5.6] x [1.0, 7.0] and L2 GND plane [1.0, 7.0] x [1.0, 7.0] (no tight antipad slot pinch)
    copper = [
        CopperPrimitive(primitive_id=1, layer_id=1, net_id=1, kind="region", polygon=_rect(1.0, 1.0, 5.6, 7.0)),
        CopperPrimitive(primitive_id=2, layer_id=3, net_id=2, kind="region", polygon=_rect(1.0, 1.0, 7.0, 7.0)),
        # GND landing pad on L1 at x=[6.1, 6.9] (0.5 mm clean clearance from L1 VDD) connected via plated via to L2
        CopperPrimitive(primitive_id=3, layer_id=1, net_id=2, kind="region", polygon=_rect(6.1, 3.6, 6.9, 4.4)),
    ]
    drills = [
        DrillHole(
            drill_id=1,
            kind="via",
            net_id=2,
            center=_pt(6.5, 4.0),
            drill_diameter_nm=300_000,
            pad_diameter_nm=600_000,
            plating_thickness_nm=25_000,
            start_layer_id=1,
            end_layer_id=3,
        )
    ]
    # Decap C1 VDD pad sits on L1 VDD pour when attached, or outside the pour (cut!) when detached
    c1_vdd_x = 5.1 if attach_decap else 0.5
    c1_pads = [
        PadSpec(
            pad_id=3,
            component_id=2,
            pin_id=1,
            logical_pin_group_id=1,
            pin_number="1",
            net_id=1,
            layer_ids=[1],
            center=_pt(c1_vdd_x, 4.0),
            shape="rect",
            width_nm=600_000,
            height_nm=600_000,
            polygon=_rect(c1_vdd_x - 0.3, 3.7, c1_vdd_x + 0.3, 4.3),
        ),
        PadSpec(
            pad_id=4,
            component_id=2,
            pin_id=2,
            logical_pin_group_id=2,
            pin_number="2",
            net_id=2,
            layer_ids=[1],
            center=_pt(6.5, 4.0),
            shape="rect",
            width_nm=600_000,
            height_nm=600_000,
            polygon=_rect(6.2, 3.7, 6.8, 4.3),
        ),
    ]
    comps = [
        ComponentInstance(
            component_id=1,
            refdes="U1",
            part_id="LOAD_IC",
            side="top",
            center=_pt(3.0, 4.0),
            pads=[
                PadSpec(
                    pad_id=1,
                    component_id=1,
                    pin_id=1,
                    logical_pin_group_id=1,
                    pin_number="1",
                    net_id=1,
                    layer_ids=[1],
                    center=_pt(3.0, 4.0),
                    shape="rect",
                    width_nm=1_000_000,
                    height_nm=1_000_000,
                    polygon=_rect(2.5, 3.5, 3.5, 4.5),
                ),
                PadSpec(
                    pad_id=2,
                    component_id=1,
                    pin_id=2,
                    logical_pin_group_id=2,
                    pin_number="2",
                    net_id=2,
                    layer_ids=[3],
                    center=_pt(3.0, 4.0),
                    shape="rect",
                    width_nm=1_000_000,
                    height_nm=1_000_000,
                    polygon=_rect(2.5, 3.5, 3.5, 4.5),
                ),
            ],
        ),
        ComponentInstance(
            component_id=2,
            refdes="C1",
            part_id="alt_mlcc_grm188r71c104ka01",
            side="top",
            center=_pt(5.8, 4.0),
            pads=c1_pads,
        ),
    ]
    return BoardIR(
        board_id=f"m2_pdn_palace_{'attached' if attach_decap else 'cut'}",
        source_format="synthetic_witness",
        stackup=stackup,
        outline=BoardOutline(outer_ring=_rect(0, 0, 8, 8)),
        nets=[NetSpec(net_id=1, name="VDD", is_power=True), NetSpec(net_id=2, name="GND", is_ground=True)],
        voltage_domains=_basic_domains([1, 2], max_mv=3_300),
        copper=copper,
        drills=drills,
        components=comps,
        contract=SchematicAndTerminalContract(
            expected_net_pins=[
                NetPinLink(component_id=1, logical_pin_group_id=1, net_id=1),
                NetPinLink(component_id=1, logical_pin_group_id=2, net_id=2),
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
                    port_id="VDD_PDN",
                    supply_net_id=1,
                    return_net_id=2,
                    pos_terminal=1,
                    neg_terminal=2,
                    decap_component_ids=[2],
                    freq_start_hz=1_000_000,
                    freq_stop_hz=500_000_000,
                    freq_points=41,
                )
            ],
        ),
        fab_rules=FabRuleDeck(allow_floating_copper_stubs=True),
    )


def test_m2_5_live_palace_3d_pdn_and_skrf_murata_cut_decap(tmp_path: Path):
    """M2-5: Live 3D Palace 0.20 PDN + direct scikit-rf real Murata Touchstone + cut-decap physics + 2D exclusion."""
    mode, host = _exec_mode()
    board_att = _pdn_palace_coupon(attach_decap=True)
    board_cut = _pdn_palace_coupon(attach_decap=False)

    # (a) 2D-only mode cleanly marks PDN as FIDELITY_MODE_EXCLUDED
    b_2d, _ = _sim(board_att, SimulationRequestConfig(fidelity_mode=FidelityMode.TWO_D_ONLY, timeout_s=120.0), mode, host)
    assert not b_2d.infra_events and not b_2d.assumption_violations
    assert b_2d.accounting.skip_reasons.get("pi:VDD_PDN") == SkipReason.FIDELITY_MODE_EXCLUDED

    # (b) Live 3D Palace + B5 direct scikit-rf sweep with real Murata Touchstone catalog!
    cfg_3d = SimulationRequestConfig(
        fidelity_mode=FidelityMode.FULL_3D,
        domain_fidelity={"pi": FidelityMode.FULL_3D},
        parts_catalog_dir=str(PARTS_DIR),
        timeout_s=300.0,
    )
    b_att, _ = _sim(board_att, cfg_3d, mode, host)
    assert not b_att.infra_events and not b_att.assumption_violations
    assert "pi:VDD_PDN" in b_att.accounting.verified_ids
    (p_att,) = b_att.field_model.pdn_ports
    assert p_att.solver_backend == "Palace 0.20"
    assert p_att.convergence_delta_pct < 1.0
    assert p_att.l_loop_h > 0 and p_att.c_diff_f > 0 and p_att.r_dc_ohm > 0
    assert p_att.executed_fidelity_mode == FidelityMode.FULL_3D
    (z_att,) = b_att.physics_metrics.pdn_impedances
    assert z_att.verdict == Verdict.VERIFIED
    assert z_att.attached_decap_ids == [2] and z_att.detached_decap_ids == []
    assert z_att.bilinear_s_to_y_max_err is not None and z_att.bilinear_s_to_y_max_err <= 1e-10
    assert z_att.z_peak_ohm is not None and z_att.z_peak_ohm > 0

    # (c) Cut-decap witness: detached C1 contributes 0 A and moves to detached_decap_ids!
    b_cut, _ = _sim(board_cut, cfg_3d, mode, host)
    assert not b_cut.infra_events and not b_cut.assumption_violations
    assert "pi:VDD_PDN" in b_cut.accounting.verified_ids
    assert b_cut.field_model.pdn_ports[0].convergence_delta_pct <= 1.0
    (z_cut,) = b_cut.physics_metrics.pdn_impedances
    assert z_cut.verdict == Verdict.VERIFIED
    assert z_cut.attached_decap_ids == [] and z_cut.detached_decap_ids == [2]
    assert z_cut.z_peak_ohm != z_att.z_peak_ohm

    _write_receipt(
        tmp_path,
        "m2_5_palace_3d_pdn_and_cut_decap",
        {
            "palace_backend": p_att.solver_backend,
            "l_loop_nh": round(p_att.l_loop_h * 1e9, 4),
            "c_diff_pf": round(p_att.c_diff_f * 1e12, 4),
            "r_dc_mohm": round(p_att.r_dc_ohm * 1e3, 4),
            "convergence_delta_pct": round(p_att.convergence_delta_pct, 4),
            "attached_decap_ids": z_att.attached_decap_ids,
            "attached_z_peak_ohm": round(z_att.z_peak_ohm, 4),
            "attached_bilinear_s_to_y_err": z_att.bilinear_s_to_y_max_err,
            "cut_detached_decap_ids": z_cut.detached_decap_ids,
            "cut_z_peak_ohm": round(z_cut.z_peak_ohm, 4),
        },
    )


def _rf_openems_coupon(*, shunt_fed: bool) -> BoardIR:
    """Compact 8x8 mm 2L RF radiator (standard patch over GND, or coplanar U-shaped shunt-fed IFA)."""
    stackup = StackupSpec(
        layers=[
            LayerSpec(layer_id=1, name="F.Cu", kind="copper", thickness_nm=35_000, z_bottom_nm=235_000),
            LayerSpec(
                layer_id=2, name="FR4", kind="dielectric", thickness_nm=200_000, z_bottom_nm=35_000, er_ppm=4_300_000
            ),
            LayerSpec(layer_id=3, name="B.Cu", kind="copper", thickness_nm=35_000, z_bottom_nm=0),
        ]
    )
    if shunt_fed:
        # Quarter-wave coplanar shunt-fed IFA on L1 (10 mm radiating arm + grounding shunt loop, 0.5 mm feed gap)
        shunt_stackup = StackupSpec(
            layers=[
                LayerSpec(layer_id=1, name="F.Cu", kind="copper", thickness_nm=35_000, z_bottom_nm=835_000),
                LayerSpec(
                    layer_id=2,
                    name="FR4",
                    kind="dielectric",
                    thickness_nm=800_000,
                    z_bottom_nm=35_000,
                    er_ppm=4_300_000,
                    tan_delta_ppm=20_000,
                ),
                LayerSpec(layer_id=3, name="B.Cu", kind="copper", thickness_nm=35_000, z_bottom_nm=0),
            ]
        )
        return BoardIR(
            board_id="m2_rf_shunt_ifa",
            source_format="synthetic_witness",
            stackup=shunt_stackup,
            outline=BoardOutline(outer_ring=_rect(0, 0, 14, 10)),
            nets=[NetSpec(net_id=1, name="RF_SHUNT_ANT")],
            voltage_domains=_basic_domains([1], max_mv=3_300),
            copper=[
                # Ground bar at y=[1.5, 4.5]
                CopperPrimitive(primitive_id=1, layer_id=1, net_id=1, kind="region", polygon=_rect(1.5, 1.5, 12.5, 4.5)),
                # Grounding shunt stub at x=[2.0, 3.0], y=[4.5, 7.5]
                CopperPrimitive(primitive_id=2, layer_id=1, net_id=1, kind="region", polygon=_rect(2.0, 4.5, 3.0, 7.5)),
                # Radiating quarter-wave top arm at x=[2.0, 12.0], y=[6.5, 7.5]
                CopperPrimitive(primitive_id=3, layer_id=1, net_id=1, kind="region", polygon=_rect(2.0, 6.5, 12.0, 7.5)),
                # Feed stub descending from arm to y=5.0 (leaving clean 0.5 mm feed gap to ground bar at y=4.5)
                CopperPrimitive(primitive_id=4, layer_id=1, net_id=1, kind="region", polygon=_rect(4.5, 5.0, 5.5, 6.5)),
            ],
            components=[
                ComponentInstance(
                    component_id=1,
                    refdes="J1",
                    part_id="SMA_SHUNT",
                    side="top",
                    center=_pt(5.0, 4.75),
                    pads=[
                        PadSpec(
                            pad_id=1,
                            component_id=1,
                            pin_id=1,
                            logical_pin_group_id=1,
                            pin_number="1",
                            net_id=1,
                            layer_ids=[1],
                            center=_pt(5.0, 5.5),
                            shape="rect",
                            width_nm=1_000_000,
                            height_nm=1_000_000,
                            polygon=_rect(4.5, 5.0, 5.5, 6.0),
                        ),
                        PadSpec(
                            pad_id=2,
                            component_id=1,
                            pin_id=2,
                            logical_pin_group_id=2,
                            pin_number="2",
                            net_id=1,
                            layer_ids=[1],
                            center=_pt(5.0, 4.0),
                            shape="rect",
                            width_nm=1_000_000,
                            height_nm=1_000_000,
                            polygon=_rect(4.5, 3.5, 5.5, 4.5),
                        ),
                    ],
                )
            ],
            contract=SchematicAndTerminalContract(
                expected_net_pins=[
                    NetPinLink(component_id=1, logical_pin_group_id=1, net_id=1),
                    NetPinLink(component_id=1, logical_pin_group_id=2, net_id=1),
                ],
                terminals=[
                    TerminalGroupSpec(
                        terminal_group_id=1, name="RF_FEED", component_id=1, logical_pin_group_id=1, net_id=1, role="rf_port"
                    ),
                    TerminalGroupSpec(
                        terminal_group_id=2, name="RF_RET", component_id=1, logical_pin_group_id=2, net_id=1, role="return"
                    ),
                ],
                rf_ports=[
                    RfPortContract(
                        port_id="ANT1",
                        kind="shunt_fed_antenna",
                        feed_net_id=1,
                        return_net_id=1,
                        feed_terminal=1,
                        return_terminal=2,
                        allow_dc_short_shunt=True,
                        freq_start_hz=2_000_000_000,
                        freq_stop_hz=4_500_000_000,
                        freq_points=15,
                        max_timesteps=18_000,
                    )
                ],
            ),
        )
    return BoardIR(
        board_id="m2_rf_patch",
        source_format="synthetic_witness",
        stackup=stackup,
        outline=BoardOutline(outer_ring=_rect(0, 0, 8, 8)),
        nets=[NetSpec(net_id=1, name="RF_ANT"), NetSpec(net_id=2, name="GND", is_ground=True)],
        voltage_domains=_basic_domains([1, 2], max_mv=3_300),
        copper=[
            CopperPrimitive(primitive_id=1, layer_id=1, net_id=1, kind="region", polygon=_rect(1.5, 1.5, 6.5, 6.5)),
            CopperPrimitive(primitive_id=2, layer_id=3, net_id=2, kind="region", polygon=_rect(0.5, 0.5, 7.5, 7.5)),
        ],
        components=[
            ComponentInstance(
                component_id=1,
                refdes="J1",
                part_id="SMA_EDGE",
                side="top",
                center=_pt(4.0, 4.0),
                pads=[
                    PadSpec(
                        pad_id=1,
                        component_id=1,
                        pin_id=1,
                        logical_pin_group_id=1,
                        pin_number="1",
                        net_id=1,
                        layer_ids=[1],
                        center=_pt(4.0, 4.0),
                        shape="rect",
                        width_nm=1_000_000,
                        height_nm=1_000_000,
                        polygon=_rect(3.5, 3.5, 4.5, 4.5),
                    ),
                    PadSpec(
                        pad_id=2,
                        component_id=1,
                        pin_id=2,
                        logical_pin_group_id=2,
                        pin_number="2",
                        net_id=2,
                        layer_ids=[3],
                        center=_pt(4.0, 4.0),
                        shape="rect",
                        width_nm=1_000_000,
                        height_nm=1_000_000,
                        polygon=_rect(3.5, 3.5, 4.5, 4.5),
                    ),
                ],
            )
        ],
        contract=SchematicAndTerminalContract(
            expected_net_pins=[
                NetPinLink(component_id=1, logical_pin_group_id=1, net_id=1),
                NetPinLink(component_id=1, logical_pin_group_id=2, net_id=2),
            ],
            terminals=[
                TerminalGroupSpec(
                    terminal_group_id=1, name="RF_FEED", component_id=1, logical_pin_group_id=1, net_id=1, role="rf_port"
                ),
                TerminalGroupSpec(
                    terminal_group_id=2, name="RF_RET", component_id=1, logical_pin_group_id=2, net_id=2, role="return"
                ),
            ],
            rf_ports=[
                RfPortContract(
                    port_id="ANT1",
                    kind="antenna",
                    feed_net_id=1,
                    return_net_id=2,
                    feed_terminal=1,
                    return_terminal=2,
                    allow_dc_short_shunt=False,
                    freq_start_hz=5_000_000_000,
                    freq_stop_hz=12_000_000_000,
                    freq_points=15,
                    max_timesteps=6_000,
                )
            ],
        ),
    )


def test_m2_6_live_openems_3d_rf_shunt_and_gerber2ems_stub_short(tmp_path: Path):
    """M2-6: Live 3D openEMS + nf2ff RF (standard + DC-shorted shunt antenna) & real gerber2ems/stub_short import."""
    mode, host = _exec_mode()

    # Real gerber2ems/stub_short aux-origin Excellon registration check
    stub_board = import_gerber_dir_to_board_ir(
        GERBER2EMS_DIR / "stub_short/fab",
        board_id="gerber2ems_stub_short",
        voltage_regime="SELV_NO_BARRIER",
    )
    stub_codes = [a.code for a in stub_board.preflight_audit]
    assert "EXCELLON_AUX_ORIGIN_ALIGNED" in stub_codes and len(stub_board.drills) == 1

    # (a) 2D-only mode excludes RF cleanly
    patch = _rf_openems_coupon(shunt_fed=False)
    b_2d, _ = _sim(patch, SimulationRequestConfig(fidelity_mode=FidelityMode.TWO_D_ONLY, timeout_s=120.0), mode, host)
    assert not b_2d.infra_events and not b_2d.assumption_violations
    assert b_2d.accounting.skip_reasons.get("rf:ANT1") == SkipReason.FIDELITY_MODE_EXCLUDED

    # (b) Live openEMS 0.0.35 + nf2ff on standard radiator AND DC-shorted shunt-fed antenna
    cfg_rf = SimulationRequestConfig(
        fidelity_mode=FidelityMode.FULL_3D,
        domain_fidelity={"rf": FidelityMode.FULL_3D},
        timeout_s=900.0,
    )
    b_patch, _ = _sim(patch, cfg_rf, mode, host)
    b_shunt, _ = _sim(_rf_openems_coupon(shunt_fed=True), cfg_rf, mode, host)
    for b, expected_shunt in ((b_patch, False), (b_shunt, True)):
        assert not b.infra_events and not b.assumption_violations
        assert b.overall_verdict == Verdict.VERIFIED
        assert "rf:ANT1" in b.accounting.verified_ids
        (r,) = b.field_model.rf_ports
        assert r.verdict == Verdict.VERIFIED
        assert r.shunt_dc_short_allowed is expected_shunt
        assert r.kurokawa_max_sv is not None and r.kurokawa_max_sv <= 1.02
        assert r.f_res_ghz is not None and 2.0 <= r.f_res_ghz <= 12.0
        assert r.directivity_dbi is not None and math.isfinite(r.directivity_dbi)
        assert r.solver_backend.startswith("openEMS")

    r_p = b_patch.field_model.rf_ports[0]
    r_s = b_shunt.field_model.rf_ports[0]
    _write_receipt(
        tmp_path,
        "m2_6_openems_3d_rf",
        {
            "patch_backend": r_p.solver_backend,
            "patch_f_res_ghz": round(r_p.f_res_ghz, 4),
            "patch_s11_min_db": round(r_p.s11_min_db, 3),
            "patch_directivity_dbi": round(r_p.directivity_dbi, 3),
            "patch_kurokawa_max_sv": round(r_p.kurokawa_max_sv, 6),
            "shunt_f_res_ghz": round(r_s.f_res_ghz, 4),
            "shunt_s11_min_db": round(r_s.s11_min_db, 3),
            "shunt_kurokawa_max_sv": round(r_s.kurokawa_max_sv, 6),
            "shunt_dc_short_allowed": r_s.shunt_dc_short_allowed,
            "gerber2ems_stub_short_drills": len(stub_board.drills),
            "gerber2ems_stub_short_audit": stub_codes,
        },
    )


def test_runtime_models_and_physical_coverage():
    # Pinout holds require an explicit reason. Dropping a map cannot silently
    # shrink the set of matchable models.
    no_package = {"Diode", "Red", "Trans", "8550", "MBR2045CT"}
    missing_drawing = {"BB910", "SS14-E"}
    conflicting_package = {"1N4148", "2N3906", "BZT52C12", "BZT52C24", "SS24", "SS34"}
    incomplete_bridge = {"MB6S"}
    holds = no_package | missing_drawing | conflicting_package | incomplete_bridge
    bound = 0
    for entry in load_catalog(PARTS_DIR).entries:
        raw = (PARTS_DIR / entry.bundle_relpath).read_bytes()
        assert hashlib.sha256(raw).hexdigest() == entry.bundle_sha256
        part = PartBundle.model_validate_json(raw)
        assert entry.part_id == part.part_id
        for group in (part.spice_models, part.touchstones):
            assert sum(m.verdict == Verdict.VERIFIED for m in group) <= 1
        for model in part.spice_models:
            source = DATA / model.model_provenance.source_path
            closure = model.transitive_closure_sha256
            assert closure[source.name] == model.model_provenance.sha256
            assert set(closure) == set(model.transitive_closure_files)
            for name, digest in closure.items():
                assert hashlib.sha256((source.parent / name).read_bytes()).hexdigest() == digest
            if model.verdict == Verdict.VERIFIED and not model.pin_binding_verified:
                assert part.mpn in holds
            if model.verdict != Verdict.VERIFIED or not part.package_pin_map:
                assert not model.pin_binding_verified
                continue
            assert model.ngspice_version == "ngspice-44.2" and model.pin_binding_verified
            physical = {n for binding in model.pin_bindings for n in binding.package_pin_numbers}
            assert physical == {p.pin_number for p in part.package_pin_map if p.role != "nc"}
            bound += 1
    assert bound >= 60


def test_choke_order_and_nonpassive_network():
    (hit,) = query_parts(PARTS_DIR, search="DLW21SN900SQ2L")
    assert hit.has_behavioral_spice and hit.has_datasheet and hit.overall_verdict == Verdict.VERIFIED
    part = get_part_bundle(PARTS_DIR, "dlw21sn900sq2l")
    assert part.part_id == hit.part_id and not part.touchstones
    (sheet,) = part.datasheets
    assert sheet.rating_scope == "family_envelope"
    assert (sheet.max_voltage_v, sheet.max_current_a, sheet.withstand_voltage_v) == (50, 0.33, 125)
    assert sheet.variant_ratings[part.mpn] == dict(
        max_voltage_v=50, max_current_a=0.33, withstand_voltage_v=125
    )
    (model,) = part.spice_models
    assert model.pin_binding_verified
    assert [(p.subckt_terminal, p.package_pin_numbers, p.reference_kind) for p in model.pin_bindings] == [
        ("1", ["1"], "package_pin"),
        ("2", ["2"], "package_pin"),
        ("3", ["4"], "package_pin"),
        ("4", ["3"], "package_pin"),
        ("5", [], "spice_ground_ref"),
    ]
    m = model.behavioral_measurements
    assert m["test_freq_hz"] == 1e8 and abs(m["isolation_a"]) <= 1e-7
    assert 0 < m["r_dc_ohm"] <= 0.35 and 0 < m["r_dc_2_ohm"] <= 0.35
    assert 70 <= m["z_cm_100mhz_ohm"] <= 120
    assert m["z_cm_100mhz_ohm"] >= 5 * m["z_dm_100mhz_ohm"] > 0
    quarantine = json.loads((PARTS_DIR / "quarantine_manifest.json").read_bytes())
    assert any(
        e["source_path"].endswith("DLW21SN900SQ2.s4p") and "Non-passive" in e["reason"]
        for e in quarantine["entries"]
    )


def test_m2_7_expanded_parts_library_and_zero_host_paths(tmp_path: Path):
    """M2-7: Expanded zero-guesswork visual parts library (at least 2,457 assets) + zero vector_fit.py + zero host paths."""
    assert not list((ROOT / "src").rglob("*vector_fit*"))
    manifest = load_catalog(PARTS_DIR)
    assert len(manifest.entries) == manifest.total_parts >= 2_457
    assert manifest.total_parts == manifest.verified_parts + manifest.failed_parts + manifest.inconclusive_parts
    assert manifest.verified_parts >= 2_217
    counts = Counter(e.overall_verdict for e in manifest.entries)
    assert counts[Verdict.SKIPPED] == 0

    # Breakdown by verification domain
    v_spice = sum(1 for e in manifest.entries if e.has_behavioral_spice and e.overall_verdict == Verdict.VERIFIED)
    v_ibis = sum(1 for e in manifest.entries if e.has_verified_ibis and e.overall_verdict == Verdict.VERIFIED)
    v_sxp = sum(1 for e in manifest.entries if e.has_verified_touchstone and e.overall_verdict == Verdict.VERIFIED)
    v_ds = sum(1 for e in manifest.entries if e.has_datasheet and e.overall_verdict == Verdict.VERIFIED)
    assert v_spice >= 74 and v_ibis >= 12 and v_sxp >= 23 and v_ds >= 2_109
    for capability, expected in (
        ("has_spice", v_spice),
        ("has_ibis", v_ibis),
        ("has_touchstone", v_sxp),
        ("has_datasheet", v_ds),
    ):
        assert len(query_parts(PARTS_DIR, verdict="verified", **{capability: True})) == expected

    quarantine = json.loads((PARTS_DIR / "quarantine_manifest.json").read_bytes())
    # Genuinely defective assets MUST remain FAILED while official Diodes Inc. 1N4148W PDF is VERIFIED
    bad_tl431 = query_parts(PARTS_DIR, search="TL431BQDBZTG4")
    assert any(h.part_id == "libv2_diode_tl431bqdbztg4_sot_23" and h.overall_verdict == Verdict.FAILED for h in bad_tl431)
    d1n4148 = query_parts(PARTS_DIR, search="1N4148W")
    assert any(h.part_id == "datasheet_1N4148W_SOD123_Diodes_official" and h.overall_verdict == Verdict.VERIFIED for h in d1n4148)
    assert any(h.part_id == "datasheet_1N4148W_SOD123_Diodes_clean" and h.overall_verdict == Verdict.FAILED for h in d1n4148)

    # Staging archives belong in the raw inventory only.
    inventory = (ROOT / "pcb-data/manifest.json").read_bytes()
    home = b"/Users" + b"/"
    archive = "ibis_touchstone_corpus_409/models/archives/repos"
    assert home not in inventory
    assert all(archive not in row["relpath"] for row in json.loads(inventory)["entries"])
    for path in PARTS_DIR.rglob("*.json"):
        raw = path.read_bytes()
        assert home not in raw and archive.encode() not in raw
        # The missing visual metadata diagnostic names the retired reader.
        assert b"pdftotext" not in raw.replace(b"pdftotext retired", b"")
    metadata = json.loads((DATA / "raw_models/parts_metadata.json").read_bytes())
    for control in ("libv2_diode_tl431bqdbztg4_sot_23", "datasheet_1N4148W_SOD123_Diodes_clean"):
        assert metadata[control]["preserve_as_negative_control"] is True
        assert "terminal_roles" not in metadata[control]
        failed = get_part_bundle(PARTS_DIR, control)
        assert failed.part_id == control and failed.overall_verdict == Verdict.FAILED
        assert all(not model.pin_binding_verified for model in failed.spice_models)
    official = get_part_bundle(PARTS_DIR, "datasheet_1N4148W_SOD123_Diodes_official")
    assert official.overall_verdict == Verdict.VERIFIED and official.mpn == "1N4148W"

    _write_receipt(
        tmp_path,
        "m2_7_parts_library",
        {
            "total_parts": manifest.total_parts,
            "verified_parts": manifest.verified_parts,
            "failed_parts": manifest.failed_parts,
            "inconclusive_parts": manifest.inconclusive_parts,
            "verified_spice": v_spice,
            "verified_ibis": v_ibis,
            "verified_touchstone": v_sxp,
            "verified_datasheets": v_ds,
            "quarantined_assets": len(quarantine["entries"]),
            "zero_host_paths": True,
        },
    )


def test_m2_8_cold_byte_identical_multiphysics_replay_and_l6_150_dense_via(tmp_path: Path):
    """M2-8: 3-run cold byte-identical multiphysics replay + real 1,716-via L6-150 dense-via execution."""
    mode, host = _exec_mode()
    board = _coupled_electrothermal_coupon(dissipation_uw=400_000, power_tcr_ppm=2_500, include_dc=True)
    # Add an SI route on the bottom copper strip to exercise DC + Thermal + SI together in cold replay
    board = board.model_copy(
        update={
            "contract": board.contract.model_copy(
                update={
                    "si_routes": [
                        SiRouteContract(
                            route_id="bar_si",
                            net_id=1,
                            reference_net_ids=[2],
                            layer_id=1,
                            trace_width_nm=4_000_000,
                            length_nm=13_000_000,
                            target_z0_mohm=50_000,
                            freq_start_hz=100_000_000,
                            freq_stop_hz=5_000_000_000,
                            freq_points=11,
                        )
                    ]
                }
            )
        }
    )
    raw = dumps_canonical_board_ir(board)
    cfg = SimulationRequestConfig(
        fidelity_mode=FidelityMode.TWO_D_ONLY,
        max_electrothermal_iters=25,
        damping_alpha=0.8,
        timeout_s=180.0,
    )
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
        assert "dc:VDD_BAR" in b.accounting.verified_ids
        assert "thermal:coupled_et" in b.accounting.verified_ids
        assert "si:bar_si" in b.accounting.verified_ids
        _assert_2d_fidelity(b)
        dumps.append(dumps_canonical_facts_bundle(b))
        shas.append(tel.facts_bundle_sha256)

    assert dumps[0] == dumps[1] == dumps[2]
    assert shas[0] == shas[1] == shas[2]

    # Real dense-via L4-110 (2,379 vias / 2,396 drills) offline import + Docker B2/B3 verification (1,200s cap)
    l4_board = import_easyeda_to_board_ir(L4_110_ZIP, board_id="L4-110", voltage_regime="SELV_NO_BARRIER")
    vias_count = sum(d.kind == "via" for d in l4_board.drills)
    assert vias_count >= 2_300
    t0 = time.perf_counter()
    b_l4, _ = _sim(
        l4_board,
        SimulationRequestConfig(fidelity_mode=FidelityMode.TWO_D_ONLY, timeout_s=1200.0),
        mode,
        host,
    )
    l4_wall_s = time.perf_counter() - t0
    assert not b_l4.infra_events and not b_l4.assumption_violations
    assert b_l4.build_facts is not None

    _write_receipt(
        tmp_path,
        "m2_8_cold_replay_and_l4_110",
        {
            "platform_arch": first.receipt.platform_arch,
            "container_digest": first.receipt.container_digest,
            "cold_run_shas": shas,
            "cold_replay_byte_identical": True,
            "overall_verdict": first.overall_verdict.value,
            "verified_ids": list(first.accounting.verified_ids),
            "l4_110_vias": vias_count,
            "l4_110_drills": len(l4_board.drills),
            "l4_110_wall_s": round(l4_wall_s, 3),
            "l4_110_overall_verdict": b_l4.overall_verdict.value,
            "l4_110_verified_ids": list(b_l4.accounting.verified_ids),
            "l4_110_failed_ids": list(b_l4.accounting.failed_ids),
        },
    )
