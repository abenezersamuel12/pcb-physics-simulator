"""Checks shared by B5 model consumers."""

import hashlib
import math
from pathlib import Path

from schemas.errors import AssumptionViolation, HypothesisId, ProvenanceTier, Verdict
from schemas.field_model import ErrorDecomposition


def require(condition, message, hypothesis=HypothesisId.H02):
    if not condition:
        raise AssumptionViolation(hypothesis, message)


def verified(part, part_id):
    return (
        part is not None
        and part.part_id == part_id
        and part.overall_verdict == Verdict.VERIFIED
        and part.provenance_tier != ProvenanceTier.EXPLICIT_HOLD
    )


def source_path(source):
    path = Path(source.source_path)
    return path if path.is_absolute() else Path("pcb-data") / path


def source_bytes(source):
    path = source_path(source)
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise AssumptionViolation(HypothesisId.H02, f"Cannot read {path}") from exc
    require(hashlib.sha256(data).hexdigest() == source.sha256, f"Model digest mismatch: {path}")
    return data


NUMERIC_ONLY = "Numerical resolution only. Model, dimensional and input uncertainties unquantified."


def bounds(unit, value, upstream=None, *, numerical=0.0):
    """Retain B4 contributions, adding B5 numerical resolution conservatively."""
    require(math.isfinite(value), f"Nonfinite {unit} result")
    if upstream:
        require(upstream.unit == unit, f"Expected bounds in {unit}, got {upstream.unit}")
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
