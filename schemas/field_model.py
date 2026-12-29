"""Passive EM & Thermal Field Extractor schemas (`field_model.v1`, B4)."""

from __future__ import annotations

import math
from typing import Literal

from pydantic import Field, model_validator

from schemas.errors import FidelityMode, SkipReason
from schemas.tokens import (
    DcConductanceModel,
    QualifiedFieldModel,
    StrictFidelityMode,
    StrictSchemaModel,
    StrictSkipReason,
    StrictVerdict,
)


class ErrorDecomposition(StrictSchemaModel):
    """Decomposed error bar attached to every physical measurement (ADR-005, H-03)."""

    e_numerical: float = Field(ge=0.0)
    e_model: float = Field(ge=0.0)
    e_dimensional: float = Field(ge=0.0)
    e_input: float = Field(ge=0.0)
    e_total: float = Field(ge=0.0)
    unit: str = Field(min_length=1)
    combination_rule: Literal["rss", "l1"] = "rss"

    @model_validator(mode="after")
    def _check_finite_and_consistent(self) -> ErrorDecomposition:
        vals = (self.e_numerical, self.e_model, self.e_dimensional, self.e_input, self.e_total)
        if not all(math.isfinite(v) for v in vals):
            raise ValueError("All ErrorDecomposition components must be finite non-negative floats")
        expected = (
            math.sqrt(
                self.e_numerical**2
                + self.e_model**2
                + self.e_dimensional**2
                + self.e_input**2
            )
            if self.combination_rule == "rss"
            else (self.e_numerical + self.e_model + self.e_dimensional + self.e_input)
        )
        if abs(self.e_total - expected) > max(1e-12, 1e-6 * max(1.0, expected)):
            raise ValueError(
                f"e_total ({self.e_total}) inconsistent with {self.combination_rule} components ({expected})"
            )
        return self


class ViaCurrentEntry(StrictSchemaModel):
    """Per-via current and current-density accounting entry (H-09)."""

    drill_id: int = Field(ge=1)
    net_id: int = Field(ge=1)
    x_nm: int
    y_nm: int
    current_a: float
    current_density_a_per_mm2: float = Field(ge=0.0)
    barrel_resistance_ohm: float = Field(gt=0.0)
    power_w: float = Field(ge=0.0)
    grouped_via_count: int = Field(default=1, ge=1)


class SpatialHeatCell(StrictSchemaModel):
    """Spatial I^2R Joule heat export cell for downstream thermal coupling (B4 -> B5)."""

    layer_id: int = Field(ge=1)
    x_nm: int
    y_nm: int
    power_w: float = Field(ge=0.0)


class SenseVoltageResult(StrictSchemaModel):
    """4-wire Kelvin differential sense voltage measurement (e.g. atx/padne)."""

    label: str = Field(min_length=1)
    pos_terminal_group_id: int = Field(ge=1)
    neg_terminal_group_id: int = Field(ge=1)
    voltage_diff_v: float
    error_bounds: ErrorDecomposition


class DcRailExtraction(StrictSchemaModel):
    """Ansys SIwave adaptive hollow-barrel 2D DC result for one rail (H-09)."""

    rail_id: str = Field(min_length=1)
    observable_key: str = Field(min_length=1)
    supply_net_id: int = Field(ge=1)
    return_net_id: int = Field(ge=1)
    verdict: StrictVerdict
    skip_reason: StrictSkipReason = SkipReason.NONE
    fidelity_mode: StrictFidelityMode = FidelityMode.TWO_D_ONLY
    load_current_a: float = Field(gt=0.0)
    supply_resistance_ohm: float | None = Field(default=None, ge=0.0)
    return_resistance_ohm: float | None = Field(default=None, ge=0.0)
    loop_resistance_ohm: float | None = Field(default=None, ge=0.0)
    voltage_drop_v: float | None = Field(default=None, ge=0.0)
    copper_loss_w: float | None = Field(default=None, ge=0.0)
    kcl_residual: float | None = Field(default=None, ge=0.0)
    joule_residual: float | None = Field(default=None, ge=0.0)
    adaptive_passes: int = Field(default=0, ge=0)
    mesh_element_count: int = Field(default=0, ge=0)
    via_polygon_sides: int = Field(default=12, ge=8, le=16)
    barrel_only: bool = True
    via_currents: list[ViaCurrentEntry] = Field(default_factory=list)
    max_via_current_density_a_per_mm2: float = Field(default=0.0, ge=0.0)
    sense_voltages: list[SenseVoltageResult] = Field(default_factory=list)
    spatial_joule_heat_map: list[SpatialHeatCell] = Field(default_factory=list)
    resistance_error_bounds: ErrorDecomposition | None = None
    voltage_drop_error_bounds: ErrorDecomposition | None = None
    notes: list[str] = Field(default_factory=list)


class ExtractionDiagnostics(StrictSchemaModel):
    """Solver diagnostics and determinism receipts (`extraction_diagnostics.v1`)."""

    schema_version: Literal["extraction_diagnostics.v1"] = "extraction_diagnostics.v1"
    mesher_backend: str = Field(min_length=1)
    gmsh_random_seed: int = 1
    gmsh_num_threads: int = 1
    total_mesh_elements: int = Field(ge=0)
    max_kcl_residual: float = Field(ge=0.0)
    max_joule_residual: float = Field(ge=0.0)
    converged_rails: int = Field(ge=0)
    skipped_rails: int = Field(ge=0)
    failed_rails: int = Field(ge=0)


class FieldModel(StrictSchemaModel):
    """Complete B4 output (`field_model.v1`) passed to B5/B6."""

    schema_version: Literal["field_model.v1"] = "field_model.v1"
    board_id: str = Field(min_length=1)
    board_ir_sha256: str = Field(min_length=64, max_length=64)
    fidelity_mode: StrictFidelityMode
    field_token: QualifiedFieldModel
    dc_token: DcConductanceModel | None = None
    dc_rails: list[DcRailExtraction] = Field(default_factory=list)
    diagnostics: ExtractionDiagnostics
    overall_verdict: StrictVerdict
