"""Coupled Operating-Point & Electrothermal State schemas (`coupled_state.v1`, `physics_metrics.v1`)."""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from schemas.errors import FidelityMode, ProvenanceTier, SkipReason
from schemas.field_model import ErrorDecomposition, SpatialHeatCell, SpatialTempCell
from schemas.tokens import (
    StrictFidelityMode,
    StrictProvenanceTier,
    StrictSchemaModel,
    StrictSkipReason,
    StrictVerdict,
)


class DeviceThermalResult(StrictSchemaModel):
    """JEDEC 2-Resistor / DELPHI junction temperature result for one component (H-11)."""

    component_id: int = Field(ge=1)
    refdes: str = Field(min_length=1)
    part_id: str = Field(min_length=1)
    power_w: float = Field(ge=0.0)
    t_board_pad_k: float = Field(gt=0.0)
    t_junction_k: float = Field(gt=0.0)
    t_case_top_k: float | None = Field(default=None, gt=0.0)
    tj_max_k: float | None = Field(default=None, gt=0.0)
    margin_k: float | None = None
    r_theta_jc_bot_k_per_w: float | None = Field(default=None, gt=0.0)
    r_theta_jb_k_per_w: float = Field(gt=0.0)
    verdict: StrictVerdict
    error_bounds: ErrorDecomposition
    notes: list[str] = Field(default_factory=list)


class PdnImpedanceResult(StrictSchemaModel):
    """Direct scikit-rf frequency-domain PDN impedance with Schur/cut-decap accounting (H-02)."""

    port_id: str = Field(min_length=1)
    observable_key: str = Field(min_length=1)
    verdict: StrictVerdict
    skip_reason: StrictSkipReason = SkipReason.NONE
    freqs_hz: list[float] = Field(default_factory=list)
    z_mag_ohm: list[float] = Field(default_factory=list)
    z_peak_ohm: float | None = Field(default=None, ge=0.0)
    f_peak_hz: float | None = Field(default=None, gt=0.0)
    attached_decap_ids: list[int] = Field(default_factory=list)
    detached_decap_ids: list[int] = Field(default_factory=list)
    bilinear_s_to_y_max_err: float | None = Field(default=None, ge=0.0)
    error_bounds: ErrorDecomposition | None = None
    notes: list[str] = Field(default_factory=list)


class OperatingPointResult(StrictSchemaModel):
    """ngspice 44.2 / IBISCHK circuit operating-point or SI endpoint result."""

    case_id: str = Field(min_length=1)
    verdict: StrictVerdict
    skip_reason: StrictSkipReason = SkipReason.NONE
    node_voltages_v: dict[str, float] = Field(default_factory=dict)
    device_currents_a: dict[str, float] = Field(default_factory=dict)
    device_powers_w: dict[str, float] = Field(default_factory=dict)
    error_bounds: ErrorDecomposition | None = None
    notes: list[str] = Field(default_factory=list)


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
    spatial_temp_map_k: list[SpatialTempCell] = Field(default_factory=list)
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
    executed_fidelity_mode: StrictFidelityMode = FidelityMode.TWO_D_ONLY
    method: str = Field(min_length=1)
    notes: list[str] = Field(default_factory=list)


class PhysicsMetrics(StrictSchemaModel):
    """Complete B5 output (`physics_metrics.v1`)."""

    schema_version: Literal["physics_metrics.v1"] = "physics_metrics.v1"
    board_id: str = Field(min_length=1)
    board_ir_sha256: str = Field(min_length=64, max_length=64)
    metrics: list[PhysicsMetric] = Field(default_factory=list)
    device_thermals: list[DeviceThermalResult] = Field(default_factory=list)
    unverified_thermal_refdes: list[str] = Field(default_factory=list)
    pdn_impedances: list[PdnImpedanceResult] = Field(default_factory=list)
    operating_points: list[OperatingPointResult] = Field(default_factory=list)
    final_coupled_state: CoupledIterationState | None = None
    thermal_runaway_detected: bool = False
    candidate_violations: list[dict[str, object]] = Field(default_factory=list)
    overall_verdict: StrictVerdict
