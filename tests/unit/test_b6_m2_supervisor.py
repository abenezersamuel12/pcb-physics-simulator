"""B6 protocol witnesses and cold replay of a modeled, synthetic heater board."""

import base64
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time
from types import SimpleNamespace

from pydantic import ValidationError
import pytest

from operating_sim import simulator
from schemas.board_ir import MAX_BOARD_IR_BYTES, dumps_canonical_board_ir, loads_strict_board_ir
from schemas.coupled_state import OperatingPointResult, PhysicsMetric, PhysicsMetrics
from schemas.errors import AssumptionViolation, FidelityMode, InfraViolation, SkipReason, Verdict
from schemas.facts_bundle import dumps_canonical_facts_bundle, seal_facts_bundle
from schemas.field_model import FieldModel
from schemas.interfaces import SimulationRequestConfig
from supervisor import cli, runner, worker_entry, worker_pool
from supervisor.multiphysics import load_parts_catalog
from supervisor.worker_pool import WarmWorkerPool, config_sha256
from test_b6_supervisor import (
    board_input,
    bounds,
    check_fixture,
    compile_fixture,
    compiler_fixture,
    extract_fixture,
)


def study(*, active=False, mixed=False):
    data = json.loads(board_input())
    contract = data["contract"]
    contract["thermal"] = dict(study_id="t", couple_dc_joule_heat=True)
    if active:
        data["components"][0].update(
            dissipation_uw=100000,
            r_theta_jb_mk_per_w=10000,
            tj_max_mk=400000,
            power_temp_coeff_ppm_per_k=1000,
        )
    if mixed:
        contract.update(
            si_routes=[
                dict(
                    route_id="s",
                    net_id=3,
                    companion_net_id=2,
                    layer_id=1,
                    trace_width_nm=50000,
                    length_nm=100000,
                )
            ],
            pdn_ports=[dict(port_id="p", supply_net_id=2, return_net_id=1, pos_terminal=4, neg_terminal=1)],
            rf_ports=[dict(port_id="r", feed_net_id=2, return_net_id=1, feed_terminal=4, return_terminal=1)],
        )
    return data


def run(data, *, transform=None, operate=None, config=None, severed=()):
    def compile_board(*args, **kwargs):
        c = compile_fixture(*args, **kwargs)
        c.board_id = args[0].board_id
        c.topology = SimpleNamespace(components=[], component_attachments=[])
        return c

    def extract(board, canonical, build, *, coupled_state=None, domain_fidelity=None, **kwargs):
        facts = extract_fixture(board, canonical, build, **kwargs).model_dump()
        if board.contract.thermal:
            facts["thermal_field"] = dict(
                study_id=board.contract.thermal.study_id,
                observable_key="thermal:" + board.contract.thermal.study_id,
                solver_backend="fixture",
                verdict="VERIFIED",
                ambient_temp_k=298.15,
                mean_board_temp_k=300.0,
                max_board_temp_k=305.0,
                temp_error_bounds=bounds("K"),
                pad_temperatures_k={board.components[0].refdes: 303.0},
            )
        if transform:
            transform(facts, coupled_state, domain_fidelity)
        return FieldModel.model_validate(facts)

    b, _ = runner.run_pipeline_stages(
        json.dumps(data).encode(),
        config or SimulationRequestConfig(),
        platform_arch="fixture",
        container_digest="local",
        git_commit_sha="fixture",
        compiler_mod=compiler_fixture(compile_board),
        buildability_mod=SimpleNamespace(check_buildability=lambda *a: check_fixture(*a, severed=severed)),
        extractor_mod=SimpleNamespace(extract_fields=extract),
        operating_mod=SimpleNamespace(simulate_operating_point=operate) if operate else None,
    )
    assert seal_facts_bundle(b)[0] == b
    ledger = b.accounting
    assert Counter(ledger.expected_ids) == Counter(
        ledger.verified_ids + ledger.failed_ids + ledger.held_ids + ledger.contract_excluded_ids
    )
    return b


@pytest.mark.parametrize("ref", ["J1", "board:mean", "layer:1"])
def test_damped_picard_external_feedback(ref):
    feedback, priors, controls = [], [], []

    def observe(facts, state, modes):
        feedback.append(state)

    def step(*args, **kw):
        priors.append(kw["prior_state"])
        controls.append((kw["max_iterations"], kw["damping_alpha"], kw["tol_k"]))
        return simulator.simulate_operating_point(*args, **kw)

    data = study(active=True)
    data["components"][0]["refdes"] = ref
    config = SimulationRequestConfig(
        max_electrothermal_iters=15, damping_alpha=0.4, electrothermal_tol_k=0.002
    )
    b = run(data, transform=observe, operate=step, config=config)
    assert b.overall_verdict == Verdict.VERIFIED
    state = b.physics_metrics.final_coupled_state
    assert state.converged and state.iteration_idx == len(priors) == len(feedback) > 1
    assert set(controls) == {(15, 0.4, 0.002)}
    assert feedback[0] is priors[0] is None
    assert priors[1].temperature_field_k == {ref: 304.0}
    assert feedback[1].temperature_field_k == {"board:mean": 300.0}
    assert feedback[1].device_power_map_w == priors[1].device_power_map_w
    assert feedback[1].device_power_map_w[ref] == pytest.approx(0.1 * (1 + 0.4 * 0.001 * (304 - 298.15)))
    assert {"thermal:t:max_board_temp_k", f"thermal:{ref}:tj", f"thermal:{ref}:margin"} <= {
        m.key for m in b.metrics if m.error_bounds
    }


@pytest.mark.parametrize("limit", [1, 2, 3])
def test_copper_self_heating_and_peak_residual(limit):
    calls = []

    def copper(facts, state, modes):
        calls.append(state)
        if state:
            facts["thermal_field"]["max_board_temp_k"] = 306.0

    b = run(study(), transform=copper, config=SimulationRequestConfig(max_electrothermal_iters=limit))
    assert len(calls) == limit
    assert all(s.temperature_field_k == {"board:mean": 300.0} and not s.device_power_map_w for s in calls[1:])
    assert b.physics_metrics.final_coupled_state.converged == (limit == 3)
    if limit == 3:
        assert b.overall_verdict == Verdict.VERIFIED
    else:
        assert b.overall_verdict == Verdict.INCONCLUSIVE
        assert b.accounting.held_ids == ["thermal:t"]
        assert all(m.verdict != Verdict.VERIFIED for m in b.metrics if m.domain == "thermal")


def test_device_residual_and_device_failure():
    b = run(study(active=True), config=SimulationRequestConfig(max_electrothermal_iters=1))
    assert b.overall_verdict == Verdict.INCONCLUSIVE and b.accounting.held_ids == ["thermal:t"]
    data = study(active=True)
    data["components"][0]["tj_max_mk"] = 300000
    b = run(data)
    assert b.overall_verdict == Verdict.FAILED and b.accounting.failed_ids == ["thermal:t"]
    assert not b.physics_metrics.thermal_runaway_detected


@pytest.mark.parametrize("state_only", [True, False])
def test_runaway_immediate(state_only):
    calls = []

    def hot(facts, state, modes):
        calls.append(state)
        facts["thermal_field"]["max_board_temp_k"] = 501.0

    def step(*args, **kwargs):
        physics = simulator.simulate_operating_point(*args, **kwargs)
        return physics.model_copy(
            update=dict(
                thermal_runaway_detected=not state_only,
                candidate_violations=[] if state_only else physics.candidate_violations * 2,
            )
        )

    b = run(study(), transform=hot, operate=step)
    assert calls == [None]
    assert b.overall_verdict == Verdict.FAILED and b.accounting.failed_ids == ["thermal:t"]
    assert [v["code"] for v in b.candidate_violations] == ["CV-THERMAL-RUNAWAY"]


@pytest.mark.parametrize(
    "missing, mode",
    [
        (True, FidelityMode.TWO_D_ONLY),
        (False, FidelityMode.TWO_D_ONLY),
        (True, FidelityMode.FULL_3D),
        (True, FidelityMode.TWO_D_PLUS_3D_ROI),
    ],
)
def test_thermal_skipped(missing, mode):
    calls = []

    def skip(facts, state, modes):
        calls.append(state)
        if missing:
            facts["thermal_field"] = None
        else:
            facts["thermal_field"].update(verdict="SKIPPED", skip_reason="FIDELITY_MODE_EXCLUDED")

    data = study()
    study_id = data["contract"]["thermal"]["study_id"]
    b = run(data, transform=skip, config=SimulationRequestConfig(fidelity_mode=mode))
    assert calls == [None] and not b.infra_events
    assert b.overall_verdict == Verdict.INCONCLUSIVE
    assert b.accounting.skip_reasons == {
        "build:insulation": SkipReason.NOT_APPLICABLE_SELV,
        f"thermal:{study_id}": SkipReason.INFRA_OUTAGE if missing else SkipReason.FIDELITY_MODE_EXCLUDED,
    }
    assert b.field_model.thermal_field.executed_fidelity_mode == mode


def mixed_fields(facts, state, modes):
    base = dict(solver_backend="fixture", verdict="VERIFIED")
    facts.update(
        si_lines=[
            dict(
                **base,
                route_id="s",
                observable_key="si:s",
                net_id=3,
                companion_net_id=2,
                z0_ohm=50.0,
                z_diff_ohm=98.0,
                z0_error_bounds=bounds("ohm"),
            )
        ],
        pdn_ports=[
            dict(
                **base,
                port_id="p",
                observable_key="pdn:p",
                supply_net_id=2,
                return_net_id=1,
                fidelity_mode=modes["pi"],
                executed_fidelity_mode=modes["pi"],
                l_loop_h=1e-9,
                c_diff_f=1e-10,
                r_dc_ohm=0.01,
                impedance_error_bounds=bounds("ohm"),
            )
        ],
        rf_ports=[
            dict(
                **base,
                port_id="r",
                observable_key="rf:r",
                fidelity_mode=modes["rf"],
                executed_fidelity_mode=modes["rf"],
                f_res_ghz=2.0,
                s11_min_db=-18.0,
                realized_gain_dbi=2.5,
                kurokawa_max_sv=1.02,
                rf_error_bounds=bounds("|S|"),
            )
        ],
    )


ROI = SimulationRequestConfig(domain_fidelity={"pi": "2d_plus_3d_roi", "rf": "2d_plus_3d_roi"})


def test_mixed_complete_and_metric_merge():
    def step(*args, **kw):
        p = simulator.simulate_operating_point(*args, **kw)
        op = p.metrics[0].model_copy(update={"key": "op:signal"})
        duplicate = op.model_copy(update={"key": "dc:V_OUT+:voltage_drop_v", "value": 999.0})
        return p.model_copy(update={"metrics": [*p.metrics, op, duplicate]})

    b = run(study(mixed=True), transform=mixed_fields, operate=step, config=ROI)
    assert b.overall_verdict == Verdict.VERIFIED, (b.infra_events, b.assumption_violations)
    assert b.accounting.verified_ids[-4:] == ["thermal:t", "si:s", "pi:p", "rf:r"]
    by_key = {m.key: m for m in b.metrics}
    assert [m.key for m in b.metrics] == sorted(by_key)
    assert by_key["dc:V_OUT+:voltage_drop_v"].value == 0.001
    for key in [
        "si:s:z0_ohm",
        "si:s:z_diff_ohm",
        "pi:p:l_loop_h",
        "pi:p:c_diff_f",
        "pi:p:z_peak_ohm",
        "rf:r:f_res_ghz",
        "rf:r:s11_min_db",
        "rf:r:realized_gain_dbi",
        "op:signal",
    ]:
        assert by_key[key].error_bounds and by_key[key].value is not None


def test_mixed_skips():
    def skip(facts, state, modes):
        mixed_fields(facts, state, dict(pi="2d_only", rf="2d_only"))
        for field, reason in (
            ("si_lines", "SKIPPED_BY_CONNECTIVITY_FAILURE"),
            ("pdn_ports", "FIDELITY_MODE_EXCLUDED"),
            ("rf_ports", "FIDELITY_MODE_EXCLUDED"),
        ):
            facts[field][0].update(verdict="SKIPPED", skip_reason=reason)

    b = run(study(mixed=True), transform=skip, severed=("V_OUT-",))
    assert b.accounting.failed_ids == ["build:connectivity"]
    assert b.accounting.held_ids == ["dc:V_OUT-", "si:s", "pi:p", "rf:r"]
    assert b.accounting.contract_excluded_ids == ["build:insulation"]
    assert b.accounting.skip_reasons == {
        "build:insulation": SkipReason.NOT_APPLICABLE_SELV,
        "dc:V_OUT-": "SKIPPED_BY_CONNECTIVITY_FAILURE",
        "si:s": "SKIPPED_BY_CONNECTIVITY_FAILURE",
        "pi:p": "FIDELITY_MODE_EXCLUDED",
        "rf:r": "FIDELITY_MODE_EXCLUDED",
    }


@pytest.mark.parametrize("verdict", ["FAILED", "SKIPPED"])
def test_impedance_overrules_field(verdict):
    def step(*args, **kw):
        p = simulator.simulate_operating_point(*args, **kw)
        port = p.pdn_impedances[0].model_copy(
            update=dict(verdict=Verdict(verdict), skip_reason=SkipReason.INFRA_OUTAGE)
        )
        return p.model_copy(update={"pdn_impedances": [port]})

    b = run(study(mixed=True), transform=mixed_fields, operate=step, config=ROI)
    if verdict == "FAILED":
        assert b.accounting.failed_ids == ["pi:p"] and b.overall_verdict == Verdict.FAILED
    else:
        assert not any(m.domain == "pi" for m in b.metrics)
        assert (
            b.accounting.skip_reasons == {"build:insulation": "NOT_APPLICABLE_SELV", "pi:p": "INFRA_OUTAGE"}
            and b.overall_verdict == Verdict.INCONCLUSIVE
        )


@pytest.mark.parametrize(
    "field,change,key",
    [
        ("si_lines", {"z0_error_bounds": None}, "si:s"),
        ("si_lines", {"z_diff_ohm": None}, "si:s"),
        ("pdn_ports", {"impedance_error_bounds": None}, "pi:p"),
        ("rf_ports", {"kurokawa_max_sv": 1.021}, "rf:r"),
        ("rf_ports", {"observable_key": "rf:stale"}, "rf:r"),
        ("rf_ports", {"s11_min_db": float("inf")}, "rf:r"),
        ("si_lines", None, "si:s"),
        ("rf_ports", {}, "rf:r"),
    ],
)
def test_bad_mixed_result(field, change, key):
    def bad(facts, state, modes):
        mixed_fields(facts, state, modes)
        if change is None:
            facts[field].clear()
        elif not change:
            facts[field] *= 2
        else:
            facts[field][0].update(change)

    b = run(study(mixed=True), transform=bad, config=ROI)
    assert b.overall_verdict == Verdict.FAILED and b.infra_events[0].code == "IV-ACCOUNTING"
    assert key in b.accounting.held_ids


@pytest.mark.parametrize("field", ["si_routes", "pdn_ports", "rf_ports"])
def test_duplicate_contract(field):
    data = study(mixed=True)
    data["contract"][field] *= 2
    b = run(data)
    assert b.candidate_violations[0]["code"] == "CV-SCHEMA"
    assert b.accounting.failed_ids == ["decode:board_ir"]


def write_catalog(path, pairs=(("part", "mpn"),), spice=False, aliases=None):
    path.mkdir(exist_ok=True)
    entries = []
    for part_id, mpn in pairs:
        common = dict(
            part_id=part_id,
            mpn=mpn,
            manufacturer="lab",
            category="heater",
            package_name="flat",
            provenance_tier="explicit_hold",
            overall_verdict="INCONCLUSIVE",
        )
        bundle = dict(common, aliases=(aliases or {}).get(part_id, []))
        if spice:
            source = dict(
                source_kind="internal_authored",
                source_name="test",
                source_path="test",
                sha256="0" * 64,
                rights_tag="redistributable",
            )
            bundle.update(
                spice_models=[
                    dict(
                        model_provenance=source,
                        subckt_name="test",
                        security_scan_passed=True,
                        ngspice_version="44",
                        behavioral_fixture="test",
                        qualification_status="syntax_only_held",
                        verdict="INCONCLUSIVE",
                    )
                ]
            )
        raw = json.dumps(bundle).encode()
        name = part_id + ".json"
        (path / name).write_bytes(raw)
        entries.append(
            dict(
                **common,
                bundle_relpath=name,
                bundle_sha256=hashlib.sha256(raw).hexdigest(),
                has_datasheet=False,
                has_verified_ibis=False,
                has_verified_touchstone=False,
                has_behavioral_spice=False,
            )
        )
    manifest = dict(
        total_parts=len(pairs),
        verified_parts=0,
        inconclusive_parts=len(pairs),
        failed_parts=0,
        entries=entries,
    )
    (path / "catalog_manifest.json").write_text(json.dumps(manifest))
    return manifest


def test_catalog_aliases_and_receipt(tmp_path):
    a, b = tmp_path / "a", tmp_path / "b"
    pairs = [("one", "A"), ("two", "shared"), ("three", "shared"), ("four", "one")]
    write_catalog(a, pairs)
    write_catalog(b, pairs)
    parts = load_parts_catalog(a)
    assert set(parts) == {"one", "two", "three", "four", "A"}
    assert parts["one"] is parts["A"]

    def digest(path):
        return config_sha256(SimulationRequestConfig(parts_catalog_dir=str(path)))

    assert digest(a) == digest(b)
    write_catalog(b)
    assert digest(a) != digest(b)


@pytest.mark.parametrize("reverse", [True, False])
def test_combined_catalog_namespace(tmp_path, reverse):
    pairs = [("one", "DLW21SN900SQ2L"), ("two", "other"), ("Canonical", "canonical")]
    if reverse:
        pairs.reverse()
    legacy = "alt_mlcc_grm188r71c104ka01"
    write_catalog(
        tmp_path,
        pairs,
        aliases={
            "one": [legacy, legacy.upper(), "ONE", "", "  "],
            "two": ["dlw21sn900sq2l", "CANONICAL", "Canonical"],
        },
    )
    parts = load_parts_catalog(tmp_path)
    assert "" not in parts and "  " not in parts
    assert parts[legacy] is parts[legacy.upper()] is parts["one"] is parts["ONE"]
    assert parts["Canonical"].part_id == "Canonical"
    assert parts["other"] is parts["two"]
    assert {"DLW21SN900SQ2L", "dlw21sn900sq2l", "CANONICAL", "canonical"}.isdisjoint(parts)


@pytest.mark.parametrize("fault", ["missing", "corrupt", "tamper", "escape", "symlink", "identity"])
def test_broken_catalog(tmp_path, fault):
    path = tmp_path / "catalog"
    if fault != "missing":
        manifest = write_catalog(path)
        entry = manifest["entries"][0]
        file = path / "part.json"
        if fault == "corrupt":
            manifest = {}
        elif fault == "tamper":
            file.write_bytes(file.read_bytes() + b" ")
        elif fault == "identity":
            entry["part_id"] = "wrong"
        else:
            file.rename(tmp_path / "outside")
            if fault == "escape":
                entry["bundle_relpath"] = "../outside"
            else:
                file.symlink_to(tmp_path / "outside")
        (path / "catalog_manifest.json").write_text(json.dumps(manifest))
    with pytest.raises((AssumptionViolation, InfraViolation)):
        load_parts_catalog(path)
    b = run(json.loads(board_input()), config=SimulationRequestConfig(parts_catalog_dir=str(path)))
    assert b.overall_verdict == Verdict.FAILED and (b.assumption_violations or b.infra_events)


def test_operating_triggers_and_m1(monkeypatch, tmp_path):
    calls = []

    def step(board, canonical, fields, **kw):
        calls.append(kw["parts"])
        return PhysicsMetrics(
            board_id=board.board_id, board_ir_sha256=fields.board_ir_sha256, overall_verdict="VERIFIED"
        )

    monkeypatch.setattr(simulator, "simulate_operating_point", step)
    data = json.loads(board_input())
    assert run(data).physics_metrics is None
    assert run(data, operate=step).physics_metrics
    config = SimulationRequestConfig(parts_catalog_dir=str(tmp_path))
    write_catalog(tmp_path, spice=True)
    assert run(data, config=config).physics_metrics is None
    write_catalog(tmp_path, [("term", "T")], spice=True)
    assert run(data, config=config).physics_metrics and calls[-1]["term"].spice_models
    data = study(mixed=True)
    del data["contract"]["thermal"]
    assert run(data, transform=mixed_fields, config=ROI).physics_metrics
    assert len(calls) == 3


def heater():
    """10 mm square, 10 mW device on a 4 mm copper pad above a cold plate."""
    data = json.loads(board_input())
    center = dict(x_nm=5000000, y_nm=5000000)
    pad = dict(
        pad_id=1,
        component_id=1,
        pin_id=1,
        logical_pin_group_id=1,
        pin_number="1",
        net_id=1,
        layer_ids=[3],
        center=center,
        shape="rect",
        width_nm=4000000,
        height_nm=4000000,
    )
    device = dict(
        component_id=1,
        refdes="U1",
        part_id="heater",
        side="top",
        center=center,
        pads=[pad],
        dissipation_uw=10000,
        r_theta_jb_mk_per_w=10000,
        tj_max_mk=400000,
        power_temp_coeff_ppm_per_k=10000,
    )
    data.update(
        board_id="cold-replay",
        components=[device],
        contract=dict(
            expected_net_pins=[dict(net_id=1, component_id=1, logical_pin_group_id=1)],
            thermal={},
        ),
        stackup=dict(
            layers=[
                dict(layer_id=i, name=str(i), kind=k, thickness_nm=t, z_bottom_nm=z)
                for i, k, t, z in [
                    (1, "copper", 35000, 0),
                    (2, "dielectric", 1000000, 35000),
                    (3, "copper", 35000, 1035000),
                ]
            ]
        ),
        thermal_boundary=dict(
            top_convection_mode="fixed_h",
            top_h_mw_per_m2k=0,
            bottom_convection_mode="cold_plate",
            cold_plate_temp_mk=298150,
            radiation_enabled=False,
        ),
        outline=dict(
            outer_ring=[
                dict(x_nm=x * 10000000, y_nm=y * 10000000) for x, y in [(0, 0), (1, 0), (1, 1), (0, 1)]
            ]
        ),
    )
    return dumps_canonical_board_ir(loads_strict_board_ir(json.dumps(data))[0])


def test_cold_replay_coupled(tmp_path):
    raw = heater()
    config = SimulationRequestConfig(timeout_s=1200.0, parts_catalog_dir=str(tmp_path))
    write_catalog(tmp_path)
    (tmp_path / "board.json").write_bytes(raw)
    (tmp_path / "config.json").write_text(config.model_dump_json())
    results = []
    for i in range(3):
        with WarmWorkerPool(mode="subprocess") as pool:
            b, _, _ = pool.solve(raw, config, worker_pool.host_identity()[0])
        payload = dumps_canonical_facts_bundle(b)
        (tmp_path / f"facts-{i}.json").write_bytes(payload)
        assert b.overall_verdict == Verdict.VERIFIED, (
            b.infra_events,
            b.assumption_violations,
            b.candidate_violations,
        )
        assert b.build_facts.insulation.verdict == Verdict.SKIPPED
        assert b.accounting.contract_excluded_ids == ["build:insulation"]
        assert b.accounting.skip_reasons == {"build:insulation": SkipReason.NOT_APPLICABLE_SELV}
        assert b.accounting.held_ids == b.accounting.failed_ids == []
        assert "build:insulation" not in b.accounting.verified_ids
        assert b.physics_metrics.final_coupled_state.converged
        assert b.physics_metrics.final_coupled_state.iteration_idx > 1
        assert b.physics_metrics.device_thermals[0].t_junction_k > 298.15
        assert b.receipt.config_sha256 == config_sha256(config)
        results.append(payload)
    assert results[0] == results[1] == results[2]
    print(tmp_path, hashlib.sha256(results[0]).hexdigest())


def test_docker_mount_and_deadline(monkeypatch, tmp_path):
    write_catalog(tmp_path)
    calls = []

    def launch(cmd, **kwargs):
        calls.append(cmd)
        raise OSError("intercepted")

    monkeypatch.setattr(
        worker_pool.subprocess, "check_output", lambda *a, **kw: "sha256:" + "0" * 64 + " arm64"
    )
    monkeypatch.setattr(worker_pool.subprocess, "Popen", launch)
    monkeypatch.setattr(worker_pool.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0))
    with WarmWorkerPool(
        mode="docker", docker_host="unix:///fixture.sock", docker_image="blank-slate-pcb-sim:m2"
    ) as pool:
        with pytest.raises(ValueError):
            pool.ping(timeout_s=1201.0)
        config = SimulationRequestConfig(parts_catalog_dir=str(tmp_path), timeout_s=1200.0)
        with pytest.raises(worker_pool.WorkerFailure):
            pool.solve(board_input(), config, "fixture")
        (cmd,) = calls
        assert cmd[cmd.index("--memory") + 1] == cmd[cmd.index("--memory-swap") + 1] == "16g"
        assert f"type=bind,src={tmp_path.resolve()},dst=/parts_catalog,readonly" in cmd
        internal = "/work/pcb-data/parts_library"
        frame = pool._docker_solve(dict(config=dict(parts_catalog_dir=internal)))
        assert frame["config"]["parts_catalog_dir"] == internal and pool._mount is None


def test_cli_options_and_doctor(monkeypatch, tmp_path):
    path = tmp_path / "board.json"
    path.write_bytes(board_input())
    configs = []

    def solve(raw, **kw):
        configs.append(kw["config"])
        return run(json.loads(raw)), None

    monkeypatch.setattr(cli, "simulate_board_bytes", solve)
    assert (
        cli.main(
            [
                "simulate",
                str(path),
                "--timeout",
                "1200",
                "--domain-fidelity",
                "thermal=2d_only",
                "--domain-fidelity",
                "pi=2d_plus_3d_roi",
                "--max-electrothermal-iters",
                "25",
                "--parts-catalog",
                "parts",
            ]
        )
        == 0
    )
    assert configs == [
        SimulationRequestConfig(
            timeout_s=1200.0,
            parts_catalog_dir="parts",
            max_electrothermal_iters=25,
            domain_fidelity={"thermal": "2d_only", "pi": "2d_plus_3d_roi"},
        )
    ]
    assert cli.main(["simulate", str(path), "--timeout", "1201"]) == 2
    monkeypatch.setattr(cli, "_probe", lambda *a: True)
    assert cli.doctor(include_m2=True).keys() - cli.doctor().keys() == {
        "elmer",
        "openems",
        "nf2ff",
        "palace_solver",
        "h5py",
    }


def test_palace_percent_impedance_retained_and_converted_at_peak():
    def palace(facts, state, modes):
        mixed_fields(facts, state, modes)
        facts["pdn_ports"][0]["impedance_error_bounds"] = dict(
            e_numerical=3.0, e_model=4.0, e_dimensional=0.0, e_input=0.0, e_total=5.0, unit="%"
        )

    b = run(study(mixed=True), transform=palace, config=ROI)
    assert b.overall_verdict == Verdict.VERIFIED
    assert b.field_model.pdn_ports[0].impedance_error_bounds.unit == "%"
    port = b.physics_metrics.pdn_impedances[0]
    assert port.error_bounds.unit == "ohm"
    for row in [port, *b.physics_metrics.metrics, *b.metrics]:
        assert simulator.NUMERIC_ONLY not in row.notes
    assert b.field_model.pdn_ports[0].r_dc_ohm == 0.01
    assert port.error_bounds.e_total == pytest.approx(0.05 * port.z_peak_ohm)
    assert port.error_bounds.e_model == pytest.approx(0.04 * port.z_peak_ohm)
    by_key = {m.key: m for m in b.metrics}
    assert by_key["pi:p:z_peak_ohm"].error_bounds == by_key["pdn:p"].error_bounds == port.error_bounds


def test_colima_catalog_snapshot(monkeypatch, tmp_path):
    host = tmp_path / "catalog"
    write_catalog(host)
    (host / "ignored.json").write_text("unrelated")
    raw = tmp_path / "raw_models"
    raw.mkdir()
    (raw / "vendor").mkdir()
    for name in ("vendor/main.lib", "vendor/cap.s2p", "test.ibs", "data.bin", "book.pdf", "vendor/OEM.PdF"):
        (raw / name).write_text(name)
    (raw / "main.mod").write_text(".include child.inc")
    (raw / "child.inc").write_text("R1 1 0 1000")
    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "entries": [
                    {
                        "relpath": "raw_models/child.inc",
                        "sha256": hashlib.sha256((raw / "child.inc").read_bytes()).hexdigest(),
                    }
                ]
            }
        )
    )
    cache = tmp_path / "Library/Caches/colima"
    cache.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    snapshots = []

    def launch(cmd, **kwargs):
        mount = cmd[cmd.index("--mount") + 1]
        snapshot = Path(mount.split("src=")[1].split(",")[0])
        snapshots.append(snapshot)
        assert load_parts_catalog(snapshot) == load_parts_catalog(host)
        assert not (snapshot / "ignored.json").exists()
        staged = snapshot.parent / "manifest.json"
        assert staged.read_bytes() == manifest.read_bytes()
        assert staged.stat().st_mode & 0o777 == 0o644
        assert f"type=bind,src={staged},dst=/parts_data/manifest.json,readonly" in cmd
        assert f"type=bind,src={snapshot.parent / 'raw_models'},dst=/parts_data/raw_models,readonly" in cmd
        assert "PCB_DATA_DIR=/parts_data" in cmd
        staged_raw = snapshot.parent / "raw_models"
        for file in raw.rglob("*"):
            if file.is_file():
                target = staged_raw / file.relative_to(raw)
                if file.suffix.lower() == ".pdf":
                    assert not target.exists()
                else:
                    assert target.read_bytes() == file.read_bytes()
        assert json.loads((snapshot.parent / ".verified").read_bytes()) == {
            "digest": snapshot.parent.name,
            "file_count": 9,
        }
        assert config_sha256(SimulationRequestConfig(parts_catalog_dir=str(snapshot))) == config_sha256(cfg)
        assert mount.endswith(",readonly")
        raise OSError("intercepted")

    monkeypatch.setattr(
        worker_pool.subprocess, "check_output", lambda *a, **kw: "sha256:" + "0" * 64 + " arm64"
    )
    monkeypatch.setattr(worker_pool.subprocess, "Popen", launch)
    monkeypatch.setattr(worker_pool.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0))
    cfg = SimulationRequestConfig(parts_catalog_dir=str(host))

    def cold_start():
        with WarmWorkerPool(mode="docker", docker_host="unix:///test/.colima/test/docker.sock") as pool:
            with pytest.raises(worker_pool.WorkerFailure, match="intercepted"):
                pool.solve(board_input(), cfg, "fixture")

    cold_start()
    inode = (snapshots[0].parent / "raw_models/child.inc").stat().st_ino
    (raw / "book.pdf").write_text("offline only")
    monkeypatch.setattr(worker_pool.tempfile, "TemporaryDirectory", lambda **kw: pytest.fail("recopied"))
    cold_start()
    assert len(snapshots) == 2 and snapshots[0] == snapshots[1]
    assert (snapshots[1].parent / "raw_models/child.inc").stat().st_ino == inode


def test_rejected_fields_gate_all_metric_aliases():
    def reject(facts, state, modes):
        mixed_fields(facts, state, modes)
        facts["dc_rails"][0]["resistance_error_bounds"] = None
        facts["thermal_field"]["temp_error_bounds"] = None
        facts["si_lines"][0]["z0_error_bounds"] = None
        facts["pdn_ports"][0]["impedance_error_bounds"] = None
        facts["rf_ports"][0]["kurokawa_max_sv"] = 1.1

    def extra(*args, **kw):
        p = simulator.simulate_operating_point(*args, **kw)
        synthetic = [
            p.metrics[0].model_copy(update=dict(key=key, domain=key.split(":")[0]))
            for key in ["dc:V_OUT-:extra", "si:s:extra", "pi:p:extra", "rf:r:extra"]
        ]
        return p.model_copy(update={"metrics": [*p.metrics, *synthetic]})

    b = run(study(active=True, mixed=True), transform=reject, operate=extra, config=ROI)
    assert set(b.accounting.held_ids) == {"dc:V_OUT-", "thermal:t", "si:s", "pi:p", "rf:r"}
    assert {"V_OUT-:load", "thermal:J1:tj", "pdn:p"} <= {m.key for m in b.physics_metrics.metrics}
    assert "V_OUT+:load" in {m.key for m in b.metrics}
    assert all(m.key.startswith(("dc:V_OUT+:", "V_OUT+:")) for m in b.metrics)


@pytest.mark.parametrize("status", [Verdict.INCONCLUSIVE, Verdict.FAILED])
def test_reconciled_rail_verdict_reaches_field_and_node_metrics(status):
    def step(*args, **kw):
        p = simulator.simulate_operating_point(*args, **kw)
        cases = [
            c.model_copy(update={"verdict": status}) if c.case_id == "V_OUT-" else c
            for c in p.operating_points
        ]
        return p.model_copy(update={"operating_points": cases})

    b = run(study(), operate=step)
    measures = [m for m in b.metrics if m.key.startswith(("dc:V_OUT-:", "V_OUT-:"))]
    assert len(measures) == 7 and all(m.verdict == status for m in measures)
    assert b.overall_verdict == status


@pytest.mark.parametrize("fault", ["missing", "duplicate", "extra"])
def test_pdn_result_must_cover_exact_contract(fault):
    def step(*args, **kw):
        p = simulator.simulate_operating_point(*args, **kw)
        (port,) = p.pdn_impedances
        extra = port.model_copy(update={"port_id": "ghost", "observable_key": "pdn:ghost"})
        results = {"missing": [], "duplicate": [port, port], "extra": [port, extra]}
        return p.model_copy(update={"pdn_impedances": results[fault]})

    b = run(study(mixed=True), transform=mixed_fields, operate=step, config=ROI)
    assert b.overall_verdict == Verdict.FAILED
    assert b.infra_events[0].code == "IV-ACCOUNTING"
    assert b.accounting.skip_reasons == {
        "build:insulation": SkipReason.NOT_APPLICABLE_SELV,
        "pi:p": SkipReason.SCHEMA_INVALID,
    }
    assert not any(m.domain == "pi" for m in b.metrics)


def test_hot_copper_without_joule_export():
    data = study()
    data["contract"]["thermal"]["couple_dc_joule_heat"] = False
    calls = []

    def hot(facts, state, modes):
        calls.append(state)
        facts["thermal_field"].update(mean_board_temp_k=358.15, max_board_temp_k=358.15)

    b = run(data, transform=hot)
    assert b.overall_verdict == Verdict.VERIFIED
    assert len(calls) == 2 and calls[1].temperature_field_k == {"board:mean": 358.15}


@pytest.mark.parametrize("limit", [1, 12])
def test_first_power_shift_at_zero_junction_residual(limit):
    data = study(active=True)
    data["contract"]["dc_rails"] = []
    calls = []

    def hot(facts, state, modes):
        calls.append(state)
        facts["thermal_field"].update(
            ambient_temp_k=358.15,
            mean_board_temp_k=358.15,
            max_board_temp_k=358.15,
            pad_temperatures_k={"J1": 357.15},
        )

    b = run(data, transform=hot, config=SimulationRequestConfig(max_electrothermal_iters=limit))
    state = b.physics_metrics.final_coupled_state
    if limit == 1:
        assert state.residual_k == pytest.approx(0.0) and not state.converged
        assert b.overall_verdict == Verdict.INCONCLUSIVE
    else:
        assert b.overall_verdict == Verdict.VERIFIED
        assert len(calls) > 1 and calls[1].device_power_map_w["J1"] == pytest.approx(0.1036)


def test_rf_short_exception_keeps_build_connectivity():
    from field_extractor.rf_openems_3d import extract_rf_ports
    from schemas.canonical_board import NetShortPair
    from test_b4_em_3d import coupon

    rf_board, canonical = coupon(rf=True)
    canonical.topology.cross_net_shorts.append(NetShortPair(net_a_id=1, net_b_id=2))

    def short(facts, state, modes):
        extract_rf_ports(rf_board, canonical)

    b = run(study(mixed=True), transform=short, config=ROI)
    assert b.candidate_violations[0]["code"] == "CV-SHORT"
    assert "build:connectivity" in b.accounting.verified_ids
    assert SkipReason.SKIPPED_BY_CONNECTIVITY_FAILURE not in b.accounting.skip_reasons.values()


@pytest.mark.parametrize("code", ["IV-TIMEOUT", "IV-CONTAINER", "IV-REPLAY-DRIFT", "IV-OUTAGE"])
def test_infra_fault_holds_only_pending_observables(code):
    def timeout(facts, state, modes):
        raise InfraViolation(code, "solver stopped")

    b = run(study(mixed=True), transform=timeout, severed=("V_OUT-",))
    (event,) = b.infra_events
    assert event.code == code and event.stage == "multiphysics"
    assert b.accounting.failed_ids == ["build:connectivity"]
    assert b.accounting.skip_reasons == {
        "build:insulation": SkipReason.NOT_APPLICABLE_SELV,
        "dc:V_OUT-": SkipReason.SKIPPED_BY_CONNECTIVITY_FAILURE,
        **dict.fromkeys(["dc:V_OUT+", "thermal:t", "si:s", "pi:p", "rf:r"], SkipReason.INFRA_OUTAGE),
    }


def test_large_malformed_input_rejected_without_child(monkeypatch):
    raw = b" " * 1_240_000 + b'{"board_id":1.5}'
    frame = dict(
        op="solve",
        raw=base64.b64encode(raw).decode(),
        container_digest="local",
        config=worker_pool.execution_config(SimulationRequestConfig()),
        timeout_s=3.0,
        git_commit_sha="fixture",
    )
    monkeypatch.setattr(worker_entry, "_disposable", lambda *args: pytest.fail("unexpected solve"))
    b = worker_entry._dispatch(frame, None)["bundle"]
    assert b["candidate_violations"][0]["code"] == "CV-SCHEMA"
    assert b["receipt"]["board_ir_sha256"] == hashlib.sha256(raw).hexdigest()
    assert "CV-SCHEMA" in worker_entry._try_fast_reject({"raw": "A" * 2_500_001})["error"]


@pytest.fixture(scope="module")
def pdn_worker_bundle():
    def fields(facts, state, modes):
        mixed_fields(facts, state, modes)
        facts["pdn_ports"][0].update(
            decap_mounting_inductance_h={2: 2.2e-10},
            decap_spreading_resistance_ohm={2: 1.3e-3},
            decap_spreading_inductance_h={2: 1.8e-10},
            port_decap_ids=[2],
            plane_r_matrix_ohm=[[1.3e-3]],
            plane_l_matrix_h=[[1.8e-10]],
        )

    data = study(mixed=True)
    return json.dumps(data).encode(), run(data, transform=fields, config=ROI)


def solve_pdn_jsonl(monkeypatch, raw, bundle):
    # Substitute only the worker executable. Keep the real JSONL pipes and receipt checks.
    original = subprocess.Popen
    frame = json.dumps(dict(bundle=bundle, service_ns=0, stage_wall_ms={"seal": 1.0}))

    def launch(cmd, **kwargs):
        if "supervisor.worker_entry" in cmd:
            cmd = [cmd[0], "-c", "import sys; input(); print(sys.argv[1])", frame]
        return original(cmd, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", launch)
    with WarmWorkerPool(mode="subprocess") as pool:
        return pool.solve(raw, ROI, "fixture")[0]


def test_pdn_jsonl_round_trip(monkeypatch, pdn_worker_bundle):
    raw, expected = pdn_worker_bundle
    result = solve_pdn_jsonl(monkeypatch, raw, expected.model_dump(mode="json"))
    assert result == expected
    assert not result.infra_events
    (port,) = result.field_model.pdn_ports
    for table in (
        port.decap_mounting_inductance_h,
        port.decap_spreading_resistance_ohm,
        port.decap_spreading_inductance_h,
    ):
        (key,) = table
        assert type(key) is int and key == 2


@pytest.mark.parametrize(
    "change, error",
    [
        ({"decap_mounting_inductance_h": {"not_an_int": 1.0}}, "int_parsing"),
        ({"decap_mounting_inductance_h": {2: "1.0"}}, "float_type"),
        ({"supply_net_id": "123"}, "int_type"),
        ({"supply_net_id": 1.5}, "int_type"),
        ({"supply_net_id": True}, "int_type"),
        ({"unknown": 1}, "extra_forbidden"),
    ],
)
def test_pdn_jsonl_strict_validation(monkeypatch, pdn_worker_bundle, change, error):
    raw, expected = pdn_worker_bundle
    bundle = expected.model_dump(mode="json")
    bundle["field_model"]["pdn_ports"][0].update(change)
    with pytest.raises(worker_pool.WorkerFailure) as failure:
        solve_pdn_jsonl(monkeypatch, raw, bundle)
    cause = failure.value.__cause__
    assert isinstance(cause, ValidationError)
    assert [e["type"] for e in cause.errors()] == [error]


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf")])
def test_pdn_jsonl_nonfinite_value(monkeypatch, pdn_worker_bundle, value):
    raw, expected = pdn_worker_bundle
    bundle = expected.model_dump(mode="json")
    bundle["field_model"]["pdn_ports"][0]["decap_mounting_inductance_h"] = {2: value}
    with pytest.raises(worker_pool.WorkerFailure) as failure:
        solve_pdn_jsonl(monkeypatch, raw, bundle)
    assert isinstance(failure.value.__cause__, ValueError)
    assert "Out of range float" in str(failure.value.__cause__)


def test_large_board_fast_decode_and_jsonl(monkeypatch, tmp_path):
    import geometry_compiler.compiler as compiler

    assert worker_entry._FAST_REJECT_B64_LIMIT == 4 * ((MAX_BOARD_IR_BYTES + 2) // 3)
    # Increase the canonical payload without changing the physical model or solver cost.
    data = json.loads(heater())
    data["preflight_audit"] = [
        dict(category="human_texture_preserved", code="SIZE_FIXTURE", detail="x" * (24 * 1024**2))
    ]
    raw = dumps_canonical_board_ir(loads_strict_board_ir(json.dumps(data))[0])
    config = SimulationRequestConfig(require_canonical_bytes=True, timeout_s=30.0)
    calls = []
    original = compiler.decode_board_ir

    def decode_large(data, **options):
        board = original(data, **options)
        calls.append((board.board_id, len(data)))
        return board

    monkeypatch.setattr(compiler, "decode_board_ir", decode_large)
    frame = dict(
        workspace=str(tmp_path),
        raw=base64.b64encode(raw).decode(),
        config=worker_pool.execution_config(config),
    )
    assert worker_entry._try_fast_reject(frame) is None
    assert calls == []
    # Exercise the actual persistent pipe, including the handoff to the disposable child.
    with WarmWorkerPool(mode="subprocess") as pool:
        result, _, _ = pool.solve(raw, config, "test")
    assert result.receipt.board_ir_sha256 == hashlib.sha256(raw).hexdigest()
    assert result.build_facts.insulation.skip_reason == SkipReason.NOT_APPLICABLE_SELV
    assert result.overall_verdict == Verdict.VERIFIED


def test_base64_limit_checks_padding_before_decoding(monkeypatch):
    # 4, 5 and 6 bytes all occupy eight base64 characters.
    monkeypatch.setattr(worker_entry, "MAX_BOARD_IR_BYTES", 4)
    monkeypatch.setattr(worker_entry, "_FAST_REJECT_B64_LIMIT", 8)
    for size in (5, 6, 7):
        frame = {"raw": base64.b64encode(bytes(size)).decode()}
        assert "CV-SCHEMA" in worker_entry._try_fast_reject(frame)["error"]


@pytest.mark.parametrize("fault", ["missing", "corrupt", "tampered"])
def test_catalog_error_namespace_parity(fault, tmp_path, monkeypatch):
    root = tmp_path / "parts"
    if fault != "missing":
        write_catalog(root)
        if fault == "corrupt":
            (root / "catalog_manifest.json").write_text("{")
        else:
            part = root / "part.json"
            part.write_bytes(part.read_bytes() + b" ")
    cfg = SimulationRequestConfig(parts_catalog_dir=str(root))
    raw = heater()

    def no_docker(pool, deadline):
        if pool.mode == "docker":
            raise RuntimeError("invalid host catalog reached Docker launch")
        return original(pool, deadline)

    original = WarmWorkerPool._start
    monkeypatch.setattr(WarmWorkerPool, "_start", no_docker)
    results = []
    for mode, host in [
        ("inprocess", None),
        ("subprocess", None),
        ("docker", "unix:///fixture.sock"),
        ("docker", "unix:///test/.colima/test/docker.sock"),
    ]:
        b, _ = runner.simulate_board_bytes(raw, execution_mode=mode, config=cfg, docker_host=host)
        assert b.overall_verdict == Verdict.FAILED and seal_facts_bundle(b)[0] == b
        results.append((b.assumption_violations, b.infra_events, b.accounting))
    assert all(r == results[0] for r in results)
    assumptions, events, ledger = results[0]
    if fault == "tampered":
        assert not assumptions and [(e.code, e.stage) for e in events] == [("IV-REPLAY-DRIFT", "catalog")]
        assert set(ledger.skip_reasons.values()) == {SkipReason.INFRA_OUTAGE}
    else:
        assert not events and [v["code"] for v in assumptions] == ["H-02"]


def test_docker_internal_path_normalization_and_escape(monkeypatch):
    with WarmWorkerPool(mode="docker") as pool:

        def wire(path):
            return pool._docker_solve(dict(config=dict(parts_catalog_dir=path)))["config"][
                "parts_catalog_dir"
            ]

        assert wire("/work") == "/work"
        assert wire("/work/sub/../models/") == "/work/models"
        assert config_sha256(
            SimulationRequestConfig(parts_catalog_dir="/work/sub/../models/")
        ) == config_sha256(SimulationRequestConfig(parts_catalog_dir="/work/models"))
        with pytest.raises(AssumptionViolation, match="H-02"):
            wire("/work/../tmp/foo")
        monkeypatch.setattr(runner, "shared_pool", lambda *a: pool)
        monkeypatch.setattr(pool, "_start", lambda *a: pytest.fail("escaped path reached Docker"))
        b, _ = runner.simulate_board_bytes(
            heater(),
            execution_mode="docker",
            config=SimulationRequestConfig(parts_catalog_dir="/work/../tmp/foo"),
        )
        assert b.assumption_violations[0]["code"] == "H-02" and not b.infra_events


@pytest.mark.parametrize("replacement", ["new_manifest", "new_inode", "in_place", "data_manifest"])
def test_docker_atomic_catalog_replacement(tmp_path, monkeypatch, replacement):
    root = tmp_path / "current"
    write_catalog(root)
    manifest = tmp_path / "manifest.json"
    manifest.write_bytes(b"{}")
    cfg = SimulationRequestConfig(parts_catalog_dir=str(root))
    previous = config_sha256(cfg)
    if replacement == "new_inode":
        write_catalog(tmp_path / "next")
    else:
        write_catalog(tmp_path / "next", [("new", "MPN")])
    request = dict(config=dict(parts_catalog_dir=str(root)))
    retired = []
    with WarmWorkerPool(mode="docker", docker_host="unix:///linux.sock") as pool:

        def stop(*, responded=False):
            retired.append(pool._proc)
            pool._proc = None
            return True, 0

        monkeypatch.setattr(pool, "_stop", stop)
        pool._docker_solve(request)
        slot = pool._proc = object()
        pool._docker_solve(request)
        assert not retired
        if replacement == "data_manifest":
            assert pool._mount.manifest_sha256 == hashlib.sha256(b"{}").hexdigest()
            manifest.write_bytes(b'{"entries":[]}')
            assert config_sha256(cfg) != previous
        elif replacement == "in_place":
            write_catalog(root, [("new", "MPN")])
        else:
            root.rename(tmp_path / "previous")
            (tmp_path / "next").rename(root)
        frame = pool._docker_solve(request)
        assert retired == [slot] and pool._proc is None
        assert frame["config"]["parts_catalog_dir"] == "/parts_catalog"


def test_spatial_copper_feedback_tracks_moving_hotspot_and_superposition():
    calls = []

    def spatial(facts, state, modes):
        calls.append(state)
        # Constant mean and peak. Only the cell temperatures change.
        temps = [305.0, 295.0] if state is None else [295.0, 305.0]
        facts["thermal_field"]["spatial_temp_map_k"] = [
            dict(layer_id=1, x_nm=i, y_nm=10, temp_k=t) for i, t in enumerate(temps)
        ]
        facts["multi_rail_superposed_heat_map"] = [
            dict(layer_id=1, x_nm=10, y_nm=10, power_w=0.025 * len(calls))
        ]

    b = run(study(), transform=spatial)
    assert b.overall_verdict == Verdict.VERIFIED
    assert len(calls) == 3
    for i, state in enumerate(calls[1:], 1):
        assert [c.temp_k for c in state.spatial_temp_map_k] == ([305, 295] if i == 1 else [295, 305])
        assert state.temperature_field_k["layer:1"] == 300.0
        assert state.spatial_joule_heat_map[0].power_w == pytest.approx(0.025 * i)
    assert (
        b.physics_metrics.final_coupled_state.spatial_temp_map_k
        == b.field_model.thermal_field.spatial_temp_map_k
    )


@pytest.mark.parametrize("explicit", [False, True])
def test_stackup_ambient_fallback_and_boundary_precedence(explicit):
    data = study()
    data["stackup"]["ambient_temp_mk"] = 325000
    if explicit:
        data["thermal_boundary"] = {"ambient_temp_mk": 315000}
    ambient = 315.0 if explicit else 325.0
    calls = []

    def steady(facts, state, modes):
        calls.append(state)
        facts["thermal_field"].update(
            ambient_temp_k=ambient, mean_board_temp_k=ambient, max_board_temp_k=ambient
        )

    def observe(board, *args, **kwargs):
        assert board.thermal_boundary.ambient_temp_mk == ambient * 1000
        return simulator.simulate_operating_point(board, *args, **kwargs)

    b = run(data, transform=steady, operate=observe)
    assert b.overall_verdict == Verdict.VERIFIED and len(calls) == 2
    assert calls[1].temperature_field_k == {"board:mean": ambient}

    def missing(facts, state, modes):
        facts["thermal_field"] = None

    assert run(data, transform=missing).field_model.thermal_field.ambient_temp_k == ambient


@pytest.mark.parametrize(("cell_k", "iterations"), [(315.0, 1), (314.0, 2)])
def test_initial_copper_delta_uses_stackup_reference(cell_k, iterations):
    data = study()
    data["stackup"]["copper_rho_ref_temp_mk"] = 315000
    calls = []

    def steady(facts, state, modes):
        calls.append(state)
        facts["thermal_field"].update(
            mean_board_temp_k=315.0,
            max_board_temp_k=315.0,
            spatial_temp_map_k=[dict(layer_id=1, x_nm=0, y_nm=0, temp_k=cell_k)],
        )

    assert run(data, transform=steady).overall_verdict == Verdict.VERIFIED
    assert len(calls) == iterations


@pytest.mark.parametrize("resistance", [None, 0.0])
def test_no_pdn_parameter_bounds_without_positive_resistance(resistance):
    from supervisor.multiphysics import pdn_parameter_bounds

    port = SimpleNamespace(
        impedance_error_bounds=SimpleNamespace(unit="ohm"),
        l_loop_h=1e-8,
        c_diff_f=1e-8,
        r_dc_ohm=resistance,
    )
    contract = SimpleNamespace(freq_start_hz=1e5, freq_stop_hz=1e8)
    assert pdn_parameter_bounds(port, contract, "H", port.l_loop_h) is None


@pytest.mark.parametrize("peak", [0.0, -1.0, float("nan"), float("inf")])
def test_no_pdn_parameter_bounds_for_invalid_bare_peak(monkeypatch, peak):
    from supervisor.multiphysics import pdn_parameter_bounds

    monkeypatch.setattr("field_extractor.extractor.bare_pdn_peak_ohm", lambda *args: peak)
    port = SimpleNamespace(
        impedance_error_bounds=SimpleNamespace(unit="ohm"),
        l_loop_h=1e-8,
        c_diff_f=1e-8,
        r_dc_ohm=0.01,
    )
    assert pdn_parameter_bounds(port, object(), "F", port.c_diff_f) is None


@pytest.mark.parametrize(("source_unit", "resistance"), [("%", 0.0), ("%", 0.01), ("ohm", 0.01)])
def test_static_pdn_error_scales_to_parameter_units(source_unit, resistance):
    def fields(facts, state, modes):
        mixed_fields(facts, state, modes)
        facts["pdn_ports"][0]["r_dc_ohm"] = resistance
        ref = 100.0
        if source_unit == "ohm":
            # Known bare parallel peak at w^2 LC = sqrt(1+2q) - q, in band.
            q = resistance**2 * 1e-10 / 1e-9
            w = (((1 + 2 * q) ** 0.5 - q) / 1e-19) ** 0.5
            ref = abs(1 / (1 / (resistance + 1j * w * 1e-9) + 1j * w * 1e-10))
        facts["pdn_ports"][0]["impedance_error_bounds"] = dict(
            e_numerical=0.03 * ref,
            e_model=0.04 * ref,
            e_dimensional=0.0,
            e_input=0.0,
            e_total=0.05 * ref,
            unit=source_unit,
        )

    data = study(mixed=True)
    if resistance == 0.0:
        # Keep the unloaded, lossless pole outside this finite-response study.
        data["contract"]["pdn_ports"][0]["freq_stop_hz"] = 100_000_000
    b = run(data, transform=fields, config=ROI)
    metrics = {m.key: m for m in b.metrics}
    for key, unit in (("pi:p:l_loop_h", "H"), ("pi:p:c_diff_f", "F")):
        m = metrics[key]
        assert m.error_bounds.unit == m.unit == unit
        assert m.error_bounds.e_total / m.value == pytest.approx(0.05)
        assert m.error_bounds.e_model / m.value == pytest.approx(0.04)


def test_spice_heat_reaches_b4_at_zero_initial_temperature_residual(tmp_path):
    import shutil
    from test_b5_operating_sim import device, spice

    if not shutil.which("ngspice"):
        pytest.skip("ngspice host binary unavailable")
    data = study(active=True)
    # Isolate the power shift from the first copper resistivity update.
    data["stackup"]["copper_rho_ref_temp_mk"] = 298150
    data["components"][0].update(
        part_id="U1",
        dissipation_uw=0,
        power_temp_coeff_ppm_per_k=0,
        pads=[p.model_dump() for p in device().pads],
    )
    path = tmp_path / "part.lib"
    path.write_text(".subckt divider hi lo\nR1 hi lo 100\n.ends divider\n")
    parts = spice(path, numbers=("2", "1"))
    watts = 4.999**2 / 100
    calls = []

    def fields(facts, state, modes):
        calls.append(state)
        facts["thermal_field"].update(
            mean_board_temp_k=298.15,
            max_board_temp_k=298.15,
            pad_temperatures_k={"J1": 298.15 - watts * 10},
        )

    def operate(*args, **kwargs):
        kwargs["parts"] = parts
        return simulator.simulate_operating_point(*args, **kwargs)

    b = run(data, transform=fields, operate=operate)
    assert b.overall_verdict == Verdict.VERIFIED
    assert len(calls) == 2
    assert calls[1].device_power_map_w == pytest.approx({"J1": watts})


def test_full_3d_request_preserves_2d_dc_and_si():
    def full(facts, state, modes):
        mixed_fields(facts, state, {"pi": "full_3d", "rf": "full_3d"})
        facts["thermal_field"].update(fidelity_mode="full_3d", executed_fidelity_mode="full_3d")

    b = run(study(mixed=True), transform=full, config=SimulationRequestConfig(fidelity_mode="full_3d"))
    assert b.overall_verdict == Verdict.VERIFIED
    assert b.receipt.fidelity_mode == b.receipt.requested_fidelity_mode == "full_3d"
    assert {m.domain for m in b.metrics} == {"dc", "si", "pi", "rf", "thermal"}
    for metric in b.metrics:
        assert metric.executed_fidelity_mode == ("2d_only" if metric.domain in {"dc", "si"} else "full_3d")


@pytest.mark.parametrize("domain", ["si", "pi", "rf", "thermal", "requested"])
def test_wrong_execution_or_requested_mode_is_accounting_failure(domain):
    def tamper(facts, state, modes):
        mixed_fields(facts, state, modes)
        if domain == "requested":
            facts["requested_fidelity_mode"] = "full_3d"
        else:
            row = {
                "si": facts["si_lines"][0],
                "pi": facts["pdn_ports"][0],
                "rf": facts["rf_ports"][0],
                "thermal": facts["thermal_field"],
            }[domain]
            row["executed_fidelity_mode"] = "2d_only" if domain in ("pi", "rf") else "full_3d"

    b = run(study(mixed=True), transform=tamper, config=ROI)
    assert b.overall_verdict == Verdict.FAILED and b.infra_events[0].code == "IV-ACCOUNTING"
    assert all(m.domain != domain for m in b.metrics)


@pytest.mark.parametrize("cropped", [True, False])
def test_thermal_roi_fallback_requires_full_outline(cropped):
    def fallback(facts, state, modes):
        facts["thermal_field"].update(fidelity_mode=modes["thermal"], executed_fidelity_mode="full_3d")
        if cropped:
            facts["thermal_field"]["crop_box"] = dict(
                min_x_nm=1, max_x_nm=10, min_y_nm=1, max_y_nm=10, halo_nm=0, trigger_reason="fixture"
            )

    cfg = SimulationRequestConfig(domain_fidelity={"thermal": "2d_plus_3d_roi"})
    b = run(study(), transform=fallback, config=cfg)
    if cropped:
        assert b.overall_verdict == Verdict.FAILED and b.infra_events[0].code == "IV-ACCOUNTING"
    else:
        assert b.overall_verdict == Verdict.VERIFIED
        assert {m.executed_fidelity_mode for m in b.metrics if m.domain == "thermal"} == {"full_3d"}


@pytest.mark.parametrize("mode", ["inprocess", "subprocess"])
def test_real_pipeline_stage_wall_times(mode):
    bundle, tel = runner.simulate_board_bytes(heater(), execution_mode=mode)
    assert bundle.overall_verdict == Verdict.VERIFIED
    assert set(tel.stage_wall_ms) == {"decode", "catalog", "compile", "buildability", "multiphysics", "seal"}
    assert min(tel.stage_wall_ms.values()) > 0
    assert sum(tel.stage_wall_ms.values()) <= tel.total_wall_ms
    assert tel.facts_bundle_sha256 == bundle.sealed_token.bundle_sha256
    assert not bundle.receipt.network_disabled and bundle.receipt.orphan_processes_detected == 0


@pytest.mark.parametrize("command", ["buildability", "render"])
def test_isolated_diagnostic_success_on_heater(command, tmp_path, capsys):
    path = tmp_path / "board.json"
    path.write_bytes(heater())
    options = ["--out-dir", str(tmp_path)] if command == "render" else []
    assert cli.main([command, str(path), "--require-canonical", *options]) == 0
    result = capsys.readouterr()
    output = json.loads(result.out)
    assert "WARNING" not in result.err
    if command == "render":
        assert output and all((tmp_path / name).is_file() for name in output)
    else:
        assert output["board_id"] == "cold-replay" and output["overall_verdict"] == "VERIFIED"


def test_colima_rejects_manifest_drift_before_launch(monkeypatch, tmp_path):
    host = tmp_path / "catalog"
    write_catalog(host)
    manifest = tmp_path / "manifest.json"
    manifest.write_text("{}")
    cache = tmp_path / "Library/Caches/colima"
    cache.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(worker_pool.subprocess, "check_output", lambda *a, **kw: "digest arm64")
    monkeypatch.setattr(worker_pool.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0))
    read_catalog = worker_pool.read_catalog

    def mutate(root, snapshot=None):
        if snapshot is not None:
            manifest.write_text('{"changed":true}')
        return read_catalog(root, snapshot)

    monkeypatch.setattr(worker_pool, "read_catalog", mutate)
    with WarmWorkerPool(mode="docker", docker_host="unix:///test/.colima/test/docker.sock") as pool:
        with pytest.raises(InfraViolation, match="IV-REPLAY-DRIFT"):
            pool.solve(board_input(), SimulationRequestConfig(parts_catalog_dir=str(host)), "fixture")
    assert not list((cache / "pcb-sim-snapshots").iterdir())


def test_manifest_symlink_is_not_mounted(tmp_path):
    host = tmp_path / "catalog"
    write_catalog(host)
    (tmp_path / "manifest.json").symlink_to(host / "catalog_manifest.json")
    with WarmWorkerPool(mode="docker") as pool:
        with pytest.raises(AssumptionViolation, match="regular file"):
            pool._docker_solve(dict(config=dict(parts_catalog_dir=str(host))))


@pytest.fixture
def colima_inputs(tmp_path):
    catalog = tmp_path / "catalog"
    write_catalog(catalog)
    cache = tmp_path / "cache"
    cache.mkdir()
    (tmp_path / "manifest.json").write_bytes(b"{}")
    raw = tmp_path / "raw_models"
    raw.mkdir()
    for name in ["main.lib", "cap.s2p", "device.ibs", "child.inc"]:
        (raw / name).write_bytes(b"model")
    return cache, catalog


def snapshot_for(cache, mount):
    return worker_pool._colima_snapshot(cache, mount, time.monotonic() + 10)


@pytest.mark.parametrize(
    "relative",
    [
        "raw_models/main.lib",
        "raw_models/cap.s2p",
        "raw_models/device.ibs",
        "raw_models/child.inc",
        "manifest.json",
        "catalog",
    ],
)
def test_colima_content_change_recycles_slot(colima_inputs, monkeypatch, relative):
    cache, host = colima_inputs
    cfg = SimulationRequestConfig(parts_catalog_dir=str(host))
    request = dict(config=dict(parts_catalog_dir=str(host)))
    retired = []

    with WarmWorkerPool(mode="docker") as pool:

        def stop(*, responded=False):
            retired.append(pool._proc)
            pool._proc = None
            return True, 0

        monkeypatch.setattr(pool, "_stop", stop)
        pool._docker_solve(request)
        old_mount = pool._mount
        with snapshot_for(cache, old_mount) as old_path:
            original = config_sha256(cfg)
            slot = pool._proc = object()
            pool._docker_solve(request)
            assert not retired
            if relative == "catalog":
                write_catalog(host, [("other", "new")])
            else:
                file = host.parent / relative
                info = file.stat()
                file.write_bytes(b"x" * info.st_size)
                os.utime(file, ns=(info.st_atime_ns, info.st_mtime_ns))
            pool._docker_solve(request)
            assert retired == [slot] and pool._proc is None
            assert config_sha256(cfg) != original
            with snapshot_for(cache, pool._mount) as new_path:
                assert new_path != old_path and old_path.exists()
                assert config_sha256(
                    SimulationRequestConfig(parts_catalog_dir=str(new_path / "catalog"))
                ) == config_sha256(cfg)
            with pytest.raises(InfraViolation, match="IV-REPLAY-DRIFT"):
                with snapshot_for(cache, old_mount):
                    pytest.fail("reused stale source")


@pytest.mark.parametrize(
    "fault", ["missing", "marker", "raw", "manifest", "bundle", "extra", "link", "hardlink", "root"]
)
def test_colima_cache_tamper_fails_closed(colima_inputs, fault):
    cache, catalog = colima_inputs
    mount = worker_pool._catalog_mount(catalog)
    with snapshot_for(cache, mount) as path:
        marker = path / ".verified"
        model = path / "raw_models/main.lib"
        if fault == "missing":
            marker.unlink()
        elif fault == "marker":
            marker.write_text("{}")
        elif fault == "raw":
            info = model.stat()
            model.write_bytes(b"wrong")
            os.utime(model, ns=(info.st_atime_ns, info.st_mtime_ns))
        elif fault == "manifest":
            (path / "manifest.json").write_bytes(b"[]")
        elif fault == "bundle":
            (path / "catalog/part.json").write_bytes(b"{}")
        elif fault == "extra":
            (path / "raw_models/surprise.pdf").touch()
        elif fault in ("link", "hardlink"):
            model.unlink()
            source = catalog.parent / "raw_models/main.lib"
            if fault == "link":
                model.symlink_to(source)
            else:
                model.hardlink_to(source)
        else:
            path.rename(cache / "elsewhere")
            path.symlink_to(cache / "elsewhere")
    with pytest.raises(InfraViolation, match="IV-REPLAY-DRIFT"):
        with snapshot_for(cache, mount):
            pytest.fail("mounted an invalid snapshot")


@pytest.mark.parametrize("fault", ["file", "pdf", "directory", "root", "fifo", "cache", "traversal"])
def test_colima_rejects_unsafe_sources(colima_inputs, fault):
    cache, catalog = colima_inputs
    raw = catalog.parent / "raw_models"
    if fault == "root":
        raw.rename(catalog.parent / "outside")
        raw.symlink_to(catalog.parent / "outside")
    elif fault == "directory":
        (raw / "vendor").symlink_to(catalog)
    elif fault == "fifo":
        os.mkfifo(raw / "pipe.pdf")
    elif fault == "cache":
        (cache / "pcb-sim-snapshots").symlink_to(catalog)
    elif fault == "traversal":
        manifest = write_catalog(catalog)
        manifest["entries"][0]["bundle_relpath"] = "../raw_models/main.lib"
        (catalog / "catalog_manifest.json").write_text(json.dumps(manifest))
    else:
        (raw / ("book.PDF" if fault == "pdf" else "extra.lib")).symlink_to(catalog / "part.json")
    with pytest.raises(AssumptionViolation, match="H-02"):
        with snapshot_for(cache, worker_pool._catalog_mount(catalog)):
            pytest.fail("mounted an unsafe source")


def test_colima_concurrent_publish_and_prune(colima_inputs, monkeypatch):
    cache, catalog = colima_inputs
    mount = worker_pool._catalog_mount(catalog)
    published = []
    replace = os.replace

    def publish(src, dest):
        assert src.parent == dest.parent and src.name.startswith(dest.name + ".tmp.")
        assert (src / ".verified").is_file()
        published.append(dest)
        replace(src, dest)

    def acquire(_):
        with snapshot_for(cache, mount) as path:
            return path

    monkeypatch.setattr(worker_pool.os, "replace", publish)
    with ThreadPoolExecutor(max_workers=3) as workers:
        paths = list(workers.map(acquire, range(3)))
    assert paths == [paths[0]] * 3 and published == [paths[0]]
    with snapshot_for(cache, mount) as held:
        for i in range(5):
            (catalog.parent / "manifest.json").write_text(str(i))
            newest = worker_pool._catalog_mount(catalog)
            with snapshot_for(cache, newest):
                assert (held / ".verified").is_file()
    with snapshot_for(cache, newest) as latest:
        assert not held.exists()
        assert len(list(latest.parent.iterdir())) == 4


@pytest.mark.parametrize("target", ["catalog/part.json", "raw_models/main.lib", "manifest.json"])
def test_colima_verifies_written_bytes_before_publish(colima_inputs, monkeypatch, target):
    cache, catalog = colima_inputs
    mount = worker_pool._catalog_mount(catalog)
    stage = worker_pool._catalog_mount

    def corrupt_copy(root, snapshot=None):
        result = stage(root, snapshot)
        if snapshot:
            (snapshot / target).write_bytes(b"corrupt")
        return result

    monkeypatch.setattr(worker_pool, "_catalog_mount", corrupt_copy)
    with pytest.raises(InfraViolation, match="IV-REPLAY-DRIFT"):
        with snapshot_for(cache, mount):
            pytest.fail("mounted corrupt copy")
    assert not list((cache / "pcb-sim-snapshots").iterdir())


def test_colima_catalog_only_no_data(tmp_path):
    cache, catalog = tmp_path / "cache", tmp_path / "catalog"
    cache.mkdir()
    write_catalog(catalog)
    mount = worker_pool._catalog_mount(catalog)
    for _ in range(2):
        with snapshot_for(cache, mount) as path:
            assert {p.name for p in path.iterdir()} == {"catalog", ".verified"}
            assert json.loads((path / ".verified").read_text())["file_count"] == 2


@pytest.mark.parametrize("iteration", [1, 2])
def test_b5_fault_keeps_latest_qualified_fields(iteration):
    error = AssumptionViolation("H-11", "Missing junction rating")

    def extract(facts, state, modes):
        mixed_fields(facts, state, modes)
        facts["thermal_field"]["max_board_temp_k"] = 306.0 if state else 305.0

    def step(*args, **kwargs):
        if iteration == 1 or kwargs["prior_state"]:
            raise error
        return simulator.simulate_operating_point(*args, **kwargs)

    b = run(study(mixed=True), transform=extract, operate=step, config=ROI)
    assert b.overall_verdict == Verdict.FAILED and not b.infra_events
    assert b.assumption_violations == [error.to_dict()]
    assert b.field_model.thermal_field.max_board_temp_k == 304.0 + iteration
    assert b.physics_metrics is None
    assert SkipReason.SCHEMA_INVALID not in b.accounting.skip_reasons.values()
    assert {"si:s", "rf:r"} <= set(b.accounting.verified_ids)
    assert set(b.accounting.held_ids) == {"dc:V_OUT+", "dc:V_OUT-", "pi:p", "thermal:t"}
    for m in b.metrics:
        assert m.verdict == (Verdict.VERIFIED if m.domain in ("si", "rf") else Verdict.INCONCLUSIVE)


def test_b5_fault_still_checks_field_accounting():
    def extract(facts, state, modes):
        mixed_fields(facts, state, modes)
        facts["si_lines"][0]["z0_error_bounds"] = None

    def step(*args, **kwargs):
        raise AssumptionViolation("H-11", "Missing junction rating")

    b = run(study(mixed=True), transform=extract, operate=step, config=ROI)
    assert [e.code for e in b.infra_events] == ["IV-ACCOUNTING"]
    assert b.accounting.skip_reasons["si:s"] == SkipReason.SCHEMA_INVALID
    assert "rf:r" in b.accounting.verified_ids


@pytest.mark.parametrize("coupled", [True, False])
def test_thermal_cap_holds_only_coupled_dc(coupled):
    def cap(facts, state, modes):
        facts["thermal_field"].update(verdict="SKIPPED", skip_reason="COMPLEXITY_CAP_EXCEEDED")

    data = study()
    data["contract"]["thermal"]["couple_dc_joule_heat"] = coupled
    b = run(data, transform=cap)
    assert b.accounting.skip_reasons["thermal:t"] == SkipReason.COMPLEXITY_CAP_EXCEEDED
    assert {"dc:V_OUT+", "dc:V_OUT-"} <= set(
        b.accounting.held_ids if coupled else b.accounting.verified_ids
    )


@pytest.mark.parametrize("rated", [False, True])
def test_unrated_heat_holds_study_but_preserves_converged_devices(rated):
    def step(*args, **kwargs):
        p = simulator.simulate_operating_point(*args, **kwargs)
        pad = PhysicsMetric(
            key="thermal:L1:pad_temp", domain="thermal", value=303.0, unit="K",
            verdict="VERIFIED", method="pad", error_bounds=bounds("K"),
        )
        missing = PhysicsMetric(
            key="thermal:R9:tj", domain="thermal", unit="K", method="junction",
            verdict="INCONCLUSIVE", skip_reason=SkipReason.MISSING_THERMAL_EVIDENCE,
        )
        return p.model_copy(update=dict(unverified_thermal_refdes=["R9"], metrics=[*p.metrics, pad, missing]))

    data = study(active=rated)
    data["contract"]["thermal"]["study_id"] = "board_thermal"
    b = run(data, operate=step)
    assert b.physics_metrics.final_coupled_state.converged
    assert len(b.physics_metrics.device_thermals) == int(rated)
    assert b.overall_verdict == Verdict.INCONCLUSIVE
    assert b.accounting.held_ids == ["thermal:board_thermal"]
    assert {"dc:V_OUT+", "dc:V_OUT-"} <= set(b.accounting.verified_ids)
    metrics = {m.key: m for m in b.metrics}
    assert metrics["thermal:board_thermal"].verdict == Verdict.INCONCLUSIVE
    missing = metrics["thermal:R9:tj"]
    assert missing.verdict == Verdict.INCONCLUSIVE and missing.value is None
    assert missing.skip_reason == SkipReason.MISSING_THERMAL_EVIDENCE
    for key in ["thermal:L1:pad_temp"] + (["thermal:J1:tj"] if rated else []):
        assert metrics[key].verdict == Verdict.VERIFIED and metrics[key].error_bounds


@pytest.mark.parametrize(
    "key, reason, expected",
    [
        ("spice:Q1", SkipReason.NOT_APPLICABLE_UNSTIMULATED, Verdict.VERIFIED),
        ("op:Q1", SkipReason.CIRCUIT_BINDING_UNAVAILABLE, Verdict.INCONCLUSIVE),
        ("ibis:Q1", SkipReason.CIRCUIT_BINDING_UNAVAILABLE, Verdict.INCONCLUSIVE),
        ("thermal:R9:tj", SkipReason.MISSING_THERMAL_EVIDENCE, Verdict.INCONCLUSIVE),
    ],
)
def test_auxiliary_sealing(key, reason, expected):
    status = Verdict.SKIPPED if expected == Verdict.VERIFIED else Verdict.INCONCLUSIVE
    metric = PhysicsMetric(
        key=key, domain="thermal" if key.startswith("thermal:") else "dc",
        unit="K" if key.startswith("thermal:") else "V", method="fixture",
        verdict=status, skip_reason=reason,
    )

    def step(*args, **kwargs):
        p = simulator.simulate_operating_point(*args, **kwargs)
        cases = list(p.operating_points)
        if key.startswith("spice:") or key.startswith("op:"):
            cases.append(OperatingPointResult(case_id=key, verdict=status, skip_reason=reason))
        return p.model_copy(update=dict(operating_points=cases, metrics=[*p.metrics, metric]))

    b = run(study(), operate=step)
    assert b.physics_metrics.overall_verdict == Verdict.VERIFIED
    assert not b.accounting.held_ids and b.overall_verdict == expected
    assert metric in b.metrics
