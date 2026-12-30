"""Behavioral DC and transient fixtures for scanned, self-contained SPICE libraries."""

from pathlib import Path
import math
import re
import shutil
import subprocess
import tempfile
from typing import Literal

from schemas.errors import Verdict
from schemas.part_bundle import SpiceModelSpec, SourceProvenance
from .parts_query import read_source, receipt


def _closure(path, data):
    root = path.resolve().parent
    seen = set()
    files = []
    flags = set()
    lines = []

    def visit(p, raw):
        if p in seen:
            return
        seen.add(p)
        files.append(str(p.relative_to(root)))
        text = raw.decode("latin1")
        for hit in re.findall(r"(?i)\$CDNENCSTART|\x00", text):
            flags.add(hit.lower())
        for line in text.splitlines():
            # Strip PSpice comments from the actual deck as well as the scan.
            s = line.partition("$")[0].partition(";")[0].strip()
            if not s or s.startswith("*"):
                continue
            inc = re.fullmatch(r"""(?i)\.inc(?:lude)?\s+["']?([A-Za-z0-9_./+-]+)["']?""", s)
            if inc:
                name = Path(inc[1])
                target = (p.parent / name).resolve()
                if (
                    name.is_absolute()
                    or ".." in name.parts
                    or not target.is_relative_to(root)
                    or not target.is_file()
                ):
                    flags.add("unsafe include")
                else:
                    visit(target, target.read_bytes())
                continue
            if s.lower() == ".end":
                continue
            if s.startswith(".") and not re.match(r"(?i)^\.(subckt|ends|model|param|func)(\s|$)", s):
                flags.add("blocked directive " + s.split()[0])
            if re.search(r"[\\\x60]|^\+\s*\.", s):
                flags.add("unsafe expansion or file access")
            lines.append(s)

    visit(path.resolve(), data)
    deck = "\n".join(lines)
    logical = re.sub(r"\n\+\s*", " ", deck)
    for hit in re.findall(r"(?i)\.control\b|\b(?:shell|system|d_source|d_state|filesource)\b", logical):
        flags.add(hit.lower())
    if re.search(r"(?i)(?:\b(?:in|out)?file|_file)\s*=|\bpwl\b.*\bfile\b", logical):
        flags.add("file access")
    return deck, files, sorted(flags)


def _entry(text, symbol):
    logical = re.sub(r"\r?\n\+\s*", " ", text)
    for m in re.finditer(r"(?im)^\.(subckt|model)\s+([\w.+-]+)[ \t]+(.*)$", logical):
        if symbol and m[2].lower() != symbol.lower():
            continue
        if m[1].lower() == "subckt":
            pins = re.split(r"(?i)\s+(?:params:|\w+\s*=)", m[3])[0].split()
            return m[2], "X", len(pins)
        kind = re.match(r"\w+", m[3])
        if kind:
            return m[2], kind[0].upper(), 0
    return symbol or "unresolved", "", 0


_VALID_CATEGORIES = {"diode", "zener_tvs", "mosfet", "bjt", "shunt_ref", "ldo_reg", "opamp", "cm_choke"}


def _finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def _mos_models(text, name, kind):
    """Resolve only the selected device, allowing local models to shadow global ones."""
    global_models = {}
    local_models = {}
    instances = []
    scope = None
    name = name.casefold()
    for line in re.sub(r"\r?\n\+\s*", " ", text).casefold().splitlines():
        tokens = line.split()
        if not tokens:
            continue
        if tokens[0] == ".subckt" and len(tokens) > 1:
            scope = tokens[1]
        elif tokens[0] == ".ends":
            scope = None
        elif scope is None or (kind == "X" and scope == name):
            if model := re.match(r"\s*\.model\s+(\S+)\s+([np]mos|vdmos)\b(.*)", line):
                models = global_models if scope is None else local_models
                models[model[1]] = (model[2], model[3])
            elif scope is not None and tokens[0].startswith("m"):
                instances.append(tokens)
    if kind != "X":
        return [global_models[name]] if name in global_models else []
    models = global_models | local_models
    # VDMOS uses three terminals, conventional MOS devices include bulk.
    return [
        models[token]
        for device in instances
        if len(device) > 4 and device[1] != device[3]  # Exclude shorted D/S capacitance helpers.
        for index, token in enumerate(device[4:6], 4)
        if token in models and (models[token][0] == "vdmos") == (index == 4)
    ]


def _fixture(
    name,
    kind,
    n,
    category,
    text,
    expected_voltage_v=None,
    supply_rails_v=None,
    *,
    bidirectional=False,
    mosfet_channel=None,
    vin_v=None,
    breakdown_sweep_v=None,
):
    """Return deck, named observables and acceptance predicate, or hold."""

    def instance(tag, pins, device):
        return f"{'X' if kind == 'X' else device}{tag} {pins} {name}\n"

    if category == "cm_choke" and (kind, n) == ("X", 5):
        # Ports 1-2 and 3-4 are the windings, 5 is reference. Use separate
        # 1 A DC tests, then drive both windings in parallel with 1 A AC total.
        deck = (
            instance("a", "a 0 open1 0 0", "X")
            + instance("b", "open2 0 b 0 0", "X")
            + instance("cm", "cm 0 cm 0 0", "X")
            + "Ia 0 a DC 1\nIb 0 b DC 1\nIcm 0 cm DC 0 AC 1"
        )
        probes = {"r_dc_ohm": "v(a)", "r_dc_2_ohm": "v(b)", "z_cm_100mhz_ohm": "mag(v(cm))"}
        return (
            deck,
            probes,
            lambda m: (
                0 < m["r_dc_ohm"] <= 0.35
                and 0 < m["r_dc_2_ohm"] <= 0.35
                and abs(m["z_cm_100mhz_ohm"] - 90) <= 27
            ),
        )
    if category in ("diode", "zener_tvs") and (kind == "D" or (kind, n) == ("X", 2)):
        deck = instance("f", "f 0", "D") + instance("r", "r 0", "D")
        if category == "diode":
            return (
                deck + "If 0 f 10m\nVr r 0 -1",
                {"vf_v": "v(f)", "reverse_a": "i(vr)"},
                lambda m: 0.025 < m["vf_v"] < 3.5 and abs(m["reverse_a"]) < 1e-3,
            )
        # Sweep mirrored polarities with identical 1k ballasts and compare
        # both branches at the same current before naming either voltage.
        deck += "Vs drive 0 0\nRs drive r 1k\nEp pos 0 0 drive 1\nRp pos sense 1k\nVp sense f 0"

        def breakdown(m):
            v = -m["reverse_v"]
            pos = m.pop("positive_v")
            symmetric = min(pos, v) > 3 and 0.8 * v < pos < 1.2 * v
            if symmetric:
                m.update(pos_breakdown_v=pos, neg_breakdown_v=-v, bidirectional=1.0)
            elif 0.05 < pos < 1.8:
                m["vf_v"] = pos
            else:
                m["positive_v"] = pos
            return (
                1.2 < v <= (breakdown_sweep_v or 200)
                and 0.55 * v <= -m["knee_v"] <= v + 1e-4
                and (symmetric if bidirectional else "vf_v" in m)
            )

        return (
            deck,
            {
                "positive_v": "find v(f) when i(vp)=5m",
                "reverse_v": "find v(r) when i(vs)=5m",
                "knee_v": "find v(r) when i(vs)=1m",
            },
            breakdown,
        )
    if category == "mosfet" and (kind in ("NMOS", "PMOS", "VDMOS") or (kind, n) == ("X", 3)):
        models = _mos_models(text, name, kind)
        polarities = {
            device == "pmos" or (device == "vdmos" and bool(re.search(r"\bpchan\b", params)))
            for device, params in models
        }
        if mosfet_channel is None and len(polarities) > 1:
            return None
        pmos = mosfet_channel == "pmos" if mosfet_channel else (kind == "PMOS" or polarities == {True})
        sign = -1 if pmos else 1
        # VDMOS computes exp((Vgs - Vto)/Ksubthres). Stay inside
        # floating-point range without altering any model parameter.
        drive = 10
        for device, params in models:
            if device == "vdmos":
                values = {
                    k: float(v)
                    for k, v in re.findall(
                        r"\b(vto|ksubthres)\s*=\s*([+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?)(?=\s|\)|$)", params
                    )
                }
                if "vto" in values and values.get("ksubthres", 0) > 0:
                    drive = min(drive, abs(values["vto"]) + 600 * values["ksubthres"])
        gate = sign * drive
        bulk = " 0" if kind in ("NMOS", "PMOS") else ""
        deck = instance("on", "d g 0" + bulk, "M") + instance("off", "o 0 0" + bulk, "M")
        deck += f"Vg g 0 {gate:g}\nVdd dd 0 {sign}\nRon dd d 100\nVo o 0 {sign}"

        def switch(m):
            m["gate_v"] = gate
            m["rds_on_ohm"] = m["on_v"] * 100 / (sign - m["on_v"]) if m["on_v"] != sign else 0
            return 0 < sign * m["threshold_v"] < drive and 0 < m["rds_on_ohm"] < 20 and abs(m["off_a"]) < 1e-5

        return (
            deck,
            {
                "on_v": f"find v(d) at={gate:g}",
                "off_a": "find i(vo) at=0",
                "threshold_v": f"find v(g) when v(d)={0.9 * sign}",
            },
            switch,
        )
    if category == "bjt" and kind in ("NPN", "PNP"):
        sign = 1 if kind == "NPN" else -1
        deck = instance("dut", "c b 0", "Q") + f"Ib 0 b {sign * 100}u\nVc c 0 {sign * 5}"

        def gain(m):
            m["beta"] = -sign * m["supply_a"] / 1e-4
            return 5 < m["beta"] < 2000 and 0.25 < sign * m["base_v"] < 1.1

        return deck, {"supply_a": "i(vc)", "base_v": "v(b)"}, gain
    if (kind, n) == ("X", 3) and category in ("shunt_ref", "ldo_reg"):
        shunt = category == "shunt_ref"
        target = expected_voltage_v
        if type(target) not in (int, float) or not math.isfinite(target) or target <= 0:
            return None
        if not shunt and vin_v is None:
            return None
        low = vin_v if vin_v is not None else max(8, target + 3)
        if low <= target:
            raise ValueError("vin_v must exceed expected_voltage_v")
        deck = ""
        probes = {"vout_v": "v(out0)", "vout_high_v": "v(out1)"}
        # Vary line and load independently to avoid cancelling errors.
        for i, vin in enumerate((low, low * 1.1) if shunt else (low, low * 1.1, low)):
            out = f"out{i}"
            pins = f"{out} 0 {out}" if shunt else f"in{i} 0 {out}"
            deck += instance(str(i), pins, "X") + f"V{i} in{i} 0 {vin}\n"
            if shunt:
                deck += f"R{i} in{i} {out} {1000 if not i else 470}\n"
            else:
                deck += f"R{i} {out} 0 {target / (0.01 if i == 2 else 0.001)}\nC{i} {out} 0 1u\n"
        if not shunt:
            deck += "Istep out0 0 PULSE(0 9m 100u 1u 1u 200u 500u)\n"
            probes.update(load_v="v(out2)", step_v="find v(out0) at=290u", recovery_v="find v(out0) at=490u")
        return deck, probes, lambda m: all(abs(v - target) <= 0.05 * target for v in m.values())

    if category == "opamp" and (kind, n) == ("X", 5):
        if supply_rails_v is None:
            return None
        vpos, vneg = supply_rails_v
        mid = (vpos + vneg) / 2
        delta = (vpos - vneg) / 10
        deck = f"Vp p 0 {vpos:g}\nVn n 0 {vneg:g}\nVref ref 0 {mid}\n"
        probes = {"positive_supply_a": "i(vp)", "negative_supply_a": "i(vn)"}
        targets = {}
        for i, x in enumerate((mid - delta, mid + delta)):
            deck += f"Vin{i} in{i} 0 {x}\n"
            deck += instance(f"u{i}", f"in{i} o{i} p n o{i}", "X")
            deck += instance(f"i{i}", f"ref fb{i} p n inv{i}", "X")
            deck += f"Rin{i} in{i} fb{i} 10k\nRf{i} fb{i} inv{i} 20k\nRl{i} o{i} ref 10k\n"
            probes[f"follower{i}_v"] = f"v(o{i})"
            probes[f"inverting{i}_v"] = f"v(inv{i})"
            targets[f"follower{i}_v"] = x
            targets[f"inverting{i}_v"] = mid - 2 * (x - mid)
        return (
            deck,
            probes,
            lambda m: all(
                vneg < m[k] < vpos and abs(m[k] - v) <= min(0.05, delta * 0.1) for k, v in targets.items()
            ),
        )
    return None


def qualify_spice(
    path: str | Path,
    provenance: SourceProvenance | None = None,
    *,
    category: str = "",
    entry_symbol: str | None = None,
    expected_voltage_v: float | None = None,
    supply_rails_v: tuple[float, float] | list[float] | None = None,
    require_explicit_rails: bool = False,
    bidirectional: bool = False,
    mosfet_channel: Literal["nmos", "pmos"] | None = None,
    vin_v: float | None = None,
    breakdown_sweep_v: float | None = None,
    timeout_s: float = 15,
) -> SpiceModelSpec:
    """Qualify a declared fixture or a structurally recognized device.

    All opamp checks require documented rails. Regulators require an explicit
    target and input voltage. Only the pinned solver can promote a model.
    """
    if not isinstance(category, str) or (category != "" and category not in _VALID_CATEGORIES):
        raise ValueError("Invalid SPICE category")
    if mosfet_channel not in (None, "nmos", "pmos"):
        raise ValueError("Invalid mosfet_channel")
    if vin_v is not None and (not _finite(vin_v) or vin_v <= 0):
        raise ValueError("Invalid vin_v")
    if breakdown_sweep_v is not None and (
        not _finite(breakdown_sweep_v) or not 1.2 < breakdown_sweep_v <= 200
    ):
        raise ValueError("Invalid breakdown_sweep_v (maximum reverse voltage in volts)")
    if type(bidirectional) is not bool:
        raise ValueError("bidirectional must be a bool")
    if type(require_explicit_rails) is not bool:
        raise ValueError("require_explicit_rails must be a bool")
    if expected_voltage_v is not None and (not _finite(expected_voltage_v) or expected_voltage_v <= 0):
        raise ValueError("expected_voltage_v must be finite and positive")
    if supply_rails_v is not None and not (
        isinstance(supply_rails_v, (tuple, list))
        and len(supply_rails_v) == 2
        and all(_finite(v) for v in supply_rails_v)
        and supply_rails_v[0] > supply_rails_v[1]
    ):
        raise ValueError("supply_rails_v requires two finite voltages with positive rail above negative rail")
    path = Path(path)
    raw, source = read_source(path, provenance)
    text, files, flags = _closure(path, raw)
    # The first declaration in an included file may just be a helper.
    # Prefer the top-level entry before searching the expanded closure.
    if not entry_symbol:
        local_name, local_kind, _ = _entry(raw.decode("latin1"), None)
        if local_kind:
            entry_symbol = local_name
    name, kind, n = _entry(text, entry_symbol)
    if not category:
        category = {
            "D": "diode",
            "NPN": "bjt",
            "PNP": "bjt",
            "VDMOS": "mosfet",
            "NMOS": "mosfet",
            "PMOS": "mosfet",
        }.get(kind, "unknown")
        if kind == "X" and n == 3 and _mos_models(text, name, kind):
            category = "mosfet"
    measurements = {}
    version = "unavailable"

    def result(status, verdict):
        return SpiceModelSpec(
            model_provenance=source,
            subckt_name=name,
            transitive_closure_files=files,
            security_scan_passed=not flags,
            security_flags=flags,
            ngspice_version=version,
            behavioral_fixture=category,
            behavioral_measurements=measurements,
            qualification_status=status,
            verdict=verdict,
        )

    if flags:
        version = "not executed"
        return result("quarantined", Verdict.FAILED)
    binary = shutil.which("ngspice")
    # require_explicit_rails remains accepted for M1 callers. M2 always requires it.
    fixture = _fixture(
        name,
        kind,
        n,
        category,
        text,
        expected_voltage_v,
        supply_rails_v,
        bidirectional=bidirectional,
        mosfet_channel=mosfet_channel,
        vin_v=vin_v,
        breakdown_sweep_v=breakdown_sweep_v,
    )
    if not binary:
        return result("syntax_only_held", Verdict.INCONCLUSIVE)
    try:
        info = subprocess.run([binary, "--version"], timeout=timeout_s, capture_output=True)
        receipt(source, "version.txt", info.stdout + info.stderr)
        match = re.search(rb"(?i)\bngspice-[\w.+-]+", info.stdout + info.stderr)
        if not match or info.returncode:
            return result("syntax_only_held", Verdict.INCONCLUSIVE)
        version = match[0].decode()
        if version != "ngspice-44.2" or not fixture:
            return result("syntax_only_held", Verdict.INCONCLUSIVE)
        circuit, probes, check = fixture
        if category == "mosfet":
            # Sweep one extra step so rounding cannot exclude the last sample.
            gate = float(probes["on_v"].split("at=")[1])
            commands = [f"dc Vg 0 {gate * 1.002} {gate / 500}"]
        elif category == "zener_tvs":
            # The ballast drops 5 V at 5 mA. Sweep beyond the crossing
            # so ngspice can interpolate it even at the clamp limit.
            commands = [f"dc Vs 0 -{(breakdown_sweep_v or 200) + 10} -0.1"]
        elif category == "cm_choke":
            commands = ["op", "print v(a) v(b)", "ac lin 1 100meg 100meg", "print mag(v(cm))"]
        else:
            commands = ["op", *("print " + v for v in probes.values() if not v.startswith("find "))]
        if category == "opamp":
            # Allow dynamic macromodels to settle after the initial OP.
            commands = ["tran 2u 2m"]
            probes = {k: f"find {v} at=1.99m" for k, v in probes.items()}
        if category == "ldo_reg":
            commands.append("tran 1u 500u")
        analysis = "tran" if category in ("ldo_reg", "opamp") else "dc"
        commands.extend(f"meas {analysis} {k} {v}" for k, v in probes.items() if v.startswith("find "))
        control = "\n".join(commands)
        deck = f"B1 {category}\n{text}\n{circuit}\n.control\n{control}\nquit\n.endc\n.end\n".encode("latin1")
        receipt(source, "bench.cir", deck)
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "bench.cir").write_bytes(deck)
            run = subprocess.run(
                [binary, "-n", "-D", "ngbehavior=ltpsa", "-b", "bench.cir"],
                cwd=tmp,
                timeout=timeout_s,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
    except (OSError, subprocess.TimeoutExpired) as exc:
        receipt(source, "outage.txt", str(exc).encode())
        return result("syntax_only_held", Verdict.INCONCLUSIVE)
    receipt(source, "ngspice.log", run.stdout)
    output = run.stdout.decode("latin1")
    for key, expr in probes.items():
        match = re.search(
            r"(?im)^"
            + re.escape(key if expr.startswith("find ") else expr)
            + r"\s*=\s*([+\d.e-]+)(?:\s+at=.*)?\s*$",
            output,
        )
        if match and math.isfinite(value := float(match[1])):
            measurements[key] = value
    if (
        run.returncode
        or re.search(r"(?im)^\s*(?:fatal|error)\b|simulation(?:\(s\))? aborted", output)
        or len(measurements) != len(probes)
    ):
        return result("failed", Verdict.FAILED)
    if check(measurements):
        return result("pass_behavioral", Verdict.VERIFIED)
    return result("failed", Verdict.FAILED)
