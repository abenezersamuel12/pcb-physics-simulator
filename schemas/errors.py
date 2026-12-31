"""Disjoint typed error namespaces, verdicts, and policy enums.

Passive, logic-free contract module shared across B1-B6.
Zero imports from `src/`.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Any


class HypothesisId(StrEnum):
    """Active load-bearing hypotheses registered in architecture/assumptions.yaml."""

    H01 = "H-01"
    H02 = "H-02"
    H03 = "H-03"
    H04 = "H-04"
    H05 = "H-05"
    H06 = "H-06"
    H07 = "H-07"
    H08 = "H-08"
    H09 = "H-09"
    H10 = "H-10"
    H11 = "H-11"
    H12 = "H-12"


class CandidateViolationCode(StrEnum):
    """Disjoint candidate/input design fault namespace (CV-*)."""

    CV_SCHEMA = "CV-SCHEMA"
    CV_COMPLEXITY = "CV-COMPLEXITY"
    CV_OPEN = "CV-OPEN"
    CV_SHORT = "CV-SHORT"
    CV_DFM = "CV-DFM"
    CV_ISOLATION = "CV-ISOLATION"
    CV_THERMAL_RUNAWAY = "CV-THERMAL-RUNAWAY"
    CV_KEEPOUT = "CV-KEEPOUT"


class InfraViolationCode(StrEnum):
    """Disjoint infrastructure/worker execution fault namespace (IV-*)."""

    IV_OUTAGE = "IV-OUTAGE"
    IV_REPLAY_DRIFT = "IV-REPLAY-DRIFT"
    IV_ACCOUNTING = "IV-ACCOUNTING"
    IV_TIMEOUT = "IV-TIMEOUT"
    IV_CONTAINER = "IV-CONTAINER"


class Verdict(StrEnum):
    """Permanent four-verdict law (AGENTS.md §2)."""

    VERIFIED = "VERIFIED"
    FAILED = "FAILED"
    INCONCLUSIVE = "INCONCLUSIVE"
    SKIPPED = "SKIPPED"


class SkipReason(StrEnum):
    """Explicit machine-readable reason whenever an observable is skipped or held."""

    NONE = "NONE"
    SKIPPED_BY_CONNECTIVITY_FAILURE = "SKIPPED_BY_CONNECTIVITY_FAILURE"
    FIDELITY_MODE_EXCLUDED = "FIDELITY_MODE_EXCLUDED"
    INFRA_OUTAGE = "INFRA_OUTAGE"
    COMPLEXITY_CAP_EXCEEDED = "COMPLEXITY_CAP_EXCEEDED"
    SCHEMA_INVALID = "SCHEMA_INVALID"
    NOT_APPLICABLE_SELV = "NOT_APPLICABLE_SELV"
    MISSING_THERMAL_EVIDENCE = "MISSING_THERMAL_EVIDENCE"
    NOT_APPLICABLE_UNSTIMULATED = "NOT_APPLICABLE_UNSTIMULATED"
    CIRCUIT_BINDING_UNAVAILABLE = "CIRCUIT_BINDING_UNAVAILABLE"


class FidelityMode(StrEnum):
    """Isolated per-domain 2D/3D policy switch (ADR-005, H-06)."""

    TWO_D_ONLY = "2d_only"
    TWO_D_PLUS_3D_ROI = "2d_plus_3d_roi"
    FULL_3D = "full_3d"


class ProvenanceTier(StrEnum):
    """Four-tier non-forgeable data provenance ladder (ADR-004, H-02)."""

    VENDOR_VERIFIED = "vendor_verified"
    DATASHEET_EXTRACTED = "datasheet_extracted"
    BOUNDED_FAMILY_PRIOR = "bounded_family_prior"
    EXPLICIT_HOLD = "explicit_hold"


class SimulatorError(Exception):
    """Base structured exception with disjoint error namespace metadata."""

    namespace: str = "SIMULATOR"

    def __init__(
        self,
        code: str,
        message: str,
        context: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message
        self.context: dict[str, Any] = dict(context) if context else {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "namespace": self.namespace,
            "code": self.code,
            "message": self.message,
            "context": self.context,
        }


class AssumptionViolation(SimulatorError):
    """Fail-loud breach of a simplifying assumption (H-01..H-12)."""

    namespace = "ASSUMPTION"

    def __init__(
        self,
        hypothesis_id: HypothesisId | str,
        message: str,
        context: dict[str, Any] | None = None,
    ) -> None:
        hid = hypothesis_id.value if isinstance(hypothesis_id, HypothesisId) else str(hypothesis_id)
        if hid not in {h.value for h in HypothesisId}:
            raise ValueError(f"Unknown hypothesis_id: {hid!r}")
        super().__init__(code=hid, message=message, context=context)
        self.hypothesis_id = HypothesisId(hid)


class CandidateViolation(SimulatorError):
    """Fail-loud fault in the submitted board or input specification (CV-*)."""

    namespace = "CANDIDATE"

    def __init__(
        self,
        code: CandidateViolationCode | str,
        message: str,
        context: dict[str, Any] | None = None,
    ) -> None:
        c = code if isinstance(code, CandidateViolationCode) else CandidateViolationCode(str(code))
        super().__init__(code=c.value, message=message, context=context)
        self.violation_code = c


class InfraViolation(SimulatorError):
    """Fail-loud host, container, kill-switch, or replay-drift fault (IV-*)."""

    namespace = "INFRA"

    def __init__(
        self,
        code: InfraViolationCode | str,
        message: str,
        context: dict[str, Any] | None = None,
    ) -> None:
        c = code if isinstance(code, InfraViolationCode) else InfraViolationCode(str(code))
        super().__init__(code=c.value, message=message, context=context)
        self.violation_code = c
