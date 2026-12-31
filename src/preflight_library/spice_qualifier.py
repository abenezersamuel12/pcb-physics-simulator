"""Behavioral DC and transient fixtures for scanned, self-contained SPICE libraries."""

from pathlib import Path
import hashlib
import math
import re
import shutil
import subprocess
import tempfile
from typing import Literal

from schemas.errors import Verdict
from schemas.part_bundle import SpiceModelSpec, SourceProvenance, PackagePinSpec, SubcktPinBinding
from .parts_query import read_source, receipt


def _closure(path, data):
    root = path.resolve().parent
    files = {}
    flags = set()
    lines = []

    def visit(p, raw):
        relative = p.relative_to(root).as_posix()
        if relative in files:
            return
        files[relative] = hashlib.sha256(raw).hexdigest()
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
            header = re.split(r"(?i)(?:^|\s)(?:params\s*:|[\w.]+\s*=)", m[3])[0]
            return m[2], "X", header.replace(",", " ").strip(" ()\t").split()
        kind = re.match(r"\w+", m[3])
        if kind:
            device = kind[0].upper()
            return m[2], device, list(_MODEL_PINS.get(device, ()))
    return symbol or "unresolved", "", []


_MODEL_PINS = {"D": "AK", "NPN": "CBE", "PNP": "CBE", "NMOS": "DGS", "PMOS": "DGS", "VDMOS": "DGS"}

# Each row is the electrical order used by the fixture, never a package pin order.
_DIODE = {"anode": ("a",), "cathode": ("k", "c")}
_ROLES = {
    "diode": _DIODE,
    "zener_tvs": _DIODE,
    # Symmetric suppressors have two interchangeable ends, no physical cathode.
    "bidirectional_tvs": {"terminal_1": ("t1", "anode1"), "terminal_2": ("t2", "anode2")},
    "mosfet": {"drain": ("d",), "gate": ("g",), "source": ("s",)},
    "bjt": {"collector": ("c",), "base": ("b",), "emitter": ("e",)},
    "ldo_reg": {"input": ("in", "vin"), "ground": ("gnd", "g"), "output": ("out", "vout")},
    "shunt_ref": {"cathode": ("k",), "anode": ("a",), "reference": ("ref", "r")},
    "cm_choke": {
        "winding1_in": ("w1_in", "1a"),
        "winding1_out": ("w1_out", "1b"),
        "winding2_in": ("w2_in", "2a"),
        "winding2_out": ("w2_out", "2b"),
        "ground_ref": ("gnd", "gnd_ref", "ref"),
    },
    "opamp": {
        "non_inverting": ("in+", "+in", "plus", "noninverting", "noninvertinginput"),
        "inverting": ("in-", "-in", "minus", "invertinginput"),
        "positive_supply": ("vcc", "vdd", "v+", "vs+", "vcc+", "p"),
        "negative_supply": ("vee", "vss", "v-", "vs-", "vcc-", "n", "gnd", "ground"),
        "output": ("out", "vout"),
    },
}


def _role(category, value):
    key = value.casefold().replace(" ", "").replace("_", "")
    for role, names in _ROLES.get(category, {}).items():
        if key == role.replace("_", "") or any(key == n.replace("_", "") for n in names):
            return role
    return None


def _terminal_roles(category, terminals, declared):
    if declared and set(declared) != set(terminals):
        raise ValueError("terminal_roles must cover exactly the selected subcircuit terminals")
    roles = []
    for terminal in terminals:
        known = _role(category, terminal)
        role = _role(category, declared[terminal]) if declared else known
        if declared and role is None:
            raise ValueError(f"Unrecognized terminal_roles value for {terminal}: {declared[terminal]!r}")
        if known and role != known:
            raise ValueError(f"terminal_roles conflicts with {terminal}")
        if role == "ground_ref" and not declared:
            return []
        roles.append(role)
    expected = _ROLES.get(category, {})
    if len(set(map(str.casefold, terminals))) != len(terminals):
        return []
    return roles if len(roles) == len(expected) and set(roles) == set(expected) else []


def _bindings(category, terminals, roles, package_pin_map, pin_count):
    """Require a complete, non-overlapping physical map before emitting any bindings."""
    if not roles or not package_pin_map:
        return []
    pins = [PackagePinSpec.model_validate(p) for p in package_pin_map]
    if pin_count is not None and pin_count != len(pins):
        return []
    if len({p.pin_number.strip().casefold() for p in pins}) != len(pins):
        return []
    by_role = {}
    junction = None
    for pin in pins:
        if pin.role.casefold() in {"nc", "no_connect", "not_connected"}:
            continue
        name = pin.pin_name
        if category == "diode" and pin.role == "series_junction":
            # Explicit K1/A2 pad of a series pair. Never infer a second die
            # from a lone two-terminal model or from the package lead count.
            if junction or pin.unit_index != 1 or len(pins) != 3:
                return []
            junction = pin
            continue
        if category == "opamp":
            # Unit membership must be declared, never inferred from a name alone.
            name = name.removeprefix(str(pin.unit_index))
        named = _role(category, name)
        role = _role(category, pin.role) or named
        if not role or role == "ground_ref" or (named and named != role):
            return []
        by_role.setdefault((pin.unit_index, role), []).append(pin)
    if junction:
        if set(by_role) != {(1, "anode"), (2, "cathode")}:
            return []
        by_role[1, "cathode"] = by_role[2, "anode"] = [junction]
    units = {idx for idx, _ in by_role}
    if not units or units != set(range(1, len(units) + 1)):
        return []
    if len(units) > 1 and category not in ("opamp", "diode", "zener_tvs"):
        return []
    shared = {"positive_supply", "negative_supply"} if category == "opamp" else set()
    if category in ("diode", "zener_tvs"):
        # A common anode/cathode has a single physical pad across declared units.
        shared = {r for r in roles if sum(role == r for _, role in by_role) == 1}
    bindings = []
    used = set()
    for unit in sorted(units):
        for terminal, role in zip(terminals, roles):
            if category == "cm_choke" and role == "ground_ref":
                bindings.append(
                    SubcktPinBinding(
                        subckt_terminal=terminal,
                        role=role,
                        package_pin_numbers=[],
                        reference_kind="spice_ground_ref",
                        unit_index=unit,
                    )
                )
                continue
            group = by_role.get((unit, role))
            if not group and role in shared:
                group = by_role.get((1, role))
            if not group:
                return []
            if len(group) > 1 and not (
                category == "mosfet"
                and role in ("drain", "source")
                and len({p.pin_name.casefold() for p in group}) == 1
            ):
                return []
            numbers = [p.pin_number for p in group]
            used.update(numbers)
            bindings.append(
                SubcktPinBinding(
                    subckt_terminal=terminal, role=role, package_pin_numbers=numbers, unit_index=unit
                )
            )
    return bindings if used == {p.pin_number for group in by_role.values() for p in group} else []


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
    roles=None,
    expected_z_cm_ohm=None,
    test_freq_hz=1e8,
    max_r_dc_ohm=None,
    vgs_test_v=None,
    rds_on_max_ohm=20.0,
    if_test_a=0.01,
    vf_max_v=3.5,
    beta_max=2000.0,
    load_current_a=0.01,
):
    """Return deck, named observables and acceptance predicate, or hold."""

    def instance(tag, pins, device):
        if roles and kind == "X":
            order = "bidirectional_tvs" if category == "zener_tvs" and bidirectional else category
            nodes = dict(zip(_ROLES[order], pins.split(), strict=True))
            pins = " ".join(nodes[r] for r in roles)
        return f"{'X' if kind == 'X' else device}{tag} {pins} {name}\n"

    if category == "cm_choke" and (kind, n) == ("X", 5):
        if not expected_z_cm_ohm or not max_r_dc_ohm:
            return None
        # Short each winding separately for a 1 V inter-winding isolation test.
        # Use the same 1 A total drive for parallel aiding and opposing windings.
        deck = (
            instance("a", "a 0 open1 0 0", "X")
            + instance("b", "open2 0 b 0 0", "X")
            + instance("iso", "hi hi lo lo 0", "X")
            + instance("cm", "cm 0 cm 0 0", "X")
            + instance("dm", "dm 0 0 dm 0", "X")
            + "Vbias hi 0 1\nViso lo 0 0\nIa 0 a DC 1\nIb 0 b DC 1\n"
            + "Icm 0 cm DC 0 AC 1\nIdm 0 dm DC 0 AC 1"
        )
        z_key = "z_cm_100mhz_ohm" if test_freq_hz == 1e8 else "z_cm_ohm"
        probes = {
            "r_dc_ohm": "v(a)",
            "r_dc_2_ohm": "v(b)",
            "isolation_a": "i(viso)",
            "z_cm_100mhz_ohm": "mag(v(cm))",
            "z_dm_100mhz_ohm": "mag(v(dm))",
        }
        if test_freq_hz != 1e8:
            probes[z_key] = "z_test"
        return (
            deck,
            probes,
            lambda m: (
                0 < m["r_dc_ohm"] <= max_r_dc_ohm
                and 0 < m["r_dc_2_ohm"] <= max_r_dc_ohm
                and abs(m["isolation_a"]) <= 1e-7  # At least 10 megohms at 1 V.
                and m["z_cm_100mhz_ohm"] >= 5 * m["z_dm_100mhz_ohm"] > 0
                and abs(m[z_key] - expected_z_cm_ohm) <= 0.30 * expected_z_cm_ohm
            ),
        )
    if category in ("diode", "zener_tvs") and (kind == "D" or (kind, n) == ("X", 2)):
        deck = instance("f", "f 0", "D") + instance("r", "r 0", "D")
        if category == "diode":
            return (
                deck + f"If 0 f {if_test_a}\nVr r 0 -1",
                {"vf_v": "v(f)", "reverse_a": "i(vr)"},
                lambda m: 0.025 < m["vf_v"] <= vf_max_v and abs(m["reverse_a"]) < 1e-3,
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
        drive = abs(vgs_test_v) if vgs_test_v is not None else 10.0
        for device, params in models:
            if device == "vdmos":
                values = {
                    k: float(v)
                    for k, v in re.findall(
                        r"\b(vto|ksubthres)\s*=\s*([+-]?(?:\d+\.?\d*|\.\d+)(?:e[+-]?\d+)?)(?=\s|\)|$)", params
                    )
                }
                if "vto" in values and values.get("ksubthres", 0) > 0:
                    safe = abs(values["vto"]) + 600 * values["ksubthres"]
                    if vgs_test_v is not None and drive > safe:
                        return None
                    drive = min(drive, safe)
        gate = sign * drive
        bulk = " 0" if kind in ("NMOS", "PMOS") else ""
        deck = instance("on", "d g 0" + bulk, "M") + instance("off", "o 0 0" + bulk, "M")
        deck += f"Vg g 0 {gate:g}\nVdd dd 0 {sign}\nRon dd d 100\nVo o 0 {sign}"

        def switch(m):
            m["gate_v"] = gate
            m["rds_on_ohm"] = m["on_v"] * 100 / (sign - m["on_v"]) if m["on_v"] != sign else 0
            return (
                0 < sign * m["threshold_v"] < drive
                and 0 < m["rds_on_ohm"] <= rds_on_max_ohm
                and abs(m["off_a"]) < 1e-5
            )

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
            return 5 < m["beta"] <= beta_max and 0.25 < sign * m["base_v"] < 1.1

        return deck, {"supply_a": "i(vc)", "base_v": "v(b)"}, gain
    if (kind, n) == ("X", 3) and category in ("shunt_ref", "ldo_reg"):
        shunt = category == "shunt_ref"
        target = expected_voltage_v
        if type(target) not in (int, float) or not math.isfinite(target) or target <= 0:
            return None
        if not shunt and vin_v is None:
            return None
        low = vin_v if vin_v is not None else max(8, 2 * target + 3)
        if low <= target:
            raise ValueError("vin_v must exceed expected_voltage_v")
        deck = ""
        probes = {"vout_v": "v(out0)", "vout_high_v": "v(out1)"}
        # Vary line and load independently to avoid cancelling errors.
        for i, vin in enumerate((low, low * 1.1, low)):
            out = f"out{i}"
            pins = f"k{i} 0 ref{i}" if shunt else f"in{i} 0 {out}"
            deck += instance(str(i), pins, "X") + f"V{i} in{i} 0 {vin}\n"
            if shunt:
                # The third circuit ties REF directly to the output (unity gain).
                sense = out if i == 2 else f"div{i}"
                if i != 2:
                    deck += f"Rtop{i} {out} div{i} 10k\nRbot{i} div{i} 0 10k\n"
                # Sense only current entering the DUT, excluding the divider branch.
                deck += (
                    f"R{i} in{i} {out} {1000 if not i else 470}\n"
                    f"Vk{i} {out} k{i} 0\nVref{i} {sense} ref{i} 0\n"
                )
                probes[f"iref{i}_a"] = f"i(vref{i})"
                probes[f"ik{i}_a"] = f"i(vk{i})"
            else:
                deck += f"R{i} {out} 0 {target / (load_current_a if i == 2 else load_current_a / 10)}\nC{i} {out} 0 1u\n"
        if shunt:
            probes["vout_unity_v"] = "v(out2)"

            def regulated(m):
                return all(
                    (ratio == 1 or 2.0 <= m[key] <= 12.0)
                    and abs(m[key] - ratio * target) <= 0.05 * ratio * target
                    and m[f"ik{i}_a"] > 0
                    and abs(m[f"iref{i}_a"]) < min(50e-6, 0.1 * abs(m[f"ik{i}_a"]))
                    for i, (key, ratio) in enumerate((("vout_v", 2), ("vout_high_v", 2), ("vout_unity_v", 1)))
                )

            return deck, probes, regulated
        deck += f"Istep out0 0 PULSE(0 {load_current_a * 0.9} 100u 1u 1u 200u 500u)\n"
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
            # A static high-gain model can solve even a positive feedback loop.
            # Exercise the sign independently with both open-loop polarities.
            deck += instance(f"sign{i}", f"in{i} ref p n sign{i}", "X")
            probes[f"sign{i}_v"] = f"v(sign{i})"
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
            lambda m: m["sign0_v"] < mid < m["sign1_v"]
            and all(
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
    package_pin_map: list[PackagePinSpec | dict] | None = None,
    pin_count: int | None = None,
    terminal_roles: dict[str, str] | None = None,
    expected_z_cm_ohm: float | None = None,
    test_freq_hz: float = 1e8,
    max_r_dc_ohm: float | None = None,
    vgs_test_v: float | None = None,
    rds_on_max_ohm: float = 20.0,
    if_test_a: float = 0.01,
    vf_max_v: float = 3.5,
    beta_max: float = 2000.0,
    load_current_a: float = 0.01,
    timeout_s: float = 15,
) -> SpiceModelSpec:
    """Qualify a declared fixture or a structurally recognized device.

    All opamp checks require documented rails. Regulators require an explicit
    target and input voltage. Only the pinned solver can promote a model.
    """
    biases = dict(
        test_freq_hz=test_freq_hz,
        rds_on_max_ohm=rds_on_max_ohm,
        if_test_a=if_test_a,
        vf_max_v=vf_max_v,
        beta_max=beta_max,
        load_current_a=load_current_a,
    )
    for key, value in (("expected_z_cm_ohm", expected_z_cm_ohm), ("max_r_dc_ohm", max_r_dc_ohm)):
        if value is not None:
            biases[key] = value
    for key, value in biases.items():
        if not _finite(value) or value <= 0:
            raise ValueError(f"{key} must be finite and positive")
    if vgs_test_v is not None and (not _finite(vgs_test_v) or not vgs_test_v):
        raise ValueError("vgs_test_v must be finite and nonzero")
    if pin_count is not None and (type(pin_count) is not int or pin_count <= 0):
        raise ValueError("pin_count must be a positive integer")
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
    name, kind, terminals = _entry(text, entry_symbol)
    n = len(terminals)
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
    interface = "bidirectional_tvs" if category == "zener_tvs" and bidirectional else category
    roles = _terminal_roles(interface, terminals, terminal_roles)
    if kind == "X" and len(re.findall(r"(?im)^\.subckt\s+" + re.escape(name) + r"(?=\s|$)", text)) != 1:
        roles = []
    bindings = [] if flags else _bindings(interface, terminals, roles, package_pin_map, pin_count)
    measurements = {}
    version = "unavailable"

    def result(status, verdict):
        return SpiceModelSpec(
            model_provenance=source,
            subckt_name=name,
            subckt_terminals=terminals,
            pin_bindings=bindings,
            pin_binding_verified=bool(bindings) and verdict == Verdict.VERIFIED,
            transitive_closure_files=list(files),
            transitive_closure_sha256=files,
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
        roles=roles,
        vgs_test_v=vgs_test_v,
        **biases,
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
            commands = [
                "op",
                "print v(a) v(b) i(viso)",
                "ac lin 1 100Meg 100Meg",
                "print mag(v(cm)) mag(v(dm))",
            ]
            if test_freq_hz != 1e8:
                commands.extend(
                    [
                        f"ac lin 1 {test_freq_hz} {test_freq_hz}",
                        "let z_test = mag(v(cm))",
                        "print z_test",
                    ]
                )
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
    passed = check(measurements)
    for key in {"cm_choke": ("test_freq_hz",), "diode": ("if_test_a",), "ldo_reg": ("load_current_a",)}.get(
        category, ()
    ):
        measurements[key] = biases[key]
    if passed:
        return result("pass_behavioral", Verdict.VERIFIED)
    return result("failed", Verdict.FAILED)
