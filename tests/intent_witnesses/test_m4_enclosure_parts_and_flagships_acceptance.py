"""ADR-011 public-boundary witnesses. Keep modeled, measured and historical evidence distinct."""

from __future__ import annotations

import json
import math
import os
import subprocess
from collections import Counter
from hashlib import sha256
from pathlib import Path

import numpy as np
import pytest
import skrf

from preflight_library.easyeda_importer import import_easyeda_project_to_board_irs
from preflight_library.kicad_gerber_importer import import_kicad_pcb_to_board_ir
from preflight_library.operating_contract import (
    bind_gerber_stub_short_contract,
    compile_operating_contract,
    prepare_preflight_packet,
    summarize_execution_readiness,
    validate_operating_contract,
)
from preflight_library.parts_query import get_part_bundle, load_catalog, query_parts
from schemas import board_ir as ir
from schemas.errors import FidelityMode, SkipReason, Verdict
from schemas.facts_bundle import dumps_canonical_facts_bundle
from schemas.interfaces import SimulationRequestConfig
from schemas.operating_contract import OperatingContract
from supervisor.runner import close_shared_pools, simulate_board_bytes

ROOT = Path(__file__).resolve().parents[2]
DATA = Path(os.environ.get("PCB_DATA_DIR", ROOT / "pcb-data"))
CATALOG = DATA / "parts_library"
FLAGSHIPS = ROOT / "tests/fixtures/flagship_contracts"
BENCH = DATA / "hardware_benchmarks"
STUB = BENCH / "gerber2ems/examples/stub_short"
IFA = BENCH / "rf_si_corpora/kicad2ant/examples/ti_ifa"
DOCKER_IMAGE = os.environ.get("PCB_SIM_DOCKER_IMAGE", "blank-slate-pcb-sim:m4")
# The public runner spells the environment setting "in_process" without the underscore.
EXEC_MODE = "inprocess" if os.environ.get("PCB_SIM_EXEC_MODE") == "in_process" else "docker"
SLOW_M4 = pytest.mark.skipif(
    os.environ.get("PCB_SIM_RUN_SLOW_M4") != "1",
    reason="Heavy M4 Docker sweep gated behind PCB_SIM_RUN_SLOW_M4=1",
)
COLIMA_SOCK = Path.home() / ".colima/pcb-verifier/docker.sock"
HOST = (
    os.environ.get("PCB_SIM_DOCKER_HOST")
    or os.environ.get("DOCKER_HOST")
    or (f"unix://{COLIMA_SOCK}" if COLIMA_SOCK.exists() else None)
)
FULL = FidelityMode.FULL_3D
ROI = FidelityMode.TWO_D_PLUS_3D_ROI
MM = 1_000_000


def _docker(*args):
    if EXEC_MODE != "docker":
        pytest.skip("Container and cgroup checks require Docker")
    return subprocess.check_output(
        ["docker", *args],
        env={**os.environ, **({"DOCKER_HOST": HOST} if HOST else {})},
        text=True,
        timeout=15,
    ).strip()


def _workers():
    return set(_docker("ps", "-q", "--filter", "name=^/pcb-", "--filter", f"ancestor={DOCKER_IMAGE}").split())


@pytest.fixture
def run(tmp_path):
    """Keep raw inputs and sealed outputs outside the checkout, including negative controls."""
    if EXEC_MODE == "docker":
        try:
            image = _docker("image", "inspect", DOCKER_IMAGE, "--format", "{{.Id}}")
        except (FileNotFoundError, subprocess.CalledProcessError):
            pytest.skip(f"Requires offline Docker image {DOCKER_IMAGE}")
        print(f"\nreceipts {tmp_path} image={image}", flush=True)

    def simulate(label, board, mode=FidelityMode.TWO_D_ONLY, *, reject=None, **overrides):
        config = SimulationRequestConfig(
            fidelity_mode=mode,
            timeout_s=600.0 if board.contract.thermal else 1200.0,
            require_canonical_bytes=True,
            **overrides,
        )
        raw = ir.dumps_canonical_board_ir(board)
        (tmp_path / f"{label}.board.json").write_bytes(raw)
        (tmp_path / f"{label}.config.json").write_text(config.model_dump_json())
        bundle, telemetry = simulate_board_bytes(
            raw, config=config, execution_mode=EXEC_MODE, docker_image=DOCKER_IMAGE,
            docker_host=HOST if EXEC_MODE == "docker" else None,
        )
        facts = dumps_canonical_facts_bundle(bundle)
        (tmp_path / f"{label}.facts.json").write_bytes(facts)
        (tmp_path / f"{label}.telemetry.json").write_text(telemetry.model_dump_json())
        print(
            label,
            f"{telemetry.total_wall_ms / 1000:.3f}s",
            telemetry.facts_bundle_sha256,
            bundle.accounting.verified_ids,
            bundle.accounting.failed_ids,
            flush=True,
        )
        assert not bundle.infra_events, bundle.infra_events
        assert bundle.receipt.network_disabled == (EXEC_MODE == "docker")
        assert bundle.receipt.orphan_processes_detected == 0
        assert bundle.receipt.board_ir_sha256 == sha256(raw).hexdigest()
        assert telemetry.facts_bundle_sha256 == bundle.sealed_token.bundle_sha256
        assert b"/tmp/" not in facts
        if reject:
            assert bundle.overall_verdict == Verdict.FAILED
            assert any(reject in a["message"] for a in bundle.assumption_violations), (
                bundle.assumption_violations
            )
        else:
            assert not bundle.assumption_violations, bundle.assumption_violations
        return bundle

    close_shared_pools()
    try:
        yield simulate
    finally:
        close_shared_pools()


def _integer_json(path):
    def reject(value):
        pytest.fail(f"{path.name} has non-integer number {value}")

    raw = path.read_bytes()
    data = json.loads(raw, parse_float=reject, parse_constant=reject)
    assert "/Users/" not in json.dumps(data)
    return data


def _flagship(key):
    index = _integer_json(FLAGSHIPS / "index.json")
    (row,) = (r for r in index["boards"] if r["board_key"] == key)
    path = FLAGSHIPS / f"{key}.operating_contract.json"
    assert row["contract_relpath"] == path.relative_to(ROOT).as_posix()
    assert sha256(path.read_bytes()).hexdigest() == row["contract_sha256"]
    case = OperatingContract.model_validate(_integer_json(path))
    source = case.source_ref
    assert case.status == "sealed" and source.scenario_id == row["scenario_id"]
    assert case.catalog_manifest_sha256 == index["catalog_manifest_sha256"]
    assert source.archive_relpath == row["archive_relpath"]
    archive = DATA / source.archive_relpath
    packet = prepare_preflight_packet(
        archive, project_member=source.project_member, pcb_ordinal=source.pcb_ordinal
    )
    assert packet["archive_sha256"] == source.archive_sha256
    assert (
        packet["imported_board_ir_sha256"] == case.imported_board_ir_sha256 == row["imported_board_ir_sha256"]
    )
    (board,) = (b for b in import_easyeda_project_to_board_irs(archive) if b.board_id == packet["board_id"])
    evidence = dict(catalog_dir=CATALOG, bom_rows=packet["bom_rows"])
    compiled, receipt = compile_operating_contract(board, case, **evidence)
    readiness = summarize_execution_readiness(compiled, receipt)
    assert readiness["ready_for_online_solve"], (key, readiness["hard_blockers"])
    digest = sha256(ir.dumps_canonical_board_ir(compiled)).hexdigest()
    assert digest == receipt.compiled_board_ir_sha256 == row["compiled_board_ir_sha256"], key
    links = board.contract.expected_net_pins
    assert receipt.preserved_expected_links == len(links)
    assert compiled.contract.expected_net_pins[: len(links)] == links
    return compiled, board, case, evidence


def _without_dc_thermal(board):
    studies = board.contract.model_copy(update={"dc_rails": [], "thermal": None})
    return board.model_copy(update={"contract": studies})


def _cgroup(worker):
    stats = _docker(
        "exec",
        worker,
        "cat",
        "/sys/fs/cgroup/memory.max",
        "/sys/fs/cgroup/memory.peak",
        "/sys/fs/cgroup/memory.events",
    ).splitlines()
    limit, peak = map(int, stats[:2])
    events = dict(line.split() for line in stats[2:])
    print(worker, "memory.max", limit, "memory.peak", peak, "events", events, flush=True)
    assert int(events["oom"]) == int(events["oom_kill"]) == 0
    assert 0 < peak <= limit
    return limit


@SLOW_M4
def test_m4_1_l6_151_zero_oom_b2_b3_under_6gib_cgroup(run, monkeypatch):
    compiled = _flagship("L6-151")[0]
    board = _without_dc_thermal(compiled)
    assert len(ir.dumps_canonical_board_ir(board)) > 23_000_000
    assert len(board.copper) == 77_253
    slots = {s.slot_id for s in board.outline.milled_slots}
    assert len(slots) == len(board.outline.milled_slots) == 33
    assert len(board.voltage_domains.galvanic_barriers) == 7
    monkeypatch.setenv("PCB_SIM_DOCKER_MEMORY", "6g")
    close_shared_pools()
    before = _workers()
    try:
        b = run("L6-151-build", board)
        (worker,) = _workers() - before
        assert _cgroup(worker) == 6 * 1024**3
    finally:
        close_shared_pools()
    assert not _workers() - before
    build = b.build_facts
    assert build.board_ir_sha256 == b.receipt.board_ir_sha256
    assert {f"build:{s}" for s in ("dfm", "connectivity", "rf_keepouts", "insulation")} == set(
        b.accounting.verified_ids + b.accounting.failed_ids
    )
    assert "build:insulation" in b.accounting.failed_ids
    ins = build.insulation
    assert ins.verdict == Verdict.FAILED and len(ins.measurements) == 7
    barriers = {m.barrier_id: m for m in ins.measurements}
    assert {i: m.passed for i, m in barriers.items()} == {i: i >= 5 for i in range(1, 8)}
    for m in ins.measurements:
        good, narrow = set(m.slot_grooves_effective), set(m.slot_grooves_rejected_narrow)
        assert len(good) == 18 and len(narrow) == 15 and good | narrow == slots
    fifth = barriers[5]
    assert fifth.measured_creepage_25d_nm > fifth.measured_air_clearance_nm + 2_000_000


def _selv(ids, mv=5_000):
    return ir.VoltageDomainMap(
        voltage_regime="SELV_NO_BARRIER",
        domains=[
            ir.VoltageDomainSpec(
                domain_id=1,
                name="SELV",
                net_ids=ids,
                min_voltage_mv=0,
                max_voltage_mv=mv,
                nominal_voltage_mv=mv,
            )
        ],
    )


def _point(x, y):
    return ir.PointNm(x_nm=round(x * MM), y_nm=round(y * MM))


def _rect(x, y, right, top):
    return [_point(x, y), _point(right, y), _point(right, top), _point(x, top)]


def _stack(core):
    return ir.StackupSpec(
        layers=[
            ir.LayerSpec(
                layer_id=1, name="F.Cu", kind="copper", thickness_nm=35_000, z_bottom_nm=core + 35_000
            ),
            ir.LayerSpec(
                layer_id=2,
                name="FR4",
                kind="dielectric",
                thickness_nm=core,
                z_bottom_nm=35_000,
                er_ppm=4_300_000,
            ),
            ir.LayerSpec(layer_id=3, name="B.Cu", kind="copper", thickness_nm=35_000, z_bottom_nm=0),
        ]
    )


def _pad(i, component, pin, net, layer, x, y, size):
    return ir.PadSpec(
        pad_id=i,
        component_id=component,
        pin_id=pin,
        pin_number=str(pin),
        logical_pin_group_id=pin,
        net_id=net,
        layer_ids=[layer],
        center=_point(x, y),
        shape="rect",
        width_nm=size,
        height_nm=size,
    )


def _plane(i, layer, net, corners):
    return ir.CopperPrimitive(
        primitive_id=i, kind="region", net_id=net, layer_id=layer, polygon=_rect(*corners)
    )


def _heater(enclosure=None):
    # Wave 2A's 40 mW source and slab, with distinct unconnected foil nets and
    # a quarter-mm fabrication setback for the public geometry/build checks.
    pad = _pad(1, 1, 1, 1, 1, 5, 5, 4 * MM)
    return ir.BoardIR(
        board_id="slab",
        source_format="synthetic",
        stackup=_stack(MM),
        outline=ir.BoardOutline(outer_ring=_rect(0, 0, 10, 10)),
        nets=[ir.NetSpec(net_id=1, name="heat"), ir.NetSpec(net_id=2, name="GND", is_ground=True)],
        voltage_domains=_selv([1, 2]),
        copper=[_plane(i, layer, i, (0.25, 0.25, 9.75, 9.75)) for i, layer in [(1, 1), (2, 3)]],
        components=[
            ir.ComponentInstance(
                component_id=1,
                refdes="U1",
                part_id="heater",
                side="top",
                center=pad.center,
                pads=[pad],
                dissipation_uw=40_000,
                r_theta_jb_mk_per_w=10_000,
                tj_max_mk=400_000,
                has_soldermask_opening=False,
            )
        ],
        thermal_boundary=ir.ThermalBoundarySpec(enclosure=enclosure),
        contract=ir.SchematicAndTerminalContract(
            expected_net_pins=[ir.NetPinLink(component_id=1, logical_pin_group_id=1, net_id=1)],
            thermal=ir.ThermalContract(monitored_component_ids=[1], couple_dc_joule_heat=False),
        ),
        fab_rules=ir.FabRuleDeck(allow_floating_copper_stubs=True),
    )


def _cavity(vent=0, fan=0, wall_h=10_000):
    return ir.EnclosureSpec(
        length_nm=18 * MM,
        width_nm=18 * MM,
        height_nm=11_070_000,
        top_clearance_nm=5 * MM,
        bottom_clearance_nm=5 * MM,
        side_clearance_nm=4 * MM,
        vent_open_area_ppm=vent,
        fan_velocity_mm_per_s=fan,
        wall_h_ext_mw_per_m2k=wall_h,
    )


def _hardware(study, path, ref, power, jb, jc, limit, boundary):
    board = import_kicad_pcb_to_board_ir(path, board_id=path.stem, voltage_regime="SELV_NO_BARRIER")
    (device,) = (c for c in board.components if c.refdes == ref)
    tab = max(device.pads, key=lambda p: p.width_nm * p.height_nm)
    powered = device.model_copy(
        update={
            "pads": [p.model_copy(update={"is_thermal_pad": p.pad_id == tab.pad_id}) for p in device.pads],
            "dissipation_uw": power,
            "r_theta_jb_mk_per_w": jb,
            "r_theta_jc_bot_mk_per_w": jc,
            "tj_max_mk": limit,
        }
    )
    thermal = ir.ThermalContract(
        study_id=study,
        monitored_component_ids=[device.component_id],
        couple_dc_joule_heat=False,
        max_board_temp_mk=450_000 if study == "an50019" else limit,
    )
    stack = board.stackup if study == "an50019" else board.stackup.model_copy(update={"board_tg_mk": 523_150})
    return board.model_copy(
        update={
            "components": [powered if c.refdes == ref else c for c in board.components],
            "stackup": stack,
            "thermal_boundary": boundary,
            "contract": board.contract.model_copy(update={"thermal": thermal}),
        }
    )


def _thermal(b, mode=FidelityMode.TWO_D_ONLY, *, conjugate=False):
    t = b.field_model.thermal_field
    assert t.verdict == Verdict.VERIFIED and f"thermal:{t.study_id}" in b.accounting.verified_ids
    assert t.executed_fidelity_mode == mode
    assert t.energy_balance_residual <= 1e-6
    assert b.physics_metrics.final_coupled_state.energy_balance_residual <= 1e-6
    devices = b.physics_metrics.device_thermals
    assert devices and all(d.r_theta_jb_k_per_w > 0 for d in devices)
    assert b"r_theta_ja" not in dumps_canonical_facts_bundle(b).lower()
    if mode == FULL:
        assert t.solver_backend == "elmer_3d_conformal"
    if conjugate:
        assert t.ambient_temp_k < t.enclosure_internal_air_temp_k < t.max_board_temp_k
        assert t.air_mass_balance_residual <= 1e-3 and t.air_enthalpy_residual <= 0.05
        assert all(name in " ".join(t.notes) for name in ("FlowSolve", "HeatSolve", "ViewFactors"))
    print(t.study_id, t.max_board_temp_k, t.energy_balance_residual, flush=True)
    return t


def _hardware_accuracy(run):
    root = BENCH / "kitherm/case_studies"
    an = root / "nexperia_an50019/an50019_LFPAK56_fr4_1l.kicad_pcb"
    ti = root / "ti_an1520_htssop/an1520_ideal.kicad_pcb"
    lm = root / "lm1117_to252/lm1117_to252_L1.kicad_pcb"
    cold = ir.ThermalBoundarySpec(bottom_convection_mode="fixed_h", bottom_h_mw_per_m2k=30_000_000)
    bare = ir.ThermalBoundarySpec(bare_copper_top=True, bare_copper_bottom=True)
    # Measured K/W is a comparison target only. Each must improve on its own
    # pre-Wave-2A error (comparison.csv, rows 1L-cold, ideal and L1).
    # Baseline 1ce8e9a9ce465ebb9d332aaa5143611108c9b5d1. Wave 2A comparison.csv
    # SHA-256 8d79155ac1ba809b3be9c8539fe0e612a3cccc8004638a06500275b0c473ccac.
    for board, measured, previous in [
        (
            _hardware("an50019", an, "Q1", 1_000_000, 20_000, 560, 448_150, cold),
            json.loads(an.with_suffix(".thermal.json").read_bytes())["reference"]["measured_coldplate"],
            35.717274920334205,
        ),
        (
            _hardware("an1520", ti, "U1", 2_000_000, 15_000, 2_000, 448_150, bare),
            json.loads(ti.with_suffix(".thermal.json").read_bytes())["reference"]["theta_ja_measured"],
            36.9524811840528,
        ),
        (
            _hardware("lm1117", lm, "U1", 1_000_000, 25_000, 10_000, 523_150, ir.ThermalBoundarySpec()),
            json.loads((lm.parent / "reference.json").read_bytes())["sites"]["1"]["theta_ja_to252"],
            202.87514069778786,
        ),
    ]:
        b = run(board.board_id, board)
        t = _thermal(b)
        (device,) = b.physics_metrics.device_thermals
        rise = (device.t_junction_k - t.ambient_temp_k) / t.total_input_power_w
        print(board.board_id, "K/W modeled, measured", rise, measured, flush=True)
        assert abs(rise - measured) < abs(previous - measured)


def _enclosure_comparison(run):
    board = _flagship("L1-5")[0]
    # Retain all three loads. Only the two TPS63100s have rated junction models.
    loads = {c.refdes: c for c in board.components if c.dissipation_uw}
    assert set(loads) == {"U1", "U2", "L1"} and loads["L1"].r_theta_jb_mk_per_w is None
    assert all(loads[r].r_theta_jb_mk_per_w == 27_300 for r in ("U1", "U2"))
    board = board.model_copy(
        update={
            "components": [
                c.model_copy(update={"thermal_model_kind": "pad_surface_only"}) if c.refdes == "L1" else c
                for c in board.components
            ]
        }
    )
    enclosure = ir.EnclosureSpec(
        length_nm=64_525_362,
        width_nm=50_733_162,
        height_nm=42 * MM,
        top_clearance_nm=25 * MM,
        bottom_clearance_nm=12 * MM,
        side_clearance_nm=10 * MM,
    )
    boundary = board.thermal_boundary.model_copy(update={"enclosure": enclosure})
    sealed = board.model_copy(update={"thermal_boundary": boundary})
    options = dict(adaptive_max_passes=5, convergence_tol=0.01)
    open_air = _thermal(run("L1-5-open", board, **options))
    enclosed = _thermal(run("L1-5-sealed", sealed, **options))
    assert open_air.enclosure_internal_air_temp_k is None
    assert enclosed.enclosure_internal_air_temp_k > enclosed.ambient_temp_k
    assert enclosed.max_board_temp_k > open_air.max_board_temp_k + 5


@SLOW_M4
def test_m4_2_thermal_accuracy_enclosure_tier1_and_tier2_conjugate(run):
    _hardware_accuracy(run)
    cold_plate = ir.ThermalBoundarySpec(
        top_convection_mode="fixed_h",
        top_h_mw_per_m2k=0,
        bottom_convection_mode="cold_plate",
        cold_plate_temp_mk=298_150,
        radiation_enabled=False,
    )
    slab = _heater().model_copy(update={"thermal_boundary": cold_plate})
    solid = _thermal(run("solid", slab, FULL), FULL)
    assert solid.enclosure_internal_air_temp_k is None
    _enclosure_comparison(run)
    run("adiabatic", _heater(_cavity(wall_h=0)), reject="Adiabatic sealed enclosure")
    peaks = []
    for label, vent, fan in [("sealed", 0, 0), ("vented", 250_000, 0), ("fan_duct", 250_000, 100)]:
        b = run(label, _heater(_cavity(vent, fan)), FULL)
        peaks.append(_thermal(b, FULL, conjugate=True).max_board_temp_k)
    assert peaks[0] > peaks[1] > peaks[2]


def _terminal(i, pad, role, layer=None):
    return ir.TerminalGroupSpec(
        terminal_group_id=i,
        name=f"T{i}",
        component_id=pad.component_id,
        logical_pin_group_id=pad.logical_pin_group_id,
        net_id=pad.net_id,
        role=role,
        launch_layer_id=layer,
    )


def _rf(b):
    (port,) = b.field_model.rf_ports
    assert f"rf:{port.port_id}" in b.accounting.verified_ids
    assert port.verdict == Verdict.VERIFIED and port.executed_fidelity_mode == FULL
    assert port.solver_backend == "openEMS 0.0.35"
    assert len(port.s11_re) == len(port.s11_im) == len(port.freqs_hz) > 0
    return port


def _stub_short(run):
    board = bind_gerber_stub_short_contract(STUB / "fab")
    assert [c.refdes for c in board.components] == ["SP1", "SP2"]
    assert any("R4 DNP" in a.detail and "50 ohms" in a.detail for a in board.preflight_audit)
    (port,) = board.contract.rf_ports
    assert (port.kind, port.z0_mohm, port.freq_start_hz, port.freq_stop_hz) == (
        "through",
        50_000,
        200_000_000,
        6_000_000_000,
    )
    # The X2 binder deliberately leaves the voltage regime unrated.
    port = port.model_copy(update={"freq_points": 1000, "max_timesteps": 21_000})
    board = board.model_copy(
        update={
            "voltage_domains": _selv([1, 2]),
            "contract": board.contract.model_copy(update={"rf_ports": [port]}),
        }
    )
    row = _rf(run("stub_short", board, FULL))
    ref = np.loadtxt(STUB / "vna.csv", delimiter=",", skiprows=1)
    assert len(row.freqs_hz) == len(ref) == 1000
    # The VNA CSV rounds MHz to three decimals. Pair all native samples, no phase fitting.
    assert np.max(abs(np.array(row.freqs_hz) - ref[:, 0] * 1e6)) <= 500
    modeled = np.array(row.s11_re) + 1j * np.array(row.s11_im)
    mae = np.mean(abs(modeled - (ref[:, 1] + 1j * ref[:, 2])))
    print("stub_short complex S11 MAE", mae, flush=True)
    assert mae < 0.25
    assert len(row.s21_re) == len(row.s21_im) == len(ref)
    through = np.array(row.s21_re) + 1j * np.array(row.s21_im)
    assert np.isfinite(through).all() and np.any(abs(through) > 0)  # Modeled only.


def _ti_ifa(run):
    board = import_kicad_pcb_to_board_ir(
        IFA / "ifa.kicad_pcb", board_id="ti", voltage_regime="SELV_NO_BARRIER"
    )
    (antenna,) = board.components
    assert antenna.refdes == "AE1"
    feed, ground = antenna.pads
    terminals = [_terminal(1, feed, "rf_port", 1), _terminal(2, ground, "rf_port", 3)]
    port = ir.RfPortContract(
        port_id="AE1",
        kind="shunt_fed_antenna",
        feed_net_id=2,
        return_net_id=1,
        feed_terminal=1,
        return_terminal=2,
        freq_start_hz=2_000_000_000,
        freq_stop_hz=2_800_000_000,
        freq_points=401,
        max_timesteps=40_000,
    )
    contract = board.contract.model_copy(update={"terminals": terminals, "rf_ports": [port]})
    board = board.model_copy(update={"contract": contract})
    narrow = port.model_copy(update={"eval_freq_start_hz": 2_350_000_000, "eval_freq_stop_hz": 2_550_000_000})
    limited = board.model_copy(update={"contract": contract.model_copy(update={"rf_ports": [narrow]})})
    rejected = run("ti-band", limited, FULL, reject="S11 minimum at evaluation band edge")
    assert "rf:AE1" not in rejected.accounting.verified_ids
    row = _rf(run("ti-wide", board, FULL))
    freq = np.array(row.freqs_hz)
    band = (freq >= narrow.eval_freq_start_hz) & (freq <= narrow.eval_freq_stop_hz)
    assert band.sum() == 101 and np.argmin(np.array(row.s11_db)[band]) == 0
    # Wave 2B wide sweep and separate nf2ff pattern, rounded as in HANDOFF.md.
    assert round(row.f_res_ghz, 3) == 2.168
    assert round(row.s11_min_db, 3) == -8.231
    assert round(row.directivity_dbi, 3) == 4.665
    reference = skrf.Network(str(IFA / "ifa_kicad2ant/results/AE1_fast.s1p"))
    mask = (reference.f >= freq[0]) & (reference.f <= freq[-1])
    f_ref = reference.f[mask][np.argmin(abs(reference.s[mask, 0, 0]))]
    assert abs(row.f_res_ghz * 1e9 / f_ref - 1) < 0.01


def _palace(b, mode):
    (port,) = b.field_model.pdn_ports
    assert f"pi:{port.port_id}" in b.accounting.verified_ids
    assert port.verdict == Verdict.VERIFIED and port.executed_fidelity_mode == mode
    assert port.solver_backend == "Palace 0.20" and port.convergence_delta_pct < 1
    assert all(math.isfinite(v) and v > 0 for v in (port.l_loop_h, port.c_diff_f))
    print(port.port_id, port.l_loop_h, port.c_diff_f, port.convergence_delta_pct, flush=True)
    return port


def _c15_halo(port):
    # SimulationRequestConfig has no halo override. The 1.5x reference is the
    # Wave 2B Palace extraction, not a second live solve. Its dielectric prior
    # differs from the sealed contract, so use matched Wave 2B C for drift.
    # e4762bc9a36e89d230a2a5486020f0ad3659e7c0, w2b_evidence/{l4final,l4halob}/result.json
    # 51788b2533afeab7c462e2563c44b0701f0f028b64474af95bcf372904e70b79
    # efb0af9981f3f1619fd7231f4f413883debde8a336fafc4b683f2501a990710f
    assert port.crop_box.halo_nm * 3 == 1_577_910 * 2
    assert port.crop_box.included_component_ids == [21]
    closure = (
        "Remote PEC load closure at [(9277320.356879154, 49712945.0, 1310386), "
        "(9084466.8437467, 49712945.0, 1310386), (9084466.8437467, 49712945.0, 245389), "
        "(9277320.356879154, 49712945.0, 245389)] nm."
    )
    assert any(n.startswith(closure) for n in port.notes)
    assert port.l_loop_h == pytest.approx(2.274352165997e-9, rel=0.01, abs=0)
    delta_l = 2.191685779405e-9 / port.l_loop_h - 1
    delta_c = 1.1838293672042152e-12 / port.c_diff_f - 1
    assert -0.05 < delta_l < 0
    # The larger crop captures more plane area. The capacitance change is
    # much larger than the mesh refinement residual.
    matched_delta_c = 1.1838293672042152e-12 / 7.82347048967306e-13 - 1
    assert abs(delta_c - matched_delta_c) < 0.05


@SLOW_M4
def test_m4_3_real_board_3d_em_stub_short_ti_ifa_and_pdn_halos(run):
    _stub_short(run)
    _ti_ifa(run)
    for key, ref, power, ground in [("L4-120", "C15", "+1V2", "GND"), ("L6-150", "C19", "VCC24V", "PGND")]:
        board = _without_dc_thermal(_flagship(key)[0])
        (port,) = board.contract.pdn_ports
        (component,) = (c for c in board.components if c.refdes == ref)
        terminals = {t.terminal_group_id: t for t in board.contract.terminals}
        names = {n.net_id: n.name for n in board.nets}
        assert port.port_id == ref
        for tid, net in ((port.pos_terminal, power), (port.neg_terminal, ground)):
            assert terminals[tid].component_id == component.component_id
            assert names[terminals[tid].net_id] == net
        result = _palace(run(key, board, domain_fidelity={"pi": ROI}), ROI)
        if key == "L4-120":
            _c15_halo(result)


def _catalog_provenance():
    assert sha256((CATALOG / "catalog_manifest.json").read_bytes()).hexdigest() == (
        "3abee571fc45afd39a0c3e2dca9ac6e9a4f9d33da4ff652c42e5dac66ec12b3d"
    )
    manifest = load_catalog(CATALOG)
    assert manifest.total_parts == len(manifest.entries) == len({e.part_id for e in manifest.entries}) == 2464
    assert (manifest.verified_parts, manifest.failed_parts, manifest.inconclusive_parts) == (2224, 154, 86)
    counts = Counter(e.overall_verdict for e in manifest.entries)
    assert counts[Verdict.SKIPPED] == 0
    assert counts == {
        Verdict.VERIFIED: 2224,
        Verdict.FAILED: 154,
        Verdict.INCONCLUSIVE: 86,
    }
    for path in CATALOG.rglob("*.json"):
        raw = path.read_bytes()
        assert b"/Users/" not in raw, path
        # The held CD4148 record documents retirement of the old tool.
        assert b"pdftotext" not in raw.replace(b"(pdftotext retired)", b""), path
    ledger = (CATALOG / "m3_baseline_digest_ledger.json").read_bytes()
    assert sha256(ledger).hexdigest() == "da03fe707a0dbcc9b4c6c109df8814a7a80ba0df4e17c3e94bcea3fe7c7a2488"
    sources, verified = set(), set()
    eligible = bound = unpackageable = 0
    origins = Counter()
    for entry in manifest.entries:
        raw = (CATALOG / entry.bundle_relpath).read_bytes()
        assert sha256(raw).hexdigest() == entry.bundle_sha256
        data = json.loads(raw)
        assert data["part_id"] == entry.part_id and data["overall_verdict"] == entry.overall_verdict
        for kind, field, key in [
            ("datasheet", "datasheets", "pdf_provenance"),
            ("spice", "spice_models", "model_provenance"),
            ("ibis", "ibis_endpoints", "ibis_provenance"),
            ("touchstone", "touchstones", "touchstone_provenance"),
        ]:
            for spec in data[field]:
                identity = kind, spec[key]["sha256"]
                sources.add(identity)
                if spec["verdict"] == "VERIFIED":
                    verified.add(identity)
        for sheet in data["datasheets"]:
            assert sheet["extraction_method"] == "method_b2_hybrid_vision"
        for note in data["notes"]:
            if note.startswith("{") and '"visual_metadata_sha256"' in note:
                sources.add(("datasheet", json.loads(note)["source"]["sha256"]))
        # Count models with a physical package map before inspecting binding status.
        pins = {p["pin_number"] for p in data["package_pin_map"]}
        for model in data["spice_models"]:
            if model["verdict"] != "VERIFIED":
                continue
            if not pins:
                unpackageable += 1
                continue
            eligible += 1
            origins[model["model_provenance"]["source_kind"]] += 1
            bindings = model["pin_bindings"]
            assert bindings and {p["subckt_terminal"] for p in bindings} == set(model["subckt_terminals"])
            for binding in bindings:
                numbers = set(binding["package_pin_numbers"])
                assert bool(numbers) == (binding["reference_kind"] == "package_pin")
                assert numbers <= pins
            bound += model["pin_binding_verified"] is True
    assert (bound, eligible, unpackageable) == (60, 60, 14)
    assert origins == {"official_oem": 4, "unofficial_community": 56}
    quarantine = json.loads((CATALOG / "quarantine_manifest.json").read_bytes())["entries"]
    assert any(row["source_path"].endswith("DLW21SN900SQ2.s4p") for row in quarantine)
    sources.update((row["modality"], row["sha256"]) for row in quarantine)
    rows = json.loads(ledger)["entries"]
    assert len(rows) == 2463
    for row in rows:
        pool = verified if row["verdict"] == "VERIFIED" else sources
        assert (row["modality"], row["source_sha256"]) in pool, row


def _parts_controls():
    choke = get_part_bundle(CATALOG, "dlw21sn900sq2l")
    assert choke.overall_verdict == Verdict.VERIFIED
    (sheet,) = choke.datasheets
    assert sheet.withstand_voltage_v == 125
    assert sheet.variant_ratings["DLW21SN900SQ2L"] == {
        "max_voltage_v": 50,
        "max_current_a": 0.33,
        "withstand_voltage_v": 125,
    }
    (model,) = choke.spice_models
    assert model.pin_binding_verified and model.verdict == Verdict.VERIFIED
    (ground,) = (p for p in model.pin_bindings if p.subckt_terminal == "5")
    assert ground.reference_kind == "spice_ground_ref" and ground.package_pin_numbers == []
    measurements = model.behavioral_measurements
    assert measurements["test_freq_hz"] == 100_000_000
    assert measurements["z_cm_100mhz_ohm"] / measurements["z_dm_100mhz_ohm"] >= 5
    (bridge,) = query_parts(CATALOG, search="GBJ2506", verdict="verified", has_datasheet=True)
    (sheet,) = get_part_bundle(CATALOG, bridge.part_id).datasheets
    assert (
        sheet.rating_scope == "family_envelope" and sheet.variant_ratings["GBJ2506"]["max_voltage_v"] == 600
    )
    for key in ("libv2_diode_tl431bqdbztg4_sot_23", "datasheet_1N4148W_SOD123_Diodes_clean"):
        assert get_part_bundle(CATALOG, key).overall_verdict == Verdict.FAILED


def _include_catalog(root):
    raw = root / "raw_models"
    catalog = root / "parts_library"
    raw.mkdir()
    catalog.mkdir()
    main, child = raw / "main.mod", raw / "child.inc"
    main.write_text(".subckt probe a b\n.include child.inc\n.ends probe\n")
    child.write_text("Rprobe a b 1000\n")
    hashes = {p.name: sha256(p.read_bytes()).hexdigest() for p in (main, child)}
    manifest = root / "manifest.json"
    manifest.write_text(
        json.dumps({"entries": [dict(relpath=f"raw_models/{k}", sha256=v) for k, v in hashes.items()]})
    )
    common = dict(
        part_id="probe",
        mpn="probe",
        manufacturer="lab",
        category="resistor",
        package_name="flat",
        provenance_tier="bounded_family_prior",
        overall_verdict="VERIFIED",
    )
    model = dict(
        model_provenance=dict(
            source_kind="internal_authored",
            source_name="fixture",
            source_path="raw_models/main.mod",
            sha256=hashes[main.name],
            rights_tag="redistributable",
        ),
        subckt_name="probe",
        subckt_terminals=["a", "b"],
        pin_binding_verified=True,
        pin_bindings=[
            dict(subckt_terminal=t, role="passive", package_pin_numbers=[str(i)])
            for i, t in enumerate("ab", 1)
        ],
        transitive_closure_files=list(hashes),
        transitive_closure_sha256=hashes,
        security_scan_passed=True,
        ngspice_version="ngspice-44.2",
        behavioral_fixture="1k load",
        qualification_status="pass_behavioral",
        verdict="VERIFIED",
    )
    bundle = json.dumps(
        dict(
            **common,
            spice_models=[model],
            package_pin_map=[
                dict(pin_number=str(i), pin_name=t, role="passive") for i, t in enumerate("ab", 1)
            ],
        )
    ).encode()
    (catalog / "probe.json").write_bytes(bundle)
    entry = dict(
        **common,
        bundle_relpath="probe.json",
        bundle_sha256=sha256(bundle).hexdigest(),
        has_datasheet=False,
        has_behavioral_spice=True,
        has_verified_ibis=False,
        has_verified_touchstone=False,
    )
    (catalog / "catalog_manifest.json").write_text(
        json.dumps(
            dict(total_parts=1, verified_parts=1, failed_parts=0, inconclusive_parts=0, entries=[entry])
        )
    )
    return catalog, child, manifest


def _probe_board():
    source, load = [
        ir.ComponentInstance(
            component_id=i,
            refdes=ref,
            part_id=part,
            side="top",
            center=_point(x, 4),
            pads=[_pad(2 * i - 1, i, 1, 1, 1, x, 2, MM), _pad(2 * i, i, 2, 2, 1, x, 6, MM)],
        )
        for i, ref, part, x in [(1, "J1", "connector", 2), (2, "R1", "probe", 8)]
    ]
    pins = [*source.pads, *load.pads]
    rail = ir.DcRailContract(
        rail_id="5V",
        supply_net_id=1,
        return_net_id=2,
        source_terminals=[1],
        load_terminals=[3],
        return_terminals=[2, 4],
        return_source_terminals=[2],
        return_load_terminals=[4],
        load_current_ua=5000,
        source_voltage_mv=5000,
    )
    return ir.BoardIR(
        board_id="probe",
        source_format="synthetic",
        stackup=_stack(MM),
        outline=ir.BoardOutline(outer_ring=_rect(0, 0, 10, 8)),
        nets=[
            ir.NetSpec(net_id=1, name="5V", is_power=True),
            ir.NetSpec(net_id=2, name="GND", is_ground=True),
        ],
        voltage_domains=_selv([1, 2]),
        components=[source, load],
        copper=[_plane(1, 1, 1, (1, 1, 9, 3)), _plane(2, 1, 2, (1, 5, 9, 7))],
        contract=ir.SchematicAndTerminalContract(
            dc_rails=[rail],
            expected_net_pins=[
                ir.NetPinLink(
                    component_id=p.component_id, logical_pin_group_id=p.logical_pin_group_id, net_id=p.net_id
                )
                for p in pins
            ],
            terminals=[
                _terminal(p.pad_id, p, role)
                for p, role in zip(pins, ["source", "return", "load", "return"], strict=True)
            ],
        ),
    )


def test_m4_4_unified_catalog_conservation_spice_closure_and_include_tamper(run, tmp_path, monkeypatch):
    _catalog_provenance()
    _parts_controls()
    catalog, child, manifest = _include_catalog(tmp_path)
    if EXEC_MODE == "inprocess":
        # Resolve the probe's relative model paths against the same tree as its manifest.
        monkeypatch.setenv("PCB_DATA_DIR", str(tmp_path))
    board = _probe_board()
    config = dict(parts_catalog_dir=str(catalog))
    valid = run("probe", board, **config)
    assert valid.overall_verdict == Verdict.VERIFIED
    (op,) = (p for p in valid.physics_metrics.operating_points if p.case_id == "spice:R1")
    assert op.verdict == Verdict.VERIFIED
    assert op.node_voltages_v["1"] == pytest.approx(5, rel=1e-3)
    assert op.device_currents_a["1"] == pytest.approx(op.node_voltages_v["1"] / 1000, rel=1e-6)
    original = child.read_bytes()
    child.write_text("Rprobe a b 2000\n")
    message = "SPICE dependency digest mismatch"
    run("tampered-child", board, reject=message, **config)
    child.write_bytes(original)
    if EXEC_MODE != "docker":
        return  # Only the mounted manifest participates in the Docker receipt.
    data = json.loads(manifest.read_bytes())
    data["entries"][1]["sha256"] = "0" * 64
    manifest.write_text(json.dumps(data))
    bad = run("tampered-manifest", board, reject=message, **config)
    assert valid.receipt.config_sha256 != bad.receipt.config_sha256


def _coupled_coupon(*, pad_only=False, feedback=0):
    board = _probe_board()
    source, load = board.components
    ic = load.model_copy(update=dict(
        refdes="U1", part_id="rated_ic", dissipation_uw=50_000,
        r_theta_jb_mk_per_w=15_000, tj_max_mk=400_000,
    ))
    resistor = ir.ComponentInstance(
        component_id=3, refdes="R9", part_id="fixed_load", side="top", center=_point(5, 4),
        pads=[_pad(5, 3, 1, 1, 1, 5, 2, MM), _pad(6, 3, 2, 2, 1, 5, 6, MM)],
        dissipation_uw=250_000, r_theta_jb_mk_per_w=None, power_temp_coeff_ppm_per_k=feedback,
        thermal_model_kind="pad_surface_only" if pad_only else None,
    )
    components = [source, ic, resistor]
    if pad_only:
        components.append(ir.ComponentInstance(
            component_id=4, refdes="L1", side="top", center=_point(3.5, 6),
            part_id=get_part_bundle(CATALOG, "dlw21sn900sq2l").part_id,
            pads=[_pad(6+i, 4, i, 2, 1, x, y, 350_000)
                  for i, (x, y) in enumerate([(3, 5.6), (4, 5.6), (4, 6.4), (3, 6.4)], 1)],
        ))
    contract = board.contract.model_copy(update={
        "thermal": ir.ThermalContract(monitored_component_ids=[2, 3]),
        "expected_net_pins": [
            ir.NetPinLink(component_id=c.component_id, logical_pin_group_id=p.logical_pin_group_id,
                          net_id=p.net_id)
            for c in components for p in c.pads
        ],
    })
    boundary = ir.ThermalBoundarySpec(top_convection_mode="fixed_h", top_h_mw_per_m2k=1_000_000)
    return board.model_copy(update=dict(components=components, contract=contract, thermal_boundary=boundary))


def test_m4_5c_wave5c_thermal_holds_pad_surface_multiface_and_spice_gating(run):
    dc, study = "dc:5V", "thermal:board_thermal"
    held = run("missing-jb", _coupled_coupon())
    physics = held.physics_metrics
    assert physics.final_coupled_state.converged
    assert physics.final_coupled_state.device_power_map_w["R9"] == pytest.approx(0.25)
    assert dc in held.accounting.verified_ids
    (ic,) = physics.device_thermals
    assert ic.refdes == "U1" and ic.verdict == Verdict.VERIFIED and ic.r_theta_jb_k_per_w == 15
    assert physics.unverified_thermal_refdes == ["R9"]
    metrics = {m.key: m for m in held.metrics}
    assert metrics["thermal:U1:tj"].verdict == Verdict.VERIFIED
    missing = metrics["thermal:R9:tj"]
    assert missing.verdict == Verdict.INCONCLUSIVE and missing.value is None
    assert missing.skip_reason == SkipReason.MISSING_THERMAL_EVIDENCE
    assert metrics[study].verdict == held.overall_verdict == Verdict.INCONCLUSIVE
    assert study in held.accounting.held_ids

    passive = run("pad-only", _coupled_coupon(pad_only=True), parts_catalog_dir=str(CATALOG))
    (aux,) = (p for p in passive.physics_metrics.operating_points if p.case_id == "spice:L1")
    assert aux.verdict == Verdict.SKIPPED and aux.skip_reason == SkipReason.NOT_APPLICABLE_UNSTIMULATED
    assert passive.physics_metrics.unverified_thermal_refdes == []
    metrics = {m.key: m for m in passive.metrics}
    assert metrics["thermal:R9:pad_temp"].verdict == Verdict.VERIFIED
    assert "thermal:R9:tj" not in metrics
    assert {dc, study} <= set(passive.accounting.verified_ids)
    assert passive.overall_verdict == Verdict.VERIFIED

    slab = _heater()
    (heater,) = slab.components
    bottom = _pad(2, 1, 2, 2, 3, 5, 5, 4 * MM)
    two_faces = heater.model_copy(update={
        "pads": [*heater.pads, bottom], "thermal_model_kind": "pad_surface_only",
        "r_theta_jb_mk_per_w": None, "tj_max_mk": None,
    })
    link = ir.NetPinLink(component_id=1, logical_pin_group_id=2, net_id=2)
    contract = slab.contract.model_copy(update={"expected_net_pins": [*slab.contract.expected_net_pins, link]})
    result = run("two-faces", slab.model_copy(update=dict(components=[two_faces], contract=contract)))
    assert result.overall_verdict == Verdict.VERIFIED
    field = result.field_model.thermal_field
    assert field.total_input_power_w == pytest.approx(0.04)
    assert field.energy_balance_residual <= 1e-6

    fault = run("no-feedback", _coupled_coupon(feedback=500), reject="feedback requires junction model")
    assert fault.field_model is not None and fault.field_model.thermal_field is not None
    assert {dc, study} <= set(fault.accounting.held_ids)
    assert all(m.verdict == Verdict.INCONCLUSIVE for m in fault.metrics if m.domain in ("dc", "thermal"))
    assert any(m.key.startswith("dc:5V:") for m in fault.metrics)
    assert any(m.domain == "thermal" for m in fault.metrics)
    assert fault.accounting.skip_reasons == {"build:insulation": SkipReason.NOT_APPLICABLE_SELV}


def _false_selv(board, case, evidence):
    data = case.model_dump(mode="json")
    data.update(
        voltage_regime="SELV_NO_BARRIER",
        galvanic_barriers=[],
        voltage_domains=_selv([n.net_id for n in board.nets], 12_000).model_dump(mode="json"),
        supply_entry_evidence=dict(
            input_refdes=["P1"],
            input_nets=["+12V", "GND"],
            max_source_voltage_mv=12_000,
            evidence=dict(
                source_kind="engineering_analysis",
                reference="P1",
                rationale="Treat P1 as the 12 V input for a low-voltage fan supply.",
            ),
        ),
    )
    # Remove all slot dispositions so the eight-slot safety check is exercised too.
    data["isolation_boundary_review"]["slot_dispositions"] = []
    false = OperatingContract.model_validate(data)
    issues = validate_operating_contract(board, false, **evidence)
    safety = [(i.target, i.detail) for i in issues if i.study == "safety" and i.status == "VIOLATED"]
    assert any(t == "340V" and "mains/HV" in d for t, d in safety)
    assert any(t == "U13" and "L and N" in d for t, d in safety)
    assert any(t == "U1" and "GBJ2506" in d for t, d in safety)
    assert {t for t, d in safety if "mechanical_mounting" in d} == {f"slot:{n}" for n in range(1, 9)}
    with pytest.raises(ValueError, match="safety 340V"):
        compile_operating_contract(board, false, **evidence)


def test_m4_5_flagship_contracts_and_false_selv_offline():
    rows = _integer_json(FLAGSHIPS / "index.json")["boards"]
    assert len(rows) == len({r["board_key"] for r in rows}) == len({r["scenario_id"] for r in rows}) == 30
    assert {p.name for p in FLAGSHIPS.glob("*.json")} == {
        "index.json",
        *(r["board_key"] + ".operating_contract.json" for r in rows),
    }
    for row in rows:
        key = row["board_key"]
        _, board, case, evidence = _flagship(key)
        if key == "L2-21":
            _false_selv(board, case, evidence)


@SLOW_M4
def test_m4_5b_live_barrier_flagships_l2_21_and_l2_41(run):
    before = _workers()
    for key, expected in [("L2-21", 254_000), ("L2-41", 1_710_000)]:
        compiled, _, case, _ = _flagship(key)
        assert case.voltage_regime == "BARRIER_RATED"
        b = run(key, _without_dc_thermal(compiled))
        (worker,) = _workers() - before
        _cgroup(worker)
        assert b.overall_verdict == Verdict.FAILED and "build:insulation" in b.accounting.failed_ids
        ins = b.build_facts.insulation
        assert ins.verdict == Verdict.FAILED and ins.voltage_regime == "BARRIER_RATED"
        assert len(ins.measurements) == 2
        assert {"air_clearance", "creepage_25d"} <= {
            v.rule_id for v in ins.violations if v.code == "CV-ISOLATION"
        }
        worst = min(ins.measurements, key=lambda m: m.measured_air_clearance_nm)
        print(key, worst.measured_air_clearance_nm, worst.measured_creepage_25d_nm, flush=True)
        assert not worst.passed and worst.clearance_margin_nm < 0 and worst.creepage_margin_nm < 0
        assert worst.measured_air_clearance_nm < worst.required_clearance_nm == 4_000_000
        assert worst.measured_creepage_25d_nm < worst.required_creepage_nm == 5_000_000
        assert worst.measured_air_clearance_nm == pytest.approx(expected, abs=10_000)


def _vertical_coupon(*, rf):
    # M2 thin-core 8 mm patch and vertical plane port, no external decap.
    x = 4 if rf else 3
    pads = [_pad(i, 1, i, i, layer, x, 4, MM) for i, layer in [(1, 1), (2, 3)]]
    roles = ("rf_port", "return") if rf else ("source", "return")
    contract = ir.SchematicAndTerminalContract(
        expected_net_pins=[ir.NetPinLink(component_id=1, logical_pin_group_id=i, net_id=i) for i in (1, 2)],
        terminals=[_terminal(p.pad_id, p, r) for p, r in zip(pads, roles, strict=True)],
    )
    if rf:
        contract.rf_ports.append(
            ir.RfPortContract(
                port_id="ANT1",
                kind="antenna",
                feed_net_id=1,
                return_net_id=2,
                feed_terminal=1,
                return_terminal=2,
                freq_start_hz=5_000_000_000,
                freq_stop_hz=12_000_000_000,
                freq_points=15,
                max_timesteps=6000,
            )
        )
        planes = [(1.5, 1.5, 6.5, 6.5), (0.5, 0.5, 7.5, 7.5)]
    else:
        contract.pdn_ports.append(
            ir.PdnPortContract(
                port_id="VDD_PDN",
                supply_net_id=1,
                return_net_id=2,
                pos_terminal=1,
                neg_terminal=2,
                freq_stop_hz=500_000_000,
            )
        )
        planes = [(1, 1, 5.6, 7), (1, 1, 7, 7)]
    return ir.BoardIR(
        board_id="patch" if rf else "pdn",
        source_format="synthetic",
        stackup=_stack(200_000),
        outline=ir.BoardOutline(outer_ring=_rect(0, 0, 8, 8)),
        contract=contract,
        voltage_domains=_selv([1, 2], 3300),
        nets=[
            ir.NetSpec(net_id=1, name="RF_ANT" if rf else "VDD", is_power=not rf),
            ir.NetSpec(net_id=2, name="GND", is_ground=True),
        ],
        copper=[_plane(1, 1, 1, planes[0]), _plane(2, 3, 2, planes[1])],
        components=[
            ir.ComponentInstance(
                component_id=1,
                refdes="J1" if rf else "U1",
                part_id="SMA_EDGE" if rf else "LOAD_IC",
                side="top",
                center=pads[0].center,
                pads=pads,
            )
        ],
    )


@SLOW_M4
def test_m4_6_three_run_cold_byte_identical_replay_2d_3d_em_and_conjugate(run):
    seen = set()
    for name, board, mode in [
        ("enclosed", _heater(_cavity()), FidelityMode.TWO_D_ONLY),
        ("palace", _vertical_coupon(rf=False), FULL),
        ("openems", _vertical_coupon(rf=True), FULL),
        ("conjugate", _heater(_cavity()), FULL),
    ]:
        dumps, shas = [], []
        for n in range(3):
            close_shared_pools()
            before = _workers()
            try:
                b = run(f"{name}-{n + 1}", board, mode)
                (worker,) = _workers() - before
                assert worker not in seen
                seen.add(worker)
                assert b.overall_verdict == Verdict.VERIFIED
                if name == "palace":
                    _palace(b, mode)
                elif name == "openems":
                    _rf(b)
                else:
                    t = _thermal(b, mode, conjugate=name == "conjugate")
                    assert t.enclosure_internal_air_temp_k > t.ambient_temp_k
                dumps.append(dumps_canonical_facts_bundle(b))
                shas.append(b.sealed_token.bundle_sha256)
            finally:
                close_shared_pools()
            assert not _workers() - before
        assert dumps[0] == dumps[1] == dumps[2]
        assert shas[0] == shas[1] == shas[2]
        print(name, "3/3 byte-identical", shas[0], flush=True)
    assert len(seen) == 12
