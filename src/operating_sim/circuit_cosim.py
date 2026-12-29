"""Signed DC rails, verified SPICE closures and IBIS high-state DC load lines."""

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from schemas.coupled_state import OperatingPointResult
from schemas.errors import (
    AssumptionViolation,
    HypothesisId,
    InfraViolation,
    InfraViolationCode,
    SkipReason,
    Verdict,
)

from ._common import NUMERIC_ONLY, bounds, data_path, require, source_bytes, source_path, verified

# Fixed nonlinear OP tolerances. Sub-picovolt criteria destabilize some
# vendor TVS models. Keep the linear IBIS divider check separate.
SPICE_TOL = (1e-8, 1e-9, 1e-12)
IBIS_TOL = (1e-10, 1e-12, 1e-14)


def _qualified_version(version):
    m = re.search(r"(?i)(?:ngspice[- ]+|^)(\d+)(?:\.(\d+))?", version)
    if m and (int(m[1]), int(m[2] or 0)) >= (44, 2):
        return m[0]
    return None


def _solve(binary, lines, probes, tolerances):
    reltol, vntol, abstol = tolerances
    options = f".options reltol={reltol} vntol={vntol} abstol={abstol}"
    executable = shutil.which(binary)
    if not executable:
        raise InfraViolation(InfraViolationCode.IV_OUTAGE, f"ngspice unavailable: {binary}")
    deck = "\n".join(
        [
            "B5 DC operating point",
            *lines,
            options,
            ".control",
            "set numdgt=17",
            "op",
            *("print " + expr for expr in probes),
            "quit",
            ".endc",
            ".end",
            "",
        ]
    )
    with tempfile.TemporaryDirectory(prefix="b5-") as tmp:

        def run(*args):
            try:
                result = subprocess.run(
                    [str(Path(executable).resolve()), *args],
                    cwd=tmp,
                    timeout=15,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    env={**os.environ, "HOME": tmp, "LC_ALL": "C", "OMP_NUM_THREADS": "1"},
                )
            except subprocess.TimeoutExpired as exc:
                raise InfraViolation(InfraViolationCode.IV_TIMEOUT, "ngspice timeout") from exc
            except OSError as exc:
                raise InfraViolation(InfraViolationCode.IV_OUTAGE, "ngspice execution failed") from exc
            output = result.stdout.decode("latin1")
            require(
                result.returncode == 0
                and not re.search(r"(?im)^\s*(?:fatal|error|warning: singular)|simulation aborted", output),
                "ngspice rejected deck or failed to converge",
            )
            return output

        version = _qualified_version(run("--version").strip())
        require(version, "ngspice >=44.2 required")
        data = deck.encode("latin1")
        (Path(tmp) / "dc.cir").write_bytes(data)
        output = run("-n", "-D", "ngbehavior=ltpsa", "-b", "dc.cir")
    readings = []
    for expr in probes:
        values = re.findall(r"(?im)^" + re.escape(expr) + r"\s*=\s*([+\d.e-]+)\s*$", output)
        require(len(values) == 1 and math.isfinite(float(values[0])), f"Invalid ngspice probe {expr}")
        readings.append(float(values[0]))
    receipt = [
        version,
        options,
        "deck sha256=" + hashlib.sha256(data).hexdigest(),
        NUMERIC_ONLY,
    ]
    if "stepping" in output.lower():
        receipt.append("ngspice used convergence stepping. Low-current results may be tolerance sensitive.")
    if "unrecognized parameter" in output.lower():
        receipt.append("ngspice ignored unrecognized model parameters.")
    return readings, receipt


def _closure(spec):
    """Expand declared local includes only. Scan the actual bytes sent to ngspice."""
    root = source_path(spec.model_provenance).resolve()
    allowed = set(spec.transitive_closure_files)
    seen = set()
    lines = []
    # The frozen SPICE record names dependencies but only hashes the root.
    # Bind any additional bytes to the repository's immutable data manifest.
    dependencies = {}
    if allowed - {root.name}:
        manifest = data_path("manifest.json")
        try:
            entries = json.loads(manifest.read_bytes())["entries"]
            dependencies = {(manifest.parent / e["relpath"]).resolve(): e["sha256"] for e in entries}
        except (OSError, KeyError, ValueError) as exc:
            raise AssumptionViolation(HypothesisId.H02, "Missing SPICE dependency manifest") from exc

    def visit(path, data):
        name = path.relative_to(root.parent).as_posix()
        require(name not in seen, "Repeated SPICE include")
        seen.add(name)
        for raw in data.decode("latin1").splitlines():
            line = raw.partition("$")[0].partition(";")[0].strip()
            if not line or line.startswith("*") or line.lower() == ".end":
                continue
            inc = re.fullmatch(r"""(?i)\.inc(?:lude)?\s+["']?([\w./+-]+)["']?""", line)
            if inc:
                relative = Path(inc[1])
                child = (path.parent / relative).resolve()
                require(
                    not relative.is_absolute()
                    and ".." not in relative.parts
                    and child.is_relative_to(root.parent)
                    and child.relative_to(root.parent).as_posix() in allowed,
                    "Undeclared SPICE dependency",
                )
                try:
                    require(child in dependencies, "Unverified SPICE dependency")
                    child_data = child.read_bytes()
                    require(
                        hashlib.sha256(child_data).hexdigest() == dependencies[child],
                        "SPICE dependency digest mismatch",
                    )
                    visit(child, child_data)
                except OSError as exc:
                    raise AssumptionViolation(HypothesisId.H02, "Missing SPICE dependency") from exc
                continue
            require(
                not line.startswith(".")
                or line.split()[0].lower() in {".subckt", ".ends", ".model", ".param", ".func"},
                "Forbidden SPICE directive",
            )
            require(not re.search(r"[\\`\x00]|^\+\s*\.", line), "Unsafe SPICE expansion")
            lines.append(line)

    visit(root, source_bytes(spec.model_provenance))
    require(not allowed or seen == allowed | {root.name}, "SPICE closure differs from qualification")
    logical = re.sub(r"\n\+\s*", " ", "\n".join(lines))
    require(
        not re.search(
            r"(?i)\.control\b|\b(?:shell|system|d_source|d_state|filesource)\b|(?:file|_file)\s*=|\bpwl\b.*\bfile\b",
            logical,
        ),
        "Unsafe SPICE closure",
    )
    name = spec.subckt_name
    require(re.fullmatch(r"[A-Za-z0-9_.+-]+", name), "Invalid SPICE symbol")
    declarations = re.findall(r"(?im)^\.(subckt|model)[ \t]+" + re.escape(name) + r"[ \t]+(.+)$", logical)
    require(len(declarations) == 1, f"Expected a unique SPICE declaration for {name}")
    declaration, header = declarations[0]
    if declaration.lower() == "subckt":
        pins = re.split(r"(?i)\s+(?:params:|\w+\s*=)", header)[0].split()
        return lines, "X", pins
    kind = re.split(r"[\s(]", header.strip(), maxsplit=1)[0].upper()
    primitives = {
        "D": ("D", ["A", "K"]),
        "NPN": ("Q", ["C", "B", "E"]),
        "PNP": ("Q", ["C", "B", "E"]),
        "NMOS": ("M", ["D", "G", "S", "B"]),
        "PMOS": ("M", ["D", "G", "S", "B"]),
        "VDMOS": ("M", ["D", "G", "S"]),
    }
    require(kind in primitives, f"Unsupported SPICE primitive {kind}")
    prefix, pins = primitives[kind]
    return lines, prefix, pins


def _rails(board, field_model):
    cases = []
    extracted = {r.rail_id: r for r in field_model.dc_rails}
    contracts = board.contract.dc_rails
    require(
        len(extracted) == len(field_model.dc_rails)
        and len({r.rail_id for r in contracts}) == len(contracts)
        and extracted.keys() <= {r.rail_id for r in contracts},
        "Unknown or duplicate DC rail",
    )
    voltages = {}
    for rail in contracts:
        e = extracted.get(rail.rail_id)
        source = rail.source_voltage_mv / 1000
        current = math.copysign(rail.load_current_ua / 1e6, source)
        notes = []
        if e:
            require(
                (e.supply_net_id, e.return_net_id) == (rail.supply_net_id, rail.return_net_id)
                and math.isclose(e.load_current_a, abs(current)),
                f"{rail.rail_id}: mismatched DC extraction",
            )
        verdict = e.verdict if e else Verdict.INCONCLUSIVE
        if verdict == Verdict.SKIPPED:
            require(
                e.skip_reason != SkipReason.NONE, f"{rail.rail_id}: missing skip reason", HypothesisId.H07
            )
            cases.append(OperatingPointResult(case_id=rail.rail_id, verdict=verdict, notes=e.notes))
            continue
        nodes = {"source": source}
        drop = None
        if e and e.voltage_drop_v is not None:
            drop = e.voltage_drop_v
        elif e and e.loop_resistance_ohm is not None:
            drop = abs(current) * e.loop_resistance_ohm
        if drop is None:
            require(verdict != Verdict.VERIFIED, f"{rail.rail_id}: missing loop resistance or voltage drop")
            notes.append("Source only. Load voltage unavailable.")
        else:
            nodes["load"] = source - math.copysign(drop, source)
            if (rail.max_ir_drop_mv is not None and drop > rail.max_ir_drop_mv / 1000) or drop > abs(source):
                verdict = Verdict.FAILED
            if e.verdict == Verdict.VERIFIED:
                for net, v in ((rail.supply_net_id, nodes["load"]), (rail.return_net_id, 0.0)):
                    require(net not in voltages or voltages[net] == v, "Conflicting DC net excitations")
                    voltages[net] = v
        upstream = e.voltage_drop_error_bounds if e else None
        if upstream is None:
            notes.append(NUMERIC_ONLY)
        cases.append(
            OperatingPointResult(
                case_id=rail.rail_id,
                verdict=verdict,
                node_voltages_v=nodes,
                device_currents_a={"load": current},
                device_powers_w={"load": current * nodes["load"]} if drop is not None else {},
                error_bounds=bounds("V", nodes.get("load", source), upstream),
                notes=notes,
            )
        )
    return cases, voltages


def circuit_case_id(c, endpoint=None):
    if endpoint is None:
        return f"spice:{c.refdes}"
    return f"ibis:{c.refdes}:{endpoint.component_name}:{endpoint.model_name}:{endpoint.pin_name}:{endpoint.corner}"


def _spice(component, model, voltages, binary):
    lines, prefix, pins = _closure(model)
    pads = {p.pin_number: p.net_id for p in component.pads if not p.is_nc}
    # Conventional MOS has a fourth bulk terminal. A three-terminal
    # discrete device ties bulk to source. VDMOS is already three-terminal.
    tie_bulk = prefix == "M" and len(pins) == 4 and len(pads) == 3
    if tie_bulk:
        pins = pins[:3]
    require(len(pads) == len(pins) and len(set(pins)) == len(pins), "SPICE pin count mismatch")
    # A named header maps by name. Numbered package pins otherwise follow
    # the declared subcircuit order, with no guessed supply or return.
    order = pins if set(pins) == pads.keys() else [str(i + 1) for i in range(len(pins))]
    require(set(order) == pads.keys(), "Ambiguous SPICE pin binding")
    nets = [pads[n] for n in order]
    require(0 not in nets and any(n in voltages for n in nets), "Missing DC stimulus for SPICE model")
    probes = []
    for n in sorted(set(nets)):
        if n in voltages:
            lines.append(f"Vrail{n} n{n} 0 {voltages[n]:.17g}")
        probes.append(f"v(n{n})")
    for i, n in enumerate(nets):
        lines.append(f"Vs{i} n{n} p{i} 0")
    terminals = [f"p{i}" for i in range(len(nets))]
    if tie_bulk:
        terminals.append(terminals[2])
    lines.append(" ".join([prefix + "dut", *terminals, model.subckt_name]))
    values, notes = _solve(binary, lines, probes + [f"i(vs{i})" for i in range(len(nets))], SPICE_TOL)
    reltol, vntol, _ = SPICE_TOL
    node_count = len(set(nets))
    v = dict(zip(sorted(set(nets)), values[:node_count], strict=True))
    currents = dict(zip(order, values[node_count:], strict=True))
    require(
        all(math.isclose(v[n], voltages[n], rel_tol=reltol, abs_tol=vntol) for n in v if n in voltages),
        "SPICE operating point violates rail stimulus",
    )
    power = math.fsum(v[pads[p]] * currents[p] for p in order)
    peak = max(map(abs, v.values()))
    return OperatingPointResult(
        case_id=circuit_case_id(component),
        verdict=Verdict.VERIFIED,
        node_voltages_v={p: v[pads[p]] for p in order},
        device_currents_a=currents,
        device_powers_w={component.refdes: power},
        error_bounds=bounds("V", peak, numerical=vntol + reltol * peak, hypothesis=HypothesisId.H02),
        notes=notes
        + [f"Isolated {prefix} instance at extracted load voltages", model.model_provenance.sha256]
        + (["Discrete MOS bulk tied to source"] if tie_bulk else []),
    )


def _drivers(component, endpoints):
    # Validate even non-drivers before selecting the high-state fixtures.
    drivers = []
    for s in endpoints:
        require(
            s.verdict == Verdict.VERIFIED
            and s.ibischk_executed
            and not s.ibischk_errors
            and s.vi_vt_consistency_passed,
            f"{component.refdes}: unqualified IBIS endpoint {s.component_name}/{s.pin_name}",
        )
        if s.direction in ("output", "io"):
            require(s.load_line_r_on_ohm and s.c_comp_f, f"{component.refdes}: incomplete driver load line")
            drivers.append(s)
    return drivers


def _ibis(c, s, binary):
    lines = [
        f"Vcc vcc 0 {s.vcc_v:.17g}",
        f"Ron vcc pin {s.load_line_r_on_ohm:.17g}",
        "Rload pin 0 50",
        f"Ccomp pin 0 {s.c_comp_f:.17g}",
    ]
    probes = ["v(pin)", "i(vcc)"]
    if s.power_clamp_vcc_minus_vpin_verified:
        lines.append("Eclamp clamp 0 vcc pin 1")
        probes.append("v(clamp)")
    (v, i, *clamp), notes = _solve(binary, lines, probes, IBIS_TOL)
    expected = s.vcc_v * 50 / (50 + s.load_line_r_on_ohm)
    err = max(abs(v - expected), abs(v + 50 * i))
    nodes = {"pin": v}
    if clamp:
        nodes["vcc_minus_vpin"] = clamp[0]
        err = max(err, abs(clamp[0] - (s.vcc_v - v)))
    else:
        notes.append("No verified POWER Clamp table. Driver load line only.")
    reltol, vntol, _ = IBIS_TOL
    tol = vntol + reltol * s.vcc_v
    return OperatingPointResult(
        case_id=circuit_case_id(c, s),
        verdict=Verdict.VERIFIED if err <= tol else Verdict.FAILED,
        node_voltages_v=nodes,
        device_currents_a={"load": -i},
        device_powers_w={"load": -i * v, "driver": -i * (s.vcc_v - v)},
        error_bounds=bounds("V", v, numerical=max(err, tol), hypothesis=HypothesisId.H02),
        notes=notes + ["High-state DC load line, C_comp open at DC"],
    )


def evaluate_operating_points(
    board, field_model, *, parts=None, ngspice_bin="ngspice"
) -> list[OperatingPointResult]:
    cases, voltages = _rails(board, field_model)
    for c in sorted(board.components, key=lambda c: c.component_id):
        part = (parts or {}).get(c.part_id)
        if not part or not (part.spice_models or part.ibis_endpoints):
            continue
        require(verified(part, c.part_id), f"{c.refdes}: unverified circuit bundle")
        drivers = _drivers(c, part.ibis_endpoints)
        if part.spice_models:
            require(len(part.spice_models) == 1, "Ambiguous SPICE model selection")
            model = part.spice_models[0]
            require(
                model.qualification_status == "pass_behavioral"
                and model.verdict == Verdict.VERIFIED
                and model.security_scan_passed
                and not model.security_flags
                and _qualified_version(model.ngspice_version.strip()),
                f"{c.refdes}: behavioral SPICE qualification required",
            )
            if not shutil.which(ngspice_bin):
                raise InfraViolation(InfraViolationCode.IV_OUTAGE, "ngspice unavailable")
            cases.append(_spice(c, model, voltages, ngspice_bin))
        cases.extend(_ibis(c, s, ngspice_bin) for s in drivers)
    require(len(cases) == len({r.case_id for r in cases}), "Duplicate operating case")
    return cases
