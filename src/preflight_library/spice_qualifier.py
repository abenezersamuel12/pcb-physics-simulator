"""Finite DC fixtures for scanned, self-contained SPICE libraries."""

from pathlib import Path
import math
import re
import shutil
import subprocess
import tempfile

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


_VALID_CATEGORIES = {"diode", "zener_tvs", "mosfet", "bjt", "shunt_ref", "ldo_reg", "opamp"}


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
        for index, token in enumerate(device[4:6], 4)
        if token in models and (models[token][0] == "vdmos") == (index == 4)
    ]


def _fixture(
    name, kind, n, category, text, expected_voltage_v=None, supply_rails_v=None, *, bidirectional=False
):
    """Return deck, named observables and acceptance predicate, or hold."""

    def instance(tag, pins, device):
        return f"{'X' if kind == 'X' else device}{tag} {pins} {name}\n"

    if category in ("diode", "zener_tvs") and (kind == "D" or (kind, n) == ("X", 2)):
        deck = instance("f", "f 0", "D") + instance("r", "r 0", "D")
        if category == "diode":
            return (
                deck + "If 0 f 10m\nVr r 0 -1",
                {"vf_v": "v(f)", "reverse_a": "i(vr)"},
                lambda m: 0.025 < m["vf_v"] < 3.5 and abs(m["reverse_a"]) < 1e-3,
            )
        deck += "If 0 f 5m\nIr r 0 5m\nIl l 0 1m\n" + instance("l", "l 0", "D")

        def breakdown(m):
            v = -m["reverse_v"]
            return (
                1.2 < v < 400
                and 0.55 * v <= -m["knee_v"] <= v
                and (0.8 * v < m["vf_v"] < 1.2 * v if bidirectional else 0.05 < m["vf_v"] < 1.8)
            )

        return deck, {"vf_v": "v(f)", "reverse_v": "v(r)", "knee_v": "v(l)"}, breakdown
    if category == "mosfet" and (kind in ("NMOS", "PMOS", "VDMOS") or (kind, n) == ("X", 3)):
        polarities = {s.upper() for s in re.findall(r"(?im)^\.model\s+\S+\s+([np]mos)\b", text)}
        pchan = any(
            device == "vdmos" and re.search(r"\bpchan\b", params)
            for device, params in _mos_models(text, name, kind)
        )
        pmos = kind == "PMOS" or (kind == "X" and polarities == {"PMOS"}) or pchan
        sign = -1 if pmos else 1
        bulk = " 0" if kind in ("NMOS", "PMOS") else ""
        deck = instance("on", "d g 0" + bulk, "M") + instance("off", "o 0 0" + bulk, "M")
        deck += f"Vg g 0 {10 * sign}\nVdd dd 0 {sign}\nRon dd d 100\nVo o 0 {sign}"

        def switch(m):
            m["rds_on_ohm"] = m["on_v"] * 100 / (sign - m["on_v"]) if m["on_v"] != sign else 0
            return 0 < m["rds_on_ohm"] < 20 and abs(m["off_a"]) < 1e-5

        return deck, {"on_v": "v(d)", "off_a": "i(vo)"}, switch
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
        deck = ""
        for i, vin in enumerate((max(8, target + 3), max(12, target + 7))):
            out = f"out{i}"
            pins = f"{out} 0 {out}" if shunt else f"in{i} 0 {out}"
            deck += instance(str(i), pins, "X") + f"V{i} in{i} 0 {vin}\n"
            deck += f"R{i} in{i} {out} 1k\n" if shunt else f"R{i} {out} 0 500\n"
        return (
            deck,
            {"vout_v": "v(out0)", "vout_high_v": "v(out1)"},
            lambda m: all(abs(v - target) < 0.05 * target for v in m.values()),
        )
    if category == "opamp" and (kind, n) == ("X", 5):
        rails = (5.0, 0.0) if supply_rails_v is None else supply_rails_v
        if not isinstance(rails, (tuple, list)) or len(rails) != 2:
            return None
        if not all(type(v) in (int, float) and math.isfinite(v) for v in rails) or rails[0] <= rails[1]:
            return None
        vpos, vneg = rails
        deck = f"Vp p 0 {vpos:g}\nVn n 0 {vneg:g}\n"
        for i in (1, 2):
            deck += instance(str(i), f"in{i} o{i} p n o{i}", "X") + f"Vin{i} in{i} 0 {i}\nR{i} o{i} 0 10k\n"
        return (
            deck,
            {"v1": "v(o1)", "v2": "v(o2)"},
            lambda m: abs(m["v1"] - 1) < 0.05 and abs(m["v2"] - 2) < 0.05,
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
    timeout_s: float = 15,
) -> SpiceModelSpec:
    """Qualify a declared fixture or a structurally recognized device.

    Direct buffer checks default to +5 V and ground. Indexed qualification
    requires documented rails. Regulation checks always need an explicit target.
    """
    if not isinstance(category, str) or (category != "" and category not in _VALID_CATEGORIES):
        raise ValueError("Invalid SPICE category")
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
    fixture = None
    if not (category == "opamp" and require_explicit_rails and supply_rails_v is None):
        fixture = _fixture(
            name, kind, n, category, text, expected_voltage_v, supply_rails_v, bidirectional=bidirectional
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
        if not fixture:
            return result("syntax_only_held", Verdict.INCONCLUSIVE)
        circuit, probes, check = fixture
        prints = "\n".join("print " + v for v in probes.values())
        deck = f"B1 {category}\n{text}\n{circuit}\n.control\nop\n{prints}\nquit\n.endc\n.end\n".encode(
            "latin1"
        )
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
        match = re.search(r"(?im)^" + re.escape(expr) + r"\s*=\s*([+\d.e-]+)\s*$", output)
        if match and math.isfinite(value := float(match[1])):
            measurements[key] = value
    if (
        run.returncode
        or re.search(r"(?im)^\s*(?:fatal|error)\b|simulation aborted", output)
        or len(measurements) != len(probes)
    ):
        return result("failed", Verdict.FAILED)
    if check(measurements):
        return result("pass_behavioral", Verdict.VERIFIED)
    return result("failed", Verdict.FAILED)
