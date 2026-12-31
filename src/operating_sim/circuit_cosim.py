"""Signed DC rails, verified SPICE closures and IBIS DC load lines."""

import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
from collections import defaultdict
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
            cases.append(
                OperatingPointResult(
                    case_id=rail.rail_id, verdict=verdict, skip_reason=e.skip_reason, notes=e.notes
                )
            )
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
            # A zero-volt Kelvin reference sets no source-voltage ceiling.
            if (rail.max_ir_drop_mv is not None and drop > rail.max_ir_drop_mv / 1000) or (
                rail.source_voltage_mv != 0 and drop > abs(source)
            ):
                verdict = Verdict.FAILED
            # A Kelvin drop alone does not set a SPICE net voltage.
            if (
                e.verdict == Verdict.VERIFIED
                and rail.source_voltage_mv != 0
                and rail.supply_net_id != rail.return_net_id
            ):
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
                device_powers_w={"load": current * nodes["load"]}
                if drop is not None and rail.source_voltage_mv != 0
                else {},
                error_bounds=bounds("V", nodes.get("load", source), upstream),
                notes=notes,
            )
        )
    return cases, voltages


def circuit_case_id(c, endpoint=None):
    if endpoint is None:
        return f"spice:{c.refdes}"
    return f"ibis:{c.refdes}:{endpoint.component_name}:{endpoint.model_name}:{endpoint.pin_name}:{endpoint.corner}"


def _bindings(component, part, model, prefix, pins):
    """Return ordered groups of package numbers per instance, in deck header order."""
    ref = component.refdes
    header = [pin.casefold() for pin in pins]
    declared = [pin.casefold() for pin in model.subckt_terminals]
    # Only a qualified three-terminal MOS interface authorizes the internal bulk tie.
    tie_bulk = prefix == "M" and len(header) == 4 and declared == header[:3]
    if tie_bulk:
        header = declared
    require(len(set(header)) == len(header) and header, f"{ref}: invalid SPICE header")
    require(not declared or declared == header, f"{ref}: SPICE terminal metadata differs from deck")
    units = defaultdict(dict)
    require(model.pin_binding_verified and model.pin_bindings, f"{ref}: no verified SPICE pin binding")
    for binding in model.pin_bindings:
        unit = units[binding.unit_index]
        key = binding.subckt_terminal.casefold()
        ground = binding.reference_kind == "spice_ground_ref"
        require(
            key not in unit and bool(binding.package_pin_numbers) != ground,
            f"{ref}: ambiguous binding for {key}",
        )
        unit[key] = None if ground else binding.package_pin_numbers

    # A package-level subcircuit can name distinct terminals for each unit.
    # Repeated terminal sets instead instantiate one copy per explicit unit.
    keys = [key for unit in units.values() for key in unit]
    if len(set(keys)) == len(keys):
        units = {1: {k: v for unit in units.values() for k, v in unit.items()}}
    groups = defaultdict(set)
    physical = {}
    for pad in component.pads:
        if pad.is_nc:
            continue
        number = pad.pin_number
        identity = pad.logical_pin_group_id, pad.net_id
        require(physical.setdefault(number, identity) == identity, f"{ref}: conflicting pad {number}")
        groups[pad.logical_pin_group_id].add(number)
    instances = []
    mapped_pads = set()
    for index, unit in sorted(units.items()):
        require(set(unit) == set(header), f"{ref}: incomplete SPICE pin binding for unit {index}")
        instance = []
        unit_pads = set()
        for key in header:
            numbers = unit[key]
            if numbers is None:
                instance.append(None)  # Internal SPICE reference, no package contact.
                continue
            require(len(set(numbers)) == len(numbers), f"{ref}: duplicate package pin for {key}")
            require(set(numbers) <= physical.keys(), f"{ref}: missing or NC package pin for {key}")
            pads = set().union(*(groups[physical[n][0]] for n in numbers))
            nets = {physical[n][1] for n in pads}
            require(len(nets) == 1, f"{ref}: split nets on terminal {key}")
            # A series junction may serve different terminals on distinct units.
            require(unit_pads.isdisjoint(pads), f"{ref}: ambiguous SPICE pin for {key}")
            unit_pads |= pads
            mapped_pads |= pads
            instance.append((tuple(sorted(pads)), nets.pop()))
        require(instance not in instances, f"{ref}: duplicate SPICE unit binding")
        instances.append(instance)
    require(mapped_pads == physical.keys(), f"{ref}: unmapped non-NC SPICE pad")
    return instances, tie_bulk


def _has_physical_spice_stimulus(component, voltages) -> bool:
    nets = {p.net_id for p in component.pads if not p.is_nc and p.net_id != 0}
    return len({voltages[n] for n in nets if n in voltages}) >= 2


def _spice(component, part, model, voltages, binary, auxiliary=False):
    lines, prefix, pins = _closure(model)
    try:
        instances, tie_bulk = _bindings(component, part, model, prefix, pins)
        ports = [port for instance in instances for port in instance if port is not None]
        nets = [net for _, net in ports]
        require(
            0 not in nets and _has_physical_spice_stimulus(component, voltages),
            "Missing DC stimulus for SPICE model",
        )
    except AssumptionViolation as exc:
        if not auxiliary or exc.hypothesis_id != HypothesisId.H02:
            raise
        return OperatingPointResult(
            case_id=circuit_case_id(component),
            verdict=Verdict.INCONCLUSIVE,
            skip_reason=SkipReason.CIRCUIT_BINDING_UNAVAILABLE,
            notes=[exc.message],
        )
    probes = []
    for n in sorted(set(nets)):
        if n in voltages:
            lines.append(f"Vrail{n} n{n} 0 {voltages[n]:.17g}")
        probes.append(f"v(n{n})")
    for i, n in enumerate(nets):
        lines.append(f"Vs{i} n{n} p{i} 0")
    sensed = iter(f"p{i}" for i in range(len(ports)))
    for i, instance in enumerate(instances):
        terminals = ["0" if port is None else next(sensed) for port in instance]
        if tie_bulk:
            terminals.append(terminals[2])
        lines.append(" ".join([f"{prefix}dut{i}", *terminals, model.subckt_name]))
    values, notes = _solve(binary, lines, probes + [f"i(vs{i})" for i in range(len(nets))], SPICE_TOL)
    reltol, vntol, _ = SPICE_TOL
    node_count = len(set(nets))
    v = dict(zip(sorted(set(nets)), values[:node_count], strict=True))
    currents = defaultdict(float)
    nodes = {}
    for (numbers, net), current in zip(ports, values[node_count:], strict=True):
        # One sense source measures the total, never an invented per-pad split.
        currents[",".join(numbers)] += current
        nodes.update(dict.fromkeys(numbers, v[net]))
    require(
        all(math.isclose(v[n], voltages[n], rel_tol=reltol, abs_tol=vntol) for n in v if n in voltages),
        "SPICE operating point violates rail stimulus",
    )
    power = math.fsum(v[n] * i for n, i in zip(nets, values[node_count:], strict=True))
    peak = max(map(abs, v.values()))
    return OperatingPointResult(
        case_id=circuit_case_id(component),
        verdict=Verdict.VERIFIED,
        node_voltages_v=nodes,
        device_currents_a=currents,
        device_powers_w={component.refdes: power},
        error_bounds=bounds("V", peak, numerical=vntol + reltol * peak, hypothesis=HypothesisId.H02),
        notes=notes
        + [f"Isolated {prefix} instance at extracted load voltages", model.model_provenance.sha256]
        + (["Discrete MOS bulk tied to source"] if tie_bulk else []),
    )


def _drivers(component, part, board, fields):
    drivers = []
    for s in part.ibis_endpoints:
        label = f"{component.refdes}: IBIS {s.component_name}/{s.pin_name}"
        require(
            s.verdict == Verdict.VERIFIED
            and s.ibischk_executed
            and not s.ibischk_errors
            and s.vi_vt_consistency_passed,
            f"{label}: unqualified endpoint",
        )
        numbers = {pin.pin_number for pin in part.package_pin_map if pin.pin_name == s.pin_name}
        numbers.add(s.pin_name)
        pads = [p for p in component.pads if p.pin_number in numbers and not p.is_nc]
        if component.pads:
            require(
                len({(p.logical_pin_group_id, p.net_id) for p in pads}) == 1 and pads[0].net_id,
                f"{label}: missing or ambiguous pad",
            )
        if s.direction not in ("output", "io"):
            continue
        legacy = s.pullup_r_on_ohm is None and s.pulldown_r_on_ohm is None
        up = s.load_line_r_on_ohm if legacy else s.pullup_r_on_ohm
        require(
            up and (legacy or s.pulldown_r_on_ohm) and s.c_comp_f, f"{label}: incomplete driver load line"
        )
        net = pads[0].net_id if pads else None
        lines = [r for r in fields.si_lines if net and net in (r.net_id, r.companion_net_id)]
        routes = [r for r in board.contract.si_routes if net and net in (r.net_id, r.companion_net_id)]
        if lines or routes:
            require(
                len(lines) == 1
                and lines[0].verdict == Verdict.VERIFIED
                and lines[0].z0_ohm
                and math.isfinite(lines[0].z0_ohm)
                and (not routes or [r.route_id for r in routes] == [lines[0].route_id]),
                f"{label}: missing or ambiguous verified SI impedance",
            )
            load = lines[0].z0_ohm
            note = f"SI route {lines[0].route_id}, R_load={load:g} ohm"
        else:
            load, note = 50.0, "No matching SI route. Using 50 ohm load."
        drivers.append((s, up, load, note))
    return drivers


def _ibis(c, s, up, load, note, binary):
    lines = [
        f"Vcc vcc 0 {s.vcc_v:.17g}",
        f"Ron vcc pin {up:.17g}",
        f"Rload pin 0 {load:.17g}",
        f"Ccomp pin 0 {s.c_comp_f:.17g}",
    ]
    probes = ["v(pin)", "i(vcc)"]
    if s.power_clamp_vcc_minus_vpin_verified:
        lines.append("Eclamp clamp 0 vcc pin 1")
        probes.append("v(clamp)")
    down = s.pulldown_r_on_ohm
    if down is not None:
        lines.extend(
            [f"Vlow supply 0 {s.vcc_v:.17g}", f"Rlow supply low {load:.17g}", f"Rdown low 0 {down:.17g}"]
        )
        probes.extend(["v(low)", "i(vlow)"])
    (v, i, *extra), notes = _solve(binary, lines, probes, IBIS_TOL)
    notes.extend([note, f"High-state pullup {up:g} ohm, C_comp open at DC"])
    expected = s.vcc_v * load / (load + up)
    err = max(abs(v - expected), abs(v + load * i))
    nodes = {"pin": v}
    currents = {"load": -i}
    powers = {"load": -i * v, "driver": -i * (s.vcc_v - v)}
    if s.power_clamp_vcc_minus_vpin_verified:
        nodes["vcc_minus_vpin"] = extra.pop(0)
        err = max(err, abs(nodes["vcc_minus_vpin"] - (s.vcc_v - v)))
    else:
        notes.append("No verified POWER Clamp table. Driver load line only.")
    if down is not None:
        low, current = extra
        err = max(err, abs(low - s.vcc_v * down / (load + down)), abs(low + down * current))
        nodes["pin_low"] = low
        currents["load_low"] = -current
        powers.update(load_low=-current * (s.vcc_v - low), driver_low=-current * low)
        notes.append(f"Low-state pulldown {down:g} ohm")
    else:
        notes.append("Legacy single-resistance fixture. Low state unavailable.")
    reltol, vntol, _ = IBIS_TOL
    tol = vntol + reltol * s.vcc_v
    return OperatingPointResult(
        case_id=circuit_case_id(c, s),
        verdict=Verdict.VERIFIED if err <= tol else Verdict.FAILED,
        node_voltages_v=nodes,
        device_currents_a=currents,
        device_powers_w=powers,
        error_bounds=bounds("V", v, numerical=max(err, tol), hypothesis=HypothesisId.H02),
        notes=notes,
    )


def _spice_case(c, part, voltages, binary, auxiliary):
    require(verified(part, c.part_id), f"{c.refdes}: unverified circuit bundle")
    if auxiliary and not _has_physical_spice_stimulus(c, voltages):
        return OperatingPointResult(
            case_id=circuit_case_id(c),
            verdict=Verdict.SKIPPED,
            skip_reason=SkipReason.NOT_APPLICABLE_UNSTIMULATED,
            notes=["Unstimulated auxiliary SPICE candidate"],
        )
    eligible = [m for m in part.spice_models if m.verdict == Verdict.VERIFIED]
    require(len(eligible) == 1, "Expected exactly one verified SPICE model")
    model = eligible[0]
    require(
        model.qualification_status == "pass_behavioral"
        and model.security_scan_passed
        and not model.security_flags
        and _qualified_version(model.ngspice_version.strip()),
        f"{c.refdes}: behavioral SPICE qualification required",
    )
    return _spice(c, part, model, voltages, binary, auxiliary)


def evaluate_operating_points(
    board, field_model, *, parts=None, ngspice_bin="ngspice", contain_unrequested_errors: bool = False
) -> list[OperatingPointResult]:
    cases, voltages = _rails(board, field_model)
    ids = board.contract.spice_component_ids
    selected = set(ids) if ids is not None else None
    if selected is not None:
        require(selected <= {c.component_id for c in board.components}, "Unknown SPICE component")
    for c in sorted(board.components, key=lambda c: c.component_id):
        part = (parts or {}).get(c.part_id)
        requested = selected is not None and c.component_id in selected
        if requested or (selected is None and part and part.spice_models):
            auxiliary = selected is None and contain_unrequested_errors
            cases.append(_spice_case(c, part, voltages, ngspice_bin, auxiliary))
        if part and part.ibis_endpoints:
            require(verified(part, c.part_id), f"{c.refdes}: unverified circuit bundle")
            drivers = _drivers(c, part, board, field_model)
            cases.extend(_ibis(c, *driver, ngspice_bin) for driver in drivers)
    require(len(cases) == len({r.case_id for r in cases}), "Duplicate operating case")
    return cases
