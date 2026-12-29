"""Anti-drift boundary capability tokens and thin-waist macro envelopes.

Each token corresponds 1-to-1 to a `boundary_type` in architecture/assumptions.yaml.
Retiring an assumption retires its token statically across all module boundaries.
"""

from __future__ import annotations

from typing import Annotated, Any

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field

from schemas.errors import (
    CandidateViolationCode,
    FidelityMode,
    HypothesisId,
    InfraViolationCode,
    ProvenanceTier,
    SkipReason,
    Verdict,
)


def _strict_enum_validator(enum_cls: type[Any]) -> Any:
    def _validate(value: Any) -> Any:
        if isinstance(value, enum_cls):
            return value
        if type(value) is str:
            return enum_cls(value)
        raise ValueError(f"Expected {enum_cls.__name__} or exact string value, got {type(value).__name__}")

    return BeforeValidator(_validate)


StrictHypothesisId = Annotated[HypothesisId, _strict_enum_validator(HypothesisId)]
StrictCandidateViolationCode = Annotated[
    CandidateViolationCode, _strict_enum_validator(CandidateViolationCode)
]
StrictInfraViolationCode = Annotated[InfraViolationCode, _strict_enum_validator(InfraViolationCode)]
StrictVerdict = Annotated[Verdict, _strict_enum_validator(Verdict)]
StrictSkipReason = Annotated[SkipReason, _strict_enum_validator(SkipReason)]
StrictFidelityMode = Annotated[FidelityMode, _strict_enum_validator(FidelityMode)]
StrictProvenanceTier = Annotated[ProvenanceTier, _strict_enum_validator(ProvenanceTier)]


class StrictSchemaModel(BaseModel):
    """Base frozen strict Pydantic model rejecting unknown extra keys."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )


class ThinWaistEnvelope(StrictSchemaModel):
    """Minimal wire metadata required across macro subsystem boundaries."""

    attempt_epoch: int = Field(ge=0, default=0)
    trace_id: str = Field(min_length=1)
    confidence: float = Field(ge=0.0, le=1.0, default=1.0)
    causal_assumptions: list[StrictHypothesisId] = Field(default_factory=list)


class PreFlightBoardToken(StrictSchemaModel):
    """H-01 boundary token certifying offline Pre-Flight audit completion."""

    hypothesis: StrictHypothesisId = HypothesisId.H01
    board_ir_sha256: str = Field(min_length=64, max_length=64)
    source_format: str = Field(min_length=1)
    out_of_magnitude_fixes_applied: int = Field(ge=0)
    human_texture_flags_preserved: int = Field(ge=0)


class VerifiedPartClosure(StrictSchemaModel):
    """H-02 boundary token certifying upfront verified Parts Library closure."""

    hypothesis: StrictHypothesisId = HypothesisId.H02
    manifest_sha256: str = Field(min_length=64, max_length=64)
    part_ids: list[str] = Field(default_factory=list)
    all_behavioral_verified: bool = True


class UncertaintyAnnotatedMetric(StrictSchemaModel):
    """H-03 boundary token certifying decomposed error bounds are present."""

    hypothesis: StrictHypothesisId = HypothesisId.H03
    metric_key: str = Field(min_length=1)
    e_total_present: bool = True


class StrictBoardIRToken(StrictSchemaModel):
    """H-04 boundary token certifying Strict Canonical JSON integer-nm decode."""

    hypothesis: StrictHypothesisId = HypothesisId.H04
    canonical_sha256: str = Field(min_length=64, max_length=64)
    byte_length: int = Field(gt=0)
    zero_floats_verified: bool = True


class CanonicalMetalBoard(StrictSchemaModel):
    """H-05 boundary token certifying exact integer-nm lowering + H_1 witness."""

    hypothesis: StrictHypothesisId = HypothesisId.H05
    board_sha256: str = Field(min_length=64, max_length=64)
    cw_complex_grid_nm: int = Field(default=1, ge=1, le=1)
    shorts_delta: int = 0


class QualifiedFieldModel(StrictSchemaModel):
    """H-06 boundary token certifying deterministic 2D / cropped-3D field model."""

    hypothesis: StrictHypothesisId = HypothesisId.H06
    fidelity_mode: str = Field(min_length=1)
    deterministic_seed_locked: bool = True


class SealedFactsBundle(StrictSchemaModel):
    """H-07 boundary token certifying complete Expected == V U F U H U E accounting."""

    hypothesis: StrictHypothesisId = HypothesisId.H07
    bundle_sha256: str = Field(min_length=64, max_length=64)
    accounting_complete: bool = True


class VerifiedBuildFacts(StrictSchemaModel):
    """H-08 boundary token certifying explicit voltage-domain & 2.5D safety audit."""

    hypothesis: StrictHypothesisId = HypothesisId.H08
    all_nets_have_explicit_voltage_domain: bool = True
    slot_grooves_validated: bool = True


class DcConductanceModel(StrictSchemaModel):
    """H-09 boundary token certifying SIwave hollow-barrel adaptive 2D DC model."""

    hypothesis: StrictHypothesisId = HypothesisId.H09
    barrel_only: bool = True
    via_polygon_sides: int = Field(ge=8, le=16)
    max_kcl_residual: float = Field(ge=0.0)


class Deterministic3DFieldModel(StrictSchemaModel):
    """H-10 boundary token certifying locked 3D convergence & determinism."""

    hypothesis: StrictHypothesisId = HypothesisId.H10
    platform_arch: str = Field(min_length=1)
    convergence_delta_pct: float = Field(ge=0.0)


class CoupledThermalResult(StrictSchemaModel):
    """H-11 boundary token certifying JEDEC 2R/DELPHI thermal coupling."""

    hypothesis: StrictHypothesisId = HypothesisId.H11
    r_theta_ja_banned: bool = True
    energy_balance_residual: float = Field(ge=0.0)


class SupervisedExecutionReceipt(StrictSchemaModel):
    """H-12 boundary token certifying external OS kill-switch & dual-arch IPC."""

    hypothesis: StrictHypothesisId = HypothesisId.H12
    network_disabled: bool = True
    orphan_processes_detected: int = Field(default=0, ge=0)
