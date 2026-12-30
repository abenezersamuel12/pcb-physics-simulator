"""B6 parent decode limits and Docker memory settings."""

import base64
import hashlib
from pathlib import Path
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
    expected, _ = run_pipeline_stages(
        raw,
        SimulationRequestConfig(),
        platform_arch=platform.machine(),
        container_digest="local",
        git_commit_sha="fixture",
    )
    monkeypatch.setattr(worker_entry, "_disposable", lambda *_: pytest.fail("unexpected child"))
    reply = worker_entry._dispatch(_frame(raw), None)
    timings = reply.pop("stage_wall_ms")
    assert timings.keys() == {"decode", "seal"} and min(timings.values()) > 0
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
    bundle = worker_entry._dispatch(frame, None)["bundle"]
    decode.assert_not_called()
    assert bundle["overall_verdict"] == "FAILED"
    assert bundle["candidate_violations"][0]["code"] == "CV-SCHEMA"
    assert bundle["accounting"]["failed_ids"] == ["decode:board_ir"]
    assert bundle["receipt"]["board_ir_sha256"] == hashlib.sha256(raw).hexdigest()
    assert bundle["sealed_token"] and not bundle["infra_events"]


@pytest.mark.parametrize("tag, default", [("m1", "3g"), ("m2", "16g"), ("m3", "16g"), ("m4", "16g")])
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


def test_large_worker_failure_never_decodes_on_host(monkeypatch):
    from supervisor import runner

    raw = b"{" * (_LIMIT + 1)
    monkeypatch.setattr(runner, "loads_strict_board_ir", lambda *a, **kw: pytest.fail("host decode"))
    with WarmWorkerPool() as pool:
        monkeypatch.setattr(runner, "shared_pool", lambda *args: pool)
        monkeypatch.setattr(pool, "solve", Mock(side_effect=runner.WorkerFailure("lost worker")))
        bundle, telemetry = runner.simulate_board_bytes(raw)
    assert bundle.overall_verdict == "FAILED" and bundle.board_id == "undecoded"
    assert bundle.accounting.skip_reasons == {"decode:board_ir": "INFRA_OUTAGE"}
    assert bundle.infra_events[0].stage == "worker"
    assert bundle.receipt.board_ir_sha256 == hashlib.sha256(raw).hexdigest()
    assert telemetry.facts_bundle_sha256 == bundle.sealed_token.bundle_sha256


def test_solve_reads_regular_file_in_nested_workspace_directory(tmp_path):
    raw = b"{"
    board = tmp_path / "nested" / "board.bin"
    board.parent.mkdir()
    board.write_bytes(raw)
    frame = _frame(b"")
    del frame["raw"]
    frame.update(workspace=str(tmp_path), raw_path=str(board))
    bundle = worker_entry._solve(frame)["bundle"]
    assert bundle["receipt"]["board_ir_sha256"] == hashlib.sha256(raw).hexdigest()


@pytest.mark.parametrize(
    "name", ["../outside.bin", "/etc/passwd", "link.bin", "alias/board.bin", "nested", "missing.bin"]
)
def test_solve_rejects_unsafe_raw_path_without_rendering(tmp_path, name):
    workspace = tmp_path / "workspace"
    nested = workspace / "nested"
    nested.mkdir(parents=True)
    board = nested / "board.bin"
    board.write_bytes(b"{")
    (tmp_path / "outside.bin").write_bytes(b"{")
    (workspace / "link.bin").symlink_to(board)
    (workspace / "alias").symlink_to(nested)
    frame = _frame(b"")
    del frame["raw"]
    frame.update(workspace=str(workspace), raw_path=str(workspace / name))
    assert not frame["config"]["render_enabled"]
    with pytest.raises(ValueError, match="^raw_path escaped workspace or is not a regular file$"):
        worker_entry._solve(frame)


@pytest.mark.parametrize("size", [_LIMIT + 1, _LIMIT + 2, _LIMIT + 3])
def test_streamed_board_only_passes_private_path(monkeypatch, size):
    import stat

    raw = bytes(size)
    frame = _frame(raw)
    read = base64.b64decode
    chunks = []

    def decode(chunk, *, validate):
        assert validate and len(chunk) % 4 == 0 and len(chunk) <= 65536
        chunks.append(len(chunk))
        return read(chunk, validate=True)

    def inspect(request, control):
        assert "raw" not in request and chunks[0] == 65536
        path = Path(request["raw_path"])
        assert path.parent == Path(request["workspace"])
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert path.read_bytes() == raw
        return path

    monkeypatch.setattr(base64, "b64decode", decode)
    monkeypatch.setattr(worker_entry, "_disposable", inspect)
    assert not worker_entry._dispatch(frame, None).exists()


@pytest.mark.parametrize("bad", ["A===", "AAAA====", "A=AA", "AAéA", "AA A", "AAAA" * 16383 + "AA==AAAA"])
def test_padding_and_alphabet_rejected_before_spawn(monkeypatch, bad):
    frame = _frame(b"")
    frame["raw"] = bad
    monkeypatch.setattr(worker_entry, "_disposable", lambda *_: pytest.fail("unexpected child"))
    assert worker_entry._dispatch(frame, None)["error"].startswith("CV-SCHEMA:")
