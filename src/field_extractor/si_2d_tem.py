"""Uniform transmission lines. All cross-section arguments are SI units."""

from dataclasses import dataclass
from math import pi, sqrt, tanh, expm1, log, hypot

import numpy as np
import shapely as sh
from scipy.constants import epsilon_0, mu_0, c
from scipy.special import ellipk
from skfem import Basis, ElementTriP1, MeshTri, asm, condense, solve
from skfem.models.poisson import laplace

from .roi_crop import drill_reaches, loss_tangent, pad_footprint, polygon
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
    # P1 gradients are constant on each triangle. A single centroid with
    # reference-triangle area 1/2 integrates the stiffness exactly.
    centroid = (np.full((2, 1), 1 / 3), np.array([0.5]))
    basis = Basis(mesh, ElementTriP1(), quadrature=centroid)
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
            # Symmetric minimum-degree ordering reduces fill on both TEM meshes.
            system = condense(matrix, x=signal.astype(float), D=fixed, b=np.zeros(x.size))
            potential = solve(*system, permc_spec="MMD_AT_PLUS_A")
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


def _xy(points):
    return [(p.x_nm, p.y_nm) for p in points]


def _track(p):
    """Return centreline and exact length, including major circular arcs."""
    _check(p.start and p.end and p.width_nm, "Incomplete trace dimensions")
    line = sh.LineString(_xy([p.start, p.end]))
    length = line.length
    if p.kind == "arc":
        _check(p.mid, "Missing arc midpoint")
        a, b, c = np.array(_xy([p.start, p.mid, p.end]), dtype=float)
        chords = np.array([b - a, c - a])
        _check(abs(np.linalg.det(chords)) > 0, "Degenerate trace arc")
        center = a + np.linalg.solve(2 * chords, (chords**2).sum(axis=1))
        radius = np.linalg.norm(a - center)
        start, mid, end = [np.arctan2(y, x) for x, y in (a - center, b - center, c - center)]
        sweep = (end - start) % (2 * pi)
        if (mid - start) % (2 * pi) > sweep:
            sweep -= 2 * pi
        length = radius * abs(sweep)
        angles = np.linspace(start, start + sweep, 1 + max(16, int(abs(sweep) * 180)))
        line = sh.LineString(center + radius * np.c_[np.cos(angles), np.sin(angles)])
    _check(length > 0, "Zero-length trace")
    return line, length


def _shape(p):
    if p.polygon:
        return sh.Polygon(_xy(p.polygon), [_xy(h) for h in p.holes])
    return _track(p)[0].buffer(p.width_nm / 2)


def _land_mask(board, primitives, net, lid):
    layers = {layer.layer_id: layer for layer in board.stackup.layers if layer.kind == "copper"}
    lands = [_shape(p) for p in primitives if p.kind == "pad" and p.polygon]
    lands.extend(
        pad_footprint(p)
        for comp in board.components
        for p in comp.pads
        if p.net_id == net and lid in p.layer_ids
    )
    lands.extend(
        sh.Point(d.center.x_nm, d.center.y_nm).buffer(d.pad_diameter_nm / 2, quad_segs=12)
        for d in board.drills
        if d.net_id == net and d.pad_diameter_nm and drill_reaches(d, layers, lid)
    )
    # Cover integer rounding at the faceted boundary too.
    return sh.union_all(lands).buffer(1)


def _sections(line, nominal, physical, ground):
    """Cut only the connected strip containing each centreline sample."""
    # Exclude launches. Local tangents also handle major arcs and rotated lines.
    stations = np.linspace(0.1, 0.9, 9)

    def positions(t):
        return sh.get_coordinates(sh.line_interpolate_point(line, t, normalized=True))

    tangent = positions(stations + 1e-4) - positions(stations - 1e-4)
    normals = tangent[:, ::-1] * [-1, 1] / np.linalg.norm(tangent, axis=1)[:, None]
    reach = max(1_000_000, 5 * nominal)
    extent = reach + nominal
    if not physical.is_empty:
        x, y, X, Y = physical.bounds
        extent = max(extent, hypot(X - x, Y - y))
    widths, gaps = [], []
    for xy, normal in zip(positions(stations), normals):
        center = sh.Point(xy)
        strip = sh.LineString([xy - normal * nominal / 2, xy + normal * nominal / 2])
        if not physical.is_empty:
            ray = sh.LineString([xy - normal * extent, xy + normal * extent])
            for part in sh.get_parts(physical.intersection(ray)):
                if part.length and part.distance(center) < 1:
                    if part.length > 1.05 * nominal:
                        strip = part
                    break
        widths.append(strip.length)
        gap = np.inf
        if not ground.is_empty:
            span = strip.length + reach
            cut = ground.intersection(sh.LineString([xy - normal * span, xy + normal * span]))
            if not cut.is_empty:
                gap = strip.distance(cut)
        gaps.append(gap if gap <= reach else np.inf)
    return float(np.median(widths)), gaps


def _route_length(tracks, lines, lengths):
    # Parallel overlapping strokes share the longitudinal run. Count it once.
    if len(tracks) == 1:
        return lengths[0]
    if all(p.kind == "track" for p in tracks):
        ends = np.array([_xy([p.start, p.end]) for p in tracks], dtype=float)
        directions = ends[:, 1] - ends[:, 0]
        axis = directions[0] / lengths[0]
        if np.all(np.abs(directions @ [-axis[1], axis[0]]) < 1):
            return min(sum(lengths), np.ptp((ends - ends[0, 0]) @ axis))
    # For coextensive arcs use the middle radius. Require overlap along the
    # entire sweep, not just a common endpoint between successive bends.
    elif all(p.kind == "arc" for p in tracks):
        i = min(range(len(tracks)), key=lambda j: (lengths[j], tracks[j].primitive_id))
        if all(
            sh.hausdorff_distance(lines[i], line) < (tracks[i].width_nm + p.width_nm) / 2
            for p, line in zip(tracks, lines)
            if p is not tracks[i]
        ):
            return (min(lengths) + max(lengths)) / 2
    return sum(lengths)


def _geometry(board, canonical, route, notes):
    regions = canonical.exact_fab_view.post_drill_copper or canonical.exact_fab_view.pre_drill_copper
    refs = set(route.reference_net_ids or [n.net_id for n in board.nets if n.is_ground])
    _check(refs, "No reference_net_ids or ground net for SI route")
    lid = route.layer_id

    def raw(net):
        return [p for p in board.copper if p.layer_id == lid and p.net_id == net]

    def copper(net, layer):
        return sh.union_all(
            [polygon(p) for r in regions if r.layer_id == layer and r.net_id == net for p in r.polygons]
        )

    grounds = []
    for net in sorted(refs):
        primitives = raw(net)
        pieces = [
            _shape(p) for p in primitives if p.kind != "pad" and (p.polygon or p.kind in ("track", "arc"))
        ]
        face = sh.union_all(pieces) if pieces else copper(net, lid)
        grounds.append(face.difference(_land_mask(board, primitives, net, lid)))
    ground = sh.union_all(grounds)
    gap_samples = []

    def sample(line, width, length, physical):
        measured, gaps = _sections(line, width, physical, ground)
        gap_samples.extend((gap, length / len(gaps)) for gap in gaps)
        if measured > 1.05 * width:
            note = f"Post-drill normal width {measured:.9g} nm exceeds nominal {width} nm."
            if note not in notes:
                notes.append(note)
            return measured
        return width

    def trace(net):
        primitives = raw(net)
        tracks = [p for p in primitives if p.kind in ("track", "arc")]
        if tracks:
            lines, lengths = zip(*map(_track, tracks))
            path = sh.union_all([line.buffer(p.width_nm / 2) for line, p in zip(lines, tracks)])
            _check(path.geom_type == "Polygon", "Disconnected trace segments on SI layer")
            physical = copper(net, lid).difference(_land_mask(board, primitives, net, lid))
            widths = [
                sample(line, p.width_nm, length, physical) for line, p, length in zip(lines, tracks, lengths)
            ]
            if np.ptp(widths) > 1:
                notes.append("Nonuniform trace. Uniform TEM uses length-weighted width.")
            return path, np.average(widths, weights=lengths), _route_length(tracks, lines, lengths)

        # Only explicit trace regions may stand in for strokes. Do not promote
        # pads, fills or pours to routes based on their aspect ratio.
        if primitives:
            path = sh.union_all([_shape(p) for p in primitives if p.kind == "region" and p.polygon])
        else:
            path = copper(net, lid).difference(_land_mask(board, primitives, net, lid))
        if path.is_empty:
            return None
        box = path.envelope if path.equals(path.envelope) else path.minimum_rotated_rectangle
        vertices = np.array(box.exterior.coords)
        edges = np.linalg.norm(np.diff(vertices, axis=0), axis=1)
        width, length = min(edges), max(edges)
        if length <= width * 1.001:
            return None
        _check(
            path.geom_type == "Polygon" and path.area >= 0.95 * box.area,
            "Nonuniform SI polygon needs track or arc centrelines",
        )
        midpoints = (vertices[1:] + vertices[:-1]) / 2
        i = int(np.argmin(edges))
        line = sh.LineString([midpoints[i], midpoints[(i + 2) % 4]])
        sample(line, width, length, sh.Polygon())
        return path, width, length

    nets = [route.net_id]
    if route.companion_net_id is not None:
        nets.append(route.companion_net_id)
    _check(not refs.intersection(nets), "Signal net used as its own SI reference")
    traces = [trace(net) for net in nets]
    if not any(traces):
        _check(board.source_format == "synthetic", "Missing trace geometry")
        notes.append("No trace geometry on synthetic coupon. Using SiRouteContract dimensions.")
        return (
            route.trace_width_nm,
            route.length_nm,
            route.trace_spacing_nm,
            route.coplanar_gap_nm,
            [copper(net, lid) for net in nets],
            refs,
        )
    _check(all(traces), "Missing differential trace geometry")
    paths, widths, lengths = zip(*traces)
    spacing = paths[0].distance(paths[1]) if len(paths) == 2 else None
    if len(paths) == 2 and (np.ptp(widths) > 1 or np.ptp(lengths) > 1):
        notes.append("Asymmetric pair. Symmetric TEM uses mean width and length.")
    _check(all(not path.intersects(ground) for path in paths), "Coplanar reference touches signal")
    # A length-weighted median requires nearby metal over at least half the
    # sampled interior. A short stub cannot define a uniform CBCPW section.
    gap = None
    remaining = sum(weight for _, weight in gap_samples) / 2
    for distance, weight in sorted(gap_samples):
        remaining -= weight
        if remaining <= 0:
            gap = distance if np.isfinite(distance) else None
            break
    _check(gap is None or gap > 0, "Coplanar reference touches signal")
    notes.append(
        f"Measured nm: width={np.mean(widths):.9g}, length={np.mean(lengths):.9g}, "
        f"minimum pair spacing={spacing}, interior ground gap={gap}."
    )
    return np.mean(widths), np.mean(lengths), spacing, gap, paths, refs


def _reference(board, canonical, signal, paths, nets):
    view = canonical.exact_fab_view
    regions = view.post_drill_copper or view.pre_drill_copper
    planes = {}
    for r in regions:
        if r.net_id in nets and r.layer_id != signal.layer_id:
            planes.setdefault(r.layer_id, []).extend(map(polygon, r.polygons))
    # Keep exact drilled surfaces when available. A raw-only synthetic
    # reference still needs positive copper coverage to qualify.
    raw = {}
    for p in board.copper:
        if (
            p.net_id in nets
            and p.layer_id != signal.layer_id
            and p.layer_id not in planes
            and (p.polygon or p.kind in ("track", "arc"))
        ):
            raw.setdefault(p.layer_id, []).append(_shape(p))
    planes.update(raw)
    refs = set(planes)
    _check(refs - {signal.layer_id}, "No reference plane copper for SI route")
    potentials = []
    for layer in board.stackup.layers:
        if layer.kind != "copper" or layer == signal or layer.layer_id not in refs:
            continue
        dz = layer.z_bottom_nm - signal.z_bottom_nm
        gap = abs(dz) - (signal if dz > 0 else layer).thickness_nm
        _check(gap > 0, "Overlapping foil layers")
        potentials.append((gap, layer.layer_id, 1 if dz > 0 else -1))
    _check(potentials, "No reference layer")
    h, lid, side = min(potentials)
    other = min((item for item in potentials if item[2] != side), default=None)

    outline = view.outline
    substrate = sh.Polygon(_xy(outline.outer_ring), [_xy(r) for r in outline.cutouts])
    for slot in outline.milled_slots:
        substrate = substrate.difference(sh.Polygon(_xy(slot.polygon)))
    discontinuous = False
    for path in paths:
        clipped = path.intersection(substrate)
        for ref in [lid] + ([other[1]] if other else []):
            copper = sh.union_all(planes[ref])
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


def _extract(board, canonical, route):
    signal = next(
        (
            layer
            for layer in board.stackup.layers
            if layer.layer_id == route.layer_id and layer.kind == "copper"
        ),
        None,
    )
    _check(signal and route.freq_stop_hz > route.freq_start_hz, "Invalid route layer or band")
    notes = ["RLGC at band start. Error terms are engineering estimates."]
    width, length_nm, spacing, gap_nm, paths, nets = _geometry(board, canonical, route, notes)
    h, upper, d, broken = _reference(board, canonical, signal, paths, nets)
    fab = board.fab_process_calibration
    removed = 2 * fab.trace_overetch_per_edge_nm if fab else 0
    w = (width - removed) * 1e-9
    t = signal.thickness_nm * 1e-9 * (fab.copper_thickness_scale_ppm * 1e-6 if fab else 1)
    er = d.er_ppm * 1e-6
    uncertainty = 0.02
    rms = signal.copper_roughness_rms_nm
    if rms is None:
        rms = 500
        notes.append("Missing copper_roughness_rms_nm. Assuming 0.5 um RMS roughness.")
        uncertainty += 0.01
    if d.tan_delta_ppm is None:
        notes.append("Missing tan_delta_ppm. Assuming 0.02 dielectric loss tangent.")
        uncertainty += 0.02
    loss = loss_tangent(d)
    pair = route.companion_net_id is not None
    _check(not pair or spacing, "Missing pair spacing or touching differential traces")
    gap = (gap_nm + removed) * 1e-9 if gap_nm else None
    dimensions = dict(
        thickness_m=t,
        coplanar_gap_m=gap,
        spacing_m=(spacing + removed) * 1e-9 if pair else None,
        upper_h_m=upper,
    )
    coarse = solve_2d_tem_cross_section(w, h, er, resolution=24, **dimensions)
    section = solve_2d_tem_cross_section(w, h, er, resolution=48, **dimensions)
    numerical = abs(section.z0_ohm - coarse.z0_ohm)
    notes.append(f"TEM mesh 24/48 absolute Z0 change {numerical:.9g} ohm.")
    f = np.linspace(route.freq_start_hz, route.freq_stop_hz, route.freq_points)
    omega = 2 * pi * f
    rho = (signal.copper_rho_pohm_m or board.stackup.default_copper_rho_pohm_m) * 1e-12
    skin = np.sqrt(2 * rho / (omega * mu_0))
    rough = 1 + 2 / pi * np.arctan(1.4 * (rms * 1e-9 / skin) ** 2)
    r = np.hypot(rho / (w * t), rough * rho / skin * (1 / (w + 2 * t) + 1 / (w + 2 * h)))
    g = omega * section.c_f_per_m * loss
    series = r + 1j * omega * section.l_h_per_m
    shunt = g + 1j * omega * section.c_f_per_m
    length = length_nm * 1e-9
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
    errors = [numerical, 0.03 * z, (0.5 if broken else 0.03) * z, uncertainty * z]
    return SiLineExtraction(
        route_id=route.route_id,
        observable_key=f"si:{route.route_id}",
        net_id=route.net_id,
        companion_net_id=route.companion_net_id,
        verdict=Verdict.INCONCLUSIVE if broken else Verdict.VERIFIED,
        fidelity_mode=FidelityMode.TWO_D_ONLY,
        executed_fidelity_mode=FidelityMode.TWO_D_ONLY,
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
    return [_extract(board, canonical, r) for r in board.contract.si_routes]
