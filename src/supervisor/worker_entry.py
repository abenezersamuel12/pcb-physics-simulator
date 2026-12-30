"""JSONL worker. Keep native dependencies out of the persistent interpreter."""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

from schemas.board_ir import MAX_BOARD_IR_BYTES
from supervisor.worker_pool import group_status, path_key, reap, receipt_for


def _config(request):
    from schemas.interfaces import SimulationRequestConfig

    options = dict(request["config"])
    workspace = request["workspace"] if options.pop("render_enabled") else None
    return SimulationRequestConfig(**options, render_out_dir=workspace, timeout_s=request["timeout_s"])


def _solve(request):
    if request["config"].get("fault_injection") == "hang_dc_2d":
        # Block in the disposable process, before native imports or solver startup.
        import signal

        while True:
            signal.pause()
    from supervisor.runner import run_pipeline_stages

    config = _config(request)
    workspace = config.render_out_dir
    raw = base64.b64decode(request["raw"], validate=True)
    bundle = run_pipeline_stages(
        raw,
        config,
        platform_arch=platform.machine(),
        container_digest=request["container_digest"],
        git_commit_sha=request["git_commit_sha"],
        render_out_dir=workspace,
    )
    files = {}
    if workspace:
        for name in bundle.receipt.render_artifact_relpaths:
            path = (Path(workspace) / name).resolve()
            if not path.is_relative_to(Path(workspace).resolve()):
                raise ValueError("render escaped workspace")
            files[name] = base64.b64encode(path.read_bytes()).decode("ascii")
    return {"bundle": bundle.model_dump(mode="json"), "files": files}


def _child_main():
    # Save the response pipe privately. Redirect fd 1 *before* importing native
    # libraries so even printf(), C++ streams and solver descendants are isolated.
    with os.fdopen(os.dup(1), "wb") as response:
        os.dup2(2, 1)
        result = _solve(json.load(sys.stdin.buffer))
        response.write(json.dumps(result, separators=(",", ":"), allow_nan=False).encode())


def _disposable(request, control):
    deadline = request.get("deadline", time.monotonic() + request["timeout_s"])
    # Leave a small budget for kill/wait and reporting to the outer watchdog.
    deadline -= min(0.03, request["timeout_s"] * 0.1)
    child = subprocess.Popen(
        [sys.executable, "-u", "-m", "supervisor.worker_entry", "--solve"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        start_new_session=True,
        env=dict(os.environ, TMPDIR=request["workspace"]),
    )
    timed_out = False
    try:
        if control is not None:
            os.write(control, str(child.pid).encode())
        payload = json.dumps(request, separators=(",", ":")).encode()
        output, _ = child.communicate(payload, timeout=max(0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        timed_out = True
    finally:
        try:
            reap(child)
        finally:
            child.stdin.close()
            child.stdout.close()
    if not group_status(child.pid)[0]:
        return {"error": "solver left surviving descendants"}
    if timed_out:
        return {"error": "solver deadline exceeded"}
    if child.returncode:
        return {"error": f"solver process exited with status {child.returncode}"}
    return json.loads(output)


_FAST_REJECT_B64_LIMIT = 4 * ((MAX_BOARD_IR_BYTES + 2) // 3)
_FAST_REJECT_DECODE_MAX_BYTES = 2 * 1024 * 1024


def _try_fast_reject(request):
    """Check every wire frame, but only decode small boards in the persistent worker."""
    config = request.get("config") or {}
    raw_b64 = request.get("raw")
    if not isinstance(raw_b64, str):
        return {"error": "CV-SCHEMA: expected a base64 BoardIR string"}
    # +1 and +2 bytes can occupy the same final quartet as a legal payload.
    padding = 2 if raw_b64.endswith("==") else int(raw_b64.endswith("="))
    if len(raw_b64) > _FAST_REJECT_B64_LIMIT or len(raw_b64) // 4 * 3 - padding > MAX_BOARD_IR_BYTES:
        return {"error": "CV-SCHEMA: oversized BoardIR frame"}
    try:
        raw = base64.b64decode(raw_b64, validate=True)
    except ValueError:
        return {"error": "CV-SCHEMA: malformed base64 BoardIR"}
    # Keep large BoardIR object graphs confined to the disposable process.
    rejected = None
    if len(raw) <= _FAST_REJECT_DECODE_MAX_BYTES and config.get("fault_injection", "none") == "none":
        rejected = _try_reject_small_board(request, raw, config)
    del raw
    return rejected


def _try_reject_small_board(request, raw, config):
    try:
        from geometry_compiler.compiler import decode_board_ir
        from schemas.errors import AssumptionViolation, CandidateViolation
    except ImportError:
        return None
    try:
        decode_board_ir(raw, require_canonical_bytes=bool(config.get("require_canonical_bytes", False)))
    except (CandidateViolation, AssumptionViolation) as exc:
        from supervisor.sealing import seal_decode_failure

        receipt = receipt_for(
            raw, _config(request), platform.machine(), request["container_digest"], request["git_commit_sha"]
        )
        bundle = seal_decode_failure(receipt, exc)
        return {"bundle": bundle.model_dump(mode="json"), "files": {}}
    return None


def _dispatch(request, control):
    if request["op"] == "ping":
        return {"op": "pong"}
    if request["op"] != "solve":
        return {"error": "unknown operation"}
    workspace = Path(tempfile.gettempdir()) / path_key(uuid.uuid4().hex)
    workspace.mkdir(mode=0o700)
    try:
        request["workspace"] = str(workspace)
        rejected = _try_fast_reject(request)
        if rejected is not None:
            return rejected
        return _disposable(request, control)
    finally:
        shutil.rmtree(workspace)


def main():
    if sys.argv[1:] == ["--solve"]:
        _child_main()
        return
    control = int(sys.argv[2]) if sys.argv[1:2] == ["--control"] else None
    with os.fdopen(os.dup(1), "w", encoding="utf-8") as protocol:
        os.dup2(2, 1)
        _serve(control, protocol)


def _serve(control, protocol):
    for line in sys.stdin.buffer:
        try:
            start = time.perf_counter_ns()
            reply = _dispatch(json.loads(line), control)
            if "bundle" in reply:
                reply["service_ns"] = time.perf_counter_ns() - start
            frame = json.dumps(reply, separators=(",", ":"), allow_nan=False)
        except Exception as exc:
            frame = json.dumps({"error": f"worker error: {type(exc).__name__}"})
        print(frame, file=protocol, flush=True)


if __name__ == "__main__":
    main()
