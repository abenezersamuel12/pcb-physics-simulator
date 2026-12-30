"""Power-wave S to Y conversion with a double-double two-port inverse check."""

import numpy as np

from schemas.errors import AssumptionViolation, HypothesisId


def require(condition, message, hypothesis=HypothesisId.H02):
    if not condition:
        raise AssumptionViolation(hypothesis, message)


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
def two_port_bilinear_error(y, refs, s):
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
            err = two_port_bilinear_error(y, refs, s)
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
