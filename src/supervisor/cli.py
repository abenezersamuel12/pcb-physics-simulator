"""Command line interface for the single-board simulator."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

from schemas.errors import FidelityMode, SimulatorError, Verdict
from schemas.facts_bundle import dumps_canonical_facts_bundle
from schemas.interfaces import SimulationRequestConfig
from supervisor.runner import simulate_board_bytes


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
    raw = args.board.read_bytes()
    if args.command == "simulate":
        if not 0 < args.timeout <= 1200.0:
            raise ValueError("timeout must be positive and at most 1200 seconds")
        config = SimulationRequestConfig(
            domain_fidelity=dict(args.domain_fidelity),
            parts_catalog_dir=args.parts_catalog,
            max_electrothermal_iters=args.max_electrothermal_iters,
            fidelity_mode=args.fidelity,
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

    # These two commands stop before field extraction.
    from geometry_compiler.compiler import compile_board, decode_board_ir

    board, token = decode_board_ir(raw, require_canonical_bytes=args.require_canonical)
    if args.command == "render":
        args.out_dir.mkdir(parents=True, exist_ok=True)
        canonical = compile_board(board, token, render_out_dir=str(args.out_dir.resolve()))
        print(json.dumps(sorted(set(canonical.render_artifacts))))
        return int(not canonical.render_artifacts)
    from buildability.checker import check_buildability

    facts = check_buildability(board, compile_board(board, token))
    print(facts.model_dump_json())
    return int(facts.overall_verdict != Verdict.VERIFIED)


def main(argv=None):
    args = _parser().parse_args(argv)
    try:
        return _run(args)
    except SimulatorError as exc:
        print(json.dumps(exc.to_dict()), file=sys.stderr)
    except (ImportError, OSError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
