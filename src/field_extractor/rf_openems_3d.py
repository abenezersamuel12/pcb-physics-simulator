"""Direct CSXCAD writer and power-wave reduction for openEMS 0.0.35."""

import math
import re
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import NamedTuple
import xml.etree.ElementTree as ET

import numpy as np
import shapely as sh
from scipy.constants import c, epsilon_0

from field_extractor.roi_crop import (
    check_geometry,
    domain,
    polygon,
    sheets,
    terminal_group,
    contact_pairs,
    loss_tangent,
    sheet_stack,
    validate_landings,
)
from schemas.errors import (
    AssumptionViolation,
    CandidateViolation,
    FidelityMode,
    HypothesisId,
    InfraViolation,
    SkipReason,
    Verdict,
)
from schemas.field_model import CropBoxNm, ErrorDecomposition, RfExtraction

PML = 8
LIMIT = 1200000


def _check(ok, reason):
    if not ok:
        raise AssumptionViolation(HypothesisId.H10, reason)


def _budget(count):
    if count > LIMIT:
        raise CandidateViolation("CV-COMPLEXITY", f"Yee grid exceeds {LIMIT} cells")


def _axis(anchors, step, clearance):
    """Grade between mandatory lines, including across the interior of feed gaps."""
    knots = sorted(set(anchors))
    if len(knots) == 1:
        knots = [knots[0] - step, knots[0], knots[0] + step]
    spans = np.diff(knots)
    counts = [max(1, math.ceil(d / step)) for d in spans]
    while True:
        changed = False
        for j in range(len(spans) - 1):
            for u, v in ((j, j + 1), (j + 1, j)):
                if spans[u] / counts[u] >= 1.299 * spans[v] / counts[v]:
                    counts[u] = math.ceil(spans[u] * counts[v] / (1.298 * spans[v]))
                    changed = True
        _budget(sum(counts) * 32**2)
        if not changed:
            break
    lines = [knots[0]]
    for a, b, n in zip(knots, knots[1:], counts):
        lines.extend(np.linspace(a, b, n + 1)[1:])

    def air(start, width, sign):
        out = []
        length = 0
        while len(out) < 8 or length < clearance:
            width = min(step, width * 1.22)
            length += width
            out.append(start + sign * length)
            _budget(len(out) * 32**2)
        return out + [out[-1] + sign * width * k for k in range(1, PML + 1)]

    return np.array(
        air(lines[0], lines[1] - lines[0], -1)[::-1] + lines + air(lines[-1], lines[-1] - lines[-2], 1)
    )


def _gap(pair, z, metal):
    p, q = pair
    first_layer, second_layer = [t.layer_ids[0] for t in pair]
    a, b = [
        polygon(t.polygon).intersection(metal.get((t.layer_ids[0], t.net_id), sh.Polygon())) for t in pair
    ]
    _check(a.area and b.area, "No post-drill RF contact")
    if z[first_layer] != z[second_layer]:
        common = a.intersection(b)
        _check(common.area > 0, "No overlapping vertical feed lands")
        x, y = common.representative_point().coords[0]
        low, high = sorted((z[first_layer], z[second_layer]))
        _check(
            not any(g.covers(sh.Point(x, y)) for (lid, _), g in metal.items() if low < z[lid] < high),
            "Vertical feed obstructed by inner copper",
        )
        return 2, [x, y, low], [x, y, high]
    for d in (0, 1):
        left, right = sorted((a, b), key=lambda g: g.bounds[d])
        start, stop = left.bounds[d + 2], right.bounds[d]
        low = max(left.bounds[1 - d], right.bounds[1 - d])
        high = min(left.bounds[3 - d], right.bounds[3 - d])
        if start < stop and low < high:
            u, v = [(s, (low + high) / 2)[:: 1 if d == 0 else -1] for s in (start, stop)]
            gap = sh.LineString([u, v])
            _check(
                left.covers(sh.Point(u))
                and right.covers(sh.Point(v))
                and all(
                    not g.intersection(gap).length for (lid, _), g in metal.items() if lid == first_layer
                ),
                "Local feed gap obstructed",
            )
            return d, [*u, z[first_layer]], [*v, z[first_layer]]
    _check(False, "No clear axis-aligned terminal gap")


def _shield_gap(groups, z, metal):
    """For off-axis SMA pins, terminate on actual copper connected to the shield lands."""
    feed, shield = groups
    candidates = []
    for pad in feed:
        lid = pad.layer_ids[0]
        signal = metal[lid, pad.net_id]
        land = signal.intersection(polygon(pad.polygon))
        for ret in shield:
            if ret.layer_ids[0] != lid:
                continue
            for island in sh.get_parts(metal[lid, ret.net_id]):
                if not island.intersection(polygon(ret.polygon)).area:
                    continue
                # Scan a line through the feed land along each Yee axis.
                for axis in (0, 1):
                    center = land.centroid.coords[0][1 - axis]

                    def xy(u):
                        return (u, center) if axis == 0 else (center, u)

                    low, high = sh.union_all([land, island]).bounds[axis::2]
                    line = sh.LineString([xy(low), xy(high)])
                    a, b = line.intersection(land), line.intersection(island)
                    if a.is_empty or b.is_empty:
                        continue
                    gap = sh.shortest_line(a, b)
                    if gap.length and not any(
                        g.intersection(gap).length for (layer, _), g in metal.items() if layer == lid
                    ):
                        lo, hi = sorted(gap.coords)
                        candidates.append((gap.length, axis, [*lo, z[lid]], [*hi, z[lid]]))
    _check(candidates, "No clear feed gap to shield copper")
    return min(candidates)[1:]


class Scene(NamedTuple):
    crop: CropBoxNm
    mask: sh.Geometry
    metal: dict
    z: dict
    gaps: list
    dielectrics: list
    via_points: list
    maximum: float
    wave: float


def _scene(board, canonical, p, mode, allowed):
    pairs = [
        (
            terminal_group(board, canonical, p.feed_terminal, p.feed_net_id),
            terminal_group(board, canonical, p.return_terminal, p.return_net_id),
        )
    ]
    if p.kind in ("through", "resonator"):
        pairs.append(
            (
                terminal_group(board, canonical, p.port2_feed_terminal),
                terminal_group(board, canonical, p.port2_return_terminal),
            )
        )
    check_geometry(board, canonical)
    graph = canonical.topology
    conductors = sheets(canonical)
    pads = [pad for pair in pairs for group in pair for pad in group]
    for a, b in (ab for pair in pairs for ab in contact_pairs(pair)):
        nets = {a.net_id, b.net_id}
        short = (
            a.net_id == b.net_id
            or (a.topology_component_id is not None and a.topology_component_id == b.topology_component_id)
            or any({s.net_a_id, s.net_b_id} == nets for s in graph.cross_net_shorts)
            or any(
                {s.drill_net_id, s.contacted_net_id} == nets
                for s in canonical.exact_fab_view.pre_drill_pth_shorts
            )
            or any(
                g.intersects(conductors[lid, b.net_id])
                for (lid, net), g in conductors.items()
                if net == a.net_id and (lid, b.net_id) in conductors
            )
            or any(
                nets.issubset(k.net_ids_present)
                or {a.terminal_group_id, b.terminal_group_id}.issubset(k.terminal_group_ids)
                for k in graph.components
            )
        )
        if short and not allowed:
            raise CandidateViolation("CV-SHORT", "Unintended RF port short")
    _check(p.freq_start_hz < p.freq_stop_hz, "Invalid RF band")
    wave = c * 1e9 / p.freq_stop_hz
    crop, mask = domain(board, pads, mode, "RF " + p.port_id, math.ceil(wave / 4))
    metal = {k: sh.normalize(g.intersection(mask)) for k, g in conductors.items() if g.intersects(mask)}
    validate_landings(board, canonical, pads, conductors)
    z, dielectrics = sheet_stack(board)
    # One lumped excitation per logical port. All shield pads and barrels
    # remain in the scene, including those off the excitation axis.
    gaps = []
    for pair in pairs:
        candidates = contact_pairs(pair)
        for contacts in candidates:
            try:
                gap = _gap(contacts, z, metal)
            except AssumptionViolation:
                if contacts != candidates[-1]:
                    continue
                if len(pair[1]) == 1:
                    raise
                gap = _shield_gap(pair, z, metal)
            gaps.append(gap)
            break
    _check(dielectrics and all(layer.er_ppm for layer in dielectrics), "Missing RF dielectric")
    maximum = wave / (15 * math.sqrt(max(layer.er_ppm for layer in dielectrics) * 1e-6))
    via_points = []
    for via in canonical.solver_views.dc_view.via_barrels:
        ring = polygon(via.barrel_ring_polygon)
        if not ring.intersects(mask):
            continue
        _check(mask.covers(ring), "ROI cuts plated barrel")
        # Put one vertical Yee edge in the wall. Use the bore centre row where
        # possible so a via in the feed row does not add a near-coincident Y line.
        x, y = via.center.x_nm, via.center.y_nm
        wall = (x - (via.drill_diameter_nm - via.plating_thickness_nm) / 2, y)
        via_points.append(wall if ring.contains(sh.Point(wall)) else ring.representative_point().coords[0])
        for d, lo, hi in gaps:
            if d == 2:
                _check(
                    not polygon(via.outer_disc_polygon).covers(sh.Point(lo[:2])), "Via obstructs local feed"
                )
    return Scene(crop, mask, metal, z, gaps, dielectrics, via_points, maximum, wave)


def _grid(scene, scale):
    _, mask, metal, z, gaps, dielectrics, via_points, maximum, wave = scene
    anchors = [set(mask.bounds[i::2]) for i in (0, 1)] + [set(z.values())]
    for x, y in via_points:
        anchors[0].add(x)
        anchors[1].add(y)
    for layer in dielectrics:
        anchors[2].update([layer.z_bottom_nm, layer.z_bottom_nm + layer.thickness_nm])
    axes = []
    for i in range(3):
        for _, lo, hi in gaps:
            anchors[i].update([lo[i], hi[i]])
        spans = [(lo[i], hi[i]) for d, lo, hi in gaps if d == i]
        # Projected outlines are hints only. A remote trace edge cannot split a feed
        # or force a sub-nanometre sliver next to a mandatory line.
        if i < 2:
            edges = {
                v for g in metal.values() for part in sh.get_parts(g) if part.area for v in part.bounds[i::2]
            }
            for v in sorted(edges):
                if not any(a < v < b for a, b in spans) and all(
                    abs(v - x) >= 0.3 * maximum for x in anchors[i]
                ):
                    anchors[i].add(v)
        # Keep the effective feed cross-section unchanged during global refinement.
        for d, lo, hi in gaps:
            if d != i:
                pitch = min(
                    maximum * 0.5,
                    (hi[d] - lo[d]) / 2,
                    min((abs(a - lo[i]) / 2 for a in anchors[i] if a != lo[i]), default=maximum),
                )
                anchors[i].update((lo[i] - pitch, lo[i] + pitch))
        step = max([maximum * scale] + [b - a for a, b in spans if b - a <= maximum])
        axis = _axis(anchors[i], step, wave / 4)
        widths = np.diff(axis)
        ratios = widths[1:] / widths[:-1]
        _check(
            max(widths) <= maximum * 1.000001 and max(ratios) < 1.3 and min(ratios) > 1 / 1.3,
            "Invalid graded mesh",
        )
        axes.append(axis)
    _budget(math.prod(len(a) for a in axes))
    return axes


def _csv(values):
    return ",".join(map(str, values))


def _simple_parts(part):
    """Bisect along the median hole interior until every CSX polygon is simple."""
    pending = [part]
    while pending:
        piece = pending.pop()
        holes = piece.interiors
        if not holes:
            yield piece
            continue
        centers = [sh.Polygon(r).representative_point().coords[0] for r in holes]
        axis = max((0, 1), key=lambda i: max(p[i] for p in centers) - min(p[i] for p in centers))
        cut = sorted(p[axis] for p in centers)[len(centers) // 2]
        for side in (0, 2):
            bounds = list(piece.bounds)
            bounds[axis + side] = cut
            for child in sh.get_parts(piece.intersection(sh.box(*bounds))):
                if child.area:
                    _check(
                        child.geom_type == "Polygon" and len(child.interiors) < len(holes),
                        "Invalid hole subdivision",
                    )
                    pending.append(child)


def _dual_index(axis, start, end):
    first, last = np.searchsorted(axis, [start, end])
    _check(last > first and axis[first] == start and axis[last] == end, "Missing feed endpoints")
    centers = (axis[first:last] + axis[first + 1 : last + 1]) / 2
    return first + int(np.argmin(abs(centers - (start + end) / 2)))


def _write_xml(p, canonical, scene, axes, drive, far_frequency=None):
    _, mask, metal, z, gaps, dielectrics, _, _, _ = scene
    root = ET.Element("openEMS")
    sub = ET.SubElement
    fd = sub(root, "FDTD", NumberOfTimesteps=str(p.max_timesteps), endCriteria="1e-30", OverSampling="4")
    center = (p.freq_stop_hz + p.freq_start_hz) / 2
    sub(
        fd,
        "Excitation",
        Type="0",
        f0=str(center),
        fc=str(max(center * 0.4, (p.freq_stop_hz - p.freq_start_hz) * 0.6)),
    )
    sub(fd, "BoundaryCond", {a + b: f"PML_{PML}" for a in "xyz" for b in ("min", "max")})
    cs = sub(root, "ContinuousStructure", CoordSystem="0")
    grid = sub(cs, "RectilinearGrid", DeltaUnit="1e-9", CoordSystem="0")
    for key, axis in zip("XYZ", axes):
        sub(grid, key + "Lines").text = _csv(axis)
    props = sub(cs, "Properties")

    def add_poly(parent, g, height, length=0):
        for part in sh.get_parts(g):
            if not part.area:
                continue
            for piece in _simple_parts(part):
                points = list(piece.exterior.coords)[:-1]
                shape = sub(
                    parent,
                    "LinPoly" if length else "Polygon",
                    Elevation=str(height),
                    NormDir="2",
                    Priority="10" if parent is copper else "1",
                    QtyVertices=str(len(points)),
                )
                if length:
                    shape.set("Length", str(length))
                for x, y in points:
                    sub(shape, "Vertex", X1=str(x), X2=str(y))

    copper = sub(sub(props, "Metal", Name="PEC"), "Primitives")
    for (lid, _), g in metal.items():
        add_poly(copper, g, z[lid])
    for via in canonical.solver_views.dc_view.via_barrels:
        a, b = sorted((z[via.start_layer_id], z[via.end_layer_id]))
        add_poly(copper, polygon(via.barrel_ring_polygon).intersection(mask), a, b - a)
    for layer in dielectrics:
        mat = sub(props, "Material", Name=f"core{layer.layer_id}")
        er = layer.er_ppm * 1e-6
        kappa = 2 * math.pi * center * epsilon_0 * er * loss_tangent(layer)
        sub(mat, "Property", Epsilon=str(er), Kappa=str(kappa))
        add_poly(sub(mat, "Primitives"), mask, layer.z_bottom_nm, layer.thickness_nm)

    def box(kind, name, lo, hi, **attrs):
        prop = sub(props, kind, Name=name, **{k: str(v) for k, v in attrs.items()})
        shape = sub(sub(prop, "Primitives"), "Box", Priority="20")
        for key, point in zip(("P1", "P2"), (lo, hi)):
            sub(shape, key, dict(zip("XYZ", map(str, point))))
        return prop

    for j, (d, lo, hi) in enumerate(gaps):
        box("LumpedElement", f"port{j}", lo, hi, Direction=d, Caps=1, R=p.z0_mohm * 0.001)
        if j == drive:
            box("Excitation", "drive", lo, hi, Type=0, Excite=_csv([-1 if k == d else 0 for k in range(3)]))
        box("ProbeBox", f"u{j}", lo, hi, Type=0, Weight=-1)
        left, right = [], []
        for k, axis in enumerate(axes):
            i = np.searchsorted(axis, lo[k])
            if k == d:
                j_mid = _dual_index(axis, lo[k], hi[k])
                left.append((axis[j_mid] + axis[j_mid + 1]) / 2)
                right.append(left[-1])
            else:
                left.append((axis[i - 1] + axis[i]) / 2)
                right.append((axis[i] + axis[i + 1]) / 2)
        box("ProbeBox", f"i{j}", left, right, Type=1, Weight=1, NormDir=d)
    if far_frequency is not None:
        for i in range(6):
            lo, hi = [[a[k] for a in axes] for k in (PML + 3, -PML - 4)]
            lo[i // 2] = hi[i // 2] = (lo, hi)[i % 2][i // 2]
            for n, name in enumerate("EH"):
                prop = box("DumpBox", name + str(i), lo, hi, DumpType=10 + n, DumpMode=1, FileType=1)
                sub(prop, "FD_Samples").text = str(far_frequency)
    return ET.tostring(root)


def _run(folder, binary, xml, *args):
    proc = subprocess.run(
        [binary, xml, *args], cwd=folder, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    (folder / (xml + ".log")).write_text(proc.stdout)
    _check(proc.returncode == 0, f"Failed solver in drive {folder.name}")
    if xml == "case.xml":
        steps = ET.parse(folder / xml).find("FDTD").get("NumberOfTimesteps")
        _check(f"Time for {steps} iterations" in proc.stdout, f"Incomplete fixed-step run in drive {folder.name}")


def _probe_indices(path):
    _check(path.exists(), f"Missing probe {path.name}")
    with path.open() as stream:
        header = "".join(stream.readline() for _ in range(4))
    pairs = re.findall(r"->\s*\[(\d+),\s*(\d+),\s*(\d+)\]", header)
    _check(len(pairs) == 2, f"Missing Yee probe coordinates {path.name}")
    return np.array(pairs, dtype=int)


def _verify_stagger(folder, i, d, axes=None, gap=None):
    # openEMS writes the lower primary index for each dual cell in the H probe header.
    u = _probe_indices(folder / f"u{i}")
    h = _probe_indices(folder / f"i{i}")
    transverse = np.arange(3) != d
    mid = (u[0, d] + u[1, d] - 1) // 2
    if axes is not None:
        _, lo, hi = gap
        expected = np.array([[np.searchsorted(axis, v) for axis, v in zip(axes, pt)] for pt in (lo, hi)])
        _check(np.array_equal(u, expected), f"Voltage probe snapped off feed in drive {folder.name}")
        mid = _dual_index(axes[d], lo[d], hi[d])
    _check(
        u[0, d] <= mid < u[1, d]
        and np.all(h[:, d] == mid)
        and np.array_equal(u[0, transverse], u[1, transverse])
        and np.array_equal(h[1, transverse], u[0, transverse])
        and np.array_equal(h[0, transverse], u[0, transverse] - 1),
        f"Incorrect dual-Yee contour in drive {folder.name}",
    )


def _phasor(path, f):
    _check(path.exists(), f"Missing probe {path.name}")
    try:
        data = np.loadtxt(path, comments=("#", "%"), ndmin=2)
    except ValueError as exc:
        raise AssumptionViolation(HypothesisId.H10, f"Malformed probe {path.name}") from exc
    _check(data.shape[1] == 2 and len(data) > 10 and np.isfinite(data).all(), f"Invalid samples {path.name}")
    time, signal = data.T
    peak = np.max(abs(signal))
    _check(
        peak > 0 and np.max(abs(signal[-max(4, len(signal) // 10) :])) < 0.005 * peak,
        f"Probe has not decayed: {path.name}",
    )
    dt = np.diff(time)
    _check(
        dt[0] > 0 and np.allclose(dt, dt[0], atol=0, rtol=0.002) and dt[0] * max(f) < 0.5,
        f"Invalid sampling {path.name}",
    )
    return np.array([np.sum(signal * np.exp(-2j * math.pi * freq * time)) * dt[0] for freq in f])


def _gate(s):
    _check(np.isfinite(s).all(), "Nonfinite S matrix")
    sv = float(np.linalg.svd(s, compute_uv=False).max())
    reciprocity = float(abs(s - s.transpose(0, 2, 1)).max())
    _check(sv <= 1.02 and reciprocity <= 0.02, f"Power wave violation: {sv=}, {reciprocity=}")
    return sv, reciprocity


def _sweep(root, binary, p, canonical, scene, axes, f, far=None):
    n = len(scene.gaps)
    inc = np.empty((len(f), n, n), complex)
    ref = np.empty_like(inc)
    r = p.z0_mohm * 0.001
    for j in range(n):
        folder = root / str(j)
        folder.mkdir(parents=True)
        (folder / "case.xml").write_bytes(_write_xml(p, canonical, scene, axes, j, far))
        _run(folder, binary, "case.xml", "--numThreads=1")
        for i in range(n):
            _verify_stagger(folder, i, scene.gaps[i][0], axes, scene.gaps[i])
            voltage = _phasor(folder / f"u{i}", f)
            current = _phasor(folder / f"i{i}", f)
            inc[:, i, j] = voltage + r * current
            ref[:, i, j] = voltage - r * current
    _check(
        np.all(np.linalg.cond(inc) < 1e6)
        and np.min(abs(inc.diagonal(axis1=1, axis2=2))) > 1e-5 * abs(inc).max(),
        f"Unresolved port drive in {root.name}",
    )
    s = ref @ np.linalg.inv(inc)
    return s, abs(inc[:, 0, 0]) ** 2 / (2 * r), _gate(s)


def _far(folder, binary, freq, incident, accepted):
    try:
        import h5py
    except ImportError as exc:
        raise InfraViolation("IV-OUTAGE", "Missing h5py for nf2ff") from exc
    doc = ET.Element("nf2ff", Outfile="result.h5", freq=str(freq), Center="0,0,0", NumThreads="1")
    for name, n in (("theta", 37), ("phi", 73)):
        ET.SubElement(doc, name).text = _csv(np.arange(n) * math.pi / 36)
    for i in range(6):
        ET.SubElement(doc, "Planes", E_Field=f"E{i}.h5", H_Field=f"H{i}.h5")
    ET.ElementTree(doc).write(folder / "far.xml")
    _run(folder, binary, "far.xml")
    _check((folder / "result.h5").is_file(), f"Missing nf2ff result in drive {folder.name}")
    with h5py.File(folder / "result.h5") as file:
        attrs = file["nf2ff"].attrs
        power = float(attrs["Prad"][0])
        direct = float(attrs["Dmax"][0])
        pattern = file["nf2ff/P_rad/FD/f0"][:]
        _check(
            math.isclose(attrs["Frequency"][0], freq, rel_tol=1e-6)
            and np.isfinite(pattern).all()
            and pattern.shape == (73, 37)
            and pattern.min() >= 0
            and pattern.max() > 0
            and 0 < power <= accepted * 1.05
            and 0 < direct < math.inf,
            f"Far field energy mismatch {power=} {accepted=} {direct=}",
        )
    return 10 * math.log10(direct), 10 * math.log10(direct * power / incident)


def _extract(board, canonical, p, mode, openems, nf2ff):
    allowed = p.allow_dc_short_shunt or p.kind == "shunt_fed_antenna"
    mode = FidelityMode(mode)
    base = dict(
        port_id=p.port_id,
        observable_key=f"rf:{p.port_id}",
        fidelity_mode=mode,
        executed_fidelity_mode=mode,
        solver_backend="openEMS 0.0.35",
        fixed_timestep_cap=p.max_timesteps,
        shunt_dc_short_allowed=allowed,
        pml_cells=PML,
    )
    if mode == FidelityMode.TWO_D_ONLY:
        return RfExtraction(**base, verdict=Verdict.SKIPPED, skip_reason=SkipReason.FIDELITY_MODE_EXCLUDED)
    scene = _scene(board, canonical, p, mode, allowed)
    antenna = len(scene.gaps) == 1

    def executable(binary):
        path = shutil.which(binary)
        if not path:
            raise InfraViolation("IV-OUTAGE", "Unavailable RF solver executable")
        return str(Path(path).absolute())

    openems = executable(openems)
    if antenna:
        nf2ff = executable(nf2ff)
    f = np.linspace(p.freq_start_hz, p.freq_stop_hz, p.freq_points)
    coarse_axes = _grid(scene, 0.8)
    axes = _grid(scene, 0.6)
    _check(any(not np.array_equal(a, b) for a, b in zip(coarse_axes, axes)), "No independent RF refinement")
    try:
        with tempfile.TemporaryDirectory(prefix="openems-") as tmp:
            root = Path(tmp)
            coarse, _, _ = _sweep(root / "coarse", openems, p, canonical, scene, coarse_axes, f)
            s, _, (sv, rec) = _sweep(root / "fine", openems, p, canonical, scene, axes, f)
            shift = float(abs(s - coarse).max())
            _check(shift < 0.01, f"S matrix refinement shift {shift}")
            k = int(np.argmin(abs(s[:, 0, 0])))
            direct = gain = None
            if antenna:
                check, power, _ = _sweep(root / "pattern", openems, p, canonical, scene, axes, f, f[k])
                _check(abs(check - s).max() < 0.001, "Inconsistent nf2ff rerun")
                direct, gain = _far(
                    root / "pattern" / "0", nf2ff, f[k], power[k], power[k] * (1 - abs(s[k, 0, 0]) ** 2)
                )
    except OSError as exc:
        raise InfraViolation("IV-OUTAGE", "openEMS workspace I/O failed") from exc

    def db(a):
        return (20 * np.log10(np.maximum(abs(a), 1e-15))).tolist()

    reflection = db(s[:, 0, 0])
    notes = [
        "PEC sheets, band-center dielectric conductivity. Error terms estimated.",
    ]
    uncertainty = 0.02
    if any(layer.tan_delta_ppm is None for layer in scene.dielectrics):
        notes.append("Missing tan_delta_ppm. Assuming 0.02 dielectric loss tangent.")
        uncertainty = 0.04
    if k in (0, len(f) - 1):
        notes.append("S11 minimum at band edge. Resonance not bracketed.")
    return RfExtraction(
        **base,
        verdict=Verdict.VERIFIED,
        crop_box=scene.crop,
        freqs_hz=f.tolist(),
        s11_db=reflection,
        s21_db=[] if antenna else db(s[:, 1, 0]),
        f_res_ghz=f[k] * 1e-9,
        s11_min_db=reflection[k],
        directivity_dbi=direct,
        realized_gain_dbi=gain,
        kurokawa_max_sv=sv,
        reciprocity_max_err=rec,
        max_cell_lambda_frac=max(max(np.diff(a)) for a in axes) / scene.wave,
        notes=notes,
        rf_error_bounds=ErrorDecomposition(
            e_numerical=shift,
            e_model=0.03,
            e_input=uncertainty,
            e_dimensional=0.02,
            e_total=math.hypot(shift, 0.03, uncertainty, 0.02),
            unit="|S|",
        ),
    )


def extract_rf_ports(
    board,
    canonical,
    *,
    fidelity_mode=FidelityMode.TWO_D_PLUS_3D_ROI,
    openems_bin="openEMS",
    nf2ff_bin="nf2ff",
) -> list[RfExtraction]:
    return [
        _extract(board, canonical, p, fidelity_mode, openems_bin, nf2ff_bin) for p in board.contract.rf_ports
    ]
