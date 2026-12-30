"""Official syntax check plus typical-corner, pin-resolved IBIS screening."""

import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import numpy as np

from schemas.errors import Verdict, InfraViolation, InfraViolationCode
from schemas.part_bundle import IbisEndpointSpec, SourceProvenance
from .parts_query import read_source, receipt


def find_ibischk():
    candidates = [os.getenv("IBISCHK_BIN"), "/usr/local/bin/ibischk7"]
    for root in (Path(__file__).resolve().parents[2], Path(sys.prefix).parent):
        candidates.append(str(root / ".local/native/ibischk7_64"))
    candidates.append("ibischk7")
    return next((shutil.which(binary) for binary in candidates if binary and shutil.which(binary)), None)


def _check(raw, source, filename):
    binary = find_ibischk()
    result = dict(ibischk_executed=False, ibischk_version="", ibischk_errors=0, ibischk_warnings=0)
    if not binary:
        return result
    if not re.fullmatch(r"(?i)[\w.-]+\.ibs", filename):
        raise ValueError("Invalid IBIS filename")
    # Restore declared basename for E1014, keeping the original bytes and SHA.
    receipt(source, "checker-filename.txt", filename.encode())
    try:
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / filename).write_bytes(raw)
            run = subprocess.run(
                [binary, "-numbered", "./" + filename],
                cwd=tmp,
                timeout=30,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
    except (OSError, subprocess.TimeoutExpired):
        return result
    receipt(source, "ibischk.log", run.stdout)
    text = run.stdout.decode("latin1")
    version = re.search(r"IBISCHK7 V[\d.]+", text)
    errors = re.search(r"Errors\s*:\s*(\d+)", text)
    warnings = re.search(r"Warnings\s*:\s*(\d+)", text)
    if version and errors and (int(errors[1]) or "File Passed" in text or "File Failed" in text):
        result.update(
            ibischk_executed=True,
            ibischk_version=version[0],
            ibischk_errors=int(errors[1]),
            ibischk_warnings=int(warnings[1]) if warnings else 0,
        )
        if not result["ibischk_errors"] and (run.returncode or "File Passed" not in text):
            raise InfraViolation(InfraViolationCode.IV_OUTAGE, "Inconsistent IBISCHK output")
    return result


def _number(s):
    m = re.fullmatch(r"([+-]?(?:\d+\.?\d*|\.\d+)(?:[Ee][+-]?\d+)?)([TGMkmunpf]?)[a-zA-Z]*", s)
    if not m:
        raise ValueError(s)
    v = float(m[1]) * dict(T=1e12, G=1e9, M=1e6, k=1e3, m=1e-3, u=1e-6, n=1e-9, p=1e-12, f=1e-15).get(m[2], 1)
    if not math.isfinite(v):
        raise ValueError(s)
    return v


def _sections(text):
    blocks = []
    for line in text.splitlines():
        s = line.partition("|")[0].strip()
        if not s:
            continue
        m = re.match(r"\[([^]]+)\]\s*(.*)", s)
        if m:
            blocks.append((m[1].lower().replace("_", " "), m[2].split(), []))
        elif blocks:
            blocks[-1][2].append(s.split())
    for key, args, rows in blocks:
        if key in {"ibis ver", "voltage range", "pullup reference"} and not args and rows:
            args.extend(rows.pop(0))
    return blocks


def _table(rows):
    pairs = []
    for row in rows:
        if row[0][0] in "+-.0123456789":
            if len(row) < 2 or row[1].upper() == "NA":
                return np.empty((0, 2))
            pairs.append((_number(row[0]), _number(row[1])))
    return np.array(pairs).reshape(-1, 2)


_LEAKAGE_A = 1e-5
_CONDUCTION_A = 1e-3


def _clamp(table, vcc, power) -> bool | None:
    """False means explicit inversion. None means insufficient evidence."""
    if not len(table):
        return None
    # IBIS currents are positive INTO the pin. POWER Clamp is indexed
    # by Vcc - Vpin, so current should rise as *table* voltage falls.
    x, y = table.T
    active = y[x <= 0]
    if not len(active):
        return None
    signed = active if power else -active
    if np.any(signed < -_LEAKAGE_A):
        return False
    # BP-4B: strong conduction only on the wrong side of the rail.
    if np.max(np.abs(active)) <= _LEAKAGE_A and np.any(np.abs(y[x > 0]) > _CONDUCTION_A):
        return False
    if len(active) < 2:
        return None
    pin = vcc - x if power else x
    order = np.argsort(pin)
    pin, y = pin[order], y[order]
    if not np.all(np.diff(pin) > 0):
        return None
    rail = vcc if power else 0
    current = y[pin >= rail if power else pin <= rail]
    span = np.ptp(current)
    if (
        span > 1e-12
        and np.min(np.diff(current)) >= -max(1e-9, span * 0.01)
        and (current[-1] > 0 if power else current[0] < 0)
    ):
        return True
    # Floating-well leakage can be slightly non-monotonic without inversion.
    return None


def _load_line(table, vcc, up=False):
    """Intersect the driver curve with a 50 ohm load to the opposite rail."""
    if len(table) < 2:
        return None
    x, i = table.T
    if up:
        i = -i  # x is the drop from Vcc, and sourcing is negative
    order = np.argsort(x)
    x, i = x[order], i[order]
    if np.any(np.diff(x) <= 0):
        return None
    lo, hi = max(0, x[0]), min(vcc, x[-1])
    if hi <= lo:
        return None
    drops = np.unique(np.r_[lo, x[(x > lo) & (x < hi)], hi])
    diff = np.interp(drops, x, i) - (vcc - drops) / 50
    crossings = np.where((diff[:-1] < 0) & (diff[1:] >= 0))[0]
    if len(crossings) != 1:
        return None
    j = crossings[0]
    drop = np.interp(0, diff[j : j + 2], drops[j : j + 2])
    return float(50 * drop / (vcc - drop)) if 0 < drop < vcc else None


def _steady_voltage(tables, vcc, high, resistance, bias, power_ref=None):
    """Find the DC intersection of the fixture, clamps and active driver."""
    driver = "pullup" if high else "pulldown"
    if driver not in tables or resistance <= 0:
        return None
    curves = []
    for key in (driver, "gnd clamp", "power clamp"):
        if key not in tables:
            continue
        if len(tables[key]) < 2:
            return None
        x, y = tables[key].T
        if key in ("pullup", "power clamp"):
            rail = power_ref if key == "power clamp" and power_ref is not None else vcc
            x = rail - x
        order = np.argsort(x)
        curves.append((x[order], y[order]))
    low = max(x[0] for x, _ in curves)
    high_limit = min(x[-1] for x, _ in curves)
    grid = np.unique(np.concatenate([x for x, _ in curves]))
    grid = grid[(grid >= low) & (grid <= high_limit)]
    residual = (grid - bias) / resistance
    for x, y in curves:
        residual += np.interp(grid, x, y)
    roots = np.where((residual[:-1] <= 0) & (residual[1:] > 0))[0]
    if len(roots) == 1:
        i = roots[0]
        return float(np.interp(0, residual[i : i + 2], grid[i : i + 2]))
    return None


def _timing(blocks, vcc, tables, power_ref=None) -> bool | None:
    """None denotes missing evidence. False requires a measured contradiction."""
    slopes = set()
    incomplete = False
    for key, _, rows in blocks:
        if key == "ramp":
            for row in rows:
                tokens = " ".join(row).replace("=", " ").split()
                tag = tokens[0].lower()
                if tag in ("dv/dt_r", "dv/dt_f"):
                    if len(tokens) < 2 or "NA" in tokens[1].upper().split("/"):
                        continue
                    dv, dt = map(_number, tokens[1].split("/"))
                    # Ramp is a ratio. Vendors can normalize to e.g. 1 us,
                    # making the numerator much larger than the actual swing.
                    if not (dv > 0 and dt > 0 and 0 < dv / dt < math.inf):
                        return False
                    slopes.add(tag)
        if key in ("rising waveform", "falling waveform"):
            wave = _table(rows)
            if len(wave) < 2:
                incomplete = True
                continue
            if np.any(np.diff(wave[:, 0]) <= 0):
                return False
            sign = 1 if key.startswith("rising") else -1
            if sign * (wave[-1, 1] - wave[0, 1]) <= 0:
                return False
            fixture = {}
            for row in rows:
                field, _, value = " ".join(row).partition("=")
                field = field.strip().lower()
                if field in ("r_fixture", "v_fixture") and value.strip():
                    fixture[field] = _number(value.split()[0])
            if len(fixture) != 2:
                incomplete = True
                continue
            # Require the settled V-t level to agree with the I-V load line
            # within 10% of supply. Open-drain release has no active pullup.
            for high, measured in ((sign > 0, wave[-1, 1]), (sign < 0, wave[0, 1])):
                if ("pullup" if high else "pulldown") not in tables:
                    continue
                expected = _steady_voltage(
                    tables, vcc, high, fixture["r_fixture"], fixture["v_fixture"], power_ref
                )
                if expected is None:
                    incomplete = True
                elif abs(expected - measured) > 0.1 * vcc:
                    return False
    return True if len(slopes) == 2 and not incomplete else None


def _series(blocks, vcc, switched):
    """Load a two-terminal path at midrail. Check off isolation separately."""
    state = None if switched else "on"
    resistance = {}
    samples = []
    for key, args, rows in blocks:
        if key in ("on", "off"):
            state = key
        if key not in ("r series", "series mosfet", "series current"):
            continue
        if state is None:
            return None, None
        if key == "r series":
            if not args or args[0].upper() == "NA":
                return None, None
            r = _number(args[0])
            if r <= 0:
                return False, None
            resistance[state] = r
            continue
        table = _table(rows)
        if len(table) < 2:
            return None, None
        x, y = table.T
        if not (np.all(np.diff(x) > 0) or np.all(np.diff(x) < 0)):
            return False, None
        if x[0] > x[-1]:
            x, y = x[::-1], y[::-1]
        if key == "series current":
            if not x[0] < 0 < x[-1]:
                return None, None
            if np.any(np.sign(x) * y < -_LEAKAGE_A):
                return False, None
            if state == "off":
                leakage = float(np.max(abs(y)))
                resistance[state] = min(-x[0], x[-1]) / max(leakage, 1e-30)
            else:
                resistance[state] = _load_line(table, vcc)
        else:
            # Each slice is I(common voltage) at a fixed Vds.
            matches = re.search(r"(?i)\bvds\s*=\s*(\S+)", " ".join(rows[0]))
            if state != "on" or not matches or not x[0] <= vcc / 2 <= x[-1]:
                return None, None
            drop = _number(matches[1])
            if drop <= 0 or np.any(y <= 0):
                return False, None
            samples.append((drop, np.interp(vcc / 2, x, y)))
    if samples:
        curve = np.array([(0, 0), *sorted(samples)])
        if np.any(np.diff(curve, axis=0) <= 0):
            return False, None
        resistance["on"] = _load_line(curve, vcc)
    ron = resistance.get("on")
    if not ron or (switched and not resistance.get("off")):
        return None, None
    if switched and resistance["off"] <= ron:
        return False, None
    return True, ron


def _leakage_only(table, vcc):
    # A tolerant port may have no conducting upper diode. Require a
    # complete, correctly signed leakage curve across the full pin range.
    x, y = table.T
    pin = vcc - x
    return (
        len(x) >= 3
        and len(np.unique(x)) == len(x)
        and min(pin) <= 0
        and max(pin) >= 2 * vcc
        and min(abs(x)) <= 0.01 * vcc
        and np.all((y >= 0) & (y < _LEAKAGE_A))
    )


_TERMINATION_RESISTORS = {"rgnd", "rpower", "rac"}
_TERMINATION_ELEMENTS = _TERMINATION_RESISTORS | {"power clamp", "gnd clamp"}


def _transition(blocks, rising):
    """First 20%-80% crossing pair of the first usable typical fixture."""
    for key, _, rows in blocks:
        if key != ("rising waveform" if rising else "falling waveform"):
            continue
        wave = _table(rows)
        if len(wave) < 2 or np.any(np.diff(wave[:, 0]) <= 0):
            continue
        t, v = wave.T
        swing = v[-1] - v[0]
        if (swing if rising else -swing) <= 0:
            continue
        level = (v - v[0]) / swing

        def crossing(fraction):
            i = np.flatnonzero(level >= fraction)[0]
            return np.interp(fraction, level[i - 1 : i + 1], t[i - 1 : i + 1])

        duration = float(crossing(0.8) - crossing(0.2))
        if duration > 0:
            return duration
    return None


_RLC = {"r": "r_pkg_ohm", "l": "l_pkg_h", "c": "c_pkg_f"}


def _parasitics(pairs):
    result = {}
    for column, value in pairs:
        col = column.lower()
        if col in {f"{k}_{suffix}" for k in _RLC for suffix in ("pkg", "pin")} and value.upper() != "NA":
            result[_RLC[col[0]]] = _number(value)
    return result


def _electrical(blocks):
    attrs = {}
    for row in blocks[0][2]:
        tokens = " ".join(row).replace("=", " ").split()
        if len(tokens) >= 2:
            attrs[tokens[0].lower()] = tokens[1]
    kind = attrs["model_type"].lower()
    if kind.startswith("series"):
        direction = "series"
    elif kind.startswith("i/o"):
        direction = "io"
    elif kind in ("input", "terminator"):
        direction = kind
    elif kind in ("3-state", "output", "open_sink", "open_drain", "open_source"):
        direction = "output"
    else:
        raise ValueError(f"Unsupported IBIS type {kind}")
    supplies = {
        k: a[0]
        for k, a, _ in blocks
        if k in ("voltage range", "pullup reference", "power clamp reference") and a and a[0].upper() != "NA"
    }
    if not supplies:
        raise ValueError("IBIS model requires a voltage range or pullup reference")
    vcc = _number(
        supplies.get("pullup reference") or supplies.get("voltage range") or supplies["power clamp reference"]
    )
    power_ref = _number(supplies["power clamp reference"]) if "power clamp reference" in supplies else vcc
    cap = _number(attrs["c_comp"]) if attrs.get("c_comp", "NA").upper() != "NA" else None
    tables = {
        k: _table(rows) for k, _, rows in blocks if k in ("pulldown", "pullup", "power clamp", "gnd clamp")
    }
    clamps = {
        label: _clamp(tables[label], power_ref, label == "power clamp")
        for label in ("power clamp", "gnd clamp")
        if label in tables
    }
    if (
        clamps.get("gnd clamp") is True
        and "power clamp" in tables
        and clamps["power clamp"] is None
        and _leakage_only(tables["power clamp"], power_ref)
    ):
        clamps["power clamp"] = True
    ron = down = up = None
    valid = bool(cap and cap > 1e-18) and all(clamps.values())
    failed = (cap is not None and cap < 0) or any(result is False for result in clamps.values())
    if direction in ("output", "io"):
        down = _load_line(tables.get("pulldown", []), vcc)
        up = _load_line(tables.get("pullup", []), vcc, True)
        ron = down or up
        timing = _timing(blocks, vcc, tables, power_ref)
        failed |= timing is False
        valid = valid and ron is not None and timing is True
        if "open" not in kind:
            valid = valid and down is not None and up is not None
    elif direction == "series":
        result, ron = _series(blocks, vcc, kind == "series_switch")
        failed |= result is False
        valid = result is True and all(clamps.values())
    elif direction == "terminator":
        # A passive termination can specify Rgnd/Rpower instead of driver curves.
        resistors = [
            _number(a[0]) if a and a[0].upper() != "NA" else None
            for k, a, _ in blocks
            if k in _TERMINATION_RESISTORS
        ]
        failed |= any(r is not None and r <= 0 for r in resistors)
        if resistors:
            valid = None not in resistors and all(clamps.values())
        else:
            valid = valid and bool(clamps)
    else:
        valid = valid and bool(clamps)
    return failed, dict(
        direction=direction,
        vcc_v=vcc,
        c_comp_f=cap if cap and cap > 0 else None,
        power_clamp_vcc_minus_vpin_verified=clamps.get("power clamp") is True,
        load_line_r_on_ohm=ron,
        pulldown_r_on_ohm=down,
        pullup_r_on_ohm=up,
        t_rise_s=_transition(blocks, True),
        t_fall_s=_transition(blocks, False),
        vi_vt_consistency_passed=valid and not failed,
    )


def _select_component(names, mpn, package_name):
    """Match one ordering code, allowing TI family wildcards and reel suffixes."""
    if len(names) == 1 and not mpn:
        return names[0]

    def compact(value):
        return re.sub("[^A-Z0-9]", "", value.upper())

    order = compact(mpn or "")
    # Some TI files omit SN74, and some separate the package with an underscore.
    codes = {order, order.removeprefix("SN74")}
    tokens = re.findall(r"[A-Z0-9]+", (package_name or "").upper())
    matches = []
    for name in names:
        component = compact(name)
        # X between digits denotes a family member, never a package wildcard.
        pattern = re.sub(r"(?<=\d)X(?=\d)", "[0-9]", component)
        if any(re.fullmatch(pattern + "[RT]?", code) for code in codes):
            matches.append(name)
        elif any(re.fullmatch(pattern, code + token) for code in codes for token in tokens):
            matches.append(name)
        elif len(names) == 1 and re.match(pattern, order):
            # A single family model may omit the full ordering suffix.
            matches.append(name)
    if len(matches) != 1:
        raise ValueError(f"Expected one IBIS component for {mpn!r} / {package_name!r}, got {matches}")
    return matches[0]


def qualify_ibis(
    path: str | Path,
    provenance: SourceProvenance | None = None,
    *,
    mpn: str | None = None,
    package_name: str | None = None,
    ibis_component_name: str | None = None,
) -> list[IbisEndpointSpec]:
    path = Path(path)
    raw, source = read_source(path, provenance)
    blocks = _sections(raw.decode("latin1"))
    names = [a[0] for k, a, _ in blocks if k == "component"]
    if ibis_component_name is None:
        target = _select_component(names, mpn, package_name)
    else:
        if names.count(ibis_component_name) != 1:
            raise ValueError(f"Expected one IBIS component named {ibis_component_name!r}")
        target = ibis_component_name
    package = {}
    pin_rlc = {}
    headers = {k: a[0] for k, a, _ in blocks if a}
    filename = headers.get("file name", path.name)
    check = _check(raw, source, filename if "__ibis__" in path.name else path.name)
    component = None
    selectors = {}
    pins = []
    models = {}
    model_blocks = {}
    # Differential declarations refer to [Pin] rows. Keep the two pin
    # identities, and never interpret the offset column as a model.
    signal_pins = set()
    differential = []
    groups = set()
    for i, (key, args, rows) in enumerate(blocks):
        if key == "component":
            component = args[0]
        elif key == "package" and component == target:
            package = _parasitics((row[0], row[1]) for row in rows if len(row) >= 2)
        elif key in ("pin", "series pin mapping", "diff pin", "series switch groups") and component != target:
            continue
        elif key in ("pin", "series pin mapping"):
            for row in rows:
                if row[2].lower() in ("power", "gnd", "nc", "na"):
                    continue
                label = ":".join(row[:2]) if key == "pin" else "->".join(row[:2])
                if key == "pin":
                    signal_pins.add((component, row[0]))
                    pin_rlc[label] = _parasitics(zip(args[2:] or ("R_pin", "L_pin", "C_pin"), row[3:]))
                group = row[3] if key == "series pin mapping" and len(row) > 3 else None
                pins.append((component, label, row[2], group))
        elif key == "diff pin":
            differential.extend((component, row[0], row[1]) for row in rows)
        elif key == "series switch groups":
            for row in rows:
                groups.update((component, value) for value in row if value.isdigit())
        elif key == "model selector":
            selectors[args[0]] = [r[0] for r in rows]
        elif key == "model":
            end = next(
                (j for j in range(i + 1, len(blocks)) if blocks[j][0] in ("model", "end", "submodel")),
                len(blocks),
            )
            model_blocks[args[0]] = blocks[i:end]
    endpoints = []
    passive = []
    missing_peers = {
        (part, pin)
        for part, a, b in differential
        for pin, peer in ((a, b), (b, a))
        if (part, peer) not in signal_pins
    }
    for component, pin, selector, group in pins:
        for name in selectors.get(selector, [selector]):
            if name not in models:
                models[name] = _electrical(model_blocks[name])
            failed, electrical = models[name]
            invalid_mapping = (component, pin.split(":")[0]) in missing_peers or (
                group and (component, group) not in groups
            )
            if invalid_mapping:
                electrical = {**electrical, "vi_vt_consistency_passed": False}
            verdict = Verdict.INCONCLUSIVE
            if check["ibischk_errors"] or failed:
                verdict = Verdict.FAILED
            elif (
                check["ibischk_executed"]
                and check["ibischk_version"].startswith("IBISCHK7 V")
                and electrical["vi_vt_consistency_passed"]
            ):
                verdict = Verdict.VERIFIED
            if (
                electrical["direction"] == "terminator"
                and not invalid_mapping
                and verdict == Verdict.INCONCLUSIVE
                # Only bare stubs can inherit verification from active pins.
                and not any(key in _TERMINATION_ELEMENTS for key, _, _ in model_blocks[name])
            ):
                passive.append(len(endpoints))
            endpoints.append(
                IbisEndpointSpec(
                    ibis_provenance=source,
                    ibis_version=headers["ibis ver"],
                    component_name=component,
                    pin_name=pin,
                    model_name=name,
                    **check,
                    **electrical,
                    **(package | pin_rlc.get(pin, {})),
                    verdict=verdict,
                )
            )
    if not endpoints:
        raise ValueError(f"No mapped signal endpoints: {path}")
    # Active VERIFIED endpoints require successful IBISCHK7 and electrical checks.
    # Passive pins have no drive waveform. Do not fabricate a V-T measurement.
    active = [e for e in endpoints if e.direction != "terminator"]
    if active and all(e.verdict == Verdict.VERIFIED for e in active):
        for i in passive:
            endpoints[i] = endpoints[i].model_copy(update={"verdict": Verdict.VERIFIED})
    return endpoints
