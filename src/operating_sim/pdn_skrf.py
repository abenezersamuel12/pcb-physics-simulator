"""Differential PDN driving-point impedances, with direct frequency-domain shunts."""

import io
import json

import numpy as np
import skrf
from scipy.optimize import brentq, minimize_scalar

from schemas.coupled_state import PdnImpedanceResult
from schemas.errors import AssumptionViolation, HypothesisId, SkipReason, Verdict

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


def bilinear_s_to_y(s, z0=50.0):
    """Return Y and maximum power-wave S round-trip error. Never invert singular Y."""
    s = np.asarray(s, complex)
    z0 = np.asarray(z0)
    require(np.isrealobj(z0) and np.all(np.isfinite(z0) & (z0 > 0)), "Real positive port impedances required")
    refs = np.broadcast_to(z0, s.shape[:-1])
    scale = np.sqrt(refs[..., :, None] * refs[..., None, :])
    eye = np.eye(s.shape[-1])
    try:
        # A singular I-S (floating series element) needs no perturbation.
        # Only regularize numerically singular I+S (ideal shorts). The
        # perturbation is below the error budget, and the independent
        # inverse map must still recover the original, unmodified S.
        system = eye + s
        singular = np.linalg.cond(system) >= 1 / np.finfo(float).eps
        system = system + singular[..., None, None] * (2.0**-42) * eye
        y = np.linalg.solve(system, eye - s) / scale
        normalized = y * scale
        back = np.linalg.solve(eye + normalized, eye - normalized)
        if s.shape[-1] == 2:
            # Decouple even/odd modes for a symmetric through connection.
            # A dense inverse loses the small common mode near an ideal short.
            a, b = normalized[..., 0, 0], normalized[..., 0, 1]
            symmetric = (a == normalized[..., 1, 1]) & (b == normalized[..., 1, 0])
            even, odd = a + b, a - b
            even = (1 - even) / (1 + even)
            odd = (1 - odd) / (1 + odd)
            modal = (even[..., None, None] + odd[..., None, None] * np.array([[1, -1], [-1, 1]])) / 2
            back = np.where(symmetric[..., None, None], modal, back)
    except np.linalg.LinAlgError as exc:
        raise AssumptionViolation(HypothesisId.H02, "No finite bilinear admittance") from exc
    err = float(np.max(np.abs(back - s)))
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


def _network(spec, port):
    require(
        spec.verdict == Verdict.VERIFIED and spec.kurokawa_passive and spec.port_count in (1, 2),
        "Unqualified Touchstone model",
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
    y, err = bilinear_s_to_y(network.s, spec.port_z0_ohm)
    # Differential drive (+V/2, -V/2) and differential current (I1-I2)/2.
    branch = y[:, 0, 0] if spec.port_count == 1 else (y[:, 0, 0] + y[:, 1, 1] - y[:, 1, 0] - y[:, 0, 1]) / 4
    return lambda grid: np.interp(grid, f, branch), err, f


def _capacitance(board, port, part, sheet):
    """Optional verified bundle annotation: dc_bias:<PDF SHA256>:[[volts, farads], ...]."""
    cap = sheet.nominal_capacitance_f
    if sheet.max_voltage_v is None:
        return cap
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
    bias = biases.pop()
    require(bias <= sheet.max_voltage_v, f"{part.part_id}: exceeds voltage rating")
    if not bias or "mlcc" not in (part.category + " " + part.package_name).lower():
        return cap
    prefix = f"dc_bias:{sheet.pdf_provenance.sha256}:"
    rows = [n.removeprefix(prefix) for n in part.notes if n.startswith(prefix)]
    require(len(rows) == 1, f"{part.part_id}: verified MLCC bias curve required")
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
        and curve[0, 0] <= bias <= curve[-1, 0],
        "Invalid bias curve or extrapolation",
    )
    return float(np.interp(bias, curve[:, 0], curve[:, 1]))


def _branch(board, port, c, part, loop_h):
    require(verified(part, c.part_id), f"{c.refdes}: verified decap model required")
    if part.touchstones:
        require(len(part.touchstones) == 1, "Ambiguous Touchstone selection")
        try:
            return _network(part.touchstones[0], port)
        except (ValueError, IndexError, UnicodeError, OSError) as exc:
            raise AssumptionViolation(HypothesisId.H02, f"{c.refdes}: malformed Touchstone file") from exc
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
    cap = _capacitance(board, port, part, sheet)
    inductance = sheet.nominal_inductance_h

    def branch(f):
        jw = 2j * np.pi * f
        impedance = sheet.esr_ohm + jw * inductance + 1 / (jw * cap)
        # A lossless short at exact series resonance forces Zport to zero.
        return np.divide(1, impedance, out=np.full_like(impedance, np.inf), where=impedance != 0)

    return (
        branch,
        None,
        [1 / (2 * np.pi * np.sqrt(inductance * cap)), 1 / (2 * np.pi * np.sqrt(cap * loop_h))],
    )


def _sweep(port, extraction, branches, seeds):
    r, inductance, c = extraction.r_dc_ohm, extraction.l_loop_h, extraction.c_diff_f
    lo, hi = port.freq_start_hz, port.freq_stop_hz
    seeds.append(1 / (2 * np.pi * np.sqrt(inductance * c)))
    grid = np.unique(np.r_[np.geomspace(lo, hi, port.freq_points), seeds])
    grid = grid[(grid >= lo) & (grid <= hi)]

    # Adjacent decap series resonances can both be minima. Probe between
    # every pair of seeds before asking the local maximum detector.
    grid = np.unique(np.r_[grid, np.sqrt(grid[:-1] * grid[1:])])

    def admittance(f):
        jw = 2j * np.pi * f
        y = 1 / (r + jw * inductance) + jw * c
        with np.errstate(divide="ignore", invalid="ignore"):
            for branch in branches:
                y = y + branch(f)
        return y

    def impedance(f):
        with np.errstate(divide="ignore", invalid="ignore"):
            mag = np.abs(1 / admittance(f))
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
        branches, seeds, errors = [], [], []
        for cid in attached:
            device = devices[cid]
            branch, err, f = _branch(board, port, device, (parts or {}).get(device.part_id), e.l_loop_h)
            branches.append(branch)
            seeds.extend(f)
            if err is not None:
                errors.append(err)
        grid, z = _sweep(port, e, branches, seeds)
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
                    *([NUMERIC_ONLY] if not e.impedance_error_bounds else []),
                    *[f"Detached decap {cid}: 0 A" for cid in detached],
                ],
            )
        )
    return results
