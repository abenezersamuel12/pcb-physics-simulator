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
    if version and errors and ("File Passed" in text or "File Failed" in text):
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


def _steady_voltage(tables, vcc, high, resistance, bias):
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
            x = vcc - x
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


def _timing(blocks, vcc, tables) -> bool | None:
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
                    if not (0 < dv <= 2 * vcc and dt > 0):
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
                expected = _steady_voltage(tables, vcc, high, fixture["r_fixture"], fixture["v_fixture"])
                if expected is None:
                    incomplete = True
                elif abs(expected - measured) > 0.1 * vcc:
                    return False
    return True if len(slopes) == 2 and not incomplete else None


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
        if k in ("voltage range", "pullup reference") and a and a[0].upper() != "NA"
    }
    if not supplies:
        raise ValueError("IBIS model requires a voltage range or pullup reference")
    vcc = _number(supplies.get("voltage range") or supplies["pullup reference"])
    cap = _number(attrs["c_comp"]) if attrs.get("c_comp", "NA").upper() != "NA" else None
    tables = {
        k: _table(rows) for k, _, rows in blocks if k in ("pulldown", "pullup", "power clamp", "gnd clamp")
    }
    clamps = {
        label: _clamp(tables[label], vcc, label == "power clamp")
        for label in ("power clamp", "gnd clamp")
        if label in tables
    }
    ron = None
    valid = bool(cap and cap > 1e-18) and all(clamps.values())
    failed = any(result is False for result in clamps.values())
    if direction in ("output", "io"):
        down = _load_line(tables.get("pulldown", []), vcc)
        up = _load_line(tables.get("pullup", []), vcc, True)
        ron = down or up
        timing = _timing(blocks, vcc, tables)
        failed |= timing is False
        valid = valid and ron is not None and timing is True
        if "open" not in kind:
            valid = valid and down is not None and up is not None
    elif direction == "series":
        # Series MOSFET tables sweep common voltage at fixed Vds. They
        # are not single-ended output curves. Hold for two-port analysis.
        valid = False
    else:
        valid = valid and bool(clamps)
    return failed, dict(
        direction=direction,
        vcc_v=vcc,
        c_comp_f=cap if cap and cap > 0 else None,
        power_clamp_vcc_minus_vpin_verified=clamps.get("power clamp") is True,
        load_line_r_on_ohm=ron,
        vi_vt_consistency_passed=valid,
    )


def qualify_ibis(path: str | Path, provenance: SourceProvenance | None = None) -> list[IbisEndpointSpec]:
    path = Path(path)
    raw, source = read_source(path, provenance)
    blocks = _sections(raw.decode("latin1"))
    headers = {k: a[0] for k, a, _ in blocks if a}
    filename = headers.get("file name", path.name)
    check = _check(raw, source, filename if "__ibis__" in path.name else path.name)
    component = None
    selectors = {}
    pins = []
    models = {}
    for i, (key, args, rows) in enumerate(blocks):
        if key == "component":
            component = args[0]
        elif key in ("pin", "series pin mapping"):
            for row in rows:
                if row[2].lower() in ("power", "gnd", "nc", "na"):
                    continue
                label = ":".join(row[:2]) if key == "pin" else "->".join(row[:2])
                pins.append((component, label, row[2]))
        elif key == "model selector":
            selectors[args[0]] = [r[0] for r in rows]
        elif key == "model":
            end = next(
                (j for j in range(i + 1, len(blocks)) if blocks[j][0] in ("model", "end", "submodel")),
                len(blocks),
            )
            models[args[0]] = _electrical(blocks[i:end])
    endpoints = []
    for component, pin, selector in pins:
        for name in selectors.get(selector, [selector]):
            failed, electrical = models[name]
            verdict = Verdict.INCONCLUSIVE
            if check["ibischk_errors"] or failed:
                verdict = Verdict.FAILED
            elif (
                check["ibischk_executed"]
                and check["ibischk_version"].startswith("IBISCHK7 V")
                and electrical["vi_vt_consistency_passed"]
            ):
                verdict = Verdict.VERIFIED
            endpoints.append(
                IbisEndpointSpec(
                    ibis_provenance=source,
                    ibis_version=headers["ibis ver"],
                    component_name=component,
                    pin_name=pin,
                    model_name=name,
                    **check,
                    **electrical,
                    verdict=verdict,
                )
            )
    if not endpoints:
        raise ValueError(f"No mapped signal endpoints: {path}")
    return endpoints
