"""Conformal PCB volumes for Elmer. No ElmerGrid or mesh interpolation.

Fragment the projected stack once. Every interface then shares Gmsh nodes.
Extrude each triangle with the same global edge-diagonal rule, including
the faceted cylindrical liners. Coordinates become metres on export.
"""

from __future__ import annotations

from dataclasses import dataclass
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
