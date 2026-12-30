"""Command line interface for the single-board simulator."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from schemas.errors import FidelityMode, InfraViolation, InfraViolationCode, SimulatorError, Verdict
from schemas.facts_bundle import dumps_canonical_facts_bundle
from schemas.interfaces import SimulationRequestConfig
from supervisor.runner import simulate_board_bytes
from supervisor.worker_pool import child_environment, reap


def _probe(code, *args):
    try:
        status = subprocess.run(
            [sys.executable, "-c", code, *args],
            timeout=20,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return status.returncode == 0
    except (subprocess.TimeoutExpired, OSError):
        return False


def doctor(include_m2=False):
    lib = os.getenv("CLIPPER2_LIB_PATH", "/opt/clipper2/libclipper2_nm.so")
    checks = {
        "clipper2": _probe("import ctypes,sys; ctypes.CDLL(sys.argv[1]).clipper2_boolean_polytree64", lib),
        "ngspice": bool(shutil.which("ngspice")),
        "ibischk7": bool(shutil.which(os.getenv("IBISCHK_BIN", "ibischk7"))),
    }
    modules = ["gmsh", "skfem", "skrf", "shapely", "pydantic", "PIL"]
    if include_m2:
        for key, binary in (("elmer", "ElmerSolver"), ("openems", "openEMS"), ("nf2ff", "nf2ff")):
            checks[key] = bool(shutil.which(binary))
        modules.extend(["palace_solver", "h5py"])
    for module in modules:
        checks[module] = _probe("import importlib,sys; importlib.import_module(sys.argv[1])", module)
    return checks


def _domain_mode(value):
    domain, _, mode = value.partition("=")
    if domain not in {"thermal", "si", "pi", "rf", "dc"} or mode not in FidelityMode:
        raise argparse.ArgumentTypeError("expected domain=mode, for example thermal=2d_only")
    return domain, FidelityMode(mode)


def _parser():
    parser = argparse.ArgumentParser(prog="pcb-sim")
    commands = parser.add_subparsers(required=True, dest="command")
    simulate = commands.add_parser("simulate")
    simulate.add_argument("board", type=Path)
    simulate.add_argument("--out", type=Path)
    simulate.add_argument("--telemetry", type=Path)
    simulate.add_argument("--render-dir")
    simulate.add_argument("--fidelity", choices=list(FidelityMode), default=FidelityMode.TWO_D_ONLY)
    simulate.add_argument(
        "--domain-fidelity", action="append", type=_domain_mode, default=[], metavar="DOMAIN=MODE"
    )
    simulate.add_argument("--parts-catalog")
    simulate.add_argument("--max-electrothermal-iters", type=int, default=12)
    simulate.add_argument("--via-polygon-sides", type=int, default=12)
    simulate.add_argument("--no-barrel-only", action="store_false", dest="barrel_only")
    simulate.add_argument("--adaptive-max-passes", type=int, default=4)
    simulate.add_argument("--convergence-tol", type=float, default=1e-3)
    simulate.add_argument("--electrothermal-tol-k", type=float, default=1e-3)
    simulate.add_argument("--damping-alpha", type=float, default=0.6)
    simulate.add_argument("--mode", choices=("inprocess", "subprocess", "docker"), default="subprocess")
    simulate.add_argument("--docker-image", default="blank-slate-pcb-sim:m1")
    simulate.add_argument("--docker-host")
    simulate.add_argument("--require-canonical", action="store_true")
    simulate.add_argument("--timeout", type=float, default=120.0)
    build = commands.add_parser("buildability")
    build.add_argument("board", type=Path)
    build.add_argument("--require-canonical", action="store_true")
    render = commands.add_parser("render")
    render.add_argument("board", type=Path)
    render.add_argument("--require-canonical", action="store_true")
    render.add_argument("--out-dir", required=True, type=Path)
    for command in (build, render):
        command.add_argument("--timeout", type=float, default=120.0)
    doctor_cmd = commands.add_parser("doctor")
    doctor_cmd.add_argument("--json", action="store_true")
    doctor_cmd.add_argument("--include-m2", action="store_true")
    return parser


def _run(args):
    if args.command == "doctor":
        checks = doctor(include_m2=args.include_m2)
        if args.json:
            print(json.dumps(checks, sort_keys=True))
        else:
            for key, available in checks.items():
                print(key, Verdict.VERIFIED if available else Verdict.FAILED)
        return int(not all(checks.values()))
    if not 0 < args.timeout <= 1200.0:
        raise ValueError("timeout must be positive and at most 1200 seconds")
    if args.command == "simulate":
        raw = args.board.read_bytes()
        config = SimulationRequestConfig(
            domain_fidelity=dict(args.domain_fidelity),
            parts_catalog_dir=args.parts_catalog,
            max_electrothermal_iters=args.max_electrothermal_iters,
            fidelity_mode=args.fidelity,
            via_polygon_sides=args.via_polygon_sides,
            barrel_only=args.barrel_only,
            adaptive_max_passes=args.adaptive_max_passes,
            convergence_tol=args.convergence_tol,
            electrothermal_tol_k=args.electrothermal_tol_k,
            damping_alpha=args.damping_alpha,
            render_out_dir=args.render_dir,
            timeout_s=args.timeout,
            require_canonical_bytes=args.require_canonical,
        )
        bundle, tel = simulate_board_bytes(
            raw,
            config=config,
            execution_mode=args.mode,
            docker_image=args.docker_image,
            docker_host=args.docker_host,
        )
        payload = dumps_canonical_facts_bundle(bundle)
        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_bytes(payload)
        else:
            print(payload.decode())
        if args.telemetry:
            args.telemetry.parent.mkdir(parents=True, exist_ok=True)
            args.telemetry.write_text(tel.model_dump_json(), encoding="utf-8")
        return int(bundle.overall_verdict != Verdict.VERIFIED)

    return _isolated_diagnostic(args)


def _isolated_diagnostic(args):
    command = [
        sys.executable,
        "-c",
        "from supervisor.cli import diagnostic_main; raise SystemExit(diagnostic_main())",
        args.command,
    ]
    if args.command == "render":
        command.append(f"--out-dir={args.out_dir}")
    if args.require_canonical:
        command.append("--require-canonical")
    command.extend(["--", str(args.board)])
    child = subprocess.Popen(
        command,
        start_new_session=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=child_environment(),
    )
    with child:
        try:
            out, err = child.communicate(timeout=args.timeout)
        except BaseException as exc:
            reap(child)
            if isinstance(exc, subprocess.TimeoutExpired):
                raise InfraViolation(
                    InfraViolationCode.IV_TIMEOUT, f"{args.command} deadline exceeded"
                ) from exc
            raise
    if child.returncode < 0:
        code = InfraViolationCode.IV_CONTAINER if child.returncode == -9 else InfraViolationCode.IV_OUTAGE
        raise InfraViolation(code, f"Diagnostic worker terminated by signal {-child.returncode}")
    sys.stdout.write(out)
    sys.stderr.write(err)
    return child.returncode


def diagnostic_main():
    return _guarded(_diagnostic, _parser().parse_args())


def _diagnostic(args):
    from geometry_compiler.compiler import compile_board_bytes

    directory = None
    if args.command == "render":
        args.out_dir.mkdir(parents=True, exist_ok=True)
        directory = str(args.out_dir.resolve())
    board, canonical = compile_board_bytes(
        args.board.read_bytes(),
        require_canonical_bytes=args.require_canonical,
        render_out_dir=directory,
        require_dc_witness=False,
    )
    witness = canonical.solver_views.dc_view.witness
    if not witness.passed or witness.shorts_delta != 0:
        print(
            f"WARNING: DC topology witness failed (shorts_delta={witness.shorts_delta}). "
            "Diagnostic output only.",
            file=sys.stderr,
        )
    if args.command == "render":
        print(json.dumps(sorted(set(canonical.render_artifacts))))
        return int(not canonical.render_artifacts)
    from buildability.checker import check_buildability

    facts = check_buildability(board, canonical)
    print(facts.model_dump_json())
    return int(facts.overall_verdict != Verdict.VERIFIED)


def main(argv=None):
    return _guarded(_run, _parser().parse_args(argv))


def _guarded(action, args):
    try:
        return action(args)
    except SimulatorError as exc:
        print(json.dumps(exc.to_dict()), file=sys.stderr)
    except (ImportError, OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
