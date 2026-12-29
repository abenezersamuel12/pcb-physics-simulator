"""Uniform transmission lines. All cross-section arguments are SI units."""

from dataclasses import dataclass
from math import pi, sqrt, tanh, expm1, log, hypot

import numpy as np
import shapely as sh
from scipy.constants import epsilon_0, mu_0, c
from scipy.special import ellipk
from skfem import Basis, ElementTriP1, MeshTri, asm, condense, solve
from skfem.models.poisson import laplace

from schemas.errors import FidelityMode, AssumptionViolation, HypothesisId, Verdict
from schemas.field_model import SiLineExtraction, ErrorDecomposition


def _check(condition, why):
    if not condition:
        raise AssumptionViolation(HypothesisId.H10, why)


def analytical_cbcpw_z0(w_m, s_m, h_m, er):
    """Zero-thickness conductor-backed CPW, half-strip width a and slot edge b."""
    _check(min(w_m, s_m, h_m, er) > 0, "Invalid CBCPW dimensions")
    a = w_m / 2
    b = a + s_m
    k = a / b
    u, v = pi * a / (2.0 * h_m), pi * b / (2.0 * h_m)
    k1 = tanh(u) / tanh(v)
    air = ellipk(k * k) / ellipk(1 - k * k)
    if k1 < 1:
        substrate = ellipk(k1 * k1) / ellipk(1 - k1 * k1)
    else:
        # tanh has rounded to one. Evaluate K(m) ~ log(4/sqrt(1-m))
        # with 1-m ~ 4 exp(-2u) (1-exp(-2(v-u))) in the log domain.
        delta = pi * s_m / (2 * h_m)
        substrate = (2 / pi) * (u + log(2) - 0.5 * log(-expm1(-2 * delta)))
    return sqrt(mu_0 / epsilon_0) / (2 * sqrt((air + substrate) * (air + er * substrate)))


@dataclass(frozen=True)
class CrossSection:
    z0_ohm: float
    eps_eff: float
    c_f_per_m: float
    l_h_per_m: float
    z_odd_ohm: float | None = None
    z_even_ohm: float | None = None
    z_diff_ohm: float | None = None


def _axis(edges, n):
    # Cosine grading resolves the integrable charge singularity at each foil edge.
    edges = sorted(set(edges))
    out = [edges[0]]
    for a, b in zip(edges, edges[1:]):
        count = max(8, round(n * min(2, sqrt(b - a))))
        if b - a > 5:
            t = np.geomspace(1, 1 + 10000 * (b - a), 3 * n + 1)
            values = a + (t - 1) / 10000
        else:
            values = a + (b - a) * np.sin(np.linspace(0, pi / 2, count + 1)) ** 2
        out.extend(values[1:-1])
        out.append(b)
    return np.array(out)


def solve_2d_tem_cross_section(
    w_m, h_m, er, *, thickness_m=0.0, coplanar_gap_m=None, spacing_m=None, upper_h_m=None, resolution=48
) -> CrossSection:
    """Half-domain by reflection. Pair spacing is edge-to-edge. RLGC uses odd mode for pairs."""
    _check(
        w_m > 0
        and h_m > 0
        and er >= 1
        and thickness_m >= 0
        and resolution >= 8
        and all(x is None or x > 0 for x in (spacing_m, coplanar_gap_m, upper_h_m)),
        "Invalid TEM section",
    )
    pair = spacing_m is not None
    inner = (spacing_m or 0) / (2 * h_m)
    edge = inner + w_m / h_m / (1 if pair else 2)
    t = thickness_m / h_m
    ground = edge + coplanar_gap_m / h_m if coplanar_gap_m else np.inf
    top = t + (upper_h_m / h_m if upper_h_m else 32)
    last = edge if np.isinf(ground) else ground
    xs = _axis([0, inner, edge, last, last + 32], resolution)
    ys = _axis([-1, 0, t, top], resolution)
    mesh = MeshTri.init_tensor(xs, ys)
    basis = Basis(mesh, ElementTriP1())
    x, y = mesh.p
    foil = (y >= 0) & (y <= t)
    signal = foil & (x >= inner) & (x <= edge)
    gnd = (y == -1) | (foil & (x >= ground))
    if upper_h_m:
        gnd |= y == top
    vacuum = asm(laplace, basis)
    dielectric = (
        vacuum
        if upper_h_m
        else asm(laplace, basis.with_elements(mesh.elements_satisfying(lambda p: p[1] < 0)))
    )
    loaded = vacuum + (er - 1) * dielectric

    def mode(odd):
        fixed = np.flatnonzero(signal | gnd | ((x == 0) & odd))
        caps = []
        for matrix in (vacuum, loaded):
            potential = solve(*condense(matrix, x=signal.astype(float), D=fixed, b=np.zeros(x.size)))
            energy = np.sum(potential * (matrix @ potential))
            _check(
                np.isfinite(energy) and energy > 0 and np.max(abs(potential)) < 1.00001,
                "Nonphysical TEM field",
            )
            caps.append(energy * epsilon_0 * (1 if pair else 2))
        c0, cap = caps
        inductance = 1 / (c * c * c0)
        return sqrt(inductance / cap), cap / c0, cap, inductance

    result = mode(pair)
    if pair:
        even = mode(False)[0]
        return CrossSection(*result, result[0], even, 2 * result[0])
    return CrossSection(*result)


def _reference(board, canonical, route, signal):
    view = canonical.exact_fab_view
    regions = view.post_drill_copper or view.pre_drill_copper
    nets = route.reference_net_ids or [n.net_id for n in board.nets if n.is_ground]
    refs = {r.layer_id for r in regions if r.net_id in nets}
    potentials = []
    for layer in board.stackup.layers:
        if layer.kind != "copper" or layer == signal or (refs and layer.layer_id not in refs):
            continue
        dz = layer.z_bottom_nm - signal.z_bottom_nm
        gap = abs(dz) - (signal if dz > 0 else layer).thickness_nm
        _check(gap > 0, "Overlapping foil layers")
        potentials.append((gap, layer.layer_id, 1 if dz > 0 else -1))
    _check(potentials, "No reference layer")
    h, lid, side = min(potentials)
    other = min((item for item in potentials if item[2] != side), default=None)

    def xy(points):
        return [(p.x_nm, p.y_nm) for p in points]

    def poly(p):
        return sh.Polygon(xy(p.exterior), [xy(h) for h in p.holes])

    outline = view.outline
    substrate = sh.Polygon(xy(outline.outer_ring), [xy(r) for r in outline.cutouts])
    for slot in outline.milled_slots:
        substrate = substrate.difference(sh.Polygon(xy(slot.polygon)))
    discontinuous = False
    for net in [route.net_id] + ([route.companion_net_id] if route.companion_net_id else []):
        footprints = []
        for p in board.copper:
            if p.layer_id != signal.layer_id or p.net_id != net:
                continue
            if p.polygon:
                footprints.append(sh.Polygon(xy(p.polygon), [xy(r) for r in p.holes]))
            elif p.start and p.end and p.kind == "track":
                footprints.append(
                    sh.LineString(xy([p.start, p.end])).buffer((p.width_nm or route.trace_width_nm) / 2)
                )
        footprints.extend(
            poly(p) for r in regions if r.layer_id == signal.layer_id and r.net_id == net for p in r.polygons
        )
        clipped = sh.union_all(footprints).intersection(substrate)
        for ref in [lid] + ([other[1]] if other else []):
            copper = sh.union_all(
                [poly(p) for r in regions if r.layer_id == ref and r.net_id in nets for p in r.polygons]
            )
            if clipped.is_empty or not copper.covers(clipped):
                discontinuous = True
    lo = signal.z_bottom_nm - h if side < 0 else signal.z_bottom_nm + signal.thickness_nm
    materials = [
        layer
        for layer in board.stackup.layers
        if layer.kind == "dielectric"
        and layer.z_bottom_nm < lo + h
        and layer.z_bottom_nm + layer.thickness_nm > lo
    ]
    _check(materials and all(layer.er_ppm is not None for layer in materials), "Missing reference dielectric")
    d = min(materials, key=lambda layer: abs(layer.z_bottom_nm - signal.z_bottom_nm))
    _check(
        all((layer.er_ppm, layer.tan_delta_ppm) == (d.er_ppm, d.tan_delta_ppm) for layer in materials),
        "Nonuniform dielectric requires a layered cross section",
    )
    if other:
        far_start = signal.z_bottom_nm - other[0] if side > 0 else signal.z_bottom_nm + signal.thickness_nm
        far = [
            layer
            for layer in board.stackup.layers
            if layer.kind == "dielectric"
            and layer.z_bottom_nm < far_start + other[0]
            and layer.z_bottom_nm + layer.thickness_nm > far_start
        ]
        _check(
            far and all((layer.er_ppm, layer.tan_delta_ppm) == (d.er_ppm, d.tan_delta_ppm) for layer in far),
            "Mixed stripline dielectrics require a layered cross section",
        )
    return h * 1e-9, other[0] * 1e-9 if other else None, d, discontinuous


def _extract(board, canonical, route, mode):
    signal = next(
        (
            layer
            for layer in board.stackup.layers
            if layer.layer_id == route.layer_id and layer.kind == "copper"
        ),
        None,
    )
    _check(signal and route.freq_stop_hz > route.freq_start_hz, "Invalid route layer or band")
    h, upper, d, broken = _reference(board, canonical, route, signal)
    fab = board.fab_process_calibration
    removed = 2 * fab.trace_overetch_per_edge_nm if fab else 0
    w = (route.trace_width_nm - removed) * 1e-9
    t = signal.thickness_nm * 1e-9 * (fab.copper_thickness_scale_ppm * 1e-6 if fab else 1)
    er = d.er_ppm * 1e-6
    notes = [
        "RLGC at band start. Hammerstad roughness prior 0.5 um RMS. Error terms are engineering estimates."
    ]
    if d.tan_delta_ppm is None:
        notes.append("Missing loss tangent: using 0.02 material prior.")
    loss = d.tan_delta_ppm * 1e-6 if d.tan_delta_ppm is not None else 0.02
    pair = route.companion_net_id is not None
    _check(not pair or route.trace_spacing_nm, "Missing pair spacing")
    gap = (route.coplanar_gap_nm + removed) * 1e-9 if route.coplanar_gap_nm else None
    section = solve_2d_tem_cross_section(
        w,
        h,
        er,
        thickness_m=t,
        coplanar_gap_m=gap,
        spacing_m=(route.trace_spacing_nm + removed) * 1e-9 if pair else None,
        upper_h_m=upper,
    )
    f = np.linspace(route.freq_start_hz, route.freq_stop_hz, route.freq_points)
    omega = 2 * pi * f
    rho = (signal.copper_rho_pohm_m or board.stackup.default_copper_rho_pohm_m) * 1e-12
    skin = np.sqrt(2 * rho / (omega * mu_0))
    rough = 1 + 2 / pi * np.arctan(1.4 * (0.5e-6 / skin) ** 2)
    r = np.hypot(rho / (w * t), rough * rho / skin * (1 / (w + 2 * t) + 1 / (w + 2 * h)))
    g = omega * section.c_f_per_m * loss
    series = r + 1j * omega * section.l_h_per_m
    shunt = g + 1j * omega * section.c_f_per_m
    length = route.length_nm * 1e-9
    gamma = np.sqrt(series * shunt)
    zref = (route.target_zdiff_mohm / 2 if pair and route.target_zdiff_mohm else route.target_z0_mohm) * 0.001
    ratio = np.sqrt(series / shunt) / zref
    reflection = (ratio - 1) / (ratio + 1)
    travel = np.exp(-length * gamma)
    den = 1 - (reflection * travel) ** 2
    s21 = travel * (1 - reflection**2) / den
    s11 = reflection * (1 - travel**2) / den
    _check(np.all(abs(s11) ** 2 + abs(s21) ** 2 <= 1 + 1e-9), "Nonpassive line")

    def db(s):
        return (20 * np.log10(np.maximum(1e-15, abs(s)))).tolist()

    z = section.z0_ohm
    errors = [0.01 * z, 0.03 * z, (0.5 if broken else 0.03) * z, 0.02 * z]
    return SiLineExtraction(
        route_id=route.route_id,
        observable_key=f"si:{route.route_id}",
        net_id=route.net_id,
        companion_net_id=route.companion_net_id,
        verdict=Verdict.INCONCLUSIVE if broken else Verdict.VERIFIED,
        fidelity_mode=mode,
        solver_backend="scikit-fem quasi-TEM",
        z0_ohm=z,
        z_odd_ohm=section.z_odd_ohm,
        z_even_ohm=section.z_even_ohm,
        z_diff_ohm=section.z_diff_ohm,
        eps_eff=section.eps_eff,
        cbcpw_2h_z0_ohm=analytical_cbcpw_z0(w, gap, h, er) if gap and not pair and not upper else None,
        delay_ps=length * sqrt(section.eps_eff) / c * 1e12,
        r_ohm_per_m=r[0],
        g_s_per_m=g[0],
        l_h_per_m=section.l_h_per_m,
        c_f_per_m=section.c_f_per_m,
        freqs_hz=f.tolist(),
        s21_db=db(s21),
        s11_db=db(s11),
        ref_plane_discontinuity_detected=broken,
        notes=notes,
        z0_error_bounds=ErrorDecomposition(
            e_numerical=errors[0],
            e_model=errors[1],
            e_dimensional=errors[2],
            e_input=errors[3],
            e_total=hypot(*errors),
            unit="ohm",
        ),
    )


def extract_si_lines(board, canonical, *, fidelity_mode=FidelityMode.TWO_D_ONLY) -> list[SiLineExtraction]:
    return [_extract(board, canonical, r, fidelity_mode) for r in board.contract.si_routes]
