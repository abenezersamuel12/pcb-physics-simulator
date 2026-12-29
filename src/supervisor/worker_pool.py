"""Persistent JSONL transports. The host owns deadlines and process cleanup."""

from __future__ import annotations

import atexit
import base64
from contextlib import suppress
from functools import cache
import hashlib
import json
import math
import os
from pathlib import Path
import selectors
import platform
import signal
import subprocess
import sys
from threading import Lock
import time
import uuid


def path_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def execution_config(config):
    values = config.model_dump(mode="json", exclude={"render_out_dir", "timeout_s"})
    return dict(values, render_enabled=bool(config.render_out_dir))


def config_sha256(config):
    payload = json.dumps(execution_config(config), sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def receipt_for(raw, config, arch, digest, commit):
    from schemas.facts_bundle import DeterministicReceipt

    return DeterministicReceipt(
        board_ir_sha256=hashlib.sha256(raw).hexdigest(),
        platform_arch=arch,
        container_digest=digest,
        git_commit_sha=commit,
        fidelity_mode=config.fidelity_mode,
        config_sha256=config_sha256(config),
    )


def host_identity():
    try:
        commit = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=Path(__file__).parent, stderr=subprocess.DEVNULL, text=True
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        commit = "unknown"
    return commit, platform.machine()


class WorkerFailure(Exception):
    def __init__(self, message, clean=True, zombies=0):
        super().__init__(message)
        self.clean = clean
        self.zombies = zombies


def _remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError("worker deadline exceeded")
    return seconds


def _exchange(proc, request, deadline):
    """Bound writes as well as reads, including boards larger than the pipe buffer."""
    data = memoryview(json.dumps(request, separators=(",", ":"), allow_nan=False).encode() + b"\n")
    writer, reader = proc.stdin.fileno(), proc.stdout.fileno()
    response = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(writer, selectors.EVENT_WRITE)
        while data:
            if selector.select(_remaining(deadline)):
                with suppress(BlockingIOError):
                    data = data[os.write(writer, data) :]
        selector.unregister(writer)
        selector.register(reader, selectors.EVENT_READ)
        while not response.endswith(b"\n"):
            if selector.select(_remaining(deadline)):
                with suppress(BlockingIOError):
                    chunk = os.read(reader, 65536)
                    if not chunk:
                        raise EOFError("worker closed its pipe")
                    response.extend(chunk)
    reply = json.loads(response)
    _remaining(deadline)
    if not isinstance(reply, dict):
        raise ValueError("invalid worker frame")
    return reply


def kill_group(pgid):
    with suppress(ProcessLookupError, PermissionError):
        os.killpg(pgid, signal.SIGKILL)


def reap(proc):
    """Wait even when macOS rejects signaling a group whose leader already exited."""
    try:
        kill_group(proc.pid)
    finally:
        try:
            if proc.poll() is None:
                with suppress(ProcessLookupError, PermissionError):
                    proc.kill()
        finally:
            proc.wait()


_PROC = Path("/proc")


def _states(groups):
    if _PROC.is_dir():
        for path in _PROC.glob("[0-9]*/stat"):
            try:
                # The comm field is parenthesized and can itself contain ')' or spaces.
                state, _, group, *_ = path.read_bytes().rsplit(b")", 1)[1].split()
                if int(group) in groups:
                    yield state.decode("ascii")
            except (FileNotFoundError, ProcessLookupError):
                continue
        return
    if not sys.platform.startswith(("darwin", "freebsd", "openbsd", "netbsd", "dragonfly")):
        raise OSError("process table unavailable")
    status = subprocess.run(
        ["ps", "-axo", "pgid=,state="], capture_output=True, text=True, timeout=2, check=True
    )
    for line in status.stdout.splitlines():
        group, state = line.split()
        if int(group) in groups:
            yield state


def _absent(pgid):
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        # EPERM does not establish whether the group is still present.
        return False
    return False


def group_status(*groups):
    """Allow init to reap killed descendants before reporting a surviving group."""
    deadline = time.monotonic() + 0.25
    while True:
        if not _PROC.is_dir() and all(_absent(pgid) for pgid in groups):
            return True, 0
        try:
            states = list(_states(groups))
        except (OSError, subprocess.SubprocessError):
            return False, 0
        if not states or time.monotonic() >= deadline:
            return not states, sum(state.startswith("Z") for state in states)
        time.sleep(0.01)


def render_manifest(directory, paths):
    root = Path(directory).resolve()
    names = {(root / name).resolve().relative_to(root).as_posix() for name in paths}
    return sorted(names)


def _publish(directory, files):
    root = Path(directory).resolve()
    for name, encoded in files.items():
        dest = (root / name).resolve()
        if Path(name).is_absolute() or not dest.is_relative_to(root) or dest == root:
            raise ValueError("render path outside output directory")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(base64.b64decode(encoded, validate=True))


class WarmWorkerPool:
    """One serial reusable slot per transport. Failed requests retire the whole slot."""

    def __init__(self, mode="subprocess", docker_image="blank-slate-pcb-sim:m1", docker_host=None):
        if mode not in ("subprocess", "docker"):
            raise ValueError("unsupported worker mode")
        self.mode = mode
        self.image = docker_image
        parents = Path(__file__).resolve().parents
        paths = [str(parents[2]), str(parents[1]), os.environ.get("PYTHONPATH", "")]
        self.env = dict(
            os.environ,
            PYTHONHASHSEED="0",
            PYTHONDONTWRITEBYTECODE="1",
            PYTHONPATH=os.pathsep.join(filter(None, paths)),
            OPENBLAS_NUM_THREADS="1",
            OMP_NUM_THREADS="1",
            MKL_NUM_THREADS="1",
        )
        if docker_host:
            self.env["DOCKER_HOST"] = docker_host
            self.env.pop("DOCKER_CONTEXT", None)
        self.container_digest = "unresolved" if mode == "docker" else "local"
        self._lock = Lock()
        self._proc = self._control = self._name = None

    @property
    def pid(self):
        return self._proc.pid if self._proc else None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def _start(self, deadline):
        args = ["-u", "-m", "supervisor.worker_entry"]
        options = dict(
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0, env=self.env, start_new_session=True
        )
        if self.mode == "docker":
            # Pin the inspected image, even if the tag is moved between inspect and run.
            self.container_digest = subprocess.check_output(
                ["docker", "image", "inspect", "--format", "{{.Id}}", self.image],
                env=self.env,
                timeout=_remaining(deadline),
                text=True,
            ).strip()
            self._name = "pcb-" + path_key(uuid.uuid4().hex)
            cmd = [
                "docker",
                "run",
                "--name",
                self._name,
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
                self.container_digest,
                "python3",
                *args,
            ]
            self._proc = subprocess.Popen(cmd, **options)
        else:
            # Independent side channel: a disposable solve is in a different session.
            # Its PGID is announced before it can receive the board.
            self._control, write_fd = os.pipe()
            os.set_blocking(self._control, False)
            try:
                self._proc = subprocess.Popen(
                    [sys.executable, *args, "--control", str(write_fd)], pass_fds=(write_fd,), **options
                )
            finally:
                os.close(write_fd)
        for stream in (self._proc.stdin, self._proc.stdout):
            os.set_blocking(stream.fileno(), False)

    def _child(self):
        if self._control is not None:
            with suppress(BlockingIOError):
                data = os.read(self._control, 64)
                if data:
                    return int(data)
        return None

    def _stop(self, *, responded=False):
        proc, self._proc = self._proc, None
        clean = True
        groups = []
        try:
            if self._name:
                try:
                    removed = subprocess.run(
                        ["docker", "rm", "-f", self._name], env=self.env, timeout=5, capture_output=True
                    )
                    clean = removed.returncode == 0 or any(
                        text in str(removed.stderr).lower()
                        for text in ("no such container", "already in progress")
                    )
                except (OSError, subprocess.TimeoutExpired):
                    clean = False
                self._name = None
            if proc:
                try:
                    child = self._child()
                    if child:
                        kill_group(child)
                        groups.append(child)
                        if not responded:
                            with suppress(ProcessLookupError, PermissionError):
                                os.kill(proc.pid, signal.SIGCONT)
                            with selectors.DefaultSelector() as selector:
                                selector.register(proc.stdout, selectors.EVENT_READ)
                                selector.select(0.1)
                finally:
                    reap(proc)
                groups.append(proc.pid)
                # Catch a spawn racing the deadline.
                late = self._child()
                if late:
                    kill_group(late)
                    groups.append(late)
                gone, zombies = group_status(*groups)
                return clean and gone, zombies
            return clean, 0
        finally:
            if proc:
                proc.stdin.close()
                proc.stdout.close()
            if self._control is not None:
                os.close(self._control)
                self._control = None

    def close(self):
        with self._lock:
            return self._stop()

    def request(self, request, *, timeout_s=120.0):
        if not math.isfinite(timeout_s) or timeout_s <= 0:
            raise ValueError("finite positive timeout required")
        deadline = time.monotonic() + timeout_s
        if not self._lock.acquire(timeout=timeout_s):
            raise WorkerFailure("worker queue deadline exceeded")
        responded = False
        try:
            if self._proc is None:
                self._start(deadline)
            frame = dict(request, timeout_s=_remaining(deadline), container_digest=self.container_digest)
            if self.mode == "subprocess":
                frame["deadline"] = deadline
            sent = time.perf_counter_ns()
            reply = _exchange(self._proc, frame, deadline)
            responded = True
            elapsed = time.perf_counter_ns() - sent
            if "error" in reply:
                raise RuntimeError(reply["error"])
            if request["op"] == "solve":
                if "bundle" not in reply:
                    raise ValueError("missing worker bundle")
                reply["ipc_ms"] = max(0, elapsed - reply.pop("service_ns")) / 1e6
            self._child()  # Normal completion: the worker already waited for this child.
            return reply
        except BaseException as exc:
            clean, zombies = self._stop(responded=responded)
            if not isinstance(exc, Exception):
                raise
            reason = "worker deadline exceeded" if isinstance(exc, TimeoutError) else str(exc)
            raise WorkerFailure(reason, clean, zombies) from exc
        finally:
            self._lock.release()

    def ping(self, timeout_s=5.0):
        start = time.perf_counter_ns()
        if self.request({"op": "ping"}, timeout_s=timeout_s).get("op") != "pong":
            raise WorkerFailure("invalid ping response")
        return (time.perf_counter_ns() - start) / 1e6

    def solve(self, raw, config, commit):
        from schemas.facts_bundle import FactsBundle, seal_facts_bundle

        request = dict(
            op="solve",
            raw=base64.b64encode(raw).decode("ascii"),
            config=execution_config(config),
            git_commit_sha=commit,
        )
        reply = self.request(request, timeout_s=config.timeout_s)
        try:
            bundle = FactsBundle.model_validate(reply["bundle"])
            if (
                bundle.sealed_token != seal_facts_bundle(bundle)[0].sealed_token
                or bundle.receipt.board_ir_sha256 != hashlib.sha256(raw).hexdigest()
                or bundle.receipt.config_sha256 != config_sha256(config)
                or bundle.receipt.container_digest != self.container_digest
                or bundle.receipt.git_commit_sha != commit
                or bundle.receipt.fidelity_mode != config.fidelity_mode
            ):
                raise ValueError("worker receipt mismatch")
            if not math.isfinite(reply["ipc_ms"]) or reply["ipc_ms"] < 0:
                raise ValueError("invalid worker timing")
            files = reply.get("files", {})
            if not isinstance(files, dict) or (files and not config.render_out_dir):
                raise ValueError("unexpected render payload")
            if sorted(files) != bundle.receipt.render_artifact_relpaths:
                raise ValueError("render manifest mismatch")
            if config.render_out_dir and files:
                _publish(config.render_out_dir, files)
            return bundle, reply["ipc_ms"]
        except Exception as exc:
            clean, zombies = self.close()
            raise WorkerFailure("Invalid worker response or render output", clean, zombies) from exc


@cache
def shared_pool(mode, docker_image, docker_host):
    pool = WarmWorkerPool(mode, docker_image, docker_host)
    atexit.register(pool.close)
    return pool
