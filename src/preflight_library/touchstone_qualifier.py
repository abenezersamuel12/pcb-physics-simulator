"""Direct frequency-domain verification for real, fixed port references."""

from pathlib import Path
import re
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


def _header_fields(comments, ports, measurement_topology, dc_bias_v, temp_c, dielectric_class):
    comments = comments.replace("_", " ")

    def reading(label, unit):
        hits = re.findall(
            rf"\b(?:{label})\s*[:=]?\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?)\s*\[?\s*({unit})\b",
            comments,
            re.I,
        )
        values = {float(v) * (0.001 if u.lower() == "mv" else 1) for v, u in hits}
        return values.pop() if len(values) == 1 else None

    if ports != 2:
        inferred = "one_port" if ports == 1 else "multi_port_coupled"
        if measurement_topology not in (None, "unspecified", inferred):
            raise ValueError("Measurement topology conflicts with port count")
        measurement_topology = inferred
    elif measurement_topology is None:
        modes = set(
            re.findall(
                r"\b(series|shunt)(?:[ \t-]+(?:thru|through|mode|connection|fixture)\b|(?=[ \t]*$))",
                comments.lower().replace("\r\n", "\n"),
                re.M,
            )
        )
        measurement_topology = f"two_port_{modes.pop()}_thru" if len(modes) == 1 else "unspecified"
    elif measurement_topology in ("multi_port_coupled", "one_port"):
        raise ValueError("Measurement topology conflicts with port count")
    if dielectric_class is None:
        classes = {x.upper() for x in re.findall(r"\b(?:C0G|NP0|X5R|X7[RS]|Y5V)\b", comments, re.I)}
        if classes & {"C0G", "NP0"}:
            classes = (classes - {"C0G", "NP0"}) | {"C0G_NP0"}
        dielectric_class = classes.pop() if len(classes) == 1 else "na"
    if dielectric_class.upper() in ("C0G", "NP0", "C0G/NP0"):
        dielectric_class = "C0G_NP0"
    return dict(
        measurement_topology=measurement_topology,
        dc_bias_v=dc_bias_v
        if dc_bias_v is not None
        else reading(r"(?:dc[\s_-]*)?bias(?:\s*voltage)?|vdc", "m?V"),
        temp_c=temp_c if temp_c is not None else reading(r"temp(?:erature)?", r"(?:°|deg\s*)?C"),
        dielectric_class=dielectric_class,
    )


def qualify_touchstone(
    path: str | Path,
    provenance: SourceProvenance | None = None,
    *,
    measurement_topology: str | None = None,
    dc_bias_v: float | None = None,
    temp_c: float | None = None,
    dielectric_class: str | None = None,
) -> TouchstoneSpec:
    path = Path(path)
    data, source = read_source(path, provenance)
    lines = []
    comments = []
    for line in data.splitlines(keepends=True):
        body, sep, comment = line.partition(b"!")
        if sep:
            comments.append(comment.decode("utf8", "replace"))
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
        **_header_fields(
            "\n".join(comments), net.nports, measurement_topology, dc_bias_v, temp_c, dielectric_class
        ),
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
