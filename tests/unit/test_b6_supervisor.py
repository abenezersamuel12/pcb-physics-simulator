"""B6 contracts. Fixtures model stage outputs, never measured board performance."""

from functools import partial
import hashlib
import json
import os
from pathlib import Path
import signal
import statistics
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest

from schemas.board_ir import MAX_BOARD_IR_BYTES, dumps_canonical_board_ir, loads_strict_board_ir
from schemas.build_facts import BuildFacts
from schemas.errors import CandidateViolation, SkipReason, Verdict
from schemas.facts_bundle import (
    FactsBundle,
    RuntimeTelemetry,
    dumps_canonical_facts_bundle,
    seal_facts_bundle,
)
from schemas.field_model import FieldModel
from schemas.interfaces import SimulationRequestConfig
from schemas.tokens import StrictBoardIRToken
from supervisor import cli, runner, worker_pool
from supervisor.runner import run_pipeline_stages, simulate_board_bytes
from supervisor.worker_pool import WarmWorkerPool, WorkerFailure, path_key


def board_input():
    data = dict(
        board_id="witness",
        source_format="fixture",
        stackup=dict(layers=[dict(layer_id=1, name="top", kind="copper", thickness_nm=35000, z_bottom_nm=0)]),
        outline=dict(outer_ring=[dict(x_nm=x, y_nm=y) for x, y in [(0, 0), (1000000, 0), (0, 1000000)]]),
        nets=[dict(net_id=n, name=name) for n, name in enumerate(("GND", "V_OUT+", "V_OUT-"), 1)],
        voltage_domains=dict(
            domains=[
                dict(
                    domain_id=1,
                    name="SELV",
                    net_ids=[1, 2, 3],
                    min_voltage_mv=0,
                    max_voltage_mv=5000,
                    nominal_voltage_mv=5000,
                )
            ]
        ),
        components=[
            dict(
                component_id=i,
                refdes=f"J{i}",
                part_id="term",
                side="top",
                center=dict(x_nm=i * 10000, y_nm=10000),
            )
            for i in range(1, 6)
        ],
        contract=dict(
            terminals=[
                dict(
                    terminal_group_id=i,
                    name=f"T{i}",
                    component_id=i,
                    logical_pin_group_id=1,
                    net_id=net,
                    role=role,
                )
                for i, (net, role) in enumerate(
                    [(1, "return"), (3, "source"), (3, "load"), (2, "source"), (2, "load")], 1
                )
            ],
            dc_rails=[
                dict(
                    rail_id=name,
                    supply_net_id=n,
                    return_net_id=1,
                    source_terminals=[i],
                    load_terminals=[i + 1],
                    return_terminals=[1],
                    load_current_ua=1000,
                    source_voltage_mv=5000,
                )
                for name, n, i in [("V_OUT-", 3, 2), ("V_OUT+", 2, 4)]
            ],
        ),
    )
    return dumps_canonical_board_ir(loads_strict_board_ir(json.dumps(data))[0])


EXPECTED = [
    "build:connectivity",
    "build:insulation",
    "build:dfm",
    "build:rf_keepouts",
    "dc:V_OUT+",
    "dc:V_OUT-",
]


def decode(raw, **kwargs):
    board, digest = loads_strict_board_ir(raw, **kwargs)
    return board, StrictBoardIRToken(canonical_sha256=digest, byte_length=len(raw))


def compile_fixture(board, token, *, via_polygon_sides=12, render_out_dir=None):
    paths = []
    if render_out_dir:
        path = Path(render_out_dir) / "top.html"
        path.write_text("fixture")
        paths.append(str(path))
    return SimpleNamespace(
        board_ir_sha256=token.canonical_sha256,
        render_artifacts=paths * 2,
        metal_token=SimpleNamespace(shorts_delta=0),
        solver_views=SimpleNamespace(dc_view=SimpleNamespace(witness=SimpleNamespace(passed=True))),
    )


def check_fixture(board, canonical, *, severed=(), dfm="VERIFIED"):
    violations = [
        dict(
            code="CV-OPEN",
            rule_id="reachability",
            severity="fatal",
            message="open",
            net_ids=[r.supply_net_id],
        )
        for r in board.contract.dc_rails
        if r.rail_id in severed
    ]
    statuses = [
        dict(
            rail_id=r.rail_id,
            supply_net_id=r.supply_net_id,
            return_net_id=r.return_net_id,
            source_to_load_connected=r.rail_id not in severed,
            return_connected=True,
            sense_terminals_connected=True,
            verdict="FAILED" if r.rail_id in severed else "VERIFIED",
        )
        for r in board.contract.dc_rails
    ]
    return BuildFacts(
        board_id=board.board_id,
        board_ir_sha256=canonical.board_ir_sha256,
        build_token={},
        connectivity=dict(
            total_expected_links=2,
            connected_links=2 - len(severed),
            rail_statuses=statuses,
            violations=violations,
            verdict="FAILED" if severed else "VERIFIED",
        ),
        insulation=dict(
            verdict="SKIPPED", voltage_regime="SELV_NO_BARRIER", skip_reason="NOT_APPLICABLE_SELV"
        ),
        dfm=dict(deck_id="fixture", verdict=dfm),
        rf_keepouts=dict(checked_keepouts=0, verdict="VERIFIED"),
        all_violations=violations,
        overall_verdict="FAILED" if severed else "VERIFIED",
    )


def bounds(unit):
    return dict(e_numerical=1e-6, e_model=0.0, e_dimensional=0.0, e_input=0.0, e_total=1e-6, unit=unit)


def extract_fixture(
    board,
    canonical,
    build_facts,
    *,
    fidelity_mode,
    adaptive_max_passes,
    convergence_tol,
    barrel_only,
    via_polygon_sides,
    mutation="none",
):
    rails = [
        dict(
            rail_id=r.rail_id,
            observable_key="dc:" + r.rail_id,
            supply_net_id=r.supply_net_id,
            return_net_id=r.return_net_id,
            verdict="VERIFIED",
            load_current_a=0.001,
            supply_resistance_ohm=0.75,
            return_resistance_ohm=0.25,
            loop_resistance_ohm=1.0,
            voltage_drop_v=0.001,
            copper_loss_w=1e-6,
            max_via_current_density_a_per_mm2=0.12,
            kcl_residual=1e-7,
            joule_residual=1e-8,
            resistance_error_bounds=bounds("ohm"),
            voltage_drop_error_bounds=bounds("V"),
            sense_voltages=[
                dict(
                    label="sense",
                    pos_terminal_group_id=2,
                    neg_terminal_group_id=1,
                    voltage_diff_v=4.999,
                    error_bounds=bounds("V"),
                )
            ],
            fidelity_mode=fidelity_mode,
        )
        for r in build_facts.connectivity.rail_statuses
        if r.source_to_load_connected
    ]
    if isinstance(mutation, dict):
        rails[0].update(mutation)
    if mutation == "wrong_net":
        rails[0]["supply_net_id"] = 1
    if mutation == "empty":
        rails.clear()
    if mutation == "duplicate":
        rails.append(rails[0])
    if mutation == "failed":
        rails[0]["verdict"] = "FAILED"
    if mutation == "exclude":
        rails[0].update(verdict="SKIPPED", skip_reason="CONTRACT_EXCLUDED")
    return FieldModel(
        board_id=board.board_id,
        board_ir_sha256=canonical.board_ir_sha256,
        fidelity_mode="full_3d" if mutation == "field_mode" else fidelity_mode,
        field_token=dict(fidelity_mode=fidelity_mode.value),
        dc_rails=rails,
        diagnostics=dict(
            mesher_backend="fixture",
            total_mesh_elements=0,
            max_kcl_residual=0.0,
            max_joule_residual=0.0,
            converged_rails=len(rails),
            skipped_rails=0,
            failed_rails=0,
        ),
        overall_verdict="VERIFIED",
    )


def stages(raw, config, *, severed=(), dfm="VERIFIED", mutation="none", **kwargs):
    return run_pipeline_stages(
        raw,
        config,
        compiler_mod=SimpleNamespace(decode_board_ir=decode, compile_board=compile_fixture),
        buildability_mod=SimpleNamespace(check_buildability=partial(check_fixture, severed=severed, dfm=dfm)),
        extractor_mod=SimpleNamespace(extract_fields=partial(extract_fixture, mutation=mutation)),
        **kwargs,
    )


def run_fixture(**kwargs):
    bundle, tel = simulate_board_bytes(
        board_input(), execution_mode="inprocess", pipeline_fn=partial(stages, **kwargs)
    )
    assert seal_facts_bundle(bundle)[0] == bundle
    assert tel.facts_bundle_sha256 == bundle.sealed_token.bundle_sha256
    assert bundle.accounting.expected_ids == EXPECTED
    return bundle


def test_healthy_and_noop_reordering():
    bundle = run_fixture()
    assert bundle.overall_verdict == Verdict.VERIFIED
    assert bundle.accounting.verified_ids == [k for k in EXPECTED if k != "build:insulation"]
    assert bundle.accounting.contract_excluded_ids == ["build:insulation"]
    assert bundle.accounting.skip_reasons == {"build:insulation": SkipReason.NOT_APPLICABLE_SELV}
    assert bundle.accounting.held_ids == bundle.accounting.failed_ids == []
    data = json.loads(board_input())
    data["contract"]["dc_rails"].reverse()
    second, _ = simulate_board_bytes(
        json.dumps(data).encode(), execution_mode="inprocess", pipeline_fn=stages
    )
    assert second.accounting == bundle.accounting


@pytest.mark.parametrize("severed", [("V_OUT-",), ("V_OUT-", "V_OUT+")])
def test_severed_rail(severed):
    bundle = run_fixture(severed=severed)
    assert bundle.overall_verdict == Verdict.FAILED
    assert bundle.accounting.failed_ids == ["build:connectivity"]
    assert bundle.candidate_violations[0]["code"] == "CV-OPEN"
    assert bundle.accounting.skip_reasons == {
        "build:insulation": SkipReason.NOT_APPLICABLE_SELV,
        **{"dc:" + r: SkipReason.SKIPPED_BY_CONNECTIVITY_FAILURE for r in severed},
    }
    assert bundle.accounting.held_ids == sorted("dc:" + r for r in severed)
    if len(severed) == 2:
        assert bundle.field_model is None
    else:
        assert "dc:V_OUT+" in bundle.accounting.verified_ids


@pytest.mark.parametrize("mutation", ["empty", "duplicate", "failed", "wrong_net"])
def test_bad_extraction_cannot_verify(mutation):
    bundle = run_fixture(mutation=mutation)
    assert bundle.overall_verdict == Verdict.FAILED
    if mutation == "failed":
        assert bundle.accounting.failed_ids == ["dc:V_OUT-"]
    else:
        assert bundle.infra_events[0].code == "IV-ACCOUNTING"
        assert "dc:V_OUT-" in bundle.accounting.held_ids


def test_build_failure_and_contract_exclusion():
    bundle = run_fixture(dfm="FAILED", mutation="exclude")
    assert bundle.overall_verdict == Verdict.FAILED
    assert bundle.accounting.failed_ids == ["build:dfm"]
    assert bundle.accounting.contract_excluded_ids == ["build:insulation", "dc:V_OUT-"]
    assert bundle.accounting.skip_reasons == {
        "build:insulation": SkipReason.NOT_APPLICABLE_SELV,
        "dc:V_OUT-": SkipReason.CONTRACT_EXCLUDED,
    }


@pytest.mark.parametrize("problem", ["float", "unknown", "domain", "duplicate_rail", "canonical"])
def test_malformed_sealed(problem):
    data = json.loads(board_input())
    if problem == "float":
        data["outline"]["outer_ring"][0]["x_nm"] = 0.5
    elif problem == "unknown":
        data["unknown"] = "bad"
    elif problem == "domain":
        data["voltage_domains"]["domains"][0]["net_ids"].pop()
    elif problem == "duplicate_rail":
        data["contract"]["dc_rails"][0]["rail_id"] = "V_OUT+"
    config = SimulationRequestConfig(require_canonical_bytes=problem == "canonical")
    bundle, _ = simulate_board_bytes(
        json.dumps(data).encode(), config=config, execution_mode="inprocess", pipeline_fn=stages
    )
    assert bundle.accounting.expected_ids == bundle.accounting.failed_ids == ["decode:board_ir"]
    assert bundle.overall_verdict == Verdict.FAILED
    assert bundle.sealed_token == seal_facts_bundle(bundle)[0].sealed_token
    assert not bundle.infra_events
    codes = [v["code"] for v in bundle.candidate_violations + bundle.assumption_violations]
    assert codes == [{"domain": "H-08", "canonical": "H-04"}.get(problem, "CV-SCHEMA")]


def test_complexity_rejection():
    def reject(*args, **kwargs):
        raise CandidateViolation("CV-COMPLEXITY", "too many vias")

    bundle = run_pipeline_stages(
        board_input(),
        SimulationRequestConfig(),
        platform_arch="fixture",
        git_commit_sha="test",
        container_digest="local",
        compiler_mod=SimpleNamespace(decode_board_ir=reject),
    )
    assert bundle.accounting.failed_ids == ["decode:board_ir"]
    assert bundle.candidate_violations[0]["code"] == "CV-COMPLEXITY"


def test_hashed_paths():
    keys = ["V_OUT+", "V_OUT-", "../../etc", "a/b"]
    actual = [path_key(key) for key in keys]
    assert actual == [hashlib.sha256(key.encode()).hexdigest()[:16] for key in keys]
    assert len(set(actual)) == len(keys)


def test_warm_jsonl_latency():
    with WarmWorkerPool() as pool:
        pool.ping()
        pid = pool.pid
        samples = [pool.ping() for _ in range(101)]
        assert pool.pid == pid
        median, p95 = statistics.median(samples), sorted(samples)[95]
        print(f"warm JSONL n=101 median_ms={median:.6f} p95_ms={p95:.6f}")
        assert median < 1.0


def test_hang_reaps_both_sessions_and_recovers(monkeypatch):
    with WarmWorkerPool() as pool:
        monkeypatch.setattr(runner, "shared_pool", lambda *args: pool)
        pool.ping()
        pid = pool.pid
        children = []
        observe = pool._child

        def observed_child():
            child = observe()
            if child:
                children.append(child)
            return child

        monkeypatch.setattr(pool, "_child", observed_child)
        config = SimulationRequestConfig(fault_injection="hang_dc_2d", timeout_s=1.0)
        start = time.monotonic()
        bundle, _ = simulate_board_bytes(board_input(), config=config)
        assert time.monotonic() - start < 3
        assert bundle.overall_verdict == Verdict.FAILED
        assert bundle.accounting.held_ids == EXPECTED
        assert bundle.accounting.skip_reasons == dict.fromkeys(EXPECTED, SkipReason.INFRA_OUTAGE)
        (event,) = bundle.infra_events
        assert event.code == "IV-OUTAGE" and "deadline" in event.message
        assert event.worker_killed_cleanly and event.zombies_remaining == 0
        assert pool.pid is None and len(children) == 1
        for group in [pid, *children]:
            with pytest.raises(ProcessLookupError):
                os.killpg(group, 0)
        with pytest.raises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)
        pool.ping()
        assert pool.pid != pid


def test_external_watchdog_when_worker_stopped():
    with WarmWorkerPool() as pool:
        pool.ping()
        pid = pool.pid
        os.kill(pid, signal.SIGSTOP)
        with pytest.raises(WorkerFailure) as exc:
            pool.request({"op": "ping", "padding": "a" * 500000}, timeout_s=0.15)
        assert exc.value.clean and exc.value.zombies == 0
        with pytest.raises(ProcessLookupError):
            os.killpg(pid, 0)
        pool.ping()


def test_unavailable():
    bundle, tel = simulate_board_bytes(
        board_input(), config=SimulationRequestConfig(fault_injection="unavailable_dc_2d")
    )
    assert bundle.overall_verdict == Verdict.FAILED
    assert bundle.infra_events[0].code == "IV-OUTAGE"
    assert "unavailable" in bundle.infra_events[0].message
    assert bundle.accounting.held_ids == EXPECTED
    assert bundle.sealed_token.bundle_sha256 == tel.facts_bundle_sha256
    assert not bundle.metrics and bundle.field_model is None


def test_cold_replay():
    script = (
        "import runpy,sys; ns=runpy.run_path(sys.argv[1]); "
        "sys.stdout.buffer.write(ns['dumps_canonical_facts_bundle'](ns['run_fixture']()))"
    )
    results = [
        subprocess.check_output(
            [sys.executable, "-c", script, str(Path(__file__).resolve())],
            env=dict(WarmWorkerPool().env, PYTHONHASHSEED=str(seed)),
        )
        for seed in range(3)
    ]
    assert results[0] == results[1] == results[2]
    assert dumps_canonical_facts_bundle(FactsBundle.model_validate_json(results[0])) == results[0]
    assert b"started_utc" not in results[0] and b"total_wall_ms" not in results[0]
    print(
        "cold sealed bytes sha256",
        hashlib.sha256(results[0]).hexdigest(),
        "board sha256",
        hashlib.sha256(board_input()).hexdigest(),
    )


def test_cli_simulate_failure_and_telemetry(tmp_path):
    raw, out, tel = (tmp_path / name for name in ("board.json", "bundle.json", "tel.json"))
    out, tel = tmp_path / "nested" / out.name, tmp_path / "logs" / tel.name
    raw.write_bytes(b'{"bad":0.5}')
    assert (
        cli.main(
            [
                "simulate",
                str(raw),
                "--out",
                str(out),
                "--telemetry",
                str(tel),
                "--docker-host",
                "unix:///fixture.sock",
                "--require-canonical",
                "--fidelity",
                "full_3d",
                "--timeout",
                "10",
            ]
        )
        == 1
    )
    bundle = FactsBundle.model_validate_json(out.read_bytes())
    assert bundle.candidate_violations[0]["code"] == "CV-SCHEMA"
    assert bundle.receipt.fidelity_mode == "full_3d"
    assert (
        bundle.sealed_token.bundle_sha256
        == RuntimeTelemetry.model_validate_json(tel.read_bytes()).facts_bundle_sha256
    )


@pytest.mark.parametrize("stderr", [b"", b"No such container", b"removal already in progress"])
def test_docker_launch_and_forced_removal(monkeypatch, stderr):
    """Check Docker arguments with a stand-in process. No daemon or image required."""
    calls = []
    original = subprocess.Popen
    digest = "sha256:" + "a" * 64
    host = "unix:///fixture.sock"

    def inspect(cmd, **kwargs):
        assert cmd[-1] == "blank-slate-pcb-sim:m1"
        assert kwargs["env"]["DOCKER_HOST"] == host
        return digest

    def launch(cmd, **kwargs):
        calls.append(cmd)
        assert kwargs["env"]["DOCKER_HOST"] == host
        return original([sys.executable, "-c", "import signal;signal.pause()"], **kwargs)

    def remove(cmd, **kwargs):
        calls.append(cmd)
        assert kwargs["env"]["DOCKER_HOST"] == host
        return SimpleNamespace(returncode=int(bool(stderr)), stderr=stderr)

    monkeypatch.setattr(subprocess, "check_output", inspect)
    monkeypatch.setattr(subprocess, "Popen", launch)
    monkeypatch.setattr(subprocess, "run", remove)
    with WarmWorkerPool(mode="docker", docker_host=host) as pool:
        with pytest.raises(WorkerFailure) as error:
            pool.ping(timeout_s=0.2)
    assert error.value.clean and error.value.zombies == 0
    command, removal = calls
    assert command[:3] == ["docker", "run", "--name"]
    assert command[4:] == [
        "--network",
        "none",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--memory",
        "3g",
        "--memory-swap",
        "3g",
        "--cpus",
        "2",
        "--pids-limit",
        "128",
        "--init",
        "-i",
        "--rm",
        digest,
        "python3",
        "-u",
        "-m",
        "supervisor.worker_entry",
    ]
    assert removal == ["docker", "rm", "-f", command[3]]


def install_stages():
    def noisy_compiler(*args, **kwargs):
        os.write(1, b"native stdout noise\n")
        return compile_fixture(*args, **kwargs)

    sys.modules["geometry_compiler.compiler"] = SimpleNamespace(
        decode_board_ir=decode, compile_board=noisy_compiler
    )
    sys.modules["buildability.checker"] = SimpleNamespace(check_buildability=check_fixture)
    sys.modules["field_extractor.extractor"] = SimpleNamespace(extract_fields=extract_fixture)


def test_stdout_isolation_and_render_delivery(tmp_path, monkeypatch):
    # Bootstrap only the disposable child with fixtures via the test file.
    # Exercise the actual worker JSONL pipes, runner imports, seals and output copy.
    script = """
import runpy, sys, subprocess
from supervisor.worker_entry import main
test_file = sys.argv.pop()
original = subprocess.Popen
def child(cmd, **kwargs):
    import os
    os.write(1,b"worker noise")
    bootstrap = ("import runpy,sys; runpy.run_path(sys.argv[1])['install_stages'](); "
                 "from supervisor.worker_entry import _child_main; _child_main()")
    return original([sys.executable, '-c', bootstrap, test_file], **kwargs)
subprocess.Popen = child
main()
"""
    original = subprocess.Popen

    def worker(cmd, **kwargs):
        return original(
            [sys.executable, "-u", "-c", script, *cmd[-2:], str(Path(__file__).resolve())], **kwargs
        )

    bundles = []
    for label, timeout in (("a", 10.0), ("b", 20.0)):
        directory = tmp_path / label
        with WarmWorkerPool() as pool:
            with monkeypatch.context() as patch:
                patch.setattr(subprocess, "Popen", worker)
                pool.ping()
            config = SimulationRequestConfig(render_out_dir=str(directory), timeout_s=timeout)
            bundle, _ = pool.solve(board_input(), config, "test")
            assert bundle.overall_verdict == Verdict.VERIFIED
            assert bundle.receipt.render_artifact_relpaths == ["top.html"]
            assert (directory / "top.html").read_text() == "fixture"
            assert str(tmp_path) not in bundle.model_dump_json()
            bundles.append(bundle)
            pool.ping()
    assert bundles[0].receipt.config_sha256 == bundles[1].receipt.config_sha256
    assert dumps_canonical_facts_bundle(bundles[0]) == dumps_canonical_facts_bundle(bundles[1])
    assert worker_pool.config_sha256(SimulationRequestConfig()) != bundles[0].receipt.config_sha256
    print(
        "rendered config",
        bundles[0].receipt.config_sha256,
        "rendered bundle",
        hashlib.sha256(dumps_canonical_facts_bundle(bundles[0])).hexdigest(),
    )


def test_buildability_and_render_only(tmp_path, monkeypatch, capsys):
    raw = tmp_path / "board.json"
    raw.write_bytes(board_input())
    monkeypatch.setitem(
        sys.modules,
        "geometry_compiler.compiler",
        SimpleNamespace(decode_board_ir=decode, compile_board=compile_fixture),
    )
    monkeypatch.setitem(
        sys.modules, "buildability.checker", SimpleNamespace(check_buildability=check_fixture)
    )
    monkeypatch.setitem(sys.modules, "field_extractor.extractor", None)
    assert cli.main(["buildability", str(raw)]) == 0
    assert BuildFacts.model_validate_json(capsys.readouterr().out).board_id == "witness"
    assert cli.main(["render", str(raw), "--out-dir", str(tmp_path)]) == 0
    assert (tmp_path / "top.html").read_text() == "fixture"


def test_doctor_reports_all_tools(monkeypatch, capsys):
    monkeypatch.setattr(cli, "_probe", lambda *args: args[-1] != "gmsh")
    assert cli.main(["doctor", "--json"]) == 1
    checks = json.loads(capsys.readouterr().out)
    assert checks.keys() == {
        "clipper2",
        "gmsh",
        "ngspice",
        "ibischk7",
        "skfem",
        "skrf",
        "shapely",
        "pydantic",
        "PIL",
    }
    assert checks["gmsh"] is False


def test_open_exception_holds_named_rail():
    def reject(board, canonical):
        raise CandidateViolation("CV-OPEN", "source severed", context={"rail_id": "V_OUT-"})

    bundle = run_pipeline_stages(
        board_input(),
        SimulationRequestConfig(),
        platform_arch="fixture",
        container_digest="local",
        git_commit_sha="fixture",
        compiler_mod=SimpleNamespace(decode_board_ir=decode, compile_board=compile_fixture),
        buildability_mod=SimpleNamespace(check_buildability=reject),
    )
    assert bundle.accounting.failed_ids == ["build:connectivity"]
    assert bundle.accounting.skip_reasons["dc:V_OUT-"] == SkipReason.SKIPPED_BY_CONNECTIVITY_FAILURE
    assert bundle.overall_verdict == Verdict.FAILED


def test_stale_build_cannot_verify():
    def stale(board, canonical):
        return check_fixture(board, canonical).model_copy(update={"board_ir_sha256": "0" * 64})

    bundle = run_pipeline_stages(
        board_input(),
        SimulationRequestConfig(),
        platform_arch="fixture",
        container_digest="local",
        git_commit_sha="fixture",
        compiler_mod=SimpleNamespace(decode_board_ir=decode, compile_board=compile_fixture),
        buildability_mod=SimpleNamespace(check_buildability=stale),
    )
    assert bundle.accounting.held_ids == EXPECTED
    assert bundle.infra_events[0].code == "IV-ACCOUNTING"
    assert bundle.build_facts is None and bundle.field_model is None


def test_deterministic_metrics():
    b = run_fixture()
    by_key = {m.key: m for m in b.metrics}
    assert len(by_key) == len(b.metrics) == 10
    assert list(by_key) == sorted(by_key)
    for name in ("dc:V_OUT+", "dc:V_OUT-"):
        for key, value, unit, bounded in [
            ("loop_resistance_ohm", 1.0, "ohm", True),
            ("voltage_drop_v", 0.001, "V", True),
            ("sense:sense", 4.999, "V", True),
            ("copper_loss_w", 1e-6, "W", False),
            ("max_via_current_density_a_per_mm2", 0.12, "A/mm²", False),
        ]:
            metric = by_key[name + ":" + key]
            assert (metric.value, metric.unit) == (value, unit)
            assert metric.verdict == Verdict.VERIFIED and metric.skip_reason == SkipReason.NONE
            assert metric.fidelity_mode == b.receipt.fidelity_mode
            if bounded:
                assert metric.error_bounds.model_dump() == {**bounds(unit), "combination_rule": "rss"}
            else:
                assert metric.error_bounds is None
    assert not b.receipt.error_bar_gating.all_metrics_carry_e_total


@pytest.mark.parametrize(
    "mutation",
    [
        "field_mode",
        {"fidelity_mode": "full_3d"},
        {"observable_key": "dc:other"},
        {"skip_reason": "CONTRACT_EXCLUDED"},
        {"resistance_error_bounds": None},
        {"voltage_drop_error_bounds": None},
        {"kcl_residual": 1.01e-7},
        {"joule_residual": 2e-7},
        {"loop_resistance_ohm": float("inf")},
        *[
            {field: None}
            for field in (
                "kcl_residual",
                "joule_residual",
                "supply_resistance_ohm",
                "return_resistance_ohm",
                "loop_resistance_ohm",
                "voltage_drop_v",
                "copper_loss_w",
            )
        ],
        {"verdict": "INCONCLUSIVE"},
        {"verdict": "SKIPPED"},
    ],
)
def test_rejected_rail_results(mutation):
    b = run_fixture(mutation=mutation)
    assert b.overall_verdict == Verdict.FAILED
    assert b.accounting.skip_reasons["dc:V_OUT-"] == SkipReason.SCHEMA_INVALID
    assert b.infra_events[0].code == "IV-ACCOUNTING"
    assert not any(m.key.startswith("dc:V_OUT-:") for m in b.metrics)


def test_excluded_required_rail_never_verifies():
    b = run_fixture(mutation="exclude")
    assert b.overall_verdict == Verdict.INCONCLUSIVE
    assert b.accounting.contract_excluded_ids == ["build:insulation", "dc:V_OUT-"]
    skipped = [m for m in b.metrics if m.key.startswith("dc:V_OUT-:")]
    assert len(skipped) == 5
    assert all(
        m.verdict == Verdict.SKIPPED and m.skip_reason == SkipReason.CONTRACT_EXCLUDED for m in skipped
    )


def pipeline_with(compile_fn=compile_fixture, check_fn=check_fixture, extract_fn=extract_fixture, *, raw=None):
    return run_pipeline_stages(
        board_input() if raw is None else raw,
        SimulationRequestConfig(),
        platform_arch="fixture",
        git_commit_sha="fixture",
        container_digest="local",
        compiler_mod=SimpleNamespace(decode_board_ir=decode, compile_board=compile_fn),
        buildability_mod=SimpleNamespace(check_buildability=check_fn),
        extractor_mod=SimpleNamespace(extract_fields=extract_fn),
    )


def test_non_selv_insulation_skip_is_held():
    def skip(board, canonical):
        data = check_fixture(board, canonical).model_dump()
        data["insulation"] = dict(verdict="SKIPPED", skip_reason="INFRA_OUTAGE")
        return BuildFacts.model_validate(data)

    b = pipeline_with(check_fn=skip)
    assert b.overall_verdict == Verdict.INCONCLUSIVE
    assert b.accounting.held_ids == ["build:insulation"]
    assert b.accounting.contract_excluded_ids == []


@pytest.mark.parametrize("conflict", ["fact", "board", "barrier"])
def test_contradictory_selv_skip_is_held(conflict):
    data = json.loads(board_input())
    mapping = data["voltage_domains"]
    if conflict == "board":
        mapping["voltage_regime"] = "BARRIER_RATED"
    elif conflict == "barrier":
        domain = mapping["domains"][0]
        domain["net_ids"] = [1, 2]
        mapping["domains"].append(dict(domain, domain_id=2, name="Secondary", net_ids=[3]))
        mapping["galvanic_barriers"] = [
            dict(
                barrier_id=1, domain_a_id=1, domain_b_id=2, min_clearance_nm=100_000,
                min_creepage_nm=100_000, min_dti_nm=100_000, working_voltage_peak_mv=5_000,
            )
        ]

    def skip(board, canonical):
        facts = check_fixture(board, canonical).model_dump()
        if conflict == "fact":
            facts["insulation"]["voltage_regime"] = "UNSPECIFIED"
        return BuildFacts.model_validate(facts)

    bundle = pipeline_with(check_fn=skip, raw=json.dumps(data).encode())
    assert bundle.overall_verdict == Verdict.INCONCLUSIVE
    assert bundle.accounting.skip_reasons == {"build:insulation": SkipReason.SCHEMA_INVALID}
    assert bundle.accounting.held_ids == ["build:insulation"]
    assert bundle.accounting.contract_excluded_ids == []


@pytest.mark.parametrize("method", ["pair", "violation"])
def test_short_blocks_rail(method):
    def short(board, canonical):
        data = check_fixture(board, canonical).model_dump()
        if method == "pair":
            data["connectivity"]["shorted_net_pairs"] = [dict(net_a_id=1, net_b_id=3)]
        else:
            data["all_violations"] = [
                dict(code="CV-SHORT", rule_id="short", severity="fatal", message="shorted", net_ids=[3, 0])
            ]
        return BuildFacts.model_validate(data)

    b = pipeline_with(check_fn=short)
    assert b.overall_verdict == Verdict.FAILED
    assert b.accounting.failed_ids == ["build:connectivity"]
    assert b.accounting.skip_reasons["dc:V_OUT-"] == SkipReason.SKIPPED_BY_CONNECTIVITY_FAILURE
    if method == "pair":
        assert b.field_model is None
        assert b.accounting.held_ids == EXPECTED[-2:]
    else:
        assert "dc:V_OUT+" in b.accounting.verified_ids
        assert not any("V_OUT-" in m.key for m in b.metrics)


@pytest.mark.parametrize("problem", ["delta", "witness", "complexity", "dfm", "inconclusive"])
def test_non_outage_classification(problem):
    def compile_board(*args, **kwargs):
        c = compile_fixture(*args, **kwargs)
        c.metal_token.shorts_delta = int(problem == "delta")
        c.solver_views.dc_view.witness.passed = problem != "witness"
        if problem == "complexity":
            raise CandidateViolation("CV-COMPLEXITY", "cap")
        return c

    def check(board, canonical):
        if problem == "dfm":
            raise CandidateViolation("CV-DFM", "rule")
        return check_fixture(board, canonical, dfm="INCONCLUSIVE")

    b = pipeline_with(compile_board, check)
    assert not b.infra_events
    assert SkipReason.INFRA_OUTAGE not in b.accounting.skip_reasons.values()
    if problem in ("delta", "witness"):
        assert b.assumption_violations[0]["code"] == "H-05"
        assert b.accounting.held_ids == EXPECTED
    elif problem == "complexity":
        assert set(b.accounting.skip_reasons.values()) == {SkipReason.COMPLEXITY_CAP_EXCEEDED}
    elif problem == "dfm":
        assert b.accounting.failed_ids == ["build:dfm"]
    else:
        assert b.accounting.held_ids == ["build:dfm"]
        assert b.overall_verdict == Verdict.INCONCLUSIVE


@pytest.mark.parametrize("raw", [b"{", b"[" * 5000 + b"]" * 5000])
def test_decode_outage_retains_infra_event(raw):
    b, _ = simulate_board_bytes(
        raw, execution_mode="inprocess", config=SimulationRequestConfig(fault_injection="unavailable_dc_2d")
    )
    assert b.candidate_violations[0]["code"] == "CV-SCHEMA"
    assert b.infra_events[0].code == "IV-OUTAGE" and b.infra_events[0].worker_killed_cleanly
    assert b.accounting.failed_ids == ["decode:board_ir"]


def test_dead_worker_reaped(monkeypatch):
    import selectors

    with WarmWorkerPool() as pool:
        monkeypatch.setattr(runner, "shared_pool", lambda *args: pool)
        pool.ping()
        proc = pool._proc
        assert os.getsid(proc.pid) == proc.pid
        os.kill(proc.pid, signal.SIGKILL)
        with selectors.DefaultSelector() as sel:
            sel.register(proc.stdout, selectors.EVENT_READ)
            assert sel.select(2) and proc.stdout.read() == b""  # EOF, no wait yet.
        original = os.killpg

        def denied(group, sig):
            if group == proc.pid and sig == signal.SIGKILL:
                raise PermissionError
            return original(group, sig)

        monkeypatch.setattr(os, "killpg", denied)
        b, _ = simulate_board_bytes(board_input(), config=SimulationRequestConfig(timeout_s=2.0))
        assert b.overall_verdict == Verdict.FAILED and b.sealed_token
        (event,) = b.infra_events
        assert event.code == "IV-OUTAGE" and event.worker_killed_cleanly
        assert event.zombies_remaining == 0 and pool.pid is None
        with pytest.raises(ChildProcessError):
            os.waitpid(proc.pid, os.WNOHANG)
        pool.ping()


def test_host_watchdog_with_live_solver(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import selectors

    with WarmWorkerPool() as pool, ThreadPoolExecutor(max_workers=1) as executor:
        pool.ping()
        pid = pool.pid
        original_stop, original_child = pool._stop, pool._child
        children, responded = [], []

        def stop(**kwargs):
            responded.append(kwargs.get("responded"))
            return original_stop(**kwargs)

        def observe():
            child = original_child()
            if child:
                children.append(child)
            return child

        monkeypatch.setattr(runner, "shared_pool", lambda *args: pool)
        monkeypatch.setattr(pool, "_stop", stop)
        monkeypatch.setattr(pool, "_child", observe)
        with selectors.DefaultSelector() as sel:
            sel.register(pool._control, selectors.EVENT_READ)
            result = executor.submit(
                simulate_board_bytes,
                board_input(),
                config=SimulationRequestConfig(fault_injection="hang_dc_2d", timeout_s=1.5),
            )
            assert sel.select(1)
            time.sleep(0.25)  # allow the announced child to enter signal.pause()
            os.kill(pid, signal.SIGSTOP)
            assert os.WIFSTOPPED(os.waitpid(pid, os.WUNTRACED)[1])
        b, _ = result.result(timeout=4)
        assert responded == [False] and len(children) == 1
        (event,) = b.infra_events
        assert event.message == "worker deadline exceeded" and event.code == "IV-OUTAGE"
        assert event.worker_killed_cleanly and event.zombies_remaining == 0
        for pgid in [pid, *children]:
            with pytest.raises(ProcessLookupError):
                os.killpg(pgid, 0)
        pool.ping()


def test_proc_stat_and_grace(tmp_path, monkeypatch):
    monkeypatch.setattr(worker_pool, "_PROC", tmp_path)

    def denied(*args):
        raise PermissionError

    monkeypatch.setattr(os, "killpg", denied)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("ps forbidden"))
    for pid, group, state in [(12, 45, "Z"), (13, 46, "S")]:
        path = tmp_path / str(pid) / "stat"
        path.parent.mkdir()
        path.write_text(f"{pid} (name with ) spaces) {state} 1 {group} 5")
    assert worker_pool.group_status(45) == (False, 1)
    original = worker_pool._states
    polls = []

    def transient(groups):
        polls.append(groups)
        return original(groups) if len(polls) == 1 else []

    monkeypatch.setattr(worker_pool, "_states", transient)
    assert worker_pool.group_status(46) == (True, 0)
    assert len(polls) == 2


def test_subprocess_environment(monkeypatch):
    monkeypatch.setenv("PYTHONPATH", "stale")
    pool = WarmWorkerPool()
    root = Path(__file__).resolve().parents[2]
    assert pool.env["PYTHONPATH"].split(os.pathsep) == [str(root), str(root / "src"), "stale"]
    for key in ["OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"]:
        assert pool.env[key] == "1"
    assert pool.env["PYTHONHASHSEED"] == "0"


@pytest.mark.parametrize(
    "fault",
    [
        "config_sha256",
        "git_commit_sha",
        "container_digest",
        "manifest",
        "base64",
        "payload",
        "seal",
        "escape",
        "bad_files",
    ],
)
def test_reject_and_retire_tainted_worker(monkeypatch, tmp_path, fault):
    config = SimulationRequestConfig(render_out_dir=str(tmp_path))
    bundle = stages(
        board_input(), config, platform_arch="fixture", git_commit_sha="test", container_digest="local"
    )
    files = {"top.html": "YQ=="}
    receipt = bundle.receipt
    if fault in ("config_sha256", "git_commit_sha", "container_digest"):
        receipt = receipt.model_copy(update={fault: "e" * 64})
    elif fault == "manifest":
        files = {}
    elif fault == "base64":
        files["top.html"] = "!"
    elif fault == "escape":
        files = {"../escape": "YQ=="}
        receipt = receipt.model_copy(update={"render_artifact_relpaths": list(files)})
    elif fault == "bad_files":
        files = []
    bundle = seal_facts_bundle(bundle.model_copy(update={"receipt": receipt}))[0]
    data = bundle.model_dump(mode="json")
    if fault == "seal":
        data["board_id"] = "forged"
    if fault == "payload":
        data = None
    with WarmWorkerPool() as pool:
        pool.ping()
        pid = pool.pid

        def reply(request, **kwargs):
            return dict(bundle=data, files=files, ipc_ms=1.0)

        monkeypatch.setattr(pool, "request", reply)
        with pytest.raises(WorkerFailure):
            pool.solve(board_input(), config, "test")
        assert pool.pid is None
        with pytest.raises(ChildProcessError):
            os.waitpid(pid, os.WNOHANG)


def test_docker_wire_config(monkeypatch):
    pool = WarmWorkerPool(mode="docker")
    config = SimulationRequestConfig(render_out_dir="/tmp/private-host/a", timeout_s=17.0)
    frames = []

    def capture(frame, **kwargs):
        frames.append(frame)
        raise WorkerFailure("intercepted before transport")

    monkeypatch.setattr(pool, "request", capture)
    with pytest.raises(WorkerFailure):
        pool.solve(board_input(), config, "test")
    (frame,) = frames
    assert "/tmp/private-host" not in json.dumps(frame)
    assert frame["config"]["render_enabled"] is True
    assert "render_out_dir" not in frame["config"] and "timeout_s" not in frame["config"]


def test_cli_options(monkeypatch, tmp_path):
    path = tmp_path / "board.json"
    path.write_bytes(board_input())
    calls = []

    def stub(raw, **options):
        calls.append(options)
        return simulate_board_bytes(
            raw, config=options["config"], execution_mode="inprocess", pipeline_fn=stages
        )

    monkeypatch.setattr(cli, "simulate_board_bytes", stub)
    out = tmp_path / "new" / "facts.json"
    assert (
        cli.main(
            [
                "simulate",
                str(path),
                "--mode",
                "docker",
                "--docker-host",
                "unix:///fixture",
                "--require-canonical",
                "--out",
                str(out),
            ]
        )
        == 0
    )
    assert calls[0]["docker_host"] == "unix:///fixture" and calls[0]["config"].require_canonical_bytes
    assert FactsBundle.model_validate_json(out.read_bytes()).overall_verdict == Verdict.VERIFIED


def test_warm_worker_fast_rejects_malformed_inputs_without_native_imports():
    """C5 regression: warm worker rejects small malformed BoardIR <= 200 ms without native geometry libs."""
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import base64, sys
from supervisor.worker_entry import _try_fast_reject
request = dict(raw=base64.b64encode(b'{"x":1.5}').decode(), config=dict(render_enabled=False),
               container_digest="local", git_commit_sha="test", timeout_s=5.0)
assert _try_fast_reject(request)["bundle"]["candidate_violations"][0]["code"] == "CV-SCHEMA"
assert not ({"shapely", "PIL", "gmsh", "scipy", "numpy"} & set(sys.modules))
""",
        ],
        env=WarmWorkerPool().env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert probe.returncode == 0

    cfg = SimulationRequestConfig(require_canonical_bytes=True, timeout_s=5.0)
    bad_inputs = [
        b'{"board_id":"dup","board_id":"dup2"}',
        b'{"x":1.5}',
        b"{",
        b'{"schema_version":"board_ir.v1","unexpected":1}',
    ]
    with WarmWorkerPool(mode="subprocess") as pool:
        pool.ping()
        # First rejected call warms pure-Python schemas/compiler once in the persistent worker.
        b0, _ = pool.solve(bad_inputs[0], cfg, "test")
        assert b0.overall_verdict == Verdict.FAILED
        assert any(v["code"] == "CV-SCHEMA" for v in b0.candidate_violations)
        for payload in bad_inputs:
            t0 = time.perf_counter()
            bundle, _ = pool.solve(payload, cfg, "test")
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            assert bundle.overall_verdict == Verdict.FAILED
            assert any(v["code"] == "CV-SCHEMA" for v in bundle.candidate_violations)
            assert elapsed_ms <= 200.0, f"Malformed reject took {elapsed_ms:.1f} ms"
            inproc, _ = simulate_board_bytes(payload, config=cfg, execution_mode="inprocess")
            assert bundle.candidate_violations == inproc.candidate_violations
            assert bundle.receipt.config_sha256 == inproc.receipt.config_sha256


def test_oversize_board_rejected_before_ipc(monkeypatch):
    assert MAX_BOARD_IR_BYTES == 256 * 1024**2
    raw = bytes(MAX_BOARD_IR_BYTES + 1)
    with WarmWorkerPool(mode="subprocess") as pool:
        monkeypatch.setattr(pool, "request", lambda *a, **kw: pytest.fail("oversize IPC"))
        config = SimulationRequestConfig()
        start = time.perf_counter()
        bundle, ipc = pool.solve(raw, config, "test")
        elapsed = time.perf_counter() - start
        assert elapsed <= 0.2
        assert ipc == 0 and pool.pid is None
    assert bundle.accounting.failed_ids == ["decode:board_ir"]
    assert bundle.candidate_violations[0]["code"] == "CV-SCHEMA"
    assert bundle.receipt.board_ir_sha256 == hashlib.sha256(raw).hexdigest()
    assert bundle.overall_verdict == Verdict.FAILED and not bundle.infra_events
    local, _ = simulate_board_bytes(raw, config=config, execution_mode="inprocess")
    assert local.candidate_violations == bundle.candidate_violations
    print(f"oversize reject {elapsed * 1000:.3f} ms, digest {bundle.receipt.board_ir_sha256}")
