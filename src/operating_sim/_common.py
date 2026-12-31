"""Checks shared by B5 model consumers."""

import hashlib
import math
import os
from pathlib import Path

from schemas.errors import AssumptionViolation, HypothesisId, ProvenanceTier, Verdict
from schemas.field_model import ErrorDecomposition


def require(condition, message, hypothesis=HypothesisId.H02):
    if not condition:
        raise AssumptionViolation(hypothesis, message)


def verified(part, part_id):
    return (
        part is not None
        and (part.part_id == part_id or part_id in part.aliases)
        and part.overall_verdict == Verdict.VERIFIED
        and part.provenance_tier != ProvenanceTier.EXPLICIT_HOLD
    )


def _contained(root: Path, rel: Path) -> Path:
    try:
        base = root.resolve()
        candidate = (base / rel).resolve()
    except (OSError, RuntimeError) as exc:
        raise AssumptionViolation(HypothesisId.H02, f"Cannot resolve data path {rel}") from exc
    require(candidate.is_relative_to(base), f"Data path escapes root: {rel}")
    return candidate


def _safe_is_file(path: Path) -> bool:
    try:
        return path.is_file()
    except OSError as exc:
        raise AssumptionViolation(HypothesisId.H02, f"Cannot access {path}") from exc


def data_path(relative):
    """B1 stores paths relative to pcb-data. Workers may run outside the repository."""
    path = Path(relative)
    if path.is_absolute():
        return path
    stripped = Path(*path.parts[1:]) if path.parts[:1] == ("pcb-data",) else path
    require(".." not in stripped.parts, f"Relative traversal rejected in data path: {relative}")
    env_root = os.environ.get("PCB_DATA_DIR")
    if env_root:
        return _contained(Path(env_root), stripped)
    docker_root = Path("/parts_data")
    if docker_root.is_dir():
        candidate = _contained(docker_root, stripped)
        if _safe_is_file(candidate):
            return candidate
    cwd_candidate = _contained(Path("pcb-data"), stripped)
    if _safe_is_file(cwd_candidate):
        return cwd_candidate
    return _contained(Path(__file__).resolve().parents[2] / "pcb-data", stripped)


def source_path(source):
    return data_path(source.source_path)


def source_bytes(source):
    try:
        path = source_path(source)
        data = path.read_bytes()
    except OSError as exc:
        raise AssumptionViolation(HypothesisId.H02, f"Cannot read {source.source_path}") from exc
    require(hashlib.sha256(data).hexdigest() == source.sha256, f"Model digest mismatch: {path}")
    return data


NUMERIC_ONLY = "Numerical resolution only. Model, dimensional and input uncertainties unquantified."


def bounds(unit, value, upstream=None, *, numerical=0.0, hypothesis=HypothesisId.H03):
    """Retain B4 contributions, adding B5 numerical resolution conservatively."""
    require(math.isfinite(value), f"Nonfinite {unit} result", hypothesis)
    require(
        math.isfinite(numerical) and numerical >= 0, f"Invalid numerical uncertainty in {unit}", hypothesis
    )
    if upstream:
        require(upstream.unit == unit, f"Expected bounds in {unit}, got {upstream.unit}", HypothesisId.H03)
    rule = upstream.combination_rule if upstream else "rss"
    terms = (
        [upstream.e_numerical, upstream.e_model, upstream.e_dimensional, upstream.e_input]
        if upstream
        else [0.0] * 4
    )
    terms[0] += max(math.ulp(value), numerical)
    return ErrorDecomposition(
        e_numerical=terms[0],
        e_model=terms[1],
        e_dimensional=terms[2],
        e_input=terms[3],
        e_total=math.hypot(*terms) if rule == "rss" else sum(terms),
        unit=unit,
        combination_rule=rule,
    )
