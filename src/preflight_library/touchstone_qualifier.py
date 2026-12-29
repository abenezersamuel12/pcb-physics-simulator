"""Direct frequency-domain verification for real, fixed port references."""

from pathlib import Path
import tempfile
import numpy as np
import skrf

from schemas.errors import Verdict
from schemas.part_bundle import TouchstoneSpec, SourceProvenance
from .parts_query import read_source, receipt


def bilinear_error(s, z0):
    """Compare power-normalized Y and its inverse map to S.

    I+S can be singular at an ideal short. Move both transforms just
    inside the unit circle there. Never perturb the passivity test.
    """
    eye = np.eye(s.shape[-1])
    singular = np.linalg.cond(eye + s) > 1e8
    a = s.copy()
    a[singular] *= 1 - 1e-7
    y = np.linalg.solve(eye + a, eye - a)
    scale = np.sqrt(z0[:, None] * z0[None, :])
    ref = skrf.network.s2y(a, z0=z0, s_def="power")
    delta = np.abs(y / scale - ref) / np.maximum(1, np.abs(ref))
    roundtrip = np.linalg.solve(eye + y, eye - y)
    return float(max(delta.max(), np.abs(roundtrip - a).max()))


def qualify_touchstone(path: str | Path, provenance: SourceProvenance | None = None) -> TouchstoneSpec:
    path = Path(path)
    data, source = read_source(path, provenance)
    lines = []
    for line in data.splitlines(keepends=True):
        body, sep, comment = line.partition(b"!")
        lines.append(body.decode("utf8") + sep.decode() + comment.decode("utf8", "replace"))
    clean = "".join(lines).encode()
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / path.name
        copy.write_bytes(clean)
        net = skrf.Network(str(copy), encoding="utf-8")
    if not all(np.isfinite(x).all() for x in (net.s, net.f, net.z0)) or np.any(np.diff(net.f) <= 0):
        raise ValueError(f"Invalid frequency grid or nonfinite network: {path}")
    if np.any(net.z0.imag) or np.any(net.z0.real <= 0) or np.any(net.z0 != net.z0[0]):
        raise ValueError("Cannot represent complex, nonpositive or varying z0")
    z = net.z0[0].real
    sv = np.linalg.svd(net.s, compute_uv=False)[:, 0]
    reciprocity = np.max(np.abs(net.s - net.s.transpose(0, 2, 1)), axis=(1, 2))
    receipt(
        source, "network.tsv", "".join(f"{f}\t{v}\t{r}\n" for f, v, r in zip(net.f, sv, reciprocity)).encode()
    )
    err = bilinear_error(net.s, z)
    passive = bool(sv.max() <= 1 + 1e-6)
    passed = passive and reciprocity.max() <= 1e-6 and err <= 1e-6
    return TouchstoneSpec(
        touchstone_provenance=source,
        port_count=net.nports,
        port_z0_ohm=z.tolist(),
        freq_count=len(net.f),
        freq_min_hz=float(net.f[0]),
        freq_max_hz=float(net.f[-1]),
        utf8_comment_hygiene_ok=clean == data,
        kurokawa_max_sv=float(sv.max()),
        kurokawa_passive=passive,
        reciprocity_max_err=float(reciprocity.max()),
        bilinear_s_to_y_max_err=err,
        verdict=Verdict.VERIFIED if passed else Verdict.FAILED,
    )
