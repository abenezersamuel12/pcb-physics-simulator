"""B6 parent decode limits and Docker memory settings."""

import base64
import hashlib
import platform
from unittest.mock import Mock

import pytest

from geometry_compiler import compiler
from schemas.interfaces import SimulationRequestConfig
from supervisor import worker_entry
from supervisor.runner import run_pipeline_stages
from supervisor.worker_pool import WarmWorkerPool, execution_config

_LIMIT = 2 * 1024 * 1024


def _frame(raw):
    return dict(
        op="solve",
        raw=base64.b64encode(raw).decode("ascii"),
        config=execution_config(SimulationRequestConfig()),
        timeout_s=10.0,
        container_digest="local",
        git_commit_sha="fixture",
    )


@pytest.mark.parametrize("size", [1, _LIMIT])
def test_parent_seals_small_decode_failures(monkeypatch, size):
    raw = b"{".ljust(size)
    expected = run_pipeline_stages(
        raw,
        SimulationRequestConfig(),
        platform_arch=platform.machine(),
        container_digest="local",
        git_commit_sha="fixture",
    )
    monkeypatch.setattr(worker_entry, "_disposable", lambda *_: pytest.fail("unexpected child"))
    reply = worker_entry._dispatch(_frame(raw), None)
    assert reply == {"bundle": expected.model_dump(mode="json"), "files": {}}
    assert reply["bundle"]["candidate_violations"][0]["code"] == "CV-SCHEMA"


def test_wire_guards_precede_child_and_fault_injection(monkeypatch):
    monkeypatch.setattr(worker_entry, "_disposable", lambda *_: pytest.fail("unexpected child"))
    frame = _frame(bytes(_LIMIT + 1))
    encoded = frame["raw"]
    for fault in ("none", "hang_dc_2d"):
        frame["config"]["fault_injection"] = fault
        for value in (None, "%%%", encoded[:-1] + "!"):
            frame["raw"] = value
            assert worker_entry._dispatch(frame, None)["error"].startswith("CV-SCHEMA:")


@pytest.mark.parametrize("extra", [1, 2])
def test_oversize_rejected_before_base64_decode(monkeypatch, extra):
    # Scale down the wire cap to exercise both same-quartet and longer frames.
    monkeypatch.setattr(worker_entry, "MAX_BOARD_IR_BYTES", _LIMIT)
    monkeypatch.setattr(worker_entry, "_FAST_REJECT_B64_LIMIT", 4 * ((_LIMIT + 2) // 3))
    frame = _frame(bytes(_LIMIT + extra))
    monkeypatch.setattr(base64, "b64decode", lambda *a, **kw: pytest.fail("oversize base64 decode"))
    assert worker_entry._try_fast_reject(frame) == {"error": "CV-SCHEMA: oversized BoardIR frame"}


def test_large_board_decode_failure_is_sealed_in_child(monkeypatch):
    raw = b"{".ljust(_LIMIT + 1)
    frame = _frame(raw)
    decode = Mock(wraps=compiler.decode_board_ir)
    monkeypatch.setattr(compiler, "decode_board_ir", decode)
    assert worker_entry._try_fast_reject(frame) is None
    bundle = worker_entry._dispatch(frame, None)["bundle"]
    decode.assert_not_called()
    assert bundle["overall_verdict"] == "FAILED"
    assert bundle["candidate_violations"][0]["code"] == "CV-SCHEMA"
    assert bundle["accounting"]["failed_ids"] == ["decode:board_ir"]
    assert bundle["receipt"]["board_ir_sha256"] == hashlib.sha256(raw).hexdigest()
    assert bundle["sealed_token"] and not bundle["infra_events"]


@pytest.mark.parametrize("tag, default", [("m1", "3g"), ("m2", "8g"), ("m3", "8g")])
@pytest.mark.parametrize("override", [None, "4096m", "12g"])
def test_docker_memory_persists_through_solve_setup(monkeypatch, tag, default, override):
    if override is None:
        monkeypatch.delenv("PCB_SIM_DOCKER_MEMORY", raising=False)
    else:
        monkeypatch.setenv("PCB_SIM_DOCKER_MEMORY", override)
    with WarmWorkerPool(mode="docker", docker_image=f"blank-slate-pcb-sim:{tag}") as pool:
        assert pool._memory == (override or default)
        pool._docker_solve({"config": {}})
        assert pool._memory == (override or default)


@pytest.mark.parametrize(
    "value", ["", "0g", "01m", "-1g", "1.5g", "8", "8G", "8gb", "8g\n", "8g --privileged"]
)
def test_invalid_docker_memory(monkeypatch, value):
    monkeypatch.setenv("PCB_SIM_DOCKER_MEMORY", value)
    with pytest.raises(ValueError, match="PCB_SIM_DOCKER_MEMORY"):
        WarmWorkerPool(mode="docker")
