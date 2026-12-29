"""Coupled Operating-Point & Electrothermal State schemas (`coupled_state.v1`, `physics_metrics.v1`)."""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from schemas.errors import FidelityMode, ProvenanceTier, SkipReason
from schemas.field_model import ErrorDecomposition, SpatialHeatCell
from schemas.tokens import (
    StrictFidelityMode,
    StrictProvenanceTier,
    StrictSchemaModel,
    StrictSkipReason,
    StrictVerdict,
)


class CoupledIterationState(StrictSchemaModel):
    """Explicit state exchanged externally via B6 between B4 and B5 (zero cyclic imports)."""

    schema_version: Literal["coupled_state.v1"] = "coupled_state.v1"
    board_id: str = Field(min_length=1)
    iteration_idx: int = Field(ge=0)
    max_iterations: int = Field(ge=1)
    damping_alpha: float = Field(gt=0.0, le=1.0)
    residual_k: float = Field(ge=0.0)
    energy_balance_residual: float = Field(ge=0.0)
    temperature_field_k: dict[str, float] = Field(default_factory=dict)
    device_power_map_w: dict[str, float] = Field(default_factory=dict)
    spatial_joule_heat_map: list[SpatialHeatCell] = Field(default_factory=list)
    converged: bool = False
    thermal_runaway_detected: bool = False


class PhysicsMetric(StrictSchemaModel):
    """Single uncertainty-annotated physical measurement emitted to FactsBundle."""

    key: str = Field(min_length=1)
    domain: Literal["dc", "thermal", "pi", "si", "rf", "buildability"]
    value: float | None = None
    unit: str = Field(min_length=1)
    verdict: StrictVerdict
    skip_reason: StrictSkipReason = SkipReason.NONE
    error_bounds: ErrorDecomposition | None = None
    provenance_tier: StrictProvenanceTier = ProvenanceTier.VENDOR_VERIFIED
    fidelity_mode: StrictFidelityMode = FidelityMode.TWO_D_ONLY
    method: str = Field(min_length=1)
    notes: list[str] = Field(default_factory=list)


class PhysicsMetrics(StrictSchemaModel):
    """Complete B5 output (`physics_metrics.v1`)."""

    schema_version: Literal["physics_metrics.v1"] = "physics_metrics.v1"
    board_id: str = Field(min_length=1)
    board_ir_sha256: str = Field(min_length=64, max_length=64)
    metrics: list[PhysicsMetric] = Field(default_factory=list)
    final_coupled_state: CoupledIterationState | None = None
    overall_verdict: StrictVerdict
