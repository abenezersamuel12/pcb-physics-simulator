"""Strict schema models, enum validators and the verified facts bundle seal."""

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


class SealedFactsBundle(StrictSchemaModel):
    """H-07 boundary token certifying complete Expected == V U F U H U E accounting."""

    hypothesis: StrictHypothesisId = HypothesisId.H07
    bundle_sha256: str = Field(min_length=64, max_length=64)
    accounting_complete: bool = True
