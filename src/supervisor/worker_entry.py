"""JSONL worker. Keep native dependencies out of the persistent interpreter."""

from __future__ import annotations

import base64
from contextlib import ExitStack
import json
import os
from pathlib import Path
import platform
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid

from schemas.board_ir import MAX_BOARD_IR_BYTES
from schemas.errors import AssumptionViolation, CandidateViolation, InfraViolationCode
from supervisor.timing import measure
from supervisor.worker_pool import (
    PARENT_DECODE_LIMIT,
    child_environment,
    group_status,
    path_key,
    reap,
    receipt_for,
)


def _config(request):
    from schemas.interfaces import SimulationRequestConfig

    options = dict(request["config"])
    workspace = request["workspace"] if options.pop("render_enabled") else None
    return SimulationRequestConfig(**options, render_out_dir=workspace, timeout_s=request["timeout_s"])


def _read_raw_path(request):
    try:
        workspace = Path(request["workspace"])
        raw_path = Path(request["raw_path"])
        root = workspace.resolve(strict=True)
        relative = raw_path.relative_to(workspace)
        resolved = raw_path.resolve(strict=True)
        if (
            ".." in relative.parts
            or not resolved.is_relative_to(root)
            or raw_path.is_symlink()
            or not resolved.is_file()
        ):
            raise ValueError

        # Pin each directory so a symlink swap cannot redirect the open after validation.
        flags = os.O_RDONLY | os.O_NOFOLLOW
        with ExitStack() as stack:
            parent = os.open(root, flags | os.O_DIRECTORY)
            stack.callback(os.close, parent)
            for part in relative.parts[:-1]:
                parent = os.open(part, flags | os.O_DIRECTORY, dir_fd=parent)
                stack.callback(os.close, parent)
            fd = os.open(relative.name, flags | os.O_NONBLOCK, dir_fd=parent)
            with os.fdopen(fd, "rb") as stream:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise ValueError
                return stream.read()
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        raise ValueError("raw_path escaped workspace or is not a regular file") from exc


def _solve(request):
    if request["config"].get("fault_injection") == "hang_dc_2d":
        # Block in the disposable process, before native imports or solver startup.
        import signal

        while True:
            signal.pause()
    from supervisor.runner import run_pipeline_stages

    config = _config(request)
    workspace = config.render_out_dir
    raw = (
        _read_raw_path(request) if "raw_path" in request else base64.b64decode(request["raw"], validate=True)
    )
    bundle, timings = run_pipeline_stages(
        raw,
        config,
        platform_arch=platform.machine(),
        container_digest=request["container_digest"],
        git_commit_sha=request["git_commit_sha"],
        render_out_dir=workspace,
        execution_mode=request.get("execution_mode", "subprocess"),
    )
    files = {}
    if workspace:
        for name in bundle.receipt.render_artifact_relpaths:
            path = (Path(workspace) / name).resolve()
            if not path.is_relative_to(Path(workspace).resolve()):
                raise ValueError("render escaped workspace")
            files[name] = base64.b64encode(path.read_bytes()).decode("ascii")
    return {"bundle": bundle.model_dump(mode="json"), "files": files, "stage_wall_ms": timings}


def _child_main():
    # Save the response pipe privately. Redirect fd 1 *before* importing native
    # libraries so even printf(), C++ streams and solver descendants are isolated.
    with os.fdopen(os.dup(1), "wb") as response:
        os.dup2(2, 1)
        try:
            result = _solve(json.load(sys.stdin.buffer))
        except AssumptionViolation as exc:
            # A seal rejected by H-03 is a contract failure, not a crashed solver.
            result = {"error": exc.message, "assumption": exc.code}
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
        env=child_environment(TMPDIR=request["workspace"]),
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
    gone, zombies = group_status(child.pid)
    if not gone:
        return {"error": "solver left surviving descendants", "zombies_remaining": zombies}
    if timed_out:
        return {"error": "solver deadline exceeded", "code": InfraViolationCode.IV_TIMEOUT}
    if child.returncode:
        code = (
            InfraViolationCode.IV_CONTAINER if child.returncode in (137, -9) else InfraViolationCode.IV_OUTAGE
        )
        return {"error": f"solver process exited with status {child.returncode}", "code": code}
    return json.loads(output)


_FAST_REJECT_B64_LIMIT = 4 * ((MAX_BOARD_IR_BYTES + 2) // 3)
_BASE64_CHUNK = 64 * 1024  # whole quartets


def _try_fast_reject(request):
    """Validate every quartet before spawning. Only parse small boards here."""
    config = request.get("config") or {}
    encoded = request.get("raw")
    if not isinstance(encoded, str):
        return {"error": "CV-SCHEMA: expected a base64 BoardIR string"}
    malformed = {"error": "CV-SCHEMA: malformed base64 BoardIR"}
    size = len(encoded)
    if size % 4:
        return malformed
    padding = 2 if encoded.endswith("==") else int(encoded.endswith("="))
    decoded_bytes = size // 4 * 3 - padding
    if size > _FAST_REJECT_B64_LIMIT or decoded_bytes > MAX_BOARD_IR_BYTES:
        return {"error": "CV-SCHEMA: oversized BoardIR frame"}

    board_path = Path(request["workspace"]) / "board_ir.bin"
    with os.fdopen(os.open(board_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as stream:
        for start in range(0, size, _BASE64_CHUNK):
            end = min(start + _BASE64_CHUNK, size)
            if encoded.find("=", start, min(end, size - padding)) != -1:
                return malformed
            try:
                stream.write(base64.b64decode(encoded[start:end], validate=True))
            except ValueError:
                return malformed

    request["raw_path"] = str(board_path)
    del request["raw"]
    if decoded_bytes <= PARENT_DECODE_LIMIT and config.get("fault_injection", "none") == "none":
        return _try_reject_small_board(request, board_path.read_bytes(), config)
    return None


def _try_reject_small_board(request, raw, config):
    try:
        from geometry_compiler.compiler import decode_board_ir
    except ImportError:
        return None
    timings = {}
    try:
        with measure(timings, "decode"):
            decode_board_ir(raw, require_canonical_bytes=bool(config.get("require_canonical_bytes", False)))
    except (CandidateViolation, AssumptionViolation) as exc:
        from supervisor.sealing import seal_decode_failure

        receipt = receipt_for(
            raw,
            _config(request),
            platform.machine(),
            request["container_digest"],
            request["git_commit_sha"],
            request.get("execution_mode", "subprocess"),
        )
        with measure(timings, "seal"):
            bundle = seal_decode_failure(receipt, exc)
        return {"bundle": bundle.model_dump(mode="json"), "files": {}, "stage_wall_ms": timings}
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
            request = json.loads(line)
            del line
            reply = _dispatch(request, control)
            del request
            if "bundle" in reply:
                reply["service_ns"] = time.perf_counter_ns() - start
            frame = json.dumps(reply, separators=(",", ":"), allow_nan=False)
        except Exception as exc:
            frame = json.dumps({"error": f"worker error: {type(exc).__name__}"})
        print(frame, file=protocol, flush=True)


if __name__ == "__main__":
    main()
