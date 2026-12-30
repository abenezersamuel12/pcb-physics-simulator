"""Numerical checks for the PDN power-wave conversion, independent of board calibration."""

import os
import subprocess
from decimal import Decimal, localcontext
from fractions import Fraction
from hashlib import sha256
from pathlib import Path

import numpy as np
import pytest
import skrf

from common_primitives.bilinear import _basis_score, _solve_coupled_modes, _two_prod, two_port_bilinear_error
from operating_sim.pdn_skrf import bilinear_s_to_y
from schemas.errors import AssumptionViolation, HypothesisId

pytestmark = pytest.mark.filterwarnings("error::RuntimeWarning")


def test_murata_series_thru():
    model = Path("raw_models/touchstone_murata_24/GRM21BR61A106KE19.s2p")
    data = Path(os.environ.get("PCB_DATA_DIR", "pcb-data"))
    path = data / model
    if not path.exists() and "PCB_DATA_DIR" not in os.environ and Path(".git").is_file():
        # Linked worktrees share the main checkout's untracked vendor data.
        common = subprocess.check_output(["git", "rev-parse", "--git-common-dir"], text=True).strip()
        path = Path(common).parent / "pcb-data" / model
    if not path.exists():
        pytest.skip(f"Missing vendor model {path}")
    expected = "82fc1767c8cc310d393455a78e894f649cd2f5ec47667403fe6c85b4e6465e96"
    assert sha256(path.read_bytes()).hexdigest() == expected
    network = skrf.Network(str(path))
    assert network.s.shape == (401, 2, 2)
    assert np.all(network.z0 == 50)
    y, err = bilinear_s_to_y(network.s, network.z0.real)
    assert err < 1e-14
    np.testing.assert_array_equal(y[:, 0, 0], y[:, 1, 1])
    np.testing.assert_array_equal(y[:, 0, 1], y[:, 1, 0])


def test_low_esr_mlcc_sweep():
    # 10 uF, 0.5 nH, 1 milliohm at and around series resonance.
    resonance = 1 / np.sqrt(10e-6 * 0.5e-9)
    jw = 1j * resonance * np.array([0.9, 0.99, 1, 1.01, 1.1])
    z = 0.001 + jw * 0.5e-9 + 1 / (jw * 10e-6)
    branch = np.array([[1, -1], [-1, 1]])
    s = np.eye(2) - (100 / (100 + z))[:, None, None] * branch
    assert np.max(np.linalg.cond(np.eye(2) + s)) == pytest.approx(1e5, rel=1e-4)
    y, err = bilinear_s_to_y(s)
    assert err < 1e-14
    np.testing.assert_allclose(y, branch / z[:, None, None], rtol=3e-11)
    np.testing.assert_array_equal(y.sum(axis=-1), 0)


def _exact_real_error(y, z0, s):
    # Convert each input separately so rounding Y * z0 cannot hide a lost mode.
    # S = 2 (I + Y_normalized)^-1 - I, with no modal transform or BLAS.
    assert np.all(y.imag == 0)
    a, b, c, d = (Fraction(float(value)) * Fraction(float(z0)) for value in y.real.flat)
    det = (1 + a) * (1 + d) - b * c
    back = (2 * (1 + d) / det - 1, -2 * b / det, -2 * c / det, 2 * (1 + a) / det - 1)
    return float(max(abs(x - Fraction(target)) for x, target in zip(back, s.flat, strict=True)))


@pytest.mark.parametrize(
    "ports",
    [
        [[-1 + 1e-10, 1e-10], [1e-10, 1 - 1e-10]],
        [[-1 + 1e-6, 1e-8], [1e-8, 0]],
        [[-1 + 1e-6, 1e-6], [1e-6, 1 - 1e-6]],
        [[0, 1e-6], [-1e-6, -1 + 1e-12]],
        [[-1 + 1e-4, 1e-4], [1e-4, 1 - 1e-4]],
    ],
)
def test_weakly_coupled_port_short(ports):
    s = np.array(ports)
    y, err = bilinear_s_to_y(s)
    exact = _exact_real_error(y, 50, s)
    assert exact < 1e-14
    assert err == pytest.approx(exact, rel=1e-6, abs=1e-31)


def test_inverse_exposes_error_in_old_rotated_solution():
    s = np.array([[-1 + 1e-10, 1e-10], [1e-10, 1 - 1e-10]])
    # The original even/odd solve lost the small diagonal, then reported 8e-18.
    y = np.array([[19999998343.19272, -1], [-1, 0]], complex) / 50
    exact = _exact_real_error(y, 50, s)
    assert exact > 1e-10
    assert two_port_bilinear_error(y, [50, 50], s) == pytest.approx(exact, rel=1e-12, abs=0)


def test_passive_short_exposes_rounding_at_50_ohms():
    r = 2.0**-40
    s = (-0.5 + r) * np.array([[1, -1], [-1, 1]])
    # The even admittance is 1, the odd admittance is 1/r - 1.
    y = (np.ones((2, 2)) - s / r) / 50
    exact = _exact_real_error(y, 50, s)
    assert exact > 5e-6
    assert two_port_bilinear_error(y, [50, 50], s) == pytest.approx(exact, rel=1e-12, abs=0)
    with pytest.raises(AssumptionViolation, match="round-trip") as exc:
        bilinear_s_to_y(s)
    assert exc.value.hypothesis_id == HypothesisId.H02


def test_defective_short():
    h = 2.0**-46
    s = np.array([[-1 + h, -h], [h, -1 - h]])
    with np.errstate(all="raise"):
        y, err = bilinear_s_to_y(s)
    assert np.isfinite(y).all()
    assert 0 < err <= 1e-12
    assert err == pytest.approx(_exact_real_error(y, 50, s), rel=1e-12, abs=0)


@pytest.mark.parametrize(
    "perturbation",
    [
        1e-7 * np.array([[1, -1], [1, -1]]),
        1e-7 * np.array([[1, 1], [-1, -1]]),
        2.0**-33 * np.array([[1, 0.5], [-0.5, -1]]),
    ],
)
def test_asymmetric_low_esr(perturbation):
    r = 0.001 / (100 + 0.001)
    s = np.array([[r, 1 - r], [1 - r, r]]) + perturbation
    assert np.linalg.cond(np.eye(2) + s) == pytest.approx(1e5, rel=1e-4)
    y, err = bilinear_s_to_y(s)
    assert err < 1e-14
    assert y[0, 0] != y[1, 1] and y[0, 1] != y[1, 0]
    assert err == pytest.approx(_exact_real_error(y, 50, s), rel=1e-6, abs=1e-28)


def test_asymmetric_low_esr_detects_old_rounding_loss():
    r = 0.001 / (100 + 0.001)
    s = np.array([[r, 1 - r], [1 - r, r]]) + 2.0**-33 * np.array([[1, 0.5], [-0.5, -1]])
    # Before componentwise row division the rounded Y lost the common mode.
    y = np.array([[999.9999998890413, -1000.0000000636661], [-999.9999999472496, 1000.0000001218743]])
    exact = _exact_real_error(y, 50, s)
    assert exact > 1e-12
    assert two_port_bilinear_error(y, [50, 50], s) == pytest.approx(exact, rel=1e-10, abs=0)


def test_singular_coupled_mode():
    # Exactly zero odd row in I + Q S Q, and nonzero even-to-odd coupling.
    delta = 2.0**-20
    s = np.array([[delta, 1 - delta], [1 + delta, -delta]])
    with np.errstate(all="raise"):
        y, err = bilinear_s_to_y(s)
    assert 0 < err <= 1e-12
    assert _exact_real_error(y, 50, s) <= 1e-12


@pytest.mark.parametrize(
    "s",
    [
        [[1e-310j, 1.0], [1.0, 0.0]],
        -np.eye(2) + 1e-320 * np.ones((2, 2)),
        [[1e-7j, 1 - 1e-7j], [1 + 1e-7j, -1e-7j]],
    ],
    ids=["subnormal-modal-row", "subnormal-port-row", "complex-null-phase"],
)
def test_lifted_short_has_positive_conductance(s):
    with np.errstate(all="raise"):
        y, err = bilinear_s_to_y(s)
    branch = (y[0, 0] + y[1, 1] - y[1, 0] - y[0, 1]) / 4
    assert np.isfinite(y).all() and 0 < err <= 1e-12
    assert branch.real > 0


def test_subnormal_row_scaling():
    modes = np.array([[[1 + 5e-311j, 5e-311j], [5e-311j, -1 + 5e-311j]]])
    with np.errstate(all="raise"):
        score = _basis_score(modes)
        solved = _solve_coupled_modes(modes)
    assert score[0] == pytest.approx(1 / np.sqrt(2))
    assert np.isfinite(solved).all() and solved[0, 1, 1].real > 0


def test_round_trip_rejects_lost_common_mode():
    # Near a thru, a small one-sided reflection can put the common mode
    # halfway between representable sums of the returned double-precision Y.
    r = 2.0**-17
    s = np.array([[r - 2.0**-37, 1 - r], [1 - r, r]])
    with pytest.raises(AssumptionViolation, match="round-trip") as exc:
        bilinear_s_to_y(s, 64.0)
    assert exc.value.hypothesis_id == HypothesisId.H02


@pytest.mark.parametrize("z0", [[50.0, 50.0], [25.0, 100.0]])
def test_ideal_limits_and_coupled_near_short(z0):
    thru = np.array([[0, 1], [1, 0]])
    near_short = np.array([[-1 + 1e-6, 2e-7], [3e-7, -1 + 2e-6]])
    s = np.array([[thru, -np.eye(2), np.eye(2)], [np.diag([-1, 0]), near_short, np.zeros((2, 2))]])
    original = s.copy()
    with np.errstate(all="raise"):
        y, err = bilinear_s_to_y(s, z0)
    np.testing.assert_array_equal(s, original)
    assert np.isfinite(y).all() and 0 < err <= 1e-12
    cross = z0[0] if z0[0] == z0[1] else np.sqrt(z0[0]) * np.sqrt(z0[1])
    normalized = y * [[z0[0], cross], [cross, z0[1]]]
    through, short, opened = normalized[0]
    assert through[0, 0] > 1e12
    np.testing.assert_array_equal(through.sum(axis=-1), 0)
    assert np.all(short.diagonal() > 1e12)
    assert short[0, 1] == short[1, 0] == 0
    np.testing.assert_array_equal(opened, 0)
    assert normalized[1, 0, 0, 0] > 1e12
    assert normalized[1, 0, 1, 1] == pytest.approx(1)
    np.testing.assert_allclose((np.eye(2) + near_short) @ normalized[1, 1], np.eye(2) - near_short, atol=1e-9)
    np.testing.assert_allclose(y[1, 2], np.diag(1 / np.asarray(z0)))


def test_ideal_thru_irrational_reference_scale():
    with np.errstate(all="raise"), pytest.raises(AssumptionViolation, match="round-trip") as exc:
        bilinear_s_to_y([[0, 1], [1, 0]], [50.0, 75.0])
    assert exc.value.hypothesis_id == HypothesisId.H02


def test_exact_milliohm_series_element_unequal_references():
    y = 1000.0 * np.array([[1, -1], [-1, 1]])
    # Rank-one M, so det(I + M) = 1 + 1000 * (50 + 75) exactly.
    cross = 2000 * np.sqrt(3750.0)
    s = np.array([[25001, cross], [cross, -24999]]) / 125001
    with np.errstate(all="raise"):
        assert two_port_bilinear_error(y, [50.0, 75.0], s) < 1e-15


def test_off_diagonal_preserves_root_rounding_error():
    # A triangular Y leaves only the irrational off-diagonal in the residual.
    y = np.array([[0, 1], [0, 0]])
    s = np.array([[1, -2 * np.sqrt(3750.0)], [0, 1]])
    with localcontext() as ctx:
        ctx.prec = 60
        exact = abs(Decimal(float(s[0, 1])) + 2 * Decimal(3750).sqrt())
    assert two_port_bilinear_error(y, [50, 75], s) == pytest.approx(float(exact), rel=1e-14, abs=0)


def test_floating_series_element_unequal_references():
    z0 = [50.0, 75.0]
    y = (0.005 + 0.01j) * np.array([[1, -1], [-1, 1]])
    a = y * np.sqrt(np.outer(z0, z0))
    eye = np.eye(2)
    s = np.linalg.solve(eye + a, eye - a)
    assert np.linalg.matrix_rank(eye - s) == 1
    actual, err = bilinear_s_to_y(s, z0)
    assert err < 1e-14
    np.testing.assert_allclose(actual, y, rtol=1e-14)


@pytest.mark.parametrize("n", [1, 4])
def test_other_port_counts(n):
    s = np.arange(1, n * n + 1).reshape(n, n) * (0.01 + 0.02j)
    z0 = np.linspace(50, 75, n)
    eye = np.eye(n)
    scale = np.outer(np.sqrt(z0), np.sqrt(z0))
    np.fill_diagonal(scale, z0)
    expected = np.linalg.solve(eye + s, eye - s) / scale
    y, err = bilinear_s_to_y(s, z0)
    np.testing.assert_array_equal(y, expected)
    assert err <= 1e-12


@pytest.mark.parametrize(
    "z0",
    [
        np.array([50, 50], dtype=np.uint8),
        np.array([50, 50], dtype=np.int8),
        np.int64(5_000_000_000),
        np.array([50, 75], dtype=np.float32),
        np.array([50, 50], dtype=np.float16),
        np.float64(1e200),
        np.float64(1e-200),
        [1e-200, 1e200],
        [1e200, 2e200],
        [1e-200, 2e-200],
    ],
)
def test_reference_precision(z0):
    # Even/odd S = (1, 0) gives normalized Y = (0, 1) exactly.
    with np.errstate(all="raise"):
        y, err = bilinear_s_to_y(np.full((2, 2), 0.5), z0)
    a, b = np.broadcast_to(np.asarray(z0, float), (2,))
    cross = a if a == b else np.sqrt(a) * np.sqrt(b)
    np.testing.assert_array_equal(y, [[0.5 / a, -0.5 / cross], [-0.5 / cross, 0.5 / b]])
    assert err < 1e-14


def test_large_finite_inverse_and_split():
    with np.errstate(all="raise"):
        hi, lo = _two_prod(np.finfo(float).max, 0.75)
        err = two_port_bilinear_error(1.2e150 * np.eye(2), [1, 1], (-1 + 1e-5) * np.eye(2))
    assert Fraction(hi) + Fraction(lo) == Fraction(np.finfo(float).max) * Fraction(3, 4)
    assert err == pytest.approx(1e-5, rel=1e-10)


@pytest.mark.parametrize(
    ("s", "z0"),
    [
        ([[0, 1e308], [0, 0]], 50.0),
        (np.zeros((2, 2)), 5e-324),
        (-np.eye(2), 1e-300),
    ],
)
def test_unrepresentable_admittance(s, z0):
    with np.errstate(all="raise"), pytest.raises(AssumptionViolation) as exc:
        bilinear_s_to_y(s, z0)
    assert exc.value.hypothesis_id == HypothesisId.H02


def test_singular_inverse_denominator():
    with np.errstate(all="raise"), pytest.raises(AssumptionViolation, match="Singular") as exc:
        two_port_bilinear_error(-np.eye(2), [1, 1], np.zeros((2, 2)))
    assert exc.value.hypothesis_id == HypothesisId.H02


@pytest.mark.parametrize(
    "s",
    [
        np.zeros((2, 1, 2)),
        np.zeros((3, 2)),
        np.zeros((2, 3)),
        np.zeros(2),
        np.array(0.0),
        np.zeros((2, 0, 0)),
        "bad",
        [["bad"]],
        np.eye(2, dtype=object),
        [[0, 1], [1]],
    ],
)
def test_invalid_scattering(s):
    with pytest.raises(AssumptionViolation) as exc:
        bilinear_s_to_y(s)
    assert exc.value.hypothesis_id == HypothesisId.H02


@pytest.mark.parametrize("n", [1, 2, 3])
def test_empty_frequency_batch(n):
    s = np.empty((0, n, n))
    y, err = bilinear_s_to_y(s, np.full(n, 50))
    assert y.shape == s.shape and y.dtype == complex
    assert err == 0.0
    with pytest.raises(AssumptionViolation) as exc:
        bilinear_s_to_y(s, np.full(n + 1, 50))
    assert exc.value.hypothesis_id == HypothesisId.H02


@pytest.mark.parametrize("z0", [0, -1, 50 + 1j, np.nan, np.inf, [50, -75], [50, 75, 100], None])
def test_invalid_reference_impedance(z0):
    with pytest.raises(AssumptionViolation) as exc:
        bilinear_s_to_y(np.eye(2), z0)
    assert exc.value.hypothesis_id == HypothesisId.H02


@pytest.mark.parametrize("bad", [np.nan, np.inf, -np.inf, complex(0, np.inf)])
def test_nonfinite_scattering(bad):
    with pytest.raises(AssumptionViolation) as exc:
        bilinear_s_to_y([[0, bad], [1, 0]])
    assert exc.value.hypothesis_id == HypothesisId.H02


def test_solver_failure_is_h02(monkeypatch):
    def fail(*args):
        raise np.linalg.LinAlgError("singular")

    monkeypatch.setattr(np.linalg, "solve", fail)
    with pytest.raises(AssumptionViolation) as exc:
        bilinear_s_to_y([[0.1, 0.7], [0.8, 0.1]])
    assert exc.value.hypothesis_id == HypothesisId.H02
    assert isinstance(exc.value.__cause__, np.linalg.LinAlgError)
