"""Conformal PCB volumes for Elmer. No ElmerGrid or mesh interpolation.

Fragment the projected stack once. Every interface then shares Gmsh nodes.
Extrude each triangle with the same global edge-diagonal rule, including
the faceted cylindrical liners. Coordinates become metres on export.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import time
import math
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import xml.etree.ElementTree as ET
from scipy.spatial import cKDTree

import numpy as np
import shapely as sh

from schemas.errors import (
    AssumptionViolation,
    CandidateViolation,
    CandidateViolationCode,
    FidelityMode,
    HypothesisId,
    InfraViolation,
    InfraViolationCode,
)
from schemas.field_model import ThermalFieldExtraction
from .gmsh_mesher import GMSH_LOCKS
from .thermal_2d import (
    validate_thermal_inputs,
    Layer,
    _check_enclosure,
    _cavity,
    _air_properties,
    _temperature_cells,
    _film_h,
    SIGMA,
    _balance,
    _domain,
    _law,
    _require,
    _result,
    _sheet_weights,
)

ELMER_BACKEND = "elmer_3d_conformal"
_MAX_TETS = 1_200_000
_LOCK = threading.Lock()
_OPTIONS = {
    **GMSH_LOCKS,
    "General.Terminal": 0,
    "Mesh.RandomFactor": 1e-9,
    "Mesh.Algorithm": 6,
    "Mesh.ElementOrder": 1,
    "Mesh.RecombineAll": 0,
    "Mesh.MeshSizeExtendFromBoundary": 0,
}


def _cap(n):
    if n > _MAX_TETS:
        raise CandidateViolation(
            CandidateViolationCode.CV_COMPLEXITY, f"Thermal mesh {n} exceeds {_MAX_TETS} tets"
        )


def _fragments(d):
    boundaries = [d.outline.boundary]
    for geom in [*(s.metal for s in d.layers), *(c.shape for c in d.contacts), *d.openings]:
        for poly in sh.get_parts(geom):
            if poly.area:
                boundaries.append(poly.boundary)
    for via in d.vias:
        for radius in (via.outer, via.inner):
            if radius:
                boundaries.append(via.point.buffer(radius, quad_segs=12).boundary)
    # Snap intersections to the BoardIR nanometre lattice before noding.
    network = sh.union_all(boundaries, grid_size=1e-6)
    parts = sh.get_parts(sh.polygonize(sh.get_parts(network)))
    faces = [sh.orient_polygons(sh.normalize(p)) for p in parts if d.outline.covers(p.representative_point())]
    return sorted(faces, key=lambda p: (p.bounds, p.wkb))


def _triangulate(d, spacing, steps):
    try:
        import gmsh
    except (ImportError, OSError) as exc:
        raise InfraViolation(InfraViolationCode.IV_OUTAGE, "Gmsh unavailable") from exc
    faces = _fragments(d)
    _cap(
        3
        * steps
        * max(
            len(faces), math.ceil(d.outline.area / spacing**2), sum(len(p.exterior.coords) - 3 for p in faces)
        )
    )
    with _LOCK:
        own = not gmsh.isInitialized()
        if own:
            gmsh.initialize([], readConfigFiles=False, interruptible=False)
        model = gmsh.model
        previous = model.getCurrent()
        options = {**_OPTIONS, "Mesh.MeshSizeMax": spacing}
        saved = {k: gmsh.option.getNumber(k) for k in options}
        model.add("thermal_conformal")
        try:
            for key, value in options.items():
                gmsh.option.setNumber(key, value)
            geo = model.geo
            points, lines = {}, {}
            for face in faces:
                loops = []
                for ring in (face.exterior, *face.interiors):
                    ids = []
                    for xy in ring.coords:
                        if xy not in points:
                            points[xy] = geo.addPoint(*xy, 0, spacing)
                        ids.append(points[xy])
                    edges = []
                    for a, b in zip(ids, ids[1:]):
                        if (a, b) not in lines:
                            edge = geo.addLine(a, b)
                            lines[a, b], lines[b, a] = edge, -edge
                        edges.append(lines[a, b])
                    loops.append(geo.addCurveLoop(edges))
                geo.addPlaneSurface(loops)
            geo.synchronize()
            model.mesh.generate(2)
            ids, xyz, _ = model.mesh.getNodes()
            _, nodes = model.mesh.getElementsByType(2)
            order = np.argsort(ids)
            triangles = np.searchsorted(ids[order], nodes).reshape(-1, 3)
            xy = xyz.reshape(-1, 3)[order, :2]
            _require(len(triangles) > 0, "Gmsh returned no triangles")
            return xy, triangles
        finally:
            model.remove()
            if own:
                gmsh.finalize()
            else:
                for key, value in saved.items():
                    gmsh.option.setNumber(key, value)
                if previous:
                    model.setCurrent(previous)


@dataclass
class Mesh:
    nodes: np.ndarray
    tets: np.ndarray
    body_ids: np.ndarray
    bodies: list  # copper flag, volumetric power W/m³
    body_layers: list[int]
    boundary: list  # patch id, parent tet id, outward nodes
    patches: list  # side, emissivity, contacts, area m²


def _extrude(d, xy, triangles, divisions):
    """Three positive-volume tets per prism. Sort before splitting so
    neighbouring prisms use the same diagonal regardless of winding.
    """
    _cap(3 * len(triangles) * sum(divisions))
    tri = np.sort(triangles, axis=1)
    a, b, c = xy[tri].transpose(1, 0, 2)
    cross = (b[:, 0] - a[:, 0]) * (c[:, 1] - a[:, 1]) - (c[:, 0] - a[:, 0]) * (b[:, 1] - a[:, 1])
    areas = abs(cross) * 0.5
    _require(
        np.all(areas > 0) and math.isclose(areas.sum(), d.outline.area, rel_tol=1e-6),
        "Degenerate or incomplete Gmsh footprint",
    )
    x, y = xy[tri].mean(axis=1).T
    n = len(xy)
    copper = np.array([sh.intersects_xy(s.metal, x, y) for s in d.layers])
    solid = np.ones_like(copper)
    walls = []
    for v in d.vias:
        span = slice(v.first, v.last + 1)
        outer = sh.intersects_xy(v.point.buffer(v.outer, quad_segs=12), x, y)
        inner = sh.intersects_xy(v.point.buffer(v.inner, quad_segs=12), x, y)
        _require(np.any(outer & ~inner), "Unresolved Gmsh via")
        walls.append(np.flatnonzero(outer & ~inner))
        copper[span, outer] = True
        solid[span, inner] = False
    density = np.zeros_like(copper, dtype=float)
    membership = [[[] for _ in tri] for _ in range(2)]
    for i, contact in enumerate(d.contacts):
        side = contact.side
        mask = sh.intersects_xy(contact.shape, x, y) & solid[-side] & copper[-side]
        area = areas[mask].sum()
        _require(area > 0, f"Unmeshed pad on {contact.ref}")
        density[-side, mask] += contact.watts / (area * d.layers[-side].depth * 1e-9)
        for j in np.flatnonzero(mask):
            membership[side][j].append(i)
    if d.joule:
        tree = sh.STRtree(sh.polygons(xy[tri]))
        barrel_cells = d.barrel_cells()
        for layer, u, v, p in d.joule:
            number = barrel_cells.get((layer, u, v))
            if number is not None:
                idx = walls[number]
                density[layer, idx] += p / (areas[idx].sum() * d.layers[layer].depth * 1e-9)
                continue
            idx, w = _sheet_weights(d, tree, layer, u, v, solid[layer])
            density[layer, idx] += p * w / (areas[idx] * d.layers[layer].depth * 1e-9)
    bodies = {}
    patches = {}
    patch_areas = []
    tets = []
    body_ids = []
    boundary = []
    z = [0.0]
    tet_count = 0
    for k, (layer, steps) in enumerate(zip(d.layers, divisions, strict=True)):
        ids = np.flatnonzero(solid[k])
        materials = np.array(
            [bodies.setdefault((k, bool(copper[k, i]), float(density[k, i])), len(bodies) + 1) for i in ids],
            dtype=int,
        )
        for step in range(steps):
            bot = tri[ids] + n * (len(z) - 1)
            top = bot + n
            z.append(z[-1] + layer.depth / steps)
            u, v, w = bot.T
            U, V, W = top.T
            block = np.stack([np.c_[u, v, w, W], np.c_[u, v, W, V], np.c_[u, U, V, W]], axis=1)
            neg = cross[ids] < 0
            block[neg] = block[neg][:, :, [1, 0, 2, 3]]
            tets.append(block.reshape(-1, 4))
            body_ids.append(np.repeat(materials, 3))
            for s, exterior in enumerate(
                (k == 0 and step == 0, k == len(d.layers) - 1 and step == steps - 1)
            ):
                if not exterior:
                    continue
                eps = d.emissivity(s, x, y)
                for j, i in enumerate(ids):
                    key = (s, float(eps[i]), tuple(membership[s][i]))
                    tag = patches.setdefault(key, len(patches) + 1)
                    if tag > len(patch_areas):
                        patch_areas.append(0.0)
                    patch_areas[tag - 1] += areas[i] * 1e-6
                    nodes = (top if s else bot)[j]
                    if (cross[i] > 0) != bool(s):
                        nodes = nodes[::-1]
                    boundary.append((tag, tet_count + j * 3 + 1 + 2 * s, nodes))
            tet_count += 3 * len(ids)
    elements = np.concatenate(tets)
    used = np.unique(elements)
    coords = np.c_[xy[used % n], np.array(z)[used // n]] * 0.001
    mapping = np.zeros(n * len(z), dtype=int)
    mapping[used] = np.arange(1, len(used) + 1)
    return Mesh(
        coords,
        mapping[elements],
        np.concatenate(body_ids),
        [(metal, power) for _, metal, power in bodies],
        [k for k, _, _ in bodies],
        [(tag, p, mapping[nodes]) for tag, p, nodes in boundary],
        [(*key, a) for key, a in zip(patches, patch_areas, strict=True)],
    )


def _mesh(d, spacing):
    divisions = [max(1, math.ceil(s.depth / spacing)) for s in d.layers]
    xy, tri = _triangulate(d, spacing, sum(divisions))
    return _extrude(d, xy, tri, divisions)


def _write_mesh(path, m):
    ne, nb = len(m.tets), len(m.boundary)
    (path / "mesh.header").write_text(f"{len(m.nodes)} {ne} {nb}\n2\n303 {nb}\n504 {ne}\n")
    with (path / "mesh.nodes").open("w") as f:
        for i, (x, y, z) in enumerate(m.nodes, 1):
            f.write(f"{i} -1 {x:.17g} {y:.17g} {z:.17g}\n")
    with (path / "mesh.elements").open("w") as f:
        for i, (tag, (a, b, c, e)) in enumerate(zip(m.body_ids, m.tets, strict=True), 1):
            f.write(f"{i} {tag} 504 {a} {b} {c} {e}\n")
    with (path / "mesh.boundary").open("w") as f:
        for i, (tag, parent, (a, b, c)) in enumerate(m.boundary, 1):
            f.write(f"{i} {tag} {parent} 0 303 {a} {b} {c}\n")


def _sif(d, m, h_values):
    """Temperature Loads is the integrated nodal reaction K_bulk*T - f_bulk.
    Volumetric sources keep that reaction free of applied surface power.
    """
    sections = [
        f"""Header
  CHECK KEYWORDS Warn
  Mesh DB "." "."
End
Simulation
  Coordinate System = Cartesian 3D
  Simulation Type = Steady State
  Steady State Max Iterations = 2
  Output Intervals = 1
End
Constants
  Stefan Boltzmann = {SIGMA}
End
Equation 1
  Active Solvers(3) = 1 2 3
End
Initial Condition 1
  Temperature = {d.ambient}
End
Solver 1
  Equation = "Heat Equation"
  Procedure = "HeatSolve" "HeatSolver"
  Variable = Temperature
  Variable DOFs = 1
  Linear System Solver = Direct
  Linear System Direct Method = Umfpack
  Steady State Convergence Tolerance = 1e-8
  Nonlinear System Convergence Tolerance = 1e-12
  Nonlinear System Max Iterations = 60
  Nonlinear System Newton After Iterations = 2
  Nonlinear System Newton After Tolerance = 1e-3
  Calculate Loads = Logical True
  Save Bulk System = Logical True
End
Solver 3
  Exec Solver = After Simulation
  Equation = "Spatial copper temperatures"
  Procedure = "ResultOutputSolve" "ResultOutputSolver"
  Output File Name = "copper"
  Vtu Format = Logical True
  Ascii Output = Logical True
  Single Precision = Logical False
  Scalar Field 1 = String "Temperature"
End"""
    ]
    for tag, (metal, power) in enumerate(m.bodies, 1):
        layer = d.layers[m.body_layers[tag - 1]]
        xy, z, capacity = layer.material(metal)
        density = 8960 if metal else 1800
        sections.append(f"""Material {tag}
  Density = {density}
  Heat Capacity = {capacity / density:.17g}
  Heat Conductivity(3,3) = Real {xy} 0 0 0 {xy} 0 0 0 {z}
End""")
        sections.append(f"""Body {tag}
  Target Bodies(1) = {tag}
  Equation = 1
  Initial Condition = 1
  Material = {tag}
  Body Force = {tag}
End
Body Force {tag}
  Volumetric Heat Source = Real {power:.17g}
End""")
    for tag, (side, eps, _, _) in enumerate(m.patches, 1):
        sink, h, rad = _law(d, side)
        lines = [
            f"Boundary Condition {tag}",
            f"  Target Boundaries(1) = {tag}",
            "  Save Scalars = Logical True",
        ]
        if side == 0:
            lines.append("  Bottom Reaction = Logical True")
        if h is None:
            lines.append(f"  Temperature = {sink}")
        else:
            value = h_values[tag - 1] if isinstance(h, str) else h
            lines.extend([f"  External Temperature = {sink}", f"  Heat Transfer Coefficient = {value:.17g}"])
            if rad:
                lines.extend(["  Radiation = Idealized", f"  Emissivity = {eps:.17g}"])
        sections.append("\n".join([*lines, "End"]))
    sections.append("""Solver 2
  Exec Solver = After Simulation
  Equation = "SaveScalars"
  Procedure = "SaveData" "SaveScalars"
  Filename = "thermal.dat"
  Variable 1 = String "Temperature"
  Operator 1 = String "max"
  Variable 2 = String "Temperature"
  Operator 2 = String "int mean"
  Variable 3 = String "Temperature Loads"
  Operator 3 = String "boundary sum"
  Variable 4 = String "Temperature"
  Operator 4 = String "boundary int mean"
  Variable 5 = String "Temperature Loads"
  Operator 5 = String "boundary sum"
  Mask Name 5 = String "Bottom Reaction"
End""")
    return "\n".join(sections) + "\n"


def _read(path, m, d):
    try:
        rows = path.read_text().strip().splitlines()
        data = np.array([float(v.replace("D", "E")) for v in rows[-1].split()])
    except (OSError, ValueError, IndexError) as exc:
        raise AssumptionViolation(HypothesisId.H11, "Missing or malformed Elmer scalars") from exc
    _require(len(data) == 4 + len(m.patches) and np.isfinite(data).all(), "Invalid Elmer scalar coverage")
    peak, mean, load, *temps, bottom = data
    throughput = abs(bottom) + abs(load - bottom)
    _require(peak >= mean > 0 and all(0 < t <= peak + 1e-7 for t in temps), "Invalid Elmer temperatures")
    _balance(d.power, -load, throughput)
    if d.power > 0:
        _require(
            peak > min(_law(d, s)[0] for s in range(2)), "Powered Elmer solution has no temperature rise"
        )
    pads = []
    for i in range(len(d.contacts)):
        pieces = [
            (t, area) for t, (_, _, members, area) in zip(temps, m.patches, strict=True) if i in members
        ]
        _require(bool(pieces), "Missing pad temperature")
        pads.append(math.fsum(t * a for t, a in pieces) / math.fsum(a for _, a in pieces))
    return peak, mean, -load, pads, temps, throughput


def _spatial(path, m, d, peak):
    """Match serial VTU points by coordinates, independent of Elmer node numbering."""
    outputs = sorted(path.glob("copper*.vtu"))
    _require(len(outputs) == 1, "Missing or ambiguous Elmer temperature output")
    try:
        piece = ET.parse(outputs[0]).find(".//Piece")
        coordinates = piece.find("Points/DataArray")
        field = next(
            a for a in piece.findall("PointData/DataArray") if a.get("Name", "").lower() == "temperature"
        )
        points = np.fromstring(coordinates.text, sep=" ").reshape(-1, 3)
        temp = np.fromstring(field.text, sep=" ")
    except (ET.ParseError, StopIteration, AttributeError, TypeError, ValueError) as exc:
        raise AssumptionViolation(HypothesisId.H11, "Malformed Elmer temperature output") from exc
    _require(
        points.shape == m.nodes.shape
        and np.isfinite(points).all()
        and len(temp) == len(points)
        and np.isfinite(temp).all()
        and min(temp) > 0
        and math.isclose(max(temp), peak, rel_tol=1e-6),
        "Invalid Elmer nodal temperatures",
    )
    distance, ids = cKDTree(points).query(m.nodes)
    _require(distance.max() < 1e-9 and len(np.unique(ids)) == len(ids), "Elmer node mismatch")
    nodal = temp[ids]
    spatial = []
    layers = np.asarray(m.body_layers)
    metals = np.array([metal for metal, _ in m.bodies])
    for i, layer in enumerate(d.layers):
        if not layer.copper:
            continue
        selected = ((layers == i) & metals)[m.body_ids - 1]
        tets = m.tets[selected] - 1
        if not len(tets):
            continue
        xyz = m.nodes[tets]
        volume = np.linalg.det(xyz[:, 1:] - xyz[:, :1]) / 6
        spatial.extend(
            _temperature_cells(layer.lid, xyz[:, :, :2].mean(axis=1) * 1e9, nodal[tets].mean(axis=1), volume)
        )
    return spatial


def _solve(d, m, binary):
    with tempfile.TemporaryDirectory(prefix="b4-elmer-") as root:
        path = Path(root)
        _write_mesh(path, m)
        variable = [i for i, (side, *_) in enumerate(m.patches) if isinstance(_law(d, side)[1], str)]
        h = np.ones(len(m.patches)) * 5
        for _ in range(50):
            (path / "case.sif").write_text(_sif(d, m, h))
            output = path / "thermal.dat"
            output.unlink(missing_ok=True)
            for old in path.glob("copper*.vtu"):
                old.unlink()
            try:
                proc = subprocess.run(
                    [binary, "case.sif"],
                    cwd=root,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    timeout=1200,
                    check=False,
                    env={**os.environ, "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1", "LC_ALL": "C"},
                )
            except subprocess.TimeoutExpired as exc:
                raise InfraViolation(InfraViolationCode.IV_TIMEOUT, "ElmerSolver timeout") from exc
            except OSError as exc:
                raise InfraViolation(InfraViolationCode.IV_OUTAGE, "ElmerSolver binary unavailable") from exc
            _require(
                proc.returncode == 0 and "did not converge" not in proc.stdout.lower(),
                f"Elmer failure {proc.returncode}: {proc.stdout[-1500:]}",
            )
            peak, mean, out, pads, temps, throughput = _read(output, m, d)
            update = h.copy()
            for i in variable:
                update[i] = _film_h(d, m.patches[i][0], temps[i] - d.ambient)
            if np.allclose(h, update, rtol=1e-7, atol=1e-8):
                return peak, mean, out, pads, throughput, _spatial(path, m, d, peak)
            h = 0.4 * h + 0.6 * update
    _require(False, "Elmer convection did not converge")


def extract_thermal_elmer_3d(
    board,
    canonical,
    *,
    fidelity_mode=FidelityMode.TWO_D_PLUS_3D_ROI,
    device_power_map_w=None,
    spatial_joule_heat_map=None,
    crop_box=None,
    elmer_bin="ElmerSolver",
) -> ThermalFieldExtraction:
    validate_thermal_inputs(board)
    if board.thermal_boundary and board.thermal_boundary.enclosure:
        _require(fidelity_mode in (FidelityMode.TWO_D_PLUS_3D_ROI, FidelityMode.FULL_3D), "Invalid 3D mode")
        _require(crop_box is None or fidelity_mode != FidelityMode.FULL_3D, "Full board cannot use crop")
        d = _domain(board, canonical, device_power_map_w, spatial_joule_heat_map, crop_box)
        _check_enclosure(d)
        return _conjugate(d, fidelity_mode, crop_box, elmer_bin)
    binary = shutil.which(elmer_bin)
    if not binary:
        raise InfraViolation(InfraViolationCode.IV_OUTAGE, "ElmerSolver binary unavailable")
    _require(fidelity_mode in (FidelityMode.TWO_D_PLUS_3D_ROI, FidelityMode.FULL_3D), "Invalid 3D mode")
    _require(crop_box is None or fidelity_mode != FidelityMode.FULL_3D, "Full board cannot use crop")
    d = _domain(board, canonical, device_power_map_w, spatial_joule_heat_map, crop_box)
    _require(d.bc.transient_duration_ms is None, "Elmer extraction is steady state only")
    binary = str(Path(binary).resolve())
    coarse = _solve(d, _mesh(d, 1.0), binary)
    m = _mesh(d, 0.5)
    peak, mean, out, pads, throughput, spatial = _solve(d, m, binary)
    error = max(
        [abs(peak - coarse[0]), abs(mean - coarse[1])] + [abs(a - b) for a, b in zip(pads, coarse[3])]
    )
    return _result(
        d,
        fidelity_mode if crop_box is not None else FidelityMode.FULL_3D,
        crop_box,
        ELMER_BACKEND,
        peak,
        mean,
        out,
        pads,
        error,
        [
            "Insulated ROI cut planes." if crop_box else "Full outline; no crop supplied.",
            f"{len(m.tets)} conformal tets. Pad sources are volumetric in the exterior copper.",
            "Numerical term: maximum 1 mm vs 0.5 mm mesh temperature difference.",
        ],
        throughput=throughput,
        spatial_temp_map_k=spatial,
    )


_CAVITY_LIMIT = 350_000
_WALL, _IN, _OUT, _PIN = range(1, 5)


def _cavity_cap(n):
    if n > _CAVITY_LIMIT:
        raise CandidateViolation(
            CandidateViolationCode.CV_COMPLEXITY, f"Conjugate mesh {n} exceeds {_CAVITY_LIMIT} tets"
        )


def _regime(d, rise):
    e = d.bc.enclosure
    length, dh, _, _ = _cavity(e)
    nu, alpha, _, _ = _air_properties(d.ambient)
    if e.fan_velocity_mm_per_s:
        re = e.fan_velocity_mm_per_s * 1e-3 * dh / nu
        _require(re <= 2300, f"Laminar duct bound exceeded Re={re:.8g}")
        return f"Re={re:.8g}"
    ra = 9.80665 * length**3 * abs(rise) / (d.ambient * nu * alpha)
    _require(ra <= 1e6, f"Laminar buoyancy bound exceeded Ra={ra:.8g}")
    return f"Ra={ra:.8g}"


def _flow_axis(e):
    axis = e.fan_axis if e.fan_velocity_mm_per_s else e.gravity_axis
    sign = 1 if axis[0] == "+" else -1
    return "xyz".index(axis[1]), sign if e.fan_velocity_mm_per_s else -sign


@dataclass
class CavityMesh:
    mesh: Mesh
    board: Mesh
    # One-based node ids in mesh, in original board order.
    board_nodes: np.ndarray
    emissivities: dict
    air_id: int
    wall_id: int
    reference: int | None


def _cavity_mesh(d, spacing):
    """Extrude one common partition. Reuse the PCB's actual material and
    heat tags, filling only the complement (including open bores) with air.
    The enclosure specification has no wall stock: assume a 1 mm shell.
    """
    e = d.bc.enclosure
    axis, sign = _flow_axis(e)
    x, y, X, Y = d.outline.bounds
    centre = np.array([(x + X) / 2, (y + Y) / 2])
    half = np.array([e.length_nm, e.width_nm]) / 2e6
    _require(
        np.all(half - [(X - x) / 2, (Y - y) / 2] >= e.side_clearance_nm / 1e6 - 1e-7)
        and np.all(half > [(X - x) / 2, (Y - y) / 2]),
        "PCB exceeds cavity width or length",
    )
    lo, hi = centre - half, centre + half
    inner = sh.box(*lo, *hi)
    outer = sh.box(*(lo - 1), *(hi + 1))
    vent = e.vent_open_area_ppm * 1e-6
    a, b = lo.copy(), hi.copy()
    # Opposed strip ports. Extend into the shell, but not the corner posts.
    if axis < 2:
        a[axis] -= 1
        b[axis] += 1
    transverse = 1 if axis == 0 else 0
    a[transverse] = centre[transverse] - half[transverse] * vent
    b[transverse] = centre[transverse] + half[transverse] * vent
    aperture = sh.box(*a, *b) if vent else sh.Polygon()
    masks = [d.outline, inner, aperture]
    projected = replace(d, outline=outer, layers=d.layers + [Layer(None, 0, g) for g in masks])
    dz = [layer.depth for layer in d.layers]
    high, low = e.top_clearance_nm / 1e6, e.bottom_clearance_nm / 1e6
    extra = e.height_nm / 1e6 - high - low - sum(dz)
    _require(extra >= -1e-6, "PCB exceeds cavity height")
    high += max(0.0, extra) / 2
    low += max(0.0, extra) / 2
    _require(min(low, high) > 0, "Air gap required above and below PCB")
    _cavity_cap(3 * (len(d.layers) + 2 + math.ceil((high + low) * 2 / spacing)))

    def graded(gap):
        n = max(3, math.ceil(2 * gap / spacing))
        return gap * np.linspace(0.0, 1.0, n + 1) ** 1.35

    z = np.r_[
        -low - 1, -graded(low)[:0:-1], 0.0, np.cumsum(dz), sum(dz) + graded(high)[1:], sum(dz) + high + 1
    ]
    steps = len(z) - 1
    _cavity_cap(3 * steps * max(1, math.ceil(outer.area / spacing**2)))
    xy, tri = _triangulate(projected, spacing, steps)
    _cavity_cap(3 * steps * len(tri))
    tri = np.sort(tri, axis=1)
    cx, cy = xy[tri].mean(axis=1).T
    pcb, inside, port = [sh.intersects_xy(g, cx, cy) for g in masks]
    board = _extrude(d, xy, tri[pcb], [1] * len(d.layers))
    air_id = len(board.bodies) + 1
    wall_id = air_id + 1
    n = len(xy)
    nodes = np.c_[np.tile(xy, (len(z), 1)), np.repeat(z, n)] * 0.001
    distance, idx = cKDTree(nodes).query(board.nodes)
    _require(max(distance) < 1e-12 and len(set(idx)) == len(idx), "PCB interface mismatch")
    pcb_tets = idx[board.tets - 1]
    tets, tags = [pcb_tets], [board.body_ids]
    start = np.searchsorted(z, 0.0)
    occupied = np.zeros((len(d.layers), len(tri)), bool)
    # The lowest tet of every solid prism contains the three bottom nodes.
    lookup = {tuple(row): i for i, row in enumerate(tri)}
    for tet in pcb_tets[::3]:
        occupied[tet[0] // n - start, lookup[tuple(sorted(tet[:3] % n))]] = True
    for k in range(steps):
        shell = k in (0, steps - 1)
        fluid = inside if not shell else np.zeros_like(inside)
        opening = (
            port & ~inside
            if not shell and axis != 2
            else port & inside
            if shell and axis == 2
            else np.zeros_like(inside)
        )
        keep = ~opening
        if start <= k < start + len(d.layers):
            keep &= ~occupied[k - start]
        u, v, w = (tri[keep] + k * n).T
        block = np.stack(
            [np.c_[u, v, w, w + n], np.c_[u, v, w + n, v + n], np.c_[u, u + n, v + n, w + n]], axis=1
        )
        p = nodes[block[:, 0]]
        flip = np.linalg.det(p[:, 1:] - p[:, :1]) < 0
        block[flip] = block[flip][:, :, [1, 0, 2, 3]]
        tets.append(block.reshape(-1, 4))
        tags.append(np.repeat(np.where(fluid[keep], air_id, wall_id), 3))
    elements = np.concatenate(tets)
    tags = np.concatenate(tags)
    used, inverse = np.unique(elements.ravel(), return_inverse=True)
    nodes = nodes[used]
    elements = inverse.reshape(-1, 4) + 1
    idx = np.searchsorted(used, idx) + 1
    # Pair identically triangulated faces by global node ids. Normals
    # on radiators point out of the adjacent solid and into the air.
    faces = elements[:, [(0, 2, 1), (1, 2, 3), (0, 1, 3), (0, 3, 2)]].reshape(-1, 3)
    keys = np.sort(faces, axis=1)
    order = np.lexsort(keys.T)
    same = np.all(np.diff(keys[order], axis=0) == 0, axis=1)
    _require(not np.any(same[1:] & same[:-1]), "Nonmanifold enclosure")
    exterior = order[~(np.r_[False, same] | np.r_[same, False])]
    pairs = np.c_[order[:-1][same], order[1:][same]]
    air = tags[pairs // 4] == air_id
    interfaces = pairs[air.sum(axis=1) == 1]
    solid = interfaces[tags[interfaces // 4] != air_id]
    boundary = []
    emissivities = {}
    ref = None
    for i in exterior:
        tag = _WALL
        if tags[i // 4] == air_id:
            face = nodes[faces[i] - 1]
            _require(vent and np.ptp(face[:, axis]) < 1e-10, "Unexpected open cavity")
            mid = centre[axis] if axis < 2 else (sum(dz) + high - low) / 2
            tag = _IN if sign * (face[0, axis] * 1000 - mid) < 0 else _OUT
        boundary.append((tag, int(i // 4 + 1), faces[i]))
    for i in solid:
        if tags[i // 4] == wall_id:
            eps = e.wall_emissivity_ppm * 1e-6
            if not vent and ref is None:
                ref = int(faces[i, 0])
        else:
            xyz = nodes[faces[i] - 1] * 1000
            mid = xyz.mean(axis=0)
            eps = d.fab.fr4_emissivity_ppm * 1e-6
            if np.ptp(xyz[:, 2]) < 1e-10:
                eps = float(d.emissivity(int(mid[2] > 0), *mid[:2]))
        tag = emissivities.setdefault(eps, 6 + len(emissivities))
        boundary.append((tag, int(i // 4 + 1), faces[i]))
    _require(not vent or {_IN, _OUT} <= {t for t, _, _ in boundary}, "Unresolved vents")
    mesh = Mesh(nodes, elements, tags, board.bodies, board.body_layers, boundary, [])
    # This build forms dense Gebhart factors. Bound storage separately
    # from the tetrahedra to avoid exhausting a 6 GiB worker.
    if d.bc.radiation_enabled and 48 * len(solid) ** 2 > 4 * 1024**3:
        raise CandidateViolation(
            CandidateViolationCode.CV_COMPLEXITY, "Radiation factors exceed memory budget"
        )
    return CavityMesh(mesh, board, idx, emissivities, air_id, wall_id, ref)


def _write_cavity(path, cm):
    m = cm.mesh
    _write_mesh(path, m)
    if cm.reference is not None:
        nb, ne = len(m.boundary), len(m.tets)
        (path / "mesh.header").write_text(f"{len(m.nodes)} {ne} {nb + 1}\n3\n101 1\n303 {nb}\n504 {ne}\n")
        with (path / "mesh.boundary").open("a") as f:
            f.write(f"{nb + 1} {_PIN} 0 0 101 {cm.reference}\n")


def _conjugate_sif(d, cm):
    e = d.bc.enclosure
    axis, sign = _flow_axis(e)
    gravity = [0] * 3
    gravity["xyz".index(e.gravity_axis[1])] = 1 if e.gravity_axis[0] == "+" else -1
    linear = """  Linear System Solver = Iterative
  Linear System Iterative Method = BiCGStabl
  Linear System Preconditioning = ILU1
  Linear System Max Iterations = 1500
  Linear System Convergence Tolerance = 1e-12
  Nonlinear System Max Iterations = 40
  Nonlinear System Convergence Tolerance = 1e-9
  Steady State Convergence Tolerance = 1e-8"""
    sections = [
        f"""Header
  CHECK KEYWORDS Warn
  Mesh DB "." "."
End
Simulation
  Coordinate System = Cartesian 3D
  Simulation Type = Steady State
  Steady State Max Iterations = 60
  Output Intervals = 1
  {'View Factors = File "mesh.viewfactors"' if d.bc.radiation_enabled else ""}
End
Constants
  Gravity(4) = {" ".join(map(str, gravity))} 9.80665
  Stefan Boltzmann = {SIGMA}
End
Equation 1
  Active Solvers(2) = 2 3
End
Equation 2
  Active Solvers(3) = 1 2 3
  Convection = Computed
End
Initial Condition 1
  Temperature = {d.ambient}
End
Solver 1
  Equation = "Navier-Stokes"
  Procedure = "FlowSolve" "FlowSolver"
  Variable = Flow Solution[Velocity:3 Pressure:1]
  Stabilize = Logical True
  Nonlinear System Newton After Iterations = 3
  Nonlinear System Newton After Tolerance = 1e-3
{linear}
End
Solver 2
  Equation = "Heat Equation"
  Stabilize = Logical True
  Procedure = "HeatSolve" "HeatSolver"
  Variable = Temperature
  Variable DOFs = 1
  Calculate Loads = Logical True
  Save Bulk System = Logical True
{linear}
End
Solver 3
  Exec Solver = After Simulation
  Equation = "output"
  Procedure = "ResultOutputSolve" "ResultOutputSolver"
  Output File Name = "solution"
  Vtu Format = Logical True
  Ascii Output = Logical False
  Single Precision = Logical False
  Scalar Field 1 = String "Temperature"
  Scalar Field 2 = String "Temperature Loads"
  Vector Field 1 = String "Velocity"
End"""
    ]
    for tag in range(1, cm.wall_id + 1):
        force = ""
        if tag == cm.air_id:
            props = f"""Density = 1.2
  Heat Capacity = 1007
  Heat Conductivity = 0.0263
  Viscosity = 1.846e-5
  Heat Expansion Coefficient = {1 / d.ambient}
  Reference Temperature = {d.ambient}"""
            if not e.fan_velocity_mm_per_s:
                force = "Boussinesq = Logical True"
        elif tag == cm.wall_id:
            props = "Density = 1800\n  Heat Capacity = 1000\n  Heat Conductivity = 1.0"
        else:
            metal, power = cm.board.bodies[tag - 1]
            layer = d.layers[cm.board.body_layers[tag - 1]]
            k, kz, cap = layer.material(metal)
            rho = 8960 if metal else 1800
            props = f"""Density = {rho}
  Heat Capacity = {cap / rho}
  Heat Conductivity(3,3) = Real {k} 0 0 0 {k} 0 0 0 {kz}"""
            force = f"Volumetric Heat Source = Real {power:.17g}"
        sections.append(f"""Body {tag}
  Target Bodies(1) = {tag}
  Equation = {2 if tag == cm.air_id else 1}
  Material = {tag}
  Initial Condition = 1
  {f"Body Force = {tag}" if force else ""}
End
Material {tag}
  {props}
End""")
        if force:
            sections.append(f"Body Force {tag}\n  {force}\nEnd")
    conditions = {
        _WALL: f"External Temperature = {d.ambient}\n  Heat Transfer Coefficient = {e.wall_h_ext_mw_per_m2k / 1000}"
    }

    def velocity(speed):
        return "\n  ".join(f"Velocity {j + 1} = {sign * speed if j == axis else 0}" for j in range(3))

    if cm.reference is not None:
        conditions[_PIN] = "Pressure = 0"
    else:
        # A zero normal traction outlet imposes ambient gauge pressure
        # weakly, retaining the pressure test functions for continuity.
        conditions[_OUT] = "External Pressure = 0"
        inlet = (
            velocity(e.fan_velocity_mm_per_s / 1000) if e.fan_velocity_mm_per_s else "External Pressure = 0"
        )
        conditions[_IN] = inlet + f"\n  Temperature = {d.ambient}"
    for eps, tag in cm.emissivities.items():
        conditions[tag] = velocity(0.0)
        if d.bc.radiation_enabled:
            conditions[tag] += (
                f"\n  Radiation = Diffuse Gray\n  Emissivity = {eps}\n  Radiation Boundary = Integer 1"
            )
    for i, (tag, bc) in enumerate(conditions.items(), 1):
        sections.append(f"Boundary Condition {i}\n  Target Boundaries(1) = {tag}\n  {bc}\nEnd")
    return "\n".join(sections) + "\n"


def _nodal(path, m):
    """Read appended binary Float64 so thin copper gradients retain precision."""
    files = list(path.glob("solution*.vtu"))
    _require(len(files) == 1, "Missing or ambiguous conjugate solution")
    try:
        header, data = files[0].read_bytes().split(b'<AppendedData encoding="raw">', 1)
        piece = ET.fromstring(header + b"</VTKFile>").find(".//Piece")
        data = memoryview(data)[data.index(b"_") + 1 :]

        def read(a, count):
            offset = int(a.get("offset"))
            size = int.from_bytes(data[offset : offset + 4], "little")
            _require(
                size == 8 * count * len(m.nodes) and a.get("type") == "Float64", "Invalid VTU field size"
            )
            return np.frombuffer(data, "<f8", size // 8, offset + 4)

        points = read(piece.find("Points/DataArray"), 3).reshape(-1, 3)
        fields = {a.get("Name").lower(): a for a in piece.findall("PointData/DataArray")}
        distance, ids = cKDTree(points).query(m.nodes)
        _require(max(distance) < 1e-10 and len(set(ids)) == len(ids), "Conjugate VTU node mismatch")
        temp = read(fields["temperature"], 1)[ids]
        vel = read(fields["velocity"], 3).reshape(-1, 3)[ids]
        loads = read(fields["temperature loads"], 1)[ids]
    except (ValueError, KeyError, AttributeError, TypeError, ET.ParseError) as exc:
        raise AssumptionViolation(HypothesisId.H11, "Malformed conjugate VTU") from exc
    _require(
        np.isfinite(temp).all() and min(temp) > 0 and np.isfinite(vel).all() and np.isfinite(loads).all(),
        "Invalid conjugate solution",
    )
    return temp, vel, loads


def _gradients(m, t):
    tet = m.tets - 1
    p = m.nodes[tet]
    jac = p[:, 1:] - p[:, :1]
    volume = np.linalg.det(jac) / 6
    _require(np.all(volume > 0), "Nonpositive tetrahedral volume")
    basis = np.linalg.inv(jac).transpose(0, 2, 1)
    basis = np.concatenate([-basis.sum(axis=1, keepdims=True), basis], axis=1)
    gradient = np.einsum("ijk,ij->ik", basis, t[tet] - t[tet[:, :1]])
    return volume, basis, gradient


def _air_balance(d, cm, temp, vel, loads):
    m = cm.mesh
    selected = m.body_ids == cm.air_id
    fluid = replace(m, tets=m.tets[selected])
    volume, basis, grad = _gradients(fluid, temp)
    rho_cp = 1.2 * 1007
    tet = fluid.tets - 1
    u = vel[tet]
    mean_u = u.mean(axis=1)
    adv = rho_cp * np.sum(volume * np.einsum("ij,ij->i", mean_u, grad))
    # Reassemble air-side loads at the shared solid nodes, excluding
    # interior nodes and the ambient Dirichlet boundary. The denominator
    # is heat entering air, not board power bypassing it via radiation.
    transport = np.einsum("ijk,ik->ij", u, grad)
    convection = rho_cp * (transport + transport.sum(axis=1, keepdims=True)) / 20
    conduction = 0.0263 * np.einsum("ijk,ik->ij", basis, grad)
    reaction = np.bincount(
        tet.ravel(), weights=(volume[:, None] * (convection + conduction)).ravel(), minlength=len(temp)
    )
    shared = np.unique([v for k, _, v in m.boundary if k in cm.emissivities.values()]) - 1
    heat_in = np.maximum(reaction[shared], 0).sum()
    air = np.average(temp[fluid.tets - 1].mean(axis=1), weights=volume)
    # Exact quadratic P1 x P1 boundary integral. Subtract the inlet
    # datum before integrating to decouple enthalpy from mass error.
    flow, exhaust = [], 0.0
    for tag in (_IN, _OUT):
        face = np.array([v for k, _, v in m.boundary if k == tag], int).reshape(-1, 3) - 1
        p = m.nodes[face]
        normal = np.cross(p[:, 1] - p[:, 0], p[:, 2] - p[:, 0]) / 2
        vn = np.einsum("ijk,ik->ij", vel[face], normal)
        theta = temp[face] - d.ambient
        flow.append(vn.sum() / 3)
        exhaust += rho_cp * np.sum(vn * (theta + theta.sum(axis=1, keepdims=True))) / 12
    if cm.reference is None and (d.power or d.bc.enclosure.fan_velocity_mm_per_s):
        _require(flow[0] < 0 and flow[1] > 0, "No through-flow in vented cavity")
    # Check the domain integral of div u even when there are no ports.
    continuity = volume @ np.einsum("ijk,ijk->i", u, basis)
    scale = (
        np.dot(volume, np.linalg.norm(mean_u, axis=1)) / _cavity(d.bc.enclosure)[0]
        if cm.reference is not None
        else max(map(abs, flow))
    )
    mass = max(abs(sum(flow)), abs(continuity)) / max(scale, 1e-18)
    _require(heat_in > 0 or not d.power, "No heat transferred to air")
    drift = abs(adv - exhaust) / max(heat_in, 1e-12)
    closed = np.array([v for k, _, v in m.boundary if k == _WALL]) - 1
    p = m.nodes[closed]
    area = np.linalg.norm(np.cross(p[:, 1] - p[:, 0], p[:, 2] - p[:, 0]), axis=1) / 2
    external = (
        np.dot(area, temp[closed].mean(axis=1) - d.ambient) * d.bc.enclosure.wall_h_ext_mw_per_m2k / 1000
    )
    inlet = np.unique(np.array([v for k, _, v in m.boundary if k == _IN], int)) - 1
    return air, mass, drift, adv, exhaust, external, -loads[inlet].sum(), flow, heat_in


def _board_balance(d, cm, temp):
    """Integrate the solid-only FE reaction at the PCB/air shared DOFs.
    Reassemble the conductive weak form independently from the nodal field.
    """
    b = cm.board
    t = temp[cm.board_nodes - 1]
    tet = b.tets - 1
    volume, basis, grad = _gradients(b, t)
    props = []
    for layer, (metal, q) in zip(b.body_layers, b.bodies, strict=True):
        k, kz, _ = d.layers[layer].material(metal)
        props.append((k, k, kz, q))
    material = np.array(props)[b.body_ids - 1]
    residual = volume[:, None] * (
        np.einsum("ijk,ik->ij", basis, grad * material[:, :3]) - material[:, 3, None] / 4
    )
    nodal = np.bincount(tet.ravel(), weights=residual.ravel(), minlength=len(t))
    air_nodes = np.unique(cm.mesh.tets[cm.mesh.body_ids == cm.air_id])
    interface = np.isin(cm.board_nodes, air_nodes)
    out = -nodal[interface].sum()
    pads = np.zeros((len(d.contacts), 2))
    for tag, _, face in b.boundary:
        xyz = b.nodes[face - 1]
        area = np.linalg.norm(np.cross(xyz[1] - xyz[0], xyz[2] - xyz[0])) / 2
        for i in b.patches[tag - 1][2]:
            pads[i] += (area * t[face - 1].mean(), area)
    _require(np.all(pads[:, 1] > 0), "Missing PCB pad")
    avg = t[tet].mean(axis=1)
    spatial = []
    layers = np.asarray(b.body_layers)[b.body_ids - 1]
    copper = np.array([metal for metal, _ in b.bodies])[b.body_ids - 1]
    for i, layer in enumerate(d.layers):
        keep = (layers == i) & copper
        if keep.any():
            spatial.extend(
                _temperature_cells(
                    layer.lid, b.nodes[tet[keep], :2].mean(axis=1) * 1e9, avg[keep], volume[keep]
                )
            )
    return max(t), np.average(avg, weights=volume), out, list(pads[:, 0] / pads[:, 1]), spatial


def _conjugate_run(d, cm, binary, view, deadline):
    with tempfile.TemporaryDirectory(prefix="b4-conjugate-") as root:
        path = Path(root)
        _write_cavity(path, cm)
        (path / "case.sif").write_text(_conjugate_sif(d, cm))
        for exe in [view, binary] if d.bc.radiation_enabled else [binary]:
            try:
                result = subprocess.run(
                    [exe, "case.sif"],
                    cwd=root,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    timeout=max(0.001, deadline - time.monotonic()),
                    env={**os.environ, "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1", "LC_ALL": "C"},
                )
            except subprocess.TimeoutExpired as exc:
                raise InfraViolation(InfraViolationCode.IV_TIMEOUT, "Conjugate Elmer deadline") from exc
            except OSError as exc:
                raise InfraViolation(
                    InfraViolationCode.IV_OUTAGE, "Conjugate Elmer executable unavailable"
                ) from exc
            log = result.stdout.lower()
            _require(
                result.returncode == 0 and "all done" in log and "did not converge" not in log,
                f"Conjugate {'ViewFactors' if exe == view else 'ElmerSolver'} failure ({result.returncode})",
            )
            if exe == view:
                _require(
                    (path / "mesh.viewfactors").is_file() and (path / "mesh.viewfactors").stat().st_size > 0,
                    "Missing radiation factors",
                )
            else:
                _require(
                    "flowsolve:" in log and "heatsolve:" in log and "ss (iter=60)" not in log,
                    "Conjugate coupling failed to converge",
                )
                _require(
                    not d.bc.radiation_enabled or "loading view factors" in log,
                    "Elmer did not load view factors",
                )
        temp, velocity, loads = _nodal(path, cm.mesh)
    board = _board_balance(d, cm, temp)
    _balance(d.power, board[2])
    air = _air_balance(d, cm, temp, velocity, loads)
    _regime(d, max(temp) - min(d.ambient, min(temp)))
    undershoot = max(0.0, d.ambient - float(temp.min()))
    _require(
        undershoot <= 0.1 * max(1.0, board[0] - d.ambient),
        f"Conjugate temperature undershoot {undershoot:.8g} K exceeds limit",
    )
    return board, air, undershoot


def _conjugate(d, mode, crop, elmer_bin):
    deadline = time.monotonic() + 600
    _require(d.bc.transient_duration_ms is None, "Elmer extraction is steady state only")
    e = d.bc.enclosure
    minimum_rise = 0.0
    if d.power and not e.vent_open_area_ppm:
        # A sealed shell must reject all input through its outer Robin
        # surface. This lower bound can already rule out a laminar solve.
        a, b, c = np.array([e.length_nm, e.width_nm, e.height_nm]) * 1e-9 + 0.002
        minimum_rise = d.power / (2 * (a * b + b * c + c * a) * e.wall_h_ext_mw_per_m2k * 1e-3)
    _regime(d, minimum_rise)
    _require(crop is None, "Conjugate airflow requires the complete PCB inside the enclosure")
    binary, view = shutil.which(elmer_bin), shutil.which("ViewFactors")
    if not binary or (d.bc.radiation_enabled and not view):
        raise InfraViolation(InfraViolationCode.IV_OUTAGE, "ElmerSolver or ViewFactors unavailable")
    # Bound the final mesh before spending time on the convergence check.
    fine = _cavity_mesh(d, 2.8)
    coarse = _cavity_mesh(d, 4.0)
    old, old_air, _ = _conjugate_run(d, coarse, binary, view, deadline)
    board, fluid, undershoot = _conjugate_run(d, fine, binary, view, deadline)
    peak, mean, out, pads, spatial = board
    air, mass, drift, adv, exhaust, external, inlet, flow, heat_in = fluid
    _require(mass <= 1e-3, f"Cavity mass residual {mass:.8g}")
    _require(drift <= 0.05, f"Refined convective enthalpy drift {drift:.8g}")
    regime = _regime(d, peak - d.ambient)
    refinement = max(
        [abs(peak - old[0]), abs(mean - old[1]), abs(air - old_air[0])]
        + [abs(x - y) for x, y in zip(pads, old[3], strict=True)]
    )
    numerical = math.hypot(refinement, drift * abs(peak - d.ambient), undershoot)
    return _result(
        d,
        mode if crop is not None else FidelityMode.FULL_3D,
        crop,
        ELMER_BACKEND,
        peak,
        mean,
        out,
        pads,
        numerical,
        [
            f"FlowSolve + HeatSolve, {regime}, {len(coarse.mesh.tets)} / {len(fine.mesh.tets)} tets.",
            "Diffuse gray ViewFactors." if d.bc.radiation_enabled else "Radiation disabled.",
            "1 mm shell, k=1 W/(m K). Opposed strip vents. Air at 1.2 kg/m³, cp=1007 J/(kg K).",
            f"Solid FE reaction. Air drift is |bulk advection - port enthalpy| / {heat_in:.12g} W entering air.",
            f"Wall {external:.12g} W, inlet reaction {inlet:.12g} W, bulk {adv:.12g} W, exhaust {exhaust:.12g} W.",
            f"Port flows {flow[0]:.12g}, {flow[1]:.12g} m³/s. Numerical RSS includes drift times peak rise.",
            f"min_temp_undershoot_k={undershoot:.4f}",
        ],
        spatial_temp_map_k=spatial,
        enclosure_internal_air_temp_k=air,
        air_mass_balance_residual=mass,
        air_enthalpy_residual=drift,
    )
