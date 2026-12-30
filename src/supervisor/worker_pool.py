"""Persistent JSONL transports. The host owns deadlines and process cleanup."""

from __future__ import annotations

import atexit
import base64
from contextlib import ExitStack, contextmanager, suppress
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import selectors
import platform
import posixpath
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
from threading import Lock
import time
from typing import NamedTuple
import uuid

from geometry_compiler import compiler
from schemas.board_ir import MAX_BOARD_IR_BYTES
from schemas.errors import AssumptionViolation, HypothesisId, InfraViolation, InfraViolationCode
from schemas.facts_bundle import DeterministicReceipt, FactsBundle, seal_facts_bundle
from supervisor.multiphysics import read_catalog
from supervisor.sealing import seal_decode_failure
from supervisor.timing import measure

PARENT_DECODE_LIMIT = 2 * 1024 * 1024


def child_environment(**overrides):
    """Resolve children against the same checkout, including linked worktrees."""
    parents = Path(__file__).resolve().parents
    paths = [str(parents[2]), str(parents[1]), *os.environ.get("PYTHONPATH", "").split(os.pathsep)]
    return dict(os.environ, PYTHONPATH=os.pathsep.join(dict.fromkeys(filter(None, paths))), **overrides)


def path_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()[:16]


def execution_config(config):
    values = config.model_dump(mode="json", exclude={"render_out_dir", "timeout_s"})
    return dict(values, render_enabled=bool(config.render_out_dir))


def _image_catalog(catalog):
    norm = posixpath.normpath(catalog)
    if norm == "/work" or norm.startswith("/work/"):
        return norm
    if catalog.startswith("/work/"):
        raise AssumptionViolation("H-02", "Catalog path escapes /work")
    return None


def _data_root(root: Path) -> Path:
    # The worker sees two distinct bind mounts instead of the host's sibling layout.
    return Path("/parts_data") if root == Path("/parts_catalog") else root.parent


def _data_manifest(root: Path) -> Path:
    return _data_root(root) / "manifest.json"


def _check_cached_file(info):
    if info.st_nlink != 1 or info.st_mode & 0o022:
        raise InfraViolation("IV-REPLAY-DRIFT", "Unsafe snapshot file metadata")


def _regular_bytes(path: Path, *, cached=False) -> bytes | None:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(mode):
        raise AssumptionViolation("H-02", "Data manifest must be a regular file, not a symlink")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise AssumptionViolation("H-02", "Expected a regular file")
        if cached:
            _check_cached_file(info)
        return stream.read()


def config_sha256(config):
    values = execution_config(config)
    catalog = config.parts_catalog_dir
    # Image-internal catalogs are pinned by path and container digest. Bind mounts
    # and local catalogs are pinned by content, independently of the mount point.
    if catalog:
        try:
            identity = _image_catalog(catalog)
            if identity is None:
                root = Path(catalog).resolve(strict=True)
                manifest = (root / "catalog_manifest.json").resolve(strict=True)
                if manifest.is_relative_to(root) and manifest.is_file():
                    identity = hashlib.sha256(manifest.read_bytes()).hexdigest()
                    raw = _runtime_models(root)
                    if raw is not None:
                        values["raw_runtime_sha256"] = raw.sha256
                    data = _regular_bytes(_data_manifest(root))
                    if data is not None:
                        values["manifest_sha256"] = hashlib.sha256(data).hexdigest()
            values["parts_catalog_dir"] = identity or "unavailable"
        except (AssumptionViolation, InfraViolation, OSError, ValueError, RuntimeError):
            values["parts_catalog_dir"] = "unavailable"  # Keep failures sealable.
    payload = json.dumps(values, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode()).hexdigest()


def receipt_for(raw, config, arch, digest, commit, execution_mode="inprocess"):
    return DeterministicReceipt(
        board_ir_sha256=hashlib.sha256(raw).hexdigest(),
        platform_arch=arch,
        container_digest=digest,
        git_commit_sha=commit,
        fidelity_mode=config.fidelity_mode,
        requested_fidelity_mode=config.fidelity_mode,
        network_disabled=execution_mode == "docker",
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
    def __init__(
        self,
        message,
        clean=True,
        zombies=0,
        *,
        code: InfraViolationCode = InfraViolationCode.IV_OUTAGE,
        stage: str = "worker",
    ):
        super().__init__(message)
        self.clean = clean
        self.zombies = zombies
        self.code = code
        self.stage = stage


def _arch_name(name):
    return {"x86_64": "amd64", "aarch64": "arm64"}.get(name.lower(), name.lower())


def _isolation_failure(message, *, zombies=0, stage="worker", code=InfraViolationCode.IV_OUTAGE, clean=False):
    return AssumptionViolation(
        HypothesisId.H12,
        message,
        context={
            "stage": stage,
            "code": code,
            "clean": clean,
            "zombies_remaining": zombies,
        },
    )


def _remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError("worker deadline exceeded")
    return seconds


def _exchange(proc, request, deadline):
    """Bound writes as well as reads, including boards larger than the pipe buffer."""
    # 64 KiB is a read chunk, not a frame cap. Avoid copying the entire
    # encoded board to append a newline to a potentially 358 MB frame.
    frame = memoryview(json.dumps(request, separators=(",", ":"), allow_nan=False).encode())
    writer, reader = proc.stdin.fileno(), proc.stdout.fileno()
    response = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(writer, selectors.EVENT_WRITE)
        for data in (frame, b"\n"):
            while data:
                if selector.select(_remaining(deadline)):
                    with suppress(BlockingIOError):
                        data = data[os.write(writer, data) :]
        del frame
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


class _RuntimeModels(NamedTuple):
    path: Path
    fingerprint: str  # Host identity for bind-mount replacement, never part of a receipt.
    sha256: str
    file_count: int


class _CatalogMount(NamedTuple):
    path: str
    catalog_manifest_sha256: str
    device: int
    inode: int
    raw: _RuntimeModels | None
    manifest_sha256: str | None

    @property
    def digest(self):
        key = (self.catalog_manifest_sha256, self.raw.sha256 if self.raw else None, self.manifest_sha256)
        return hashlib.sha256(json.dumps(key, separators=(",", ":")).encode()).hexdigest()


def _walk_error(exc):
    raise exc


def _scan_raw_models(raw_dir: Path, stage_to: Path | None = None, *, staged=False) -> _RuntimeModels:
    """Pin directories by descriptor. Even excluded datasheets must be safe regular files."""
    try:
        root_stat = raw_dir.lstat()
        if not stat.S_ISDIR(root_stat.st_mode):
            raise AssumptionViolation("H-02", "raw_models must be a regular directory, not a symlink")
        root = raw_dir.resolve(strict=True)
        if "," in str(root):
            raise AssumptionViolation("H-02", "Invalid Docker raw_models mount path")
        identity = hashlib.sha256()
        content = hashlib.sha256()
        count = 0
        pending = {root: root_stat}
        for cur, dirs, files, fd in os.fwalk(root, onerror=_walk_error, follow_symlinks=False):
            directory = Path(cur)
            info = os.fstat(fd)
            if not os.path.samestat(info, pending.pop(directory)):
                raise InfraViolation("IV-REPLAY-DRIFT", "raw_models directory changed during scan")
            rel = directory.relative_to(root)
            identity.update(f"D:{rel}:{info.st_dev}:{info.st_ino}\n".encode())
            content.update(b"D" + os.fsencode(rel) + b"\0")
            if stage_to is not None:
                dest = stage_to / rel
                dest.mkdir()
                dest.chmod(0o755)
            dirs.sort()
            for name in dirs:
                entry = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if not stat.S_ISDIR(entry.st_mode):
                    raise AssumptionViolation("H-02", "Symlink or non-directory rejected in raw_models")
                pending[directory / name] = entry
            for name in sorted(files):
                entry = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if not stat.S_ISREG(entry.st_mode):
                    raise AssumptionViolation("H-02", "Symlink or special file rejected in raw_models")
                if staged:
                    _check_cached_file(entry)
                if Path(name).suffix.lower() == ".pdf":
                    if staged:
                        raise InfraViolation("IV-REPLAY-DRIFT", "Unexpected PDF in snapshot")
                    continue
                flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                with os.fdopen(os.open(name, flags, dir_fd=fd), "rb") as stream:
                    if not os.path.samestat(entry, os.fstat(stream.fileno())):
                        raise InfraViolation("IV-REPLAY-DRIFT", "raw_models file changed during scan")
                    if stage_to is not None:
                        hasher = hashlib.sha256()
                        with (dest / name).open("xb") as out:
                            while chunk := stream.read(256 * 1024):
                                hasher.update(chunk)
                                out.write(chunk)
                        (dest / name).chmod(0o644)
                    else:
                        hasher = hashlib.file_digest(stream, "sha256")
                    if os.fstat(stream.fileno()).st_ctime_ns != entry.st_ctime_ns:
                        raise InfraViolation("IV-REPLAY-DRIFT", "raw_models file changed while reading")
                identity.update(
                    f"F:{rel / name}:{entry.st_dev}:{entry.st_ino}:{entry.st_size}:{entry.st_mtime_ns}\n".encode()
                )
                content.update(b"F" + os.fsencode(rel / name) + b"\0" + hasher.digest())
                count += 1
        if pending:
            raise InfraViolation("IV-REPLAY-DRIFT", "Incomplete raw_models traversal")
        return _RuntimeModels(root, identity.hexdigest(), content.hexdigest(), count)
    except (OSError, RuntimeError) as exc:
        raise AssumptionViolation("H-02", "Cannot safely scan raw_models") from exc


def _runtime_models(root: Path, stage_to=None):
    path = _data_root(root) / "raw_models"
    try:
        path.lstat()
    except FileNotFoundError:
        return None
    return _scan_raw_models(path, stage_to)


def _catalog_mount(catalog, snapshot=None):
    _, manifest_sha = read_catalog(catalog, snapshot / "catalog" if snapshot else None)
    try:
        root = Path(catalog).resolve(strict=True)
        info = root.stat()
    except (OSError, RuntimeError) as exc:
        raise AssumptionViolation("H-02", "Host parts catalog unavailable") from exc
    if "," in str(root):
        raise AssumptionViolation("H-02", "Invalid Docker catalog mount path")
    raw = _runtime_models(root, snapshot / "raw_models" if snapshot else None)
    data = _regular_bytes(_data_manifest(root))
    if snapshot and data is not None:
        (snapshot / "manifest.json").write_bytes(data)
        (snapshot / "manifest.json").chmod(0o644)
    return _CatalogMount(
        str(root),
        manifest_sha,
        info.st_dev,
        info.st_ino,
        raw,
        hashlib.sha256(data).hexdigest() if data is not None else None,
    )


def _verify_snapshot(path: Path, mount: _CatalogMount, *, publishing=False):
    """Trust only the host digests. A sentinel alone cannot authenticate a mutable host cache."""
    try:
        expected = {"catalog"}
        if mount.raw:
            expected.add("raw_models")
        if mount.manifest_sha256:
            expected.add("manifest.json")
        if not publishing:
            expected.add(".verified")
        if not stat.S_ISDIR(path.lstat().st_mode) or {p.name for p in path.iterdir()} != expected:
            raise ValueError("Invalid snapshot layout")
        catalog = path / "catalog"
        if not stat.S_ISDIR(catalog.lstat().st_mode):
            raise ValueError("Unsafe catalog")
        manifest = _regular_bytes(catalog / "catalog_manifest.json", cached=True)
        if manifest is None or hashlib.sha256(manifest).hexdigest() != mount.catalog_manifest_sha256:
            raise ValueError("Catalog manifest mismatch")
        bundles = {
            Path(entry["bundle_relpath"]): entry["bundle_sha256"]
            for entry in json.loads(manifest).get("entries", [])
        }
        count = len(bundles) + 1 + (mount.raw.file_count if mount.raw else 0) + bool(mount.manifest_sha256)
        marker = path / ".verified"
        payload = json.dumps({"digest": mount.digest, "file_count": count}).encode()
        if not publishing and _regular_bytes(marker, cached=True) != payload:
            raise ValueError("Invalid snapshot sentinel")
        for cur, dirs, files in os.walk(catalog, onerror=_walk_error):
            directory = Path(cur)
            if any((directory / name).is_symlink() for name in dirs):
                raise ValueError("Unsafe catalog subdirectory")
            if publishing:
                directory.chmod(0o755)
            for name in files:
                file = directory / name
                if file == catalog / "catalog_manifest.json":
                    continue
                data = _regular_bytes(file, cached=True)
                if data is None or hashlib.sha256(data).hexdigest() != bundles.pop(file.relative_to(catalog)):
                    raise ValueError("Catalog bundle mismatch")
        if bundles:
            raise ValueError("Missing catalog bundles")
        if mount.raw:
            raw = _scan_raw_models(path / "raw_models", staged=True)
            if raw.sha256 != mount.raw.sha256:
                raise ValueError("Runtime model mismatch")
        if mount.manifest_sha256:
            data = _regular_bytes(path / "manifest.json", cached=True)
            if data is None or hashlib.sha256(data).hexdigest() != mount.manifest_sha256:
                raise ValueError("Data manifest mismatch")
        if publishing:
            with marker.open("xb") as out:
                out.write(payload)
            marker.chmod(0o600)
    except (AssumptionViolation, KeyError, ValueError, OSError) as exc:
        raise InfraViolation("IV-REPLAY-DRIFT", "Snapshot verification failed") from exc


@contextmanager
def _directory_fd(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        yield fd
    finally:
        os.close(fd)


def _prune_snapshots(cache, current):
    # The parent lock excludes other publishers. Live workers hold shared directory locks.
    older = []
    for path in cache.iterdir():
        if path == current or not stat.S_ISDIR(path.lstat().st_mode):
            continue
        if re.fullmatch(r"[0-9a-f]{64}\.tmp\.\d+\.[a-z0-9_]+", path.name):
            shutil.rmtree(path)
        elif re.fullmatch("[0-9a-f]{64}", path.name):
            older.append(path)
    for path in sorted(older, key=lambda p: p.stat().st_mtime_ns, reverse=True)[3:]:
        with _directory_fd(path) as fd:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                continue
            shutil.rmtree(path)


@contextmanager
def _colima_snapshot(cache_dir: Path, mount: _CatalogMount, deadline):
    cache = cache_dir / "pcb-sim-snapshots"
    if cache_dir.resolve(strict=True) != cache_dir.absolute():
        raise AssumptionViolation("H-02", "Unsafe Colima cache directory")
    cache.mkdir(mode=0o700, exist_ok=True)
    info = cache.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
        raise AssumptionViolation("H-02", "Unsafe snapshot cache directory")
    path = cache / mount.digest
    with ExitStack() as lease:
        with _directory_fd(cache) as lock:
            while True:
                try:
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    time.sleep(min(0.05, _remaining(deadline)))
            if path.exists() or path.is_symlink():
                if _catalog_mount(mount.path) != mount:
                    raise InfraViolation("IV-REPLAY-DRIFT", "Source changed before snapshot reuse")
                _verify_snapshot(path, mount)
                os.utime(path, follow_symlinks=False)
            else:
                prefix = f"{mount.digest}.tmp.{os.getpid()}."
                with tempfile.TemporaryDirectory(dir=cache, prefix=prefix) as tmp:
                    stage = Path(tmp)
                    if _catalog_mount(mount.path, stage) != mount:
                        raise InfraViolation("IV-REPLAY-DRIFT", "Source changed during staging")
                    _verify_snapshot(stage, mount, publishing=True)
                    os.replace(stage, path)
            fd = lease.enter_context(_directory_fd(path))
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            _prune_snapshots(cache, path)
        yield path


class WarmWorkerPool:
    """One serial reusable slot per transport. Failed requests retire the whole slot."""

    def __init__(self, mode="subprocess", docker_image="blank-slate-pcb-sim:m1", docker_host=None):
        if mode not in ("subprocess", "docker"):
            raise ValueError("unsupported worker mode")
        self.mode = mode
        self.image = docker_image
        self._mount = None
        self._snapshot = ExitStack()
        default_memory = "3g" if docker_image == "blank-slate-pcb-sim:m1" else "16g"
        self._memory = os.environ.get("PCB_SIM_DOCKER_MEMORY", default_memory)
        if not re.fullmatch(r"[1-9][0-9]*[mg]", self._memory):
            raise ValueError("PCB_SIM_DOCKER_MEMORY must be a positive integer followed by m or g")
        self.env = child_environment(
            PYTHONHASHSEED="0",
            PYTHONDONTWRITEBYTECODE="1",
            OPENBLAS_NUM_THREADS="1",
            OMP_NUM_THREADS="1",
            MKL_NUM_THREADS="1",
        )
        if docker_host:
            self.env["DOCKER_HOST"] = docker_host
            self.env.pop("DOCKER_CONTEXT", None)
        self.container_digest = "unresolved" if mode == "docker" else "local"
        self._lock = Lock()
        self._tainted = False
        self._image_arch = None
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
            inspected = subprocess.check_output(
                ["docker", "image", "inspect", "--format", "{{.Id}} {{.Architecture}}", self.image],
                env=self.env,
                timeout=_remaining(deadline),
                text=True,
            ).strip()
            self.container_digest, self._image_arch = inspected.split()
            self._name = "pcb-" + path_key(uuid.uuid4().hex)
            mount = self._mount.path if self._mount else None
            raw_models = self._mount.raw.path if self._mount and self._mount.raw else None
            manifest = _data_manifest(Path(mount)) if mount and self._mount.manifest_sha256 else None
            cache_dir = Path.home() / "Library/Caches/colima"
            colima = "/.colima/" in self.env.get("DOCKER_HOST", "") or self.env.get(
                "DOCKER_CONTEXT", ""
            ).startswith("colima")
            if mount and colima and cache_dir.is_dir():
                # Restricted Colima profiles expose the cache but not the Mac home.
                snapshot = self._snapshot.enter_context(_colima_snapshot(cache_dir, self._mount, deadline))
                mount = snapshot / "catalog"
                if raw_models:
                    raw_models = snapshot / "raw_models"
                if manifest:
                    manifest = snapshot / "manifest.json"
            if mount and "," in str(mount):
                raise AssumptionViolation("H-02", "Invalid Docker catalog mount path")
            if raw_models and "," in str(raw_models):
                raise AssumptionViolation("H-02", "Invalid Docker raw_models mount path")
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
                self._memory,
                "--memory-swap",
                self._memory,
                "--cpus",
                "2",
                "--pids-limit",
                "128",
                "--init",
                "-i",
                "--rm",
                *(["--mount", f"type=bind,src={mount},dst=/parts_catalog,readonly"] if mount else []),
                *(
                    [
                        "--mount",
                        f"type=bind,src={raw_models},dst=/parts_data/raw_models,readonly",
                    ]
                    if raw_models
                    else []
                ),
                *(
                    ["--mount", f"type=bind,src={manifest},dst=/parts_data/manifest.json,readonly"]
                    if manifest
                    else []
                ),
                *(["-e", "PCB_DATA_DIR=/parts_data"] if raw_models or manifest else []),
                self.container_digest,
                "python3",
                *args,
            ]
            _remaining(deadline)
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
            self._mount = None
            self._snapshot.close()
            if proc:
                proc.stdin.close()
                proc.stdout.close()
            if self._control is not None:
                os.close(self._control)
                self._control = None

    def _retire(self, *, responded=False):
        clean, zombies = self._stop(responded=responded)
        if not clean or zombies:
            self._tainted = True
        if zombies:
            raise _isolation_failure("solver left surviving descendants", zombies=zombies)
        return clean, zombies

    def close(self):
        with self._lock:
            return self._retire()

    def _docker_solve(self, request):
        # Recreate the slot if its immutable mount changes.
        config = dict(request["config"])
        catalog = config.get("parts_catalog_dir")
        mount = None
        if catalog is not None:
            internal = _image_catalog(catalog)
            if internal:
                config["parts_catalog_dir"] = internal
            else:
                # Validate on the host before launch, even for an existing Colima snapshot.
                mount = _catalog_mount(catalog)
                config["parts_catalog_dir"] = "/parts_catalog"
        if self._proc and self._mount != mount:
            clean, zombies = self._retire()
            if not clean:
                raise _isolation_failure(
                    "Failed to retire previous Docker worker",
                    stage="transport",
                    code=InfraViolationCode.IV_CONTAINER,
                    clean=False,
                    zombies=zombies,
                )
        self._mount = mount
        return dict(request, config=config)

    def request(self, request, *, timeout_s=120.0):
        if not 0 < timeout_s <= 1200.0:
            raise ValueError("timeout must be positive and at most 1200 seconds")
        deadline = time.monotonic() + timeout_s
        if not self._lock.acquire(timeout=timeout_s):
            raise WorkerFailure(
                "worker queue deadline exceeded", code=InfraViolationCode.IV_TIMEOUT, stage="transport"
            )
        responded = False
        try:
            if self._tainted:
                raise _isolation_failure("Attempted reuse of tainted worker pool", stage="transport")
            if self.mode == "docker" and request["op"] == "solve":
                request = self._docker_solve(request)
            if self._proc is None:
                self._start(deadline)
            frame = dict(
                request,
                execution_mode=self.mode,
                timeout_s=_remaining(deadline),
                container_digest=self.container_digest,
            )
            if self.mode == "subprocess":
                frame["deadline"] = deadline
            sent = time.perf_counter_ns()
            reply = _exchange(self._proc, frame, deadline)
            responded = True
            elapsed = time.perf_counter_ns() - sent
            if "error" in reply:
                reason = reply["error"]
                zombies = reply.get("zombies_remaining", 0)
                if zombies or reason == "solver left surviving descendants":
                    self._tainted = True
                    raise _isolation_failure(reason, zombies=zombies)
                if "assumption" in reply:
                    raise AssumptionViolation(reply["assumption"], reason)
                raise WorkerFailure(
                    reason, code=InfraViolationCode(reply.get("code", InfraViolationCode.IV_OUTAGE))
                )
            if request["op"] == "solve":
                if "bundle" not in reply:
                    raise ValueError("missing worker bundle")
                reply["ipc_ms"] = max(0, elapsed - reply.pop("service_ns")) / 1e6
            self._child()  # Normal completion: the worker already waited for this child.
            return reply
        except BaseException as exc:
            # A failed mount switch already retired the slot. Preserve its cleanup result.
            if self._tainted and self._proc is None:
                raise
            clean, zombies = self._retire(responded=responded)
            if not isinstance(exc, Exception) or isinstance(exc, (AssumptionViolation, InfraViolation)):
                raise
            if isinstance(exc, WorkerFailure):
                exc.clean, exc.zombies = clean, zombies
                raise
            if isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)):
                raise WorkerFailure(
                    "worker deadline exceeded",
                    clean,
                    zombies,
                    code=InfraViolationCode.IV_TIMEOUT,
                    stage="transport",
                ) from exc
            if self.mode == "docker" and not responded:
                raise WorkerFailure(
                    str(exc) or "Docker transport failed",
                    clean,
                    zombies,
                    code=InfraViolationCode.IV_CONTAINER,
                    stage="transport",
                ) from exc
            raise WorkerFailure(str(exc) or "worker crashed", clean, zombies) from exc
        finally:
            self._lock.release()

    def ping(self, timeout_s=5.0):
        start = time.perf_counter_ns()
        if self.request({"op": "ping"}, timeout_s=timeout_s).get("op") != "pong":
            raise WorkerFailure("invalid ping response")
        return (time.perf_counter_ns() - start) / 1e6

    def solve(self, raw, config, commit):
        if len(raw) > MAX_BOARD_IR_BYTES:
            # Reject before base64 or IPC, retaining the digest of the actual input.
            timings = {}
            receipt = receipt_for(raw, config, platform.machine(), self.container_digest, commit, self.mode)
            with measure(timings, "seal"):
                bundle = seal_decode_failure(receipt, compiler.board_size_violation(len(raw)))
            return bundle, 0.0, timings

        request = dict(
            op="solve",
            raw=base64.b64encode(raw).decode("ascii"),
            config=execution_config(config),
            git_commit_sha=commit,
        )
        expected_config = config_sha256(config)
        reply = self.request(request, timeout_s=config.timeout_s)
        try:
            if not isinstance(reply["bundle"], dict):
                raise ValueError("invalid worker bundle")
            # JSON object keys are strings, even for the PDN maps keyed by integer decap IDs.
            bundle = FactsBundle.model_validate_json(json.dumps(reply["bundle"], allow_nan=False))
            if (
                self.mode == "docker"
                and self._image_arch
                and _arch_name(bundle.receipt.platform_arch) != _arch_name(self._image_arch)
            ):
                raise _isolation_failure(
                    f"Worker architecture {bundle.receipt.platform_arch} conflicts with image {self._image_arch}",
                    code=InfraViolationCode.IV_CONTAINER,
                    stage="transport",
                )
            if (
                bundle.sealed_token != seal_facts_bundle(bundle)[0].sealed_token
                or bundle.receipt.board_ir_sha256 != hashlib.sha256(raw).hexdigest()
                or bundle.receipt.config_sha256 != expected_config
                or bundle.receipt.container_digest != self.container_digest
                or bundle.receipt.git_commit_sha != commit
                or bundle.receipt.fidelity_mode != config.fidelity_mode
                or bundle.receipt.requested_fidelity_mode != config.fidelity_mode
                or bundle.receipt.network_disabled != (self.mode == "docker")
            ):
                raise ValueError("worker receipt mismatch")
            if not math.isfinite(reply["ipc_ms"]) or reply["ipc_ms"] < 0:
                raise ValueError("invalid worker timing")
            timings = reply["stage_wall_ms"]
            if not isinstance(timings, dict) or any(
                type(ms) not in (int, float) or not math.isfinite(ms) or ms < 0 for ms in timings.values()
            ):
                raise ValueError("invalid stage timing")
            files = reply.get("files", {})
            if not isinstance(files, dict) or (files and not config.render_out_dir):
                raise ValueError("unexpected render payload")
            if sorted(files) != bundle.receipt.render_artifact_relpaths:
                raise ValueError("render manifest mismatch")
            if config.render_out_dir and files:
                _publish(config.render_out_dir, files)
            return bundle, reply["ipc_ms"], timings
        except AssumptionViolation as exc:
            clean, _ = self.close()
            exc.context["clean"] = clean
            raise
        except Exception as exc:
            clean, zombies = self.close()
            raise WorkerFailure("Invalid worker response or render output", clean, zombies) from exc


_pools = {}
_pools_lock = Lock()


def shared_pool(mode, docker_image, docker_host):
    key = mode, docker_image, docker_host
    with _pools_lock:
        if key not in _pools:
            _pools[key] = WarmWorkerPool(*key)
        return _pools[key]


@atexit.register
def close_cached_pools() -> None:
    with _pools_lock:
        pools = list(_pools.values())
        _pools.clear()
    with ExitStack() as stack:
        for pool in pools:
            stack.callback(pool.close)
