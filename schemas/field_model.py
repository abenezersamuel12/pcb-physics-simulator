"""Passive EM & Thermal Field Extractor schemas (`field_model.v1`, B4)."""

from __future__ import annotations

import math
from typing import Literal

from pydantic import Field, model_validator

from schemas.errors import FidelityMode, SkipReason
from schemas.tokens import (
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


class SpatialTempCell(StrictSchemaModel):
    """Spatial copper temperature export cell for electrothermal feedback (B4 thermal -> B4 DC)."""

    layer_id: int = Field(ge=1)
    x_nm: int
    y_nm: int
    temp_k: float = Field(gt=0.0)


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
    executed_fidelity_mode: StrictFidelityMode = FidelityMode.TWO_D_ONLY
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
    copper_loss_error_bounds: ErrorDecomposition | None = None
    max_via_current_density_error_bounds: ErrorDecomposition | None = None
    notes: list[str] = Field(default_factory=list)


class ExtractionDiagnostics(StrictSchemaModel):
    """Solver diagnostics and determinism receipts (`extraction_diagnostics.v1`)."""

    schema_version: Literal["extraction_diagnostics.v1"] = "extraction_diagnostics.v1"
    mesher_backend: str = Field(min_length=1)
    gmsh_random_seed: int | None = None
    gmsh_num_threads: int | None = None
    total_mesh_elements: int = Field(ge=0)
    max_kcl_residual: float = Field(ge=0.0)
    max_joule_residual: float = Field(ge=0.0)
    converged_rails: int = Field(ge=0)
    skipped_rails: int = Field(ge=0)
    failed_rails: int = Field(ge=0)


class CropBoxNm(StrictSchemaModel):
    """Deterministic integer-nm cropped 3D ROI box with physical decay halo (H-06)."""

    min_x_nm: int
    min_y_nm: int
    max_x_nm: int
    max_y_nm: int
    halo_nm: int = Field(ge=0)
    included_component_ids: list[int] = Field(default_factory=list)
    included_net_ids: list[int] = Field(default_factory=list)
    clipped_to_outline: bool = True
    trigger_reason: str = Field(min_length=1)


class ThermalFieldExtraction(StrictSchemaModel):
    """Icepak/Flotherm anisotropic 2D Thermal Territories + 3D Elmer conformal extraction (H-11)."""

    study_id: str = Field(default="board_thermal", min_length=1)
    observable_key: str = Field(default="thermal:board_thermal", min_length=1)
    verdict: StrictVerdict
    skip_reason: StrictSkipReason = SkipReason.NONE
    fidelity_mode: StrictFidelityMode = FidelityMode.TWO_D_ONLY
    executed_fidelity_mode: StrictFidelityMode = FidelityMode.TWO_D_ONLY
    solver_backend: str = Field(min_length=1)
    ambient_temp_k: float = Field(gt=0.0)
    max_board_temp_k: float | None = Field(default=None, gt=0.0)
    mean_board_temp_k: float | None = Field(default=None, gt=0.0)
    total_input_power_w: float = Field(default=0.0, ge=0.0)
    total_dissipated_power_w: float = Field(default=0.0, ge=0.0)
    energy_balance_residual: float = Field(default=0.0, ge=0.0)
    air_mass_balance_residual: float | None = Field(default=None, ge=0.0)
    air_enthalpy_residual: float | None = Field(default=None, ge=0.0)
    enclosure_internal_air_temp_k: float | None = Field(default=None, gt=0.0)
    pad_temperatures_k: dict[str, float] = Field(default_factory=dict)
    r_theta_board_k_per_w: dict[str, float] = Field(default_factory=dict)
    spatial_temp_map_k: list[SpatialTempCell] = Field(default_factory=list)
    transient_peak_temp_k: float | None = Field(default=None, gt=0.0)
    territory_fine_cells: int = Field(default=0, ge=0)
    coarse_cells: int = Field(default=0, ge=0)
    crop_box: CropBoxNm | None = None
    temp_error_bounds: ErrorDecomposition | None = None
    notes: list[str] = Field(default_factory=list)


class SiLineExtraction(StrictSchemaModel):
    """2D quasi-TEM scikit-fem RLGC cross-section + exact 2*h CBCPW audit (B4 SI)."""

    route_id: str = Field(min_length=1)
    observable_key: str = Field(min_length=1)
    net_id: int = Field(ge=1)
    companion_net_id: int | None = Field(default=None, ge=1)
    verdict: StrictVerdict
    skip_reason: StrictSkipReason = SkipReason.NONE
    fidelity_mode: StrictFidelityMode = FidelityMode.TWO_D_ONLY
    executed_fidelity_mode: StrictFidelityMode = FidelityMode.TWO_D_ONLY
    solver_backend: str = Field(min_length=1)
    z0_ohm: float | None = Field(default=None, gt=0.0)
    z_diff_ohm: float | None = Field(default=None, gt=0.0)
    z_odd_ohm: float | None = Field(default=None, gt=0.0)
    z_even_ohm: float | None = Field(default=None, gt=0.0)
    cbcpw_2h_z0_ohm: float | None = Field(default=None, gt=0.0)
    eps_eff: float | None = Field(default=None, gt=0.0)
    delay_ps: float | None = Field(default=None, ge=0.0)
    r_ohm_per_m: float | None = Field(default=None, ge=0.0)
    l_h_per_m: float | None = Field(default=None, ge=0.0)
    c_f_per_m: float | None = Field(default=None, ge=0.0)
    g_s_per_m: float | None = Field(default=None, ge=0.0)
    freqs_hz: list[float] = Field(default_factory=list)
    s21_db: list[float] = Field(default_factory=list)
    s11_db: list[float] = Field(default_factory=list)
    ref_plane_discontinuity_detected: bool = False
    z0_error_bounds: ErrorDecomposition | None = None
    notes: list[str] = Field(default_factory=list)


class PdnExtraction(StrictSchemaModel):
    """3D Palace / cropped-ROI PDN static M & C extraction with differential reduction (H-10)."""

    port_id: str = Field(min_length=1)
    observable_key: str = Field(min_length=1)
    supply_net_id: int = Field(ge=1)
    return_net_id: int = Field(ge=1)
    verdict: StrictVerdict
    skip_reason: StrictSkipReason = SkipReason.NONE
    fidelity_mode: StrictFidelityMode = FidelityMode.TWO_D_ONLY
    executed_fidelity_mode: StrictFidelityMode = FidelityMode.TWO_D_ONLY
    solver_backend: str = Field(min_length=1)
    l_loop_h: float | None = Field(default=None, gt=0.0)
    c_diff_f: float | None = Field(default=None, gt=0.0)
    r_dc_ohm: float | None = Field(default=None, ge=0.0)
    decap_mounting_inductance_h: dict[int, float] = Field(default_factory=dict)
    decap_spreading_resistance_ohm: dict[int, float] = Field(default_factory=dict)
    decap_spreading_inductance_h: dict[int, float] = Field(default_factory=dict)
    port_decap_ids: list[int] = Field(default_factory=list)
    plane_r_matrix_ohm: list[list[float]] = Field(default_factory=list)
    plane_l_matrix_h: list[list[float]] = Field(default_factory=list)
    ports_clipped_div_js_zero: bool = True
    mpi_threads_per_rank: int = Field(default=1, ge=1)
    convergence_delta_pct: float = Field(default=0.0, ge=0.0)
    crop_box: CropBoxNm | None = None
    impedance_error_bounds: ErrorDecomposition | None = None
    notes: list[str] = Field(default_factory=list)


class RfExtraction(StrictSchemaModel):
    """openEMS 0.0.35 + nf2ff 3D FDTD RF extraction with shunt-feed support (H-10)."""

    port_id: str = Field(min_length=1)
    observable_key: str = Field(min_length=1)
    verdict: StrictVerdict
    skip_reason: StrictSkipReason = SkipReason.NONE
    fidelity_mode: StrictFidelityMode = FidelityMode.TWO_D_PLUS_3D_ROI
    executed_fidelity_mode: StrictFidelityMode = FidelityMode.TWO_D_PLUS_3D_ROI
    solver_backend: str = Field(min_length=1)
    shunt_dc_short_allowed: bool = False
    freqs_hz: list[float] = Field(default_factory=list)
    s11_db: list[float] = Field(default_factory=list)
    s21_db: list[float] = Field(default_factory=list)
    s11_re: list[float] = Field(default_factory=list)
    s11_im: list[float] = Field(default_factory=list)
    s21_re: list[float] = Field(default_factory=list)
    s21_im: list[float] = Field(default_factory=list)
    f_res_ghz: float | None = Field(default=None, gt=0.0)
    s11_min_db: float | None = None
    directivity_dbi: float | None = None
    realized_gain_dbi: float | None = None
    kurokawa_max_sv: float | None = Field(default=None, ge=0.0)
    reciprocity_max_err: float | None = Field(default=None, ge=0.0)
    max_cell_lambda_frac: float | None = Field(default=None, gt=0.0)
    pml_cells: int = Field(default=8, ge=6, le=12)
    fixed_timestep_cap: int = Field(default=120_000, ge=1000)
    crop_box: CropBoxNm | None = None
    rf_error_bounds: ErrorDecomposition | None = None
    notes: list[str] = Field(default_factory=list)


class FieldModel(StrictSchemaModel):
    """Complete B4 output (`field_model.v1`) passed to B5/B6."""

    schema_version: Literal["field_model.v1"] = "field_model.v1"
    board_id: str = Field(min_length=1)
    board_ir_sha256: str = Field(min_length=64, max_length=64)
    fidelity_mode: StrictFidelityMode
    requested_fidelity_mode: StrictFidelityMode = FidelityMode.TWO_D_ONLY
    dc_rails: list[DcRailExtraction] = Field(default_factory=list)
    multi_rail_superposed_heat_map: list[SpatialHeatCell] = Field(default_factory=list)
    multi_rail_cross_term_power_w: float = 0.0
    superposed_via_currents: list[ViaCurrentEntry] = Field(default_factory=list)
    superposed_rail_voltage_drops_v: dict[str, float] = Field(default_factory=dict)
    thermal_field: ThermalFieldExtraction | None = None
    si_lines: list[SiLineExtraction] = Field(default_factory=list)
    pdn_ports: list[PdnExtraction] = Field(default_factory=list)
    rf_ports: list[RfExtraction] = Field(default_factory=list)
    diagnostics: ExtractionDiagnostics
    overall_verdict: StrictVerdict
