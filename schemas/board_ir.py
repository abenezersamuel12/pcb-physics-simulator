"""Strict Canonical JSON Full BoardIR schema (`board_ir.v1`).

Per ADR-002 (Option 2) & H-04:
- Whole-number nanometres (`*_nm`), millidegrees (`*_mdeg`), millivolts (`*_mv`),
  microamps (`*_ua`), ppm/pohm integers everywhere.
- ZERO floating-point literals permitted anywhere in `BoardIR` JSON.
- Sorted keys, duplicate JSON keys rejected, unknown fields rejected.
- Integer IDs for layers, nets, via templates, components, pins, pads, drills, primitives.
- Explicit `VoltageDomainMap` required for every net (H-08, zero net-name regexes).
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Literal

from pydantic import Field, ValidationError, model_validator

from schemas.errors import (
    AssumptionViolation,
    CandidateViolation,
    CandidateViolationCode,
    HypothesisId,
    ProvenanceTier,
)
from schemas.tokens import StrictProvenanceTier, StrictSchemaModel

MAX_BOARD_IR_BYTES: int = 256 * 1024 * 1024


class PointNm(StrictSchemaModel):
    """Exact 2D integer-nanometre coordinate."""

    x_nm: int
    y_nm: int


class ArcSegmentNm(StrictSchemaModel):
    """Exact analytic circular arc defined by three integer-nm points."""

    start: PointNm
    mid: PointNm
    end: PointNm


class LayerSpec(StrictSchemaModel):
    """Single copper or dielectric layer in the board stackup."""

    layer_id: int = Field(ge=1)
    name: str = Field(min_length=1)
    kind: Literal["copper", "dielectric"]
    thickness_nm: int = Field(gt=0)
    z_bottom_nm: int = Field(ge=0)
    er_ppm: int | None = Field(default=None, gt=0)
    tan_delta_ppm: int | None = Field(default=None, ge=0)
    copper_rho_pohm_m: int | None = Field(default=None, gt=0)
    k_xy_mw_per_mk: int | None = Field(default=None, gt=0)
    k_z_mw_per_mk: int | None = Field(default=None, gt=0)
    volumetric_heat_capacity_j_per_m3k: int | None = Field(default=None, gt=0)
    copper_roughness_rms_nm: int | None = Field(default=None, ge=0)


class StackupSpec(StrictSchemaModel):
    """Complete physical stackup specification in exact integer units."""

    layers: list[LayerSpec] = Field(min_length=1)
    plating_thickness_nm: int = Field(default=25_000, gt=0)
    default_copper_rho_pohm_m: int = Field(default=17_240, gt=0)
    copper_rho_ref_temp_mk: int = Field(default=293_150, gt=100_000, lt=500_000)
    copper_tcr_ppm_per_k: int = Field(default=3_930, ge=0)
    via_plating_rho_pohm_m: int | None = Field(default=None, gt=0)
    board_tg_mk: int | None = Field(default=None, gt=273_150, lt=600_000)
    ambient_temp_mk: int = Field(default=298_150, gt=0)
    provenance: StrictProvenanceTier = ProvenanceTier.VENDOR_VERIFIED


class MilledSlotSpec(StrictSchemaModel):
    """Explicit routed/milled board slot or notch (2.5D creepage/clearance)."""

    slot_id: int = Field(ge=1)
    polygon: list[PointNm] = Field(min_length=3)
    width_nm: int = Field(gt=0)
    plated: bool = False


class BoardOutline(StrictSchemaModel):
    """Board perimeter, interior cutouts, milled slots, and analytic arcs."""

    outer_ring: list[PointNm] = Field(min_length=3)
    cutouts: list[list[PointNm]] = Field(default_factory=list)
    milled_slots: list[MilledSlotSpec] = Field(default_factory=list)
    analytic_arcs: list[ArcSegmentNm] = Field(default_factory=list)


class NetSpec(StrictSchemaModel):
    """Package-assigned integer net identity."""

    net_id: int = Field(ge=1)
    name: str = Field(min_length=1)
    is_power: bool = False
    is_ground: bool = False


class VoltageDomainSpec(StrictSchemaModel):
    """Explicit voltage domain for IEC clearance/creepage (H-08)."""

    domain_id: int = Field(ge=1)
    name: str = Field(min_length=1)
    net_ids: list[int] = Field(min_length=1)
    min_voltage_mv: int
    max_voltage_mv: int
    nominal_voltage_mv: int
    is_mains_or_hv: bool = False
    # Regulatory provenance metadata for the declared voltage domain.
    overvoltage_category: int = Field(default=2, ge=1, le=4)
    pollution_degree: int = Field(default=2, ge=1, le=4)

    @model_validator(mode="after")
    def _check_voltage_bounds(self) -> VoltageDomainSpec:
        if self.min_voltage_mv > self.max_voltage_mv:
            raise ValueError("min_voltage_mv must be <= max_voltage_mv")
        return self


class GalvanicBarrierSpec(StrictSchemaModel):
    """Explicit galvanic isolation barrier between two voltage domains."""

    barrier_id: int = Field(ge=1)
    domain_a_id: int = Field(ge=1)
    domain_b_id: int = Field(ge=1)
    min_clearance_nm: int = Field(gt=0)
    min_creepage_nm: int = Field(gt=0)
    min_dti_nm: int = Field(gt=0)
    # Regulatory provenance metadata for the specified barrier minima.
    working_voltage_peak_mv: int = Field(gt=0)
    standard: str = Field(default="IEC-62368-1", min_length=1)


VoltageRegime = Literal["BARRIER_RATED", "SELV_NO_BARRIER", "UNSPECIFIED"]


class VoltageDomainMap(StrictSchemaModel):
    """Exhaustive explicit mapping of all board nets to voltage domains (H-08)."""

    domains: list[VoltageDomainSpec] = Field(default_factory=list)
    galvanic_barriers: list[GalvanicBarrierSpec] = Field(default_factory=list)
    voltage_regime: VoltageRegime = "UNSPECIFIED"


class ViaTemplateSpec(StrictSchemaModel):
    """Reusable integer-ID via geometry template."""

    via_template_id: int = Field(ge=1)
    pad_diameter_nm: int = Field(gt=0)
    drill_diameter_nm: int = Field(gt=0)
    plating_thickness_nm: int = Field(gt=0)
    start_layer_id: int = Field(ge=1)
    end_layer_id: int = Field(ge=1)
    is_filled: bool = False


class CopperPrimitive(StrictSchemaModel):
    """Single copper object on a copper layer in integer nanometres."""

    primitive_id: int = Field(ge=1)
    layer_id: int = Field(ge=1)
    net_id: int = Field(ge=0)
    kind: Literal["track", "arc", "pad", "pour", "fill", "region"]
    polygon: list[PointNm] = Field(default_factory=list)
    holes: list[list[PointNm]] = Field(default_factory=list)
    start: PointNm | None = None
    end: PointNm | None = None
    mid: PointNm | None = None
    width_nm: int | None = Field(default=None, gt=0)
    component_id: int | None = Field(default=None, ge=1)
    pad_id: int | None = Field(default=None, ge=1)
    is_teardrop: bool = False
    source_id: str = ""


class DrillHole(StrictSchemaModel):
    """Plated or unplated drill hole or slot spanning copper layers."""

    drill_id: int = Field(ge=1)
    kind: Literal["via", "pth_pad", "npth", "slot_pth", "slot_npth"]
    net_id: int = Field(ge=0)
    center: PointNm
    drill_diameter_nm: int = Field(gt=0)
    pad_diameter_nm: int = Field(ge=0)
    plating_thickness_nm: int = Field(ge=0)
    start_layer_id: int = Field(ge=1)
    end_layer_id: int = Field(ge=1)
    via_template_id: int | None = Field(default=None, ge=1)
    component_id: int | None = Field(default=None, ge=1)
    pad_id: int | None = Field(default=None, ge=1)
    slot_outline: list[PointNm] = Field(default_factory=list)
    source_id: str = ""


class PadSpec(StrictSchemaModel):
    """Physical pad belonging to a logical component pin group."""

    pad_id: int = Field(ge=1)
    component_id: int = Field(ge=1)
    pin_id: int = Field(ge=1)
    logical_pin_group_id: int = Field(ge=1)
    pin_number: str = Field(min_length=1)
    net_id: int = Field(ge=0)
    layer_ids: list[int] = Field(min_length=1)
    center: PointNm
    shape: Literal["circle", "rect", "oval", "roundrect", "polygon"]
    width_nm: int = Field(gt=0)
    height_nm: int = Field(gt=0)
    rotation_mdeg: int = 0
    corner_radius_nm: int | None = Field(default=None, ge=0)
    polygon: list[PointNm] = Field(default_factory=list)
    drill_id: int | None = Field(default=None, ge=1)
    is_thermal_pad: bool = False
    is_nc: bool = False
    source_id: str = ""


class ComponentInstance(StrictSchemaModel):
    """Placed PCB component instance with integer ID and physical footprint."""

    component_id: int = Field(ge=1)
    refdes: str = Field(min_length=1)
    part_id: str = Field(min_length=1)
    side: Literal["top", "bottom"]
    center: PointNm
    rotation_mdeg: int = 0
    body_outline: list[PointNm] = Field(default_factory=list)
    height_nm: int = Field(default=0, ge=0)
    is_tht: bool = False
    is_shield: bool = False
    is_conductive_floating_body: bool = False
    is_ceramic_patch_antenna: bool = False
    pads: list[PadSpec] = Field(default_factory=list)
    dissipation_uw: int = Field(default=0, ge=0)
    r_theta_jc_bot_mk_per_w: int | None = Field(default=None, gt=0)
    r_theta_jb_mk_per_w: int | None = Field(default=None, gt=0)
    r_theta_jc_top_mk_per_w: int | None = Field(default=None, gt=0)
    tj_max_mk: int | None = Field(default=None, gt=273_150, lt=600_000)
    power_temp_coeff_ppm_per_k: int = 0
    power_temp_ref_mk: int = Field(default=298_150, gt=100_000, lt=500_000)
    thermal_capacitance_uj_per_k: int | None = Field(default=None, gt=0)
    thermal_pad_group_id: int | None = Field(default=None, ge=1)
    thermal_model_kind: Literal["junction_2r", "pad_surface_only"] | None = None
    has_soldermask_opening: bool = False
    source_id: str = ""


class PinEquivalenceClass(StrictSchemaModel):
    """Pin-level symmetry class S_2 on a single component (e.g. 2-pin passive)."""

    class_id: int = Field(ge=1)
    component_id: int = Field(ge=1)
    logical_pin_group_ids: list[int] = Field(min_length=2)


class InstanceEquivalenceGroup(StrictSchemaModel):
    """Bank-level component symmetry group S_k (e.g. identical parallel decaps)."""

    group_id: int = Field(ge=1)
    component_ids: list[int] = Field(min_length=2)


class TerminalGroupSpec(StrictSchemaModel):
    """Logical port/terminal bound to (component_id, logical_pin_group_id)."""

    terminal_group_id: int = Field(ge=1)
    name: str = Field(min_length=1)
    component_id: int = Field(ge=1)
    logical_pin_group_id: int = Field(ge=1)
    net_id: int = Field(ge=1)
    role: Literal[
        "source",
        "load",
        "return",
        "sense_pos",
        "sense_neg",
        "rf_port",
        "si_driver",
        "si_receiver",
    ]
    launch_layer_id: int | None = Field(default=None, ge=1)


class SensePairSpec(StrictSchemaModel):
    """Kelvin 4-wire differential voltage sense pair between two terminal groups."""

    label: str = Field(min_length=1)
    pos_terminal_group_id: int = Field(ge=1)
    neg_terminal_group_id: int = Field(ge=1)


class DcRailContract(StrictSchemaModel):
    """Explicit fixed terminal contract for a DC rail (kills EX-10601)."""

    rail_id: str = Field(min_length=1)
    supply_net_id: int = Field(ge=1)
    return_net_id: int = Field(ge=1)
    source_terminals: list[int] = Field(min_length=1)
    load_terminals: list[int] = Field(min_length=1)
    return_terminals: list[int] = Field(min_length=1)
    return_source_terminals: list[int] = Field(default_factory=list)
    return_load_terminals: list[int] = Field(default_factory=list)
    sense_pairs: list[SensePairSpec] = Field(default_factory=list)
    load_current_ua: int = Field(gt=0)
    source_voltage_mv: int
    max_ir_drop_mv: int | None = Field(default=None, gt=0)
    max_via_current_density_ma_per_mm2: int | None = Field(default=None, gt=0)


class NetPinLink(StrictSchemaModel):
    """Required schematic connection between net_id and (component_id, logical_pin_group_id)."""

    net_id: int = Field(ge=1)
    component_id: int = Field(ge=1)
    logical_pin_group_id: int = Field(ge=1)


class NcPinSpec(StrictSchemaModel):
    """Explicit No-Connect pin that must remain electrically isolated."""

    component_id: int = Field(ge=1)
    logical_pin_group_id: int = Field(ge=1)


class FabProcessCalibration(StrictSchemaModel):
    """Optional integer fab process overetch, plating, and emissivity calibration (ADR-009)."""

    trace_overetch_per_edge_nm: int = Field(default=0, ge=0)
    copper_thickness_scale_ppm: int = Field(default=1_000_000, gt=0, le=5_000_000)
    via_plating_thickness_nm: int | None = Field(default=None, gt=0)
    soldermask_emissivity_ppm: int = Field(default=880_000, ge=0, le=1_000_000)
    bare_copper_emissivity_ppm: int = Field(default=150_000, ge=0, le=1_000_000)
    fr4_emissivity_ppm: int = Field(default=900_000, ge=0, le=1_000_000)


class EnclosureSpec(StrictSchemaModel):
    """Internal cavity dimensions, board clearances and airflow in integer units."""

    length_nm: int = Field(gt=0)
    width_nm: int = Field(gt=0)
    height_nm: int = Field(gt=0)
    top_clearance_nm: int = Field(ge=0)
    bottom_clearance_nm: int = Field(ge=0)
    side_clearance_nm: int = Field(ge=0)
    wall_emissivity_ppm: int = Field(default=850_000, ge=0, le=1_000_000)
    wall_h_ext_mw_per_m2k: int = Field(default=10_000, ge=0)
    vent_open_area_ppm: int = Field(default=0, ge=0, le=1_000_000)
    fan_velocity_mm_per_s: int = Field(default=0, ge=0)
    fan_axis: Literal["+x", "-x", "+y", "-y", "+z", "-z"] = "+x"
    gravity_axis: Literal["-z", "+z", "-y", "+y", "-x", "+x"] = "-z"

    @model_validator(mode="after")
    def validate_cavity(self) -> EnclosureSpec:
        if self.top_clearance_nm + self.bottom_clearance_nm >= self.height_nm:
            raise ValueError("top and bottom clearances must leave positive board height")
        if 2 * self.side_clearance_nm >= min(self.length_nm, self.width_nm):
            raise ValueError("side clearance must leave positive board area")
        if self.fan_velocity_mm_per_s > 0 and self.vent_open_area_ppm == 0:
            raise ValueError("fan_velocity_mm_per_s > 0 requires vent_open_area_ppm > 0")
        return self


class ThermalBoundarySpec(StrictSchemaModel):
    """Optional explicit thermal environment & convective boundary conditions (ADR-009, H-11)."""

    ambient_temp_mk: int = Field(default=298_150, gt=100_000, lt=500_000)
    top_convection_mode: Literal[
        "natural_churchill_chu", "forced_flat_plate", "fixed_h", "cold_plate"
    ] = "natural_churchill_chu"
    bottom_convection_mode: Literal[
        "natural_churchill_chu", "forced_flat_plate", "fixed_h", "cold_plate"
    ] = "natural_churchill_chu"
    top_h_mw_per_m2k: int | None = Field(default=None, ge=0)
    bottom_h_mw_per_m2k: int | None = Field(default=None, ge=0)
    air_velocity_mm_per_s: int = Field(default=0, ge=0)
    cold_plate_temp_mk: int | None = Field(default=None, gt=100_000, lt=500_000)
    board_orientation: Literal["horizontal", "vertical"] = "horizontal"
    radiation_enabled: bool = True
    bare_copper_top: bool = False
    bare_copper_bottom: bool = False
    transient_duration_ms: int | None = Field(default=None, gt=0)
    ambient_max_temp_mk: int | None = Field(default=None, gt=100_000, lt=500_000)
    enclosure: EnclosureSpec | None = None


class ThermalContract(StrictSchemaModel):
    """Explicit thermal evaluation contract over board heat sources (H-11)."""

    study_id: str = Field(default="board_thermal", min_length=1)
    monitored_component_ids: list[int] = Field(default_factory=list)
    couple_dc_joule_heat: bool = True
    max_board_temp_mk: int = Field(default=423_150, gt=273_150)


class SiRouteContract(StrictSchemaModel):
    """Explicit signal-integrity trace / differential-pair contract (B4 SI)."""

    route_id: str = Field(min_length=1)
    net_id: int = Field(ge=1)
    companion_net_id: int | None = Field(default=None, ge=1)
    reference_net_ids: list[int] = Field(default_factory=list)
    layer_id: int = Field(ge=1)
    trace_width_nm: int = Field(gt=0)
    trace_spacing_nm: int | None = Field(default=None, gt=0)
    coplanar_gap_nm: int | None = Field(default=None, gt=0)
    length_nm: int = Field(gt=0)
    target_z0_mohm: int = Field(default=50_000, gt=0)
    target_zdiff_mohm: int | None = Field(default=None, gt=0)
    freq_start_hz: int = Field(default=100_000_000, gt=0)
    freq_stop_hz: int = Field(default=10_000_000_000, gt=0)
    freq_points: int = Field(default=51, ge=2, le=1001)


class PdnPortContract(StrictSchemaModel):
    """Explicit PDN / power-integrity port contract (B4 Palace 3D + B5 skrf)."""

    port_id: str = Field(min_length=1)
    supply_net_id: int = Field(ge=1)
    return_net_id: int = Field(ge=1)
    pos_terminal: int = Field(ge=1)
    neg_terminal: int = Field(ge=1)
    decap_component_ids: list[int] = Field(default_factory=list)
    freq_start_hz: int = Field(default=1_000_000, gt=0)
    freq_stop_hz: int = Field(default=1_000_000_000, gt=0)
    freq_points: int = Field(default=41, ge=2, le=501)
    target_z_mohm: int | None = Field(default=None, gt=0)


class RfPortContract(StrictSchemaModel):
    """Explicit RF / antenna / filter 3D FDTD port contract (B4 openEMS)."""

    port_id: str = Field(min_length=1)
    kind: Literal["antenna", "through", "resonator", "shunt_fed_antenna"] = "antenna"
    feed_net_id: int = Field(ge=1)
    return_net_id: int = Field(ge=1)
    feed_terminal: int = Field(ge=1)
    return_terminal: int = Field(ge=1)
    port2_feed_terminal: int | None = Field(default=None, ge=1)
    port2_return_terminal: int | None = Field(default=None, ge=1)
    allow_dc_short_shunt: bool = False
    z0_mohm: int = Field(default=50_000, gt=0)
    freq_start_hz: int = Field(default=1_000_000_000, gt=0)
    freq_stop_hz: int = Field(default=6_000_000_000, gt=0)
    freq_points: int = Field(default=101, ge=5, le=1001)
    max_timesteps: int = Field(default=120_000, ge=1000, le=2_000_000)
    eval_freq_start_hz: int | None = Field(default=None, gt=0)
    eval_freq_stop_hz: int | None = Field(default=None, gt=0)

    def valid_eval_window(self) -> bool:
        start, stop = self.eval_freq_start_hz, self.eval_freq_stop_hz
        return (start is None and stop is None) or (
            start is not None and stop is not None and self.freq_start_hz <= start < stop <= self.freq_stop_hz
        )

    @model_validator(mode="after")
    def validate_eval_window(self) -> RfPortContract:
        if not self.valid_eval_window():
            raise ValueError("RF evaluation band requires both endpoints in ascending order within the sweep")
        return self


class SchematicAndTerminalContract(StrictSchemaModel):
    """Authoritative netlist, symmetry classes, and fixed simulation terminals."""

    expected_net_pins: list[NetPinLink] = Field(default_factory=list)
    nc_pins: list[NcPinSpec] = Field(default_factory=list)
    pin_equivalence_classes: list[PinEquivalenceClass] = Field(default_factory=list)
    instance_equivalence_groups: list[InstanceEquivalenceGroup] = Field(default_factory=list)
    terminals: list[TerminalGroupSpec] = Field(default_factory=list)
    dc_rails: list[DcRailContract] = Field(default_factory=list)
    thermal: ThermalContract | None = None
    si_routes: list[SiRouteContract] = Field(default_factory=list)
    pdn_ports: list[PdnPortContract] = Field(default_factory=list)
    rf_ports: list[RfPortContract] = Field(default_factory=list)
    spice_component_ids: list[int] | None = None


class KeepoutRegion(StrictSchemaModel):
    """Sourced RF, crystal, or mechanical exclusion region."""

    keepout_id: int = Field(ge=1)
    name: str = Field(min_length=1)
    owner_component_id: int | None = Field(default=None, ge=1)
    layer_ids: list[int] = Field(min_length=1)
    polygon: list[PointNm] = Field(min_length=3)
    kind: Literal["rf_keepout", "mechanical_keepout", "crystal_keepout", "copper_keepout"]
    prohibited_primitives: list[Literal["tracks", "vias", "pads", "copperpour", "footprints"]] = Field(
        default_factory=list
    )
    reference_net_ids: list[int] = Field(default_factory=list)
    requires_ground_plane: bool = False
    exempt_owner_launch_pads: bool = True


class FabRuleDeck(StrictSchemaModel):
    """Versioned fabrication and mechanical DFM rules in integer nanometres."""

    deck_id: str = Field(default="jlc_standard_v1", min_length=1)
    min_trace_width_nm: int = Field(default=100_000, gt=0)
    min_clearance_nm: int = Field(default=100_000, gt=0)
    min_edge_clearance_nm: int = Field(default=250_000, gt=0)
    min_drill_spacing_nm: int = Field(default=250_000, gt=0)
    min_annular_ring_nm: int = Field(default=75_000, gt=0)
    min_mask_dam_nm: int = Field(default=75_000, gt=0)
    soldermask_expansion_per_side_nm: int = Field(default=0, ge=0)
    min_slot_groove_width_nm: int = Field(default=1_000_000, gt=0)
    allow_floating_copper_stubs: bool = False


class PreFlightAuditEntry(StrictSchemaModel):
    """Change log entry produced by offline Pre-Flight (B1, H-01)."""

    category: Literal["human_texture_preserved", "out_of_magnitude_fixed"]
    code: str = Field(min_length=1)
    detail: str = Field(min_length=1)
    affected_ids: list[int] = Field(default_factory=list)


class BoardIR(StrictSchemaModel):
    """Sole full-board Strict Canonical JSON authority (`board_ir.v1`, ADR-002)."""

    schema_version: Literal["board_ir.v1"] = "board_ir.v1"
    board_id: str = Field(min_length=1)
    source_format: str = Field(min_length=1)
    stackup: StackupSpec
    outline: BoardOutline
    nets: list[NetSpec] = Field(default_factory=list)
    voltage_domains: VoltageDomainMap
    via_templates: list[ViaTemplateSpec] = Field(default_factory=list)
    copper: list[CopperPrimitive] = Field(default_factory=list)
    drills: list[DrillHole] = Field(default_factory=list)
    components: list[ComponentInstance] = Field(default_factory=list)
    keepouts: list[KeepoutRegion] = Field(default_factory=list)
    contract: SchematicAndTerminalContract = Field(default_factory=SchematicAndTerminalContract)
    fab_rules: FabRuleDeck = Field(default_factory=FabRuleDeck)
    fab_process_calibration: FabProcessCalibration | None = None
    thermal_boundary: ThermalBoundarySpec | None = None
    preflight_audit: list[PreFlightAuditEntry] = Field(default_factory=list)


def _reject_float(raw: str) -> Any:
    raise CandidateViolation(
        CandidateViolationCode.CV_SCHEMA,
        f"Floating-point literal rejected in Strict Canonical BoardIR JSON: {raw!r}",
        context={"hypothesis": HypothesisId.H04.value, "literal": raw},
    )


def _reject_constant(raw: str) -> Any:
    raise CandidateViolation(
        CandidateViolationCode.CV_SCHEMA,
        f"Non-finite JSON constant rejected in BoardIR: {raw!r}",
        context={"hypothesis": HypothesisId.H04.value, "literal": raw},
    )


def _reject_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, val in pairs:
        if key in out:
            raise CandidateViolation(
                CandidateViolationCode.CV_SCHEMA,
                f"Duplicate JSON key rejected in Strict Canonical BoardIR: {key!r}",
                context={"hypothesis": HypothesisId.H04.value, "key": key},
            )
        out[key] = val
    return out


def validate_board_ir_integrity(board: BoardIR) -> None:
    """Enforce unique integer IDs and explicit VoltageDomainMap coverage (H-04, H-08)."""

    def _check_unique(label: str, ids: list[int]) -> set[int]:
        seen: set[int] = set()
        for item_id in ids:
            if item_id in seen:
                raise CandidateViolation(
                    CandidateViolationCode.CV_SCHEMA,
                    f"Duplicate integer ID in {label}: {item_id}",
                    context={"hypothesis": HypothesisId.H04.value, "collection": label, "id": item_id},
                )
            seen.add(item_id)
        return seen

    layer_ids = _check_unique("stackup.layers", [ly.layer_id for ly in board.stackup.layers])
    copper_layer_ids = {ly.layer_id for ly in board.stackup.layers if ly.kind == "copper"}
    net_ids = _check_unique("nets", [n.net_id for n in board.nets])
    _check_unique("via_templates", [v.via_template_id for v in board.via_templates])
    _check_unique("copper", [c.primitive_id for c in board.copper])
    drill_ids = _check_unique("drills", [d.drill_id for d in board.drills])
    comp_ids = _check_unique("components", [c.component_id for c in board.components])
    spice_ids = board.contract.spice_component_ids
    if spice_ids is not None:
        # model_copy updates bypass strict validation, and True compares equal to 1.
        if not isinstance(spice_ids, list) or any(type(cid) is not int for cid in spice_ids):
            raise CandidateViolation(
                CandidateViolationCode.CV_SCHEMA, "contract.spice_component_ids must be a list of integers"
            )
        unknown = _check_unique("contract.spice_component_ids", spice_ids) - comp_ids
        if unknown:
            raise CandidateViolation(
                CandidateViolationCode.CV_SCHEMA,
                f"Unknown component IDs in contract.spice_component_ids: {sorted(unknown)}",
            )
    _check_unique(
        "components.pads",
        [p.pad_id for c in board.components for p in c.pads],
    )
    _check_unique("keepouts", [k.keepout_id for k in board.keepouts])
    _check_unique("outline.milled_slots", [s.slot_id for s in board.outline.milled_slots])
    terminal_ids = _check_unique(
        "contract.terminals",
        [t.terminal_group_id for t in board.contract.terminals],
    )
    domain_ids = _check_unique(
        "voltage_domains.domains",
        [d.domain_id for d in board.voltage_domains.domains],
    )
    _check_unique(
        "voltage_domains.galvanic_barriers",
        [b.barrier_id for b in board.voltage_domains.galvanic_barriers],
    )

    # Check domain assignment coverage for every declared net (H-08)
    assigned_net_ids: set[int] = set()
    for dom in board.voltage_domains.domains:
        for nid in dom.net_ids:
            if nid not in net_ids:
                raise CandidateViolation(
                    CandidateViolationCode.CV_SCHEMA,
                    f"VoltageDomain {dom.domain_id} references unknown net_id {nid}",
                    context={"hypothesis": HypothesisId.H08.value, "net_id": nid},
                )
            if nid in assigned_net_ids:
                raise CandidateViolation(
                    CandidateViolationCode.CV_SCHEMA,
                    f"Net {nid} assigned to multiple voltage domains",
                    context={"hypothesis": HypothesisId.H08.value, "net_id": nid},
                )
            assigned_net_ids.add(nid)

    missing_domain_nets = sorted(net_ids - assigned_net_ids)
    if missing_domain_nets:
        raise AssumptionViolation(
            HypothesisId.H08,
            f"Nets missing explicit VoltageDomainMap assignment: {missing_domain_nets}",
            context={"missing_net_ids": missing_domain_nets},
        )

    for barrier in board.voltage_domains.galvanic_barriers:
        if barrier.domain_a_id not in domain_ids or barrier.domain_b_id not in domain_ids:
            raise CandidateViolation(
                CandidateViolationCode.CV_SCHEMA,
                f"GalvanicBarrier {barrier.barrier_id} references unknown domain_id",
                context={"barrier_id": barrier.barrier_id},
            )

    for prim in board.copper:
        if prim.layer_id not in copper_layer_ids:
            raise CandidateViolation(
                CandidateViolationCode.CV_SCHEMA,
                f"Copper primitive {prim.primitive_id} references non-copper layer {prim.layer_id}",
                context={"primitive_id": prim.primitive_id, "layer_id": prim.layer_id},
            )
        if prim.net_id != 0 and prim.net_id not in net_ids:
            raise CandidateViolation(
                CandidateViolationCode.CV_SCHEMA,
                f"Copper primitive {prim.primitive_id} references unknown net_id {prim.net_id}",
                context={"primitive_id": prim.primitive_id, "net_id": prim.net_id},
            )

    for drill in board.drills:
        if drill.start_layer_id not in layer_ids or drill.end_layer_id not in layer_ids:
            raise CandidateViolation(
                CandidateViolationCode.CV_SCHEMA,
                f"Drill {drill.drill_id} references unknown layer_id",
                context={"drill_id": drill.drill_id},
            )
        if drill.net_id != 0 and drill.net_id not in net_ids:
            raise CandidateViolation(
                CandidateViolationCode.CV_SCHEMA,
                f"Drill {drill.drill_id} references unknown net_id {drill.net_id}",
                context={"drill_id": drill.drill_id, "net_id": drill.net_id},
            )

    for comp in board.components:
        if comp.thermal_model_kind not in (None, "junction_2r", "pad_surface_only"):
            raise CandidateViolation(
                CandidateViolationCode.CV_SCHEMA,
                f"Invalid thermal_model_kind for component {comp.component_id}: {comp.thermal_model_kind!r}",
            )
        for pad in comp.pads:
            if pad.component_id != comp.component_id:
                raise CandidateViolation(
                    CandidateViolationCode.CV_SCHEMA,
                    f"Pad {pad.pad_id} component_id mismatch ({pad.component_id} != {comp.component_id})",
                    context={"pad_id": pad.pad_id},
                )
            if pad.net_id != 0 and pad.net_id not in net_ids:
                raise CandidateViolation(
                    CandidateViolationCode.CV_SCHEMA,
                    f"Pad {pad.pad_id} references unknown net_id {pad.net_id}",
                    context={"pad_id": pad.pad_id, "net_id": pad.net_id},
                )
            if pad.drill_id is not None and pad.drill_id not in drill_ids:
                raise CandidateViolation(
                    CandidateViolationCode.CV_SCHEMA,
                    f"Pad {pad.pad_id} references unknown drill_id {pad.drill_id}",
                    context={"pad_id": pad.pad_id, "drill_id": pad.drill_id},
                )
            for lid in pad.layer_ids:
                if lid not in copper_layer_ids:
                    raise CandidateViolation(
                        CandidateViolationCode.CV_SCHEMA,
                        f"Pad {pad.pad_id} references non-copper layer {lid}",
                        context={"pad_id": pad.pad_id, "layer_id": lid},
                    )

    for term in board.contract.terminals:
        if term.component_id not in comp_ids:
            raise CandidateViolation(
                CandidateViolationCode.CV_SCHEMA,
                f"Terminal {term.terminal_group_id} references unknown component_id {term.component_id}",
                context={"terminal_group_id": term.terminal_group_id},
            )
        if term.net_id not in net_ids:
            raise CandidateViolation(
                CandidateViolationCode.CV_SCHEMA,
                f"Terminal {term.terminal_group_id} references unknown net_id {term.net_id}",
                context={"terminal_group_id": term.terminal_group_id},
            )
        if term.launch_layer_id is not None and term.launch_layer_id not in copper_layer_ids:
            raise CandidateViolation(
                CandidateViolationCode.CV_SCHEMA,
                f"Terminal {term.terminal_group_id} references non-copper launch_layer_id {term.launch_layer_id}",
                context={"terminal_group_id": term.terminal_group_id},
            )

    for ko in board.keepouts:
        for ref_nid in ko.reference_net_ids:
            if ref_nid not in net_ids:
                raise CandidateViolation(
                    CandidateViolationCode.CV_SCHEMA,
                    f"Keepout {ko.keepout_id} references unknown reference_net_id {ref_nid}",
                    context={"keepout_id": ko.keepout_id, "net_id": ref_nid},
                )

    for rail in board.contract.dc_rails:
        for tg_id in (
            rail.source_terminals
            + rail.load_terminals
            + rail.return_terminals
            + rail.return_source_terminals
            + rail.return_load_terminals
        ):
            if tg_id not in terminal_ids:
                raise CandidateViolation(
                    CandidateViolationCode.CV_SCHEMA,
                    f"DC rail {rail.rail_id} references unknown terminal_group_id {tg_id}",
                    context={"rail_id": rail.rail_id, "terminal_group_id": tg_id},
                )
        for sp in rail.sense_pairs:
            if sp.pos_terminal_group_id not in terminal_ids or sp.neg_terminal_group_id not in terminal_ids:
                raise CandidateViolation(
                    CandidateViolationCode.CV_SCHEMA,
                    f"DC rail {rail.rail_id} sense pair {sp.label} references unknown terminal_group_id",
                    context={"rail_id": rail.rail_id, "sense_label": sp.label},
                )

    if board.contract.thermal is not None:
        for cid in board.contract.thermal.monitored_component_ids:
            if cid not in comp_ids:
                raise CandidateViolation(
                    CandidateViolationCode.CV_SCHEMA,
                    f"ThermalContract references unknown component_id {cid}",
                    context={"component_id": cid},
                )

    for route in board.contract.si_routes:
        if route.net_id not in net_ids or route.layer_id not in copper_layer_ids:
            raise CandidateViolation(
                CandidateViolationCode.CV_SCHEMA,
                f"SI route {route.route_id} references unknown net_id or non-copper layer_id",
                context={"route_id": route.route_id},
            )
        if route.companion_net_id is not None and route.companion_net_id not in net_ids:
            raise CandidateViolation(
                CandidateViolationCode.CV_SCHEMA,
                f"SI route {route.route_id} references unknown companion_net_id {route.companion_net_id}",
                context={"route_id": route.route_id},
            )
        if route.freq_start_hz >= route.freq_stop_hz:
            raise CandidateViolation(
                CandidateViolationCode.CV_SCHEMA,
                f"SI route {route.route_id} freq_start_hz must be < freq_stop_hz",
                context={"route_id": route.route_id},
            )

    for pdn in board.contract.pdn_ports:
        if pdn.supply_net_id not in net_ids or pdn.return_net_id not in net_ids:
            raise CandidateViolation(
                CandidateViolationCode.CV_SCHEMA,
                f"PDN port {pdn.port_id} references unknown net_id",
                context={"port_id": pdn.port_id},
            )
        if pdn.pos_terminal not in terminal_ids or pdn.neg_terminal not in terminal_ids:
            raise CandidateViolation(
                CandidateViolationCode.CV_SCHEMA,
                f"PDN port {pdn.port_id} references unknown terminal_group_id",
                context={"port_id": pdn.port_id},
            )
        if pdn.freq_start_hz >= pdn.freq_stop_hz:
            raise CandidateViolation(
                CandidateViolationCode.CV_SCHEMA,
                f"PDN port {pdn.port_id} freq_start_hz must be < freq_stop_hz",
                context={"port_id": pdn.port_id},
            )
        for cid in pdn.decap_component_ids:
            if cid not in comp_ids:
                raise CandidateViolation(
                    CandidateViolationCode.CV_SCHEMA,
                    f"PDN port {pdn.port_id} references unknown decap component_id {cid}",
                    context={"port_id": pdn.port_id, "component_id": cid},
                )

    if board.thermal_boundary is not None and board.thermal_boundary.enclosure is not None:
        # Validate raw fields because model_copy(update=...) bypasses field and cavity checks.
        try:
            EnclosureSpec.model_validate(dict(board.thermal_boundary.enclosure))
        except ValidationError as exc:
            raise CandidateViolation(
                CandidateViolationCode.CV_SCHEMA,
                f"Invalid thermal enclosure: {exc}",
                context={"hypothesis": HypothesisId.H04.value},
            ) from exc

    for rf in board.contract.rf_ports:
        if rf.feed_net_id not in net_ids or rf.return_net_id not in net_ids:
            raise CandidateViolation(
                CandidateViolationCode.CV_SCHEMA,
                f"RF port {rf.port_id} references unknown net_id",
                context={"port_id": rf.port_id},
            )
        for tg_id in (rf.feed_terminal, rf.return_terminal, rf.port2_feed_terminal, rf.port2_return_terminal):
            if tg_id is not None and tg_id not in terminal_ids:
                raise CandidateViolation(
                    CandidateViolationCode.CV_SCHEMA,
                    f"RF port {rf.port_id} references unknown terminal_group_id {tg_id}",
                    context={"port_id": rf.port_id},
                )
        if not rf.valid_eval_window():  # model_copy(update=...) can bypass Pydantic validation.
            raise CandidateViolation(
                CandidateViolationCode.CV_SCHEMA,
                f"RF port {rf.port_id} has an invalid evaluation band",
                context={"port_id": rf.port_id},
            )
        if rf.freq_start_hz >= rf.freq_stop_hz:
            raise CandidateViolation(
                CandidateViolationCode.CV_SCHEMA,
                f"RF port {rf.port_id} freq_start_hz must be < freq_stop_hz",
                context={"port_id": rf.port_id},
            )


def dumps_canonical_board_ir(board: BoardIR) -> bytes:
    """Serialize a validated BoardIR into deterministic sorted-key canonical JSON bytes."""
    validate_board_ir_integrity(board)
    payload = board.model_dump(mode="json")
    # Preserve legacy bytes, including every pre-existing explicit null.
    for comp in payload.get("components", []):
        if comp.get("thermal_model_kind") is None:
            comp.pop("thermal_model_kind", None)
    boundary = payload.get("thermal_boundary")
    if boundary is not None and boundary.get("enclosure") is None:
        boundary.pop("enclosure", None)
    contract = payload.get("contract") or {}
    if contract.get("spice_component_ids") is None:
        contract.pop("spice_component_ids", None)
    for rf in contract.get("rf_ports", []):
        for key in ("eval_freq_start_hz", "eval_freq_stop_hz"):
            if rf.get(key) is None:
                rf.pop(key, None)
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)
    return text.encode("utf-8")


def loads_strict_board_ir(
    raw: bytes | str,
    *,
    max_bytes: int = MAX_BOARD_IR_BYTES,
    require_canonical_bytes: bool = False,
) -> tuple[BoardIR, str]:
    """Decode Strict Canonical JSON BoardIR, rejecting floats, dup keys, unknown fields, and size bombs."""
    raw_bytes = raw.encode("utf-8") if isinstance(raw, str) else raw
    if len(raw_bytes) > max_bytes:
        raise CandidateViolation(
            CandidateViolationCode.CV_COMPLEXITY,
            f"BoardIR byte size {len(raw_bytes)} exceeds hard cap {max_bytes}",
            context={"byte_length": len(raw_bytes), "max_bytes": max_bytes},
        )
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CandidateViolation(
            CandidateViolationCode.CV_SCHEMA,
            f"BoardIR is not valid UTF-8: {exc}",
            context={"hypothesis": HypothesisId.H04.value},
        ) from exc

    try:
        parsed = json.loads(
            text,
            parse_float=_reject_float,
            parse_constant=_reject_constant,
            object_pairs_hook=_reject_duplicate_keys,
        )
    except (CandidateViolation, AssumptionViolation):
        raise
    except json.JSONDecodeError as exc:
        raise CandidateViolation(
            CandidateViolationCode.CV_SCHEMA,
            f"Malformed JSON in BoardIR: {exc}",
            context={"hypothesis": HypothesisId.H04.value},
        ) from exc

    if not isinstance(parsed, dict):
        raise CandidateViolation(
            CandidateViolationCode.CV_SCHEMA,
            "Top-level BoardIR JSON value must be an object",
            context={"hypothesis": HypothesisId.H04.value},
        )

    try:
        board = BoardIR.model_validate(parsed)
    except Exception as exc:
        raise CandidateViolation(
            CandidateViolationCode.CV_SCHEMA,
            f"BoardIR schema validation failed: {exc}",
            context={"hypothesis": HypothesisId.H04.value},
        ) from exc

    validate_board_ir_integrity(board)
    canonical_bytes = dumps_canonical_board_ir(board)
    if require_canonical_bytes and raw_bytes != canonical_bytes:
        raise AssumptionViolation(
            HypothesisId.H04,
            "Input JSON is not in strict sorted-key canonical encoding",
            context={"input_len": len(raw_bytes), "canonical_len": len(canonical_bytes)},
        )
    return board, hashlib.sha256(canonical_bytes).hexdigest()
