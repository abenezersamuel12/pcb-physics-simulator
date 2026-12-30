"""Buildability, Connectivity, DFM & 2.5D IEC Safety schemas (`build_facts.v1`, B3)."""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from schemas.board_ir import NcPinSpec
from schemas.canonical_board import NetShortPair
from schemas.errors import SkipReason
from schemas.tokens import (
    StrictCandidateViolationCode,
    StrictSchemaModel,
    StrictSkipReason,
    StrictVerdict,
    VerifiedBuildFacts,
)


class ViolationRecord(StrictSchemaModel):
    """Single actionable geometric, connectivity, DFM, or safety violation."""

    code: StrictCandidateViolationCode
    rule_id: str = Field(min_length=1)
    severity: Literal["fatal", "moderate", "advisory"]
    message: str = Field(min_length=1)
    measured_nm: int | None = None
    required_nm: int | None = None
    layer_id: int | None = None
    net_ids: list[int] = Field(default_factory=list)
    component_ids: list[int] = Field(default_factory=list)
    drill_ids: list[int] = Field(default_factory=list)
    location_x_nm: int | None = None
    location_y_nm: int | None = None


class RailConnectivityStatus(StrictSchemaModel):
    """Fixed terminal-group reachability verdict for one DC rail (kills EX-10601)."""

    rail_id: str = Field(min_length=1)
    supply_net_id: int = Field(ge=1)
    return_net_id: int = Field(ge=1)
    source_to_load_connected: bool
    return_connected: bool
    sense_terminals_connected: bool
    disconnected_terminal_group_ids: list[int] = Field(default_factory=list)
    supply_component_ids: list[int] = Field(default_factory=list)
    return_component_ids: list[int] = Field(default_factory=list)
    verdict: StrictVerdict


class ConnectivityFact(StrictSchemaModel):
    """Pin-level netlist, S_2/S_k symmetry, short/open, and terminal reachability audit."""

    total_expected_links: int = Field(ge=0)
    connected_links: int = Field(ge=0)
    open_nets: list[int] = Field(default_factory=list)
    shorted_net_pairs: list[NetShortPair] = Field(default_factory=list)
    symmetry_matches_applied: int = Field(default=0, ge=0)
    wired_nc_pins: list[NcPinSpec] = Field(default_factory=list)
    rail_statuses: list[RailConnectivityStatus] = Field(default_factory=list)
    violations: list[ViolationRecord] = Field(default_factory=list)
    verdict: StrictVerdict


class InsulationMeasurement(StrictSchemaModel):
    """Single 2.5D clearance / geodesic creepage / DTI / floating-metal measurement."""

    barrier_id: int = Field(ge=1)
    domain_a_id: int = Field(ge=1)
    domain_b_id: int = Field(ge=1)
    measured_air_clearance_nm: int = Field(ge=0)
    required_clearance_nm: int = Field(gt=0)
    measured_creepage_25d_nm: int = Field(ge=0)
    required_creepage_nm: int = Field(gt=0)
    measured_dti_nm: int | None = Field(default=None, ge=0)
    required_dti_nm: int = Field(gt=0)
    clearance_margin_nm: int | None = None
    creepage_margin_nm: int | None = None
    dti_margin_nm: int | None = None
    floating_metal_bridged: bool = False
    slot_grooves_effective: list[int] = Field(default_factory=list)
    slot_grooves_rejected_narrow: list[int] = Field(default_factory=list)
    passed: bool


class InsulationFact(StrictSchemaModel):
    """Explicit VoltageDomainMap + 2.5D IEC clearance/creepage/DTI audit (H-08)."""

    voltage_regime: Literal["BARRIER_RATED", "SELV_NO_BARRIER", "UNSPECIFIED"] = "UNSPECIFIED"
    skip_reason: StrictSkipReason = SkipReason.NONE
    min_margin_nm: int | None = None
    measurements: list[InsulationMeasurement] = Field(default_factory=list)
    violations: list[ViolationRecord] = Field(default_factory=list)
    verdict: StrictVerdict


class DfmFact(StrictSchemaModel):
    """STRtree-indexed fabrication & mechanical DFM audit."""

    deck_id: str = Field(min_length=1)
    min_observed_clearance_nm: int | None = Field(default=None, ge=0)
    min_observed_edge_clearance_nm: int | None = Field(default=None, ge=0)
    min_observed_annular_ring_nm: int | None = Field(default=None, ge=0)
    floating_copper_island_count: int = Field(default=0, ge=0)
    tht_cross_side_collisions: int = Field(default=0, ge=0)
    violations: list[ViolationRecord] = Field(default_factory=list)
    verdict: StrictVerdict


class RfKeepoutFact(StrictSchemaModel):
    """Sourced RF/crystal keepout volume check with ceramic patch polarity (W-16/W-18)."""

    checked_keepouts: int = Field(ge=0)
    violations: list[ViolationRecord] = Field(default_factory=list)
    verdict: StrictVerdict


class BuildFacts(StrictSchemaModel):
    """Complete B3 output (`build_facts.v1`) passed to B6."""

    schema_version: Literal["build_facts.v1"] = "build_facts.v1"
    board_id: str = Field(min_length=1)
    board_ir_sha256: str = Field(min_length=64, max_length=64)
    build_token: VerifiedBuildFacts | None = None
    connectivity: ConnectivityFact
    insulation: InsulationFact
    dfm: DfmFact
    rf_keepouts: RfKeepoutFact
    all_violations: list[ViolationRecord] = Field(default_factory=list)
    overall_verdict: StrictVerdict
