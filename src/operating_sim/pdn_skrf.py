"""Differential PDN driving-point impedances, with direct frequency-domain shunts."""

import io
import json

import numpy as np
import skrf
from scipy.optimize import brentq, minimize_scalar

from schemas.coupled_state import PdnImpedanceResult
from schemas.errors import (
    AssumptionViolation,
    CandidateViolation,
    CandidateViolationCode,
    HypothesisId,
    SkipReason,
    Verdict,
)

from ._common import NUMERIC_ONLY, bounds, require, source_bytes, verified


def schur_decap_sweep(z_bare_matrix, decap_admittances):
    """Terminate the last m ports, retaining the leading port block (scalar for one).

    Z has shape (..., n, n), shunt Y (..., m). Leading sweep/frequency
    dimensions broadcast. This form also handles a zero-admittance open.
    """
    z = np.asarray(z_bare_matrix, complex)
    y = np.atleast_1d(np.asarray(decap_admittances, complex))
    m = y.shape[-1]
    k = z.shape[-1] - m
    if z.ndim < 2 or z.shape[-1] != z.shape[-2] or k < 1:
        raise ValueError("Expected a square Z with at least one retained port")
    rhs = y[..., :, None] * z[..., k:, :k]
    reduced = z[..., :k, :k] - z[..., :k, k:] @ np.linalg.solve(
        np.eye(m) + y[..., :, None] * z[..., k:, k:], rhs
    )
    return reduced[..., 0, 0] if k == 1 else reduced


def _even_odd(matrix):
    """Apply Q @ matrix @ Q, with Q = [[1, 1], [1, -1]] / sqrt(2) its own inverse."""
    # Halve before adding so the intermediate pair sums cannot overflow.
    left, right = 0.5 * matrix[..., :, 0], 0.5 * matrix[..., :, 1]
    plus, minus = left + right, left - right
    result = np.empty_like(matrix)
    result[..., 0, 0] = plus[..., 0] + plus[..., 1]
    result[..., 0, 1] = minus[..., 0] + minus[..., 1]
    result[..., 1, 0] = plus[..., 0] - plus[..., 1]
    result[..., 1, 1] = minus[..., 0] - minus[..., 1]
    return result


# A finite short with a perturbation below the independent inverse's 1e-12 budget.
_SHORT_SHIFT = 3 * 2.0**-43


def _divide_by_real(values, divisor):
    """Avoid forming a complex reciprocal of a subnormal real divisor."""
    return values.real / divisor + 1j * (values.imag / divisor)


@np.errstate(under="ignore")
def _basis_score(matrix):
    """Absolute determinant after unit row scaling, larger is better conditioned."""
    system = np.eye(2) + matrix
    norms = np.hypot(abs(system[:, :, 0]), abs(system[:, :, 1]))
    rows = _divide_by_real(system, np.where(norms > 0, norms, 1)[..., None])
    det = rows[:, 0, 0] * rows[:, 1, 1] - rows[:, 0, 1] * rows[:, 1, 0]
    # A diagonal system stays decoupled even when a short needs a finite shift.
    diagonal = (matrix[:, 0, 1] == 0) & (matrix[:, 1, 0] == 0)
    return np.where(diagonal, 1.0, np.minimum(abs(det), 1.0))


@np.errstate(under="ignore")
def _solve_coupled_modes(coupled):
    """Equilibrate both sides of each system by the largest entry in each row."""
    eye = np.eye(2, dtype=complex)
    system = eye + coupled
    u, sigma, vh = np.linalg.svd(system)
    singular = sigma <= np.finfo(float).eps * np.maximum(1, sigma[:, :1])
    if singular.any():
        # Align the arbitrary null-vector phases so each lift has positive
        # real trace. Orthogonal vectors in a defective short still need a lift.
        overlap = np.einsum("...ki,...ik->...k", vh, u)
        magnitude = abs(overlap)
        phase = _divide_by_real(overlap.conj(), np.where(magnitude > 0, magnitude, 1))
        phase = np.where(magnitude > 0, phase, 1.0)
        lift = u @ ((singular * phase)[..., None] * vh)
        # If both modes vanish, the entire space is free. Match the two
        # bases directly instead of accepting an arbitrary swap of the ports.
        lift[singular.all(axis=-1)] = eye
        system += _SHORT_SHIFT * lift
    rows = np.max(abs(system), axis=-1, keepdims=True)
    require(np.all(rows > 0), "Singular bilinear system")
    return np.linalg.solve(_divide_by_real(system, rows), _divide_by_real(eye - coupled, rows))


def _two_port_bilinear(matrix):
    """Solve (I + S) X = I - S in the better conditioned basis per slice."""
    ports = matrix.reshape(-1, 2, 2)
    modes = _even_odd(ports)
    rotate = _basis_score(modes) > _basis_score(ports)
    modes[~rotate] = ports[~rotate]
    diagonal = (modes[:, 0, 1] == 0) & (modes[:, 1, 0] == 0)
    solved = np.zeros_like(modes)
    values = modes[diagonal].diagonal(axis1=-2, axis2=-1)
    denominator = 1 + values
    denominator = np.where(abs(denominator) <= 2 * np.finfo(float).eps, _SHORT_SHIFT, denominator)
    scalar = (1 - values) / denominator
    solved[diagonal, 0, 0] = scalar[:, 0]
    solved[diagonal, 1, 1] = scalar[:, 1]

    if not diagonal.all():
        solved[~diagonal] = _solve_coupled_modes(modes[~diagonal])
    solved[rotate] = _even_odd(solved[rotate])
    return solved.reshape(matrix.shape)


def _two_sum(a, b):
    """Error-free sum as (rounded value, residual), componentwise for complex inputs."""
    total = a + b
    part = total - a
    return total, (a - (total - part)) + (b - part)


def _two_prod(a, b):
    """Dekker product of real binary64 arrays, without platform-specific long doubles."""
    # Split mantissas only. Even the high half of DBL_MAX can round up to 2**1024.
    a, ea = np.frexp(a)
    b, eb = np.frexp(b)
    splitter = 2.0**27 + 1
    x, y = splitter * a, splitter * b
    ah, bh = x - (x - a), y - (y - b)
    al, bl = a - ah, b - bh
    product = a * b
    residual = (((ah * bh - product) + ah * bl) + al * bh) + al * bl
    exponent = ea + eb
    require(
        np.all(np.frexp(product)[1] + exponent <= np.finfo(float).maxexp), "Bilinear product out of range"
    )
    with np.errstate(under="ignore"):
        return np.ldexp(product, exponent), np.ldexp(residual, exponent)


def _dd_add(x, y):
    high, carry = _two_sum(x[0], y[0])
    return _two_sum(high, carry + (x[1] + y[1]))


def _complex_product(a, b):
    """Complex binary64 product with a double-double result for each component."""
    real = _dd_add(_two_prod(a.real, b.real), _two_prod(-a.imag, b.imag))
    imag = _dd_add(_two_prod(a.real, b.imag), _two_prod(a.imag, b.real))
    return real[0] + 1j * imag[0], real[1] + 1j * imag[1]


def _dd_real_complex(real, value):
    """Multiply a real double-double by a complex double-double."""
    hi, lo = real
    a, b = value
    re = _two_prod(hi, a.real)
    im = _two_prod(hi, a.imag)
    return _two_sum(re[0] + 1j * im[0], (re[1] + 1j * im[1]) + (lo * a + hi * b))


def _reference_root(z0, z1, squared):
    """One Newton step in residual form, with exact equal-port roots."""
    root = np.sqrt(z0) * np.sqrt(z1)
    remainder = _dd_add(squared, _two_prod(-root, root))
    correction = (remainder[0] + remainder[1]) / (2 * root)
    equal = z0 == z1
    return _two_sum(np.where(equal, z0, root), np.where(equal, 0.0, correction))


@np.errstate(under="ignore")
def _two_port_error(y, refs, s):
    """Check the returned doubles in port coordinates at ~106 bits.

    For M = sqrt(Z) Y sqrt(Z), det(M) = z0 z1 det(Y). Only the two
    off-diagonal numerators need a square root. Never round M to binary64.
    """
    y = np.asarray(y, complex)
    refs = np.broadcast_to(np.asarray(refs, float), y.shape[:-1])
    s = np.asarray(s, complex)
    require(np.isfinite(y).all(), "No finite bilinear admittance")
    require(np.all(np.isfinite(refs) & (refs > 0)), "Real positive port impedances required")
    # Transfer even powers of two from Z to Y exactly, keeping both reference
    # mantissas in [0.5, 2) even when the original product is out of range.
    powers = np.frexp(refs)[1] // 2
    z = np.ldexp(refs, -2 * powers)
    shifts = powers[..., :, None] + powers[..., None, :]
    scaled = np.ldexp(y.real, shifts) + 1j * np.ldexp(y.imag, shifts)
    a, b = scaled[..., 0, 0], scaled[..., 0, 1]
    c, d = scaled[..., 1, 0], scaled[..., 1, 1]
    z0, z1 = z[..., 0], z[..., 1]
    p00 = _dd_real_complex((z0, 0.0), (a, 0.0))
    p11 = _dd_real_complex((z1, 0.0), (d, 0.0))
    squared = _two_prod(z0, z1)
    det_y = _dd_add(_complex_product(a, d), _complex_product(-b, c))
    det_m = _dd_real_complex(squared, det_y)
    denom = _dd_add(_dd_add(p00, p11), _dd_add((1.0, 0.0), det_m))
    high, low = (part[..., None, None] for part in denom)
    require(np.isfinite(high).all() and np.all(abs(high) > 0), "Singular bilinear inverse")

    base = _dd_add((1.0, 0.0), (-det_m[0], -det_m[1]))
    diff = _dd_add(p00, (-p11[0], -p11[1]))
    n00 = _dd_add(base, (-diff[0], -diff[1]))
    n11 = _dd_add(base, diff)
    root, tail = _reference_root(z0, z1, squared)
    n01 = _dd_real_complex((-2 * root, -2 * tail), (b, 0.0))
    n10 = _dd_real_complex((-2 * root, -2 * tail), (c, 0.0))
    numerator = (np.empty_like(y), np.empty_like(y))
    for i, part in enumerate(numerator):
        part[..., 0, 0], part[..., 0, 1] = n00[i], n01[i]
        part[..., 1, 0], part[..., 1, 1] = n10[i], n11[i]

    # Subtract before division so errors smaller than one ulp of S survive.
    target = _dd_add(_complex_product(-high, s), _complex_product(-low, s))
    residual = _dd_add(numerator, target)
    return float(np.max(abs(residual[0] + residual[1]) / abs(high + low)))


@np.errstate(under="ignore", over="raise", invalid="raise", divide="raise")
def bilinear_s_to_y(s, z0=50.0):
    """Return Y and maximum power-wave S round-trip error. Never invert singular Y."""
    try:
        s = np.asarray(s)
        require(s.dtype.kind in "iufc", "Numeric scattering parameters required")
        require(s.ndim >= 2 and s.shape[-1] == s.shape[-2] >= 1, "Nonempty square port matrix required")
        s = np.asarray(s, complex)
        require(np.isfinite(s).all(), "Finite scattering parameters required")
    except (TypeError, ValueError, FloatingPointError) as exc:
        raise AssumptionViolation(HypothesisId.H02, "Invalid scattering parameters") from exc
    try:
        z0 = np.asarray(z0)
        require(
            z0.dtype.kind in "iuf" and np.all(np.isfinite(z0) & (z0 > 0)),
            "Real positive port impedances required",
        )
        z0 = np.asarray(z0, dtype=np.float64)
        refs = np.broadcast_to(z0, s.shape[:-1])
    except (TypeError, ValueError, FloatingPointError) as exc:
        raise AssumptionViolation(HypothesisId.H02, "Incompatible port impedances") from exc
    if not s.size:
        return np.empty_like(s, dtype=complex), 0.0

    try:
        root = np.sqrt(refs)
        scale = root[..., :, None] * root[..., None, :]
        # Preserve exact references on the diagonal and between equal ports.
        # Even one ulp of mismatch can swamp the common mode of a series element.
        np.copyto(scale, refs[..., :, None], where=refs[..., :, None] == refs[..., None, :])
        require(np.all(np.isfinite(scale) & (scale > 0)), "Invalid port impedance scale")
        if s.shape[-1] == 2:
            require(np.all(abs(s) < 1e300), "Scattering parameters out of range")
            y = _two_port_bilinear(s)
            # Real division avoids an extra reciprocal rounding in complex
            # division that can leak the large odd mode into the even mode.
            with np.errstate(over="ignore"):
                y.real /= scale
                y.imag /= scale
            require(np.isfinite(y).all(), "No finite bilinear admittance")
            err = _two_port_error(y, refs, s)
        else:
            # A singular I-S (floating series element) needs no perturbation.
            eye = np.eye(s.shape[-1])
            system = eye + s
            singular = np.linalg.cond(system) >= 1 / np.finfo(float).eps
            system = system + singular[..., None, None] * (2.0**-42) * eye
            y = np.linalg.solve(system, eye - s) / scale
            normalized = y * scale
            back = np.linalg.solve(eye + normalized, eye - normalized)
            err = float(np.max(np.abs(back - s)))
    except (np.linalg.LinAlgError, FloatingPointError) as exc:
        raise AssumptionViolation(HypothesisId.H02, "No finite bilinear admittance") from exc
    require(err <= 1e-12, "Bilinear round-trip exceeds 1e-12")
    return y, err


def _attached(topology, port, c):
    pads = [p for p in c.pads if not p.is_nc]
    if len(pads) != 2 or any(
        a.component_id == c.component_id and not a.attached for a in topology.component_attachments
    ):
        return False
    for net, term in ((port.supply_net_id, port.pos_terminal), (port.return_net_id, port.neg_terminal)):
        ids = [p.pad_id for p in pads if p.net_id == net]
        if len(ids) != 1:
            return False
        islands = [i for i in topology.components if ids[0] in i.pad_ids]
        if (
            len(islands) != 1
            or set(islands[0].net_ids_present) != {net}
            or term not in islands[0].terminal_group_ids
        ):
            return False
    return True


def _reciprocal(value):
    """Represent a pole as inf+0j, without a NaN imaginary component."""
    return np.divide(1, value, out=np.full_like(value, np.inf, dtype=complex), where=value != 0)


def _shunt_thru(s, z0):
    # Series fixture arms contribute to Z11 and Z22, but not Z21.
    s12, s21 = s[:, 0, 1], s[:, 1, 0]
    thru = (s12 + s21) / 2
    det = (1 - s[:, 0, 0]) * (1 - s[:, 1, 1]) - s12 * s21
    require(not np.any((det == 0) & (thru == 0)), "Indeterminate 0/0 shunt-through measurement")
    scale = 2 * np.sqrt(z0[0] * z0[1])
    branch = np.divide(det, scale * thru, out=np.full_like(thru, np.inf), where=thru != 0)

    # Recover the reciprocal transfer wave via Z21. At a singular I-S
    # the inverse map is undefined, so check the open/short limit directly.
    regular = det != 0
    back = det[regular] * _reciprocal(branch[regular]) / scale
    err = float(np.max(np.abs(back - thru[regular]), initial=0))
    require(err <= 1e-12 and np.all(branch[~regular] == 0), "Shunt-through round-trip exceeds 1e-12")
    return branch, err


def _network(spec, port):
    require(
        spec.verdict == Verdict.VERIFIED and spec.kurokawa_passive,
        "Unqualified Touchstone model",
    )
    topology = spec.measurement_topology
    counts = {"one_port": 1, "two_port_series_thru": 2, "two_port_shunt_thru": 2}
    require(
        counts.get(topology) == spec.port_count,
        f"Unsupported or inconsistent Touchstone topology {topology} for a two-terminal decap",
    )
    source = spec.touchstone_provenance
    data = source_bytes(source)
    # B1 allows legacy encoding only inside comments.
    lines = []
    for line in data.splitlines():
        body, sep, comment = line.partition(b"!")
        lines.append(body.decode("utf8") + sep.decode() + comment.decode("utf8", "replace"))
    stream = io.StringIO("\n".join(lines) + "\n")
    stream.name = source.source_path
    network = skrf.Network(file=stream)
    f = network.f
    require(
        network.nports == spec.port_count
        and len(f) == spec.freq_count
        and np.all(np.diff(f) > 0)
        and f[0] == spec.freq_min_hz
        and f[-1] == spec.freq_max_hz
        and f[0] <= port.freq_start_hz <= port.freq_stop_hz <= f[-1]
        and len(spec.port_z0_ohm) == spec.port_count
        and np.all(network.z0 == spec.port_z0_ohm),
        "Touchstone metadata mismatch or extrapolation",
    )
    require(
        np.all(np.isfinite(network.s))
        and np.max(np.linalg.svd(network.s, compute_uv=False)) <= 1 + 1e-6
        and np.max(np.abs(network.s - network.s.swapaxes(-1, -2))) <= 1e-6,
        "Non-passive or non-reciprocal decap",
    )
    s = network.s
    if topology == "two_port_shunt_thru":
        branch, err = _shunt_thru(s, spec.port_z0_ohm)
        if np.any(np.isinf(branch)):
            # Interpolate intervals touching a short in impedance so that
            # infinite admittance does not spread to neighbouring frequencies.
            impedance = _reciprocal(branch)

            def measured(grid):
                y = np.interp(grid, f, branch)
                return np.where(np.isinf(y), _reciprocal(np.interp(grid, f, impedance)), y)

            return measured, err, f
    else:
        y, err = bilinear_s_to_y(s, spec.port_z0_ohm)
        if topology == "one_port":
            branch = y[:, 0, 0]
        else:
            branch = (y[:, 0, 0] + y[:, 1, 1] - y[:, 1, 0] - y[:, 0, 1]) / 4
    return lambda grid: np.interp(grid, f, branch), err, f


_CLASS_II = {"X5R", "X7R", "X7S", "Y5V"}


def _bias(board, port, part):
    biases = {
        abs(r.source_voltage_mv) / 1000
        for r in board.contract.dc_rails
        if {r.supply_net_id, r.return_net_id} == {port.supply_net_id, port.return_net_id}
    }
    if not biases:

        def nominal_mv(net):
            values = [d.nominal_voltage_mv for d in board.voltage_domains.domains if net in d.net_ids]
            require(len(values) == 1, f"{part.part_id}: ambiguous or missing voltage domain for net {net}")
            return values[0]

        biases = {abs(nominal_mv(port.supply_net_id) - nominal_mv(port.return_net_id)) / 1000}
    require(len(biases) == 1, f"{part.part_id}: ambiguous or missing DC bias")
    return biases.pop()


def _bias_correction(board, port, part, notes, *, network=None, nominal=None):
    """Return the change in 1/C, preserving measured series resistance and inductance."""
    sheets = [s for s in part.datasheets if s.verdict == Verdict.VERIFIED]
    ratings = [s.max_voltage_v for s in sheets if s.max_voltage_v is not None]
    if not ratings:
        notes.append(f"{part.part_id}: voltage rating unavailable in verified datasheets")
    classes = {s.dielectric_class for s in sheets}
    if network:
        classes.add(network.dielectric_class)
    classes.discard("na")
    require(len(classes) <= 1, f"{part.part_id}: conflicting dielectric classes")
    sensitive = bool(classes & _CLASS_II)
    if not ratings and not sensitive:
        return 0.0
    bias = _bias(board, port, part)
    if ratings and bias > min(ratings):
        raise CandidateViolation(
            CandidateViolationCode.CV_SCHEMA,
            f"{part.part_id}: {bias:g} V exceeds voltage rating {min(ratings):g} V",
            {"bias_v": bias, "max_voltage_v": min(ratings), "port_id": port.port_id},
        )
    if not sensitive:
        return 0.0
    measured = network.dc_bias_v if network else 0.0
    require(measured is not None, f"{part.part_id}: unknown Class-II Touchstone DC bias")
    measured = abs(measured)
    if measured == bias:
        return 0.0
    # Verified annotation format: dc_bias:<PDF SHA256>:[[volts, farads], ...].
    prefixes = {f"dc_bias:{s.pdf_provenance.sha256}:" for s in sheets}
    rows = [n.removeprefix(prefix) for n in part.notes for prefix in prefixes if n.startswith(prefix)]
    require(
        len(rows) == 1,
        f"{part.part_id}: DC bias mismatch ({measured:g} vs {bias:g} V), verified MLCC bias curve required",
    )
    try:
        curve = np.asarray(json.loads(rows[0]), float)
    except (TypeError, ValueError) as exc:
        raise AssumptionViolation(HypothesisId.H02, "Invalid MLCC bias curve") from exc
    require(
        curve.ndim == 2
        and curve.shape[1] == 2
        and len(curve) >= 2
        and np.isfinite(curve).all()
        and np.all(np.diff(curve[:, 0]) > 0)
        and np.all(curve[:, 1] > 0)
        and curve[0, 0] <= bias <= curve[-1, 0]
        and (network is None or curve[0, 0] <= measured <= curve[-1, 0]),
        "Invalid bias curve or extrapolation",
    )
    target = np.interp(bias, curve[:, 0], curve[:, 1])
    original = nominal if network is None else np.interp(measured, curve[:, 0], curve[:, 1])
    return 1 / target - 1 / original


def _branch(board, port, c, part, loop_h, path_h, notes):
    require(verified(part, c.part_id), f"{c.refdes}: verified decap model required")
    if part.touchstones:
        require(len(part.touchstones) == 1, "Ambiguous Touchstone selection")
        spec = part.touchstones[0]
        correction = _bias_correction(board, port, part, notes, network=spec)
        try:
            measured, error, frequencies = _network(spec, port)
        except (ValueError, IndexError, UnicodeError, OSError) as exc:
            raise AssumptionViolation(HypothesisId.H02, f"{c.refdes}: malformed Touchstone file") from exc
        if not correction:
            return measured, error, frequencies
        notes.append(f"{c.refdes}: DC bias corrected using series capacitance curve")

        def corrected(f):
            y = measured(f)
            return _reciprocal(_reciprocal(y) + correction / (2j * np.pi * f))

        return corrected, error, frequencies
    sheets = [
        s
        for s in part.datasheets
        if s.verdict == Verdict.VERIFIED
        and s.nominal_capacitance_f
        and s.nominal_inductance_h
        and s.esr_ohm is not None
    ]
    require(len(sheets) == 1, f"{c.refdes}: explicit verified C, ESL and ESR required")
    sheet = sheets[0]
    correction = _bias_correction(board, port, part, notes, nominal=sheet.nominal_capacitance_f)
    cap = 1 / (1 / sheet.nominal_capacitance_f + correction)
    require(cap > 0, f"{c.refdes}: inconsistent DC bias capacitance")
    if correction:
        notes.append(f"{c.refdes}: DC bias corrected capacitance {cap:.12g} F")
    inductance = sheet.nominal_inductance_h

    def branch(f):
        jw = 2j * np.pi * f
        impedance = sheet.esr_ohm + jw * inductance + 1 / (jw * cap)
        # A lossless short at exact series resonance forces Zport to zero.
        return _reciprocal(impedance)

    return (
        branch,
        None,
        [1 / (2 * np.pi * np.sqrt((inductance + path_h) * cap)), 1 / (2 * np.pi * np.sqrt(cap * loop_h))],
    )


def _paths(extraction, attached):
    tables = (
        extraction.decap_mounting_inductance_h,
        extraction.decap_spreading_resistance_ohm,
        extraction.decap_spreading_inductance_h,
    )
    if not any(tables):
        return {}
    paths = {}
    for cid in attached:
        require(
            all(cid in table for table in tables if table),
            f"Missing PDN placement for decap {cid}",
        )
        mounting, r, spreading = [t.get(cid, 0.0) for t in tables]
        require(
            all(0 <= x < np.inf for x in (mounting, r, spreading)), f"Invalid PDN placement for decap {cid}"
        )
        paths[cid] = (r, mounting + spreading)
    return paths


def _plane_paths(extraction, attached):
    """Validate the full B4 matrices before selecting the live ports in branch order."""
    if len(extraction.plane_r_matrix_ohm) == len(extraction.plane_l_matrix_h) == 0:
        return None
    ids = extraction.port_decap_ids
    index = {cid: i for i, cid in enumerate(ids)}
    require(ids and len(index) == len(ids), "Missing or duplicate PDN matrix port IDs")
    require(index.keys() >= set(attached), "Missing attached decap in PDN matrix")
    live = [index[cid] for cid in attached]

    def select(rows, name):
        try:
            matrix = np.asarray(rows, dtype=float)
            require(matrix.shape == (len(ids), len(ids)), f"Invalid {name} matrix dimensions")
            require(np.isfinite(matrix).all(), f"Nonfinite {name} matrix")
            # Scale to the matrix itself: a fixed absolute tolerance can hide nH errors.
            tol = 1e-12 * np.max(np.abs(matrix))
            require(np.max(np.abs(matrix - matrix.T)) <= tol, f"Asymmetric {name} matrix")
            require(np.linalg.eigvalsh(matrix)[0] >= -tol, f"Non-PSD {name} matrix")
        except (TypeError, ValueError, np.linalg.LinAlgError) as exc:
            raise AssumptionViolation(HypothesisId.H02, f"Malformed {name} matrix") from exc
        return matrix[np.ix_(live, live)]

    resistance = select(extraction.plane_r_matrix_ohm, "plane R")
    inductance = select(extraction.plane_l_matrix_h, "plane L")
    mounting = extraction.decap_mounting_inductance_h
    for i, cid in enumerate(attached):
        require(not mounting or cid in mounting, f"Missing PDN placement for decap {cid}")
        h = mounting.get(cid, 0.0)
        require(0 <= h < np.inf, f"Invalid PDN mounting inductance for decap {cid}")
        inductance[i, i] += h
    return (resistance, inductance) if attached else None


def _parallel_y_lstsq(system, active):
    """Resolve one singular frequency, ignoring open ports and arbitrary current splits."""
    if not active.any():
        return 0j
    z = system[np.ix_(active, active)]
    if np.any(np.max(np.abs(z), axis=1) == 0):
        return np.inf
    # Scale current unknowns so a high-impedance path cannot dominate the rank test.
    rhs = np.ones(len(z), dtype=complex)
    col_scale = np.max(np.abs(z), axis=0)
    safe_scale = np.where(col_scale > 0, col_scale, 1.0)
    z_scaled = z / safe_scale[None, :]
    u, s, vh = np.linalg.svd(z_scaled)
    if s[0] == 0:
        return np.inf
    keep = s > 1e-12 * s[0]
    proj = u.conj().T @ rhs
    if not np.all(np.abs(proj[~keep]) <= 1e-10):
        return np.inf
    scaled_i = vh[keep].conj().T @ (proj[keep] / s[keep])
    return (scaled_i / safe_scale).sum()


def _parallel_y(branch, loads):
    """Solve for branch currents at unit port voltage, including ideal terminations."""
    system = branch.copy()
    k = loads.shape[-1]
    diag = np.arange(k)
    # Open ports carry zero current. A short contributes zero series impedance.
    active = loads != 0
    freq, port = np.nonzero(~active)
    system[freq, port, :] = 0
    system[freq, :, port] = 0
    system[:, diag, diag] += _reciprocal(np.where(active, loads, 1.0))
    rhs = active[..., None]
    try:
        currents = np.linalg.solve(system, rhs)
    except np.linalg.LinAlgError:
        # Isolate singular frequencies so the rest keep the ordinary solve.
        if len(system) > 1:
            mid = len(system) // 2
            return np.concatenate(
                [_parallel_y(branch[:mid], loads[:mid]), _parallel_y(branch[mid:], loads[mid:])]
            )
        return np.array([_parallel_y_lstsq(system[0], active[0])], dtype=complex)

    # A tiny LU pivot can produce huge opposing voltage drops even with zero residual.
    ok = (
        np.all(np.isfinite(currents), axis=(-2, -1))
        & np.all(np.abs(system) @ np.abs(currents) < 1e12, axis=(-2, -1))
        & np.all(np.isclose(system @ currents, rhs, rtol=1e-10, atol=1e-12), axis=(-2, -1))
    )
    admittance = currents[..., 0].sum(axis=-1)
    for i in np.flatnonzero(~ok):
        admittance[i] = _parallel_y_lstsq(system[i], active[i])
    return admittance


def _coupled_response(jw, y_bare, plane, loads, *, admittance):
    """Use the loaded admittance for peak bracketing and as the bare-pole pivot."""
    shape = np.shape(jw)
    resistance, inductance = plane
    branch = resistance + np.atleast_1d(jw)[:, None, None] * inductance
    loads = np.atleast_2d(loads)
    y_bare = np.atleast_1d(y_bare)
    if admittance:
        return (y_bare + _parallel_y(branch, loads)).reshape(shape)

    z = _reciprocal(y_bare)
    regular = np.flatnonzero(np.isfinite(z) & np.isfinite(loads).all(axis=-1))
    pivot = np.ones(len(z), dtype=bool)
    if regular.size:
        n = loads.shape[-1] + 1
        bare = z[regular]
        matrix = np.broadcast_to(bare[:, None, None], (len(bare), n, n)).copy()
        matrix[:, 1:, 1:] += branch[regular]
        try:
            # An internal odd-mode resonance can destabilize Schur even far from a bare pole.
            a = np.eye(n - 1) + loads[regular, :, None] * matrix[:, 1:, 1:]
            row_scale = np.max(np.abs(a), axis=-1, keepdims=True)
            a_scaled = a / np.where(row_scale > 0, row_scale, 1.0)
            ill = ~np.all(np.isfinite(a_scaled), axis=(-2, -1))
            ill[~ill] = np.linalg.cond(a_scaled[~ill]) >= 1e12
            reduced = schur_decap_sweep(matrix, loads[regular])
            z[regular] = reduced
            # Near a bare pole the Schur subtraction loses significant digits.
            pivot[regular] = ill | ~np.isfinite(reduced) | (np.abs(reduced) <= 1e-4 * np.abs(bare))
        except np.linalg.LinAlgError:
            # Use the branch solve below for a singular Schur block.
            pass
    if pivot.any():
        z[pivot] = _reciprocal(y_bare[pivot] + _parallel_y(branch[pivot], loads[pivot]))
    return z.reshape(shape)


def _sweep(port, extraction, branches, seeds, paths, plane):
    r, inductance, c = extraction.r_dc_ohm, extraction.l_loop_h, extraction.c_diff_f
    lo, hi = port.freq_start_hz, port.freq_stop_hz
    seeds.append(1 / (2 * np.pi * np.sqrt(inductance * c)))
    grid = np.unique(np.r_[np.geomspace(lo, hi, port.freq_points), seeds])
    grid = grid[(grid >= lo) & (grid <= hi)]

    # Adjacent decap series resonances can both be minima. Probe between
    # every pair of seeds before asking the local maximum detector.
    grid = np.unique(np.r_[grid, np.sqrt(grid[:-1] * grid[1:])])

    def coupled(f, *, admittance):
        jw = 2j * np.pi * f
        y_bare = 1 / (r + jw * inductance) + jw * c
        loads = np.stack([branch(f) for branch in branches.values()], axis=-1)
        return _coupled_response(jw, y_bare, plane, loads, admittance=admittance)

    def admittance(f):
        if plane is not None:
            return coupled(f, admittance=True)
        # Use the series-reduced branches to bracket susceptance zeros.
        jw = 2j * np.pi * f
        y = 1 / (r + jw * inductance) + jw * c
        with np.errstate(divide="ignore", invalid="ignore"):
            for cid, branch in branches.items():
                load = branch(f)
                if paths:
                    resistance, h = paths[cid]
                    load = _reciprocal(resistance + jw * h + _reciprocal(load))
                y = y + load
        return y

    def impedance(f):
        with np.errstate(divide="ignore", invalid="ignore"):
            if plane is not None:
                mag = np.abs(coupled(f, admittance=False))
            elif not paths:
                mag = np.abs(1 / admittance(f))
            else:
                jw = 2j * np.pi * f
                z = _reciprocal(1 / (r + jw * inductance) + jw * c)
                # Independent paths share the IC port. Eliminate one remote
                # port at a time to avoid a dense frequency x N x N matrix.
                for cid, branch in branches.items():
                    resistance, h = paths[cid]
                    path = resistance + jw * h
                    load = np.asarray(branch(f))
                    series = path + _reciprocal(load)
                    # Pivot on the smaller parallel impedance to avoid subtracting
                    # nearly equal terms. At a bare pole the first finite path
                    # becomes the base, terminated by zero bare admittance.
                    swap = np.abs(series) < np.abs(z)
                    base = np.where(swap, series, z)
                    remote = np.where(swap, series, z + path)
                    termination = np.where(swap, _reciprocal(z), load)
                    # Two opens stay open. A coincident pair of shorts stays
                    # short. Neither limit belongs in the dense solve.
                    opened = np.isinf(base)
                    short = np.isinf(termination)
                    base = np.where(opened, 0, base)
                    remote = np.where(opened, 0, remote)
                    matrix = np.stack([base, base, base, remote], axis=-1).reshape(np.shape(f) + (2, 2))
                    try:
                        reduced = schur_decap_sweep(matrix, np.where(short, 0, termination)[..., None])
                    except np.linalg.LinAlgError as exc:
                        raise AssumptionViolation(HypothesisId.H02, "Singular PDN termination") from exc
                    shorted = np.divide(base * path, remote, out=np.zeros_like(base), where=base != 0)
                    z = np.where(opened, np.inf, np.where(short, shorted, reduced))
                mag = np.abs(z)
        require(np.all(np.isfinite(mag)), "Singular or nonfinite PDN response")
        return mag

    # A negative-to-positive susceptance crossing seeds high-Q parallel
    # resonances. Losses may shift the peak, so refine magnitude as well.
    imag = admittance(grid).imag
    crossings = np.flatnonzero((imag[:-1] < 0) & (imag[1:] > 0))
    roots = [brentq(lambda f: admittance(f).imag, grid[i], grid[i + 1]) for i in crossings]
    grid = np.unique(np.r_[grid, roots])
    z = impedance(grid)
    peaks = np.flatnonzero((z[1:-1] >= z[:-2]) & (z[1:-1] >= z[2:])) + 1
    extra = []
    for i in peaks:
        fit = minimize_scalar(lambda f: -impedance(f), bounds=(grid[i - 1], grid[i + 1]), method="bounded")
        require(fit.success, "PDN peak refinement failed")
        extra.append(fit.x)
    grid = np.unique(np.r_[grid, extra])
    return grid, impedance(grid)


def evaluate_pdn_impedances(board, canonical, field_model, *, parts=None) -> list[PdnImpedanceResult]:
    ports = {p.port_id: p for p in board.contract.pdn_ports}
    devices = {c.component_id: c for c in board.components}
    require(
        len(ports) == len(board.contract.pdn_ports) == len(field_model.pdn_ports)
        and ports.keys() == {e.port_id for e in field_model.pdn_ports},
        "PDN contract/extraction mismatch",
    )
    results = []
    for e in field_model.pdn_ports:
        port = ports[e.port_id]
        require(
            port.freq_start_hz < port.freq_stop_hz
            and port.supply_net_id != port.return_net_id
            and (port.supply_net_id, port.return_net_id) == (e.supply_net_id, e.return_net_id),
            "Invalid PDN port",
        )
        require(
            e.verdict != Verdict.SKIPPED or e.skip_reason != SkipReason.NONE,
            f"{e.port_id}: missing skip reason",
            HypothesisId.H07,
        )
        base = dict(port_id=e.port_id, observable_key=e.observable_key, skip_reason=e.skip_reason)
        attached, detached = [], []
        for cid in sorted(port.decap_component_ids):
            require(cid in devices and cid not in attached + detached, f"Missing or duplicate decap {cid}")
            (attached if _attached(canonical.topology, port, devices[cid]) else detached).append(cid)
        base.update(attached_decap_ids=attached, detached_decap_ids=detached)
        if e.verdict != Verdict.VERIFIED:
            results.append(
                PdnImpedanceResult(
                    **base, verdict=e.verdict, error_bounds=e.impedance_error_bounds, notes=e.notes
                )
            )
            continue
        require(e.l_loop_h and e.c_diff_f and e.r_dc_ohm is not None, "Missing bare PDN RLC")
        plane = _plane_paths(e, attached)
        paths = _paths(e, attached) if plane is None else {}
        notes = []
        if plane is not None:
            notes.append("Schur reduction with mutual plane spreading")
        elif attached:
            notes.append(
                "Schur reduction of individual decap paths"
                if paths
                else "No placement data. Ideal lumped decap node."
            )
        branches, seeds, errors = {}, [], []
        for i, cid in enumerate(attached):
            device = devices[cid]
            path_h = plane[1][i, i] if plane is not None else paths.get(cid, (0.0, 0.0))[1]
            branch, err, f = _branch(
                board, port, device, (parts or {}).get(device.part_id), e.l_loop_h, path_h, notes
            )
            branches[cid] = branch
            seeds.extend(f)
            if err is not None:
                errors.append(err)
        grid, z = _sweep(port, e, branches, seeds, paths, plane)
        index = int(np.argmax(z))
        peak = float(z[index])
        fail = port.target_z_mohm is not None and peak > port.target_z_mohm / 1000
        results.append(
            PdnImpedanceResult(
                **base,
                verdict=Verdict.FAILED if fail else Verdict.VERIFIED,
                freqs_hz=grid.tolist(),
                z_mag_ohm=z.tolist(),
                z_peak_ohm=peak,
                f_peak_hz=float(grid[index]),
                bilinear_s_to_y_max_err=max(errors, default=None),
                error_bounds=bounds("ohm", peak, e.impedance_error_bounds),
                notes=[
                    *e.notes,
                    *notes,
                    *([NUMERIC_ONLY] if not e.impedance_error_bounds else []),
                    *[f"Detached decap {cid}: 0 A" for cid in detached],
                ],
            )
        )
    return results
