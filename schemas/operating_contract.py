"""Offline B1 Pre-Flight evidence and compilation receipt (ADR-011)."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field

from schemas.board_ir import (
    DcRailContract,
    GalvanicBarrierSpec,
    PdnPortContract,
    RfPortContract,
    SiRouteContract,
    ThermalBoundarySpec,
    ThermalContract,
    VoltageDomainMap,
    VoltageRegime,
)
from schemas.tokens import StrictSchemaModel

Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class BoardSourceRef(StrictSchemaModel):
    archive_relpath: str
    archive_sha256: Sha256
    project_member: str
    pcb_ordinal: int = Field(ge=1)
    scenario_id: str


class EvidenceCitation(StrictSchemaModel):
    source_kind: Literal[
        "schematic_png", "bom_csv", "connectivity_csv", "datasheet_pdf", "fab_stackup", "engineering_analysis"
    ]
    reference: str
    rationale: str


class SupplyEntryEvidence(StrictSchemaModel):
    input_refdes: list[str]
    input_nets: list[str]
    max_source_voltage_mv: int = Field(ge=0)
    evidence: EvidenceCitation


class SlotDisposition(StrictSchemaModel):
    slot_id: str
    kind: Literal["mechanical_mounting", "creepage_slot"]
    rationale: str


class IsolationComponentDisposition(StrictSchemaModel):
    refdes: str
    role: Literal[
        "mains_bridge",
        "isolated_converter",
        "optocoupler",
        "transformer",
        "line_choke",
        "bulk_hv_cap",
        "non_isolating",
    ]
    rationale: str


class IsolationBoundaryReview(StrictSchemaModel):
    slot_dispositions: list[SlotDisposition]
    component_dispositions: list[IsolationComponentDisposition]
    summary_rationale: str


class DielectricOverrideSpec(StrictSchemaModel):
    layer_id: int = Field(ge=1)
    material: str
    er_ppm: int = Field(gt=0)
    tan_delta_ppm: int = Field(ge=0)
    evidence: EvidenceCitation


class ComponentOperatingSpec(StrictSchemaModel):
    refdes: str
    part_id: str | None = None
    dissipation_uw: int = Field(default=0, ge=0)
    r_theta_jc_bot_mk_per_w: int | None = Field(default=None, gt=0)
    r_theta_jb_mk_per_w: int | None = Field(default=None, gt=0)
    r_theta_jc_top_mk_per_w: int | None = Field(default=None, gt=0)
    tj_max_mk: int | None = Field(default=None, gt=273_150, lt=600_000)
    height_nm: int | None = Field(default=None, ge=0)
    power_temp_coeff_ppm_per_k: int = 0
    thermal_pad_group_id: int | None = Field(default=None, ge=1)
    variant_max_voltage_mv: int | None = Field(default=None, gt=0)
    variant_max_current_ua: int | None = Field(default=None, gt=0)
    evidence: EvidenceCitation


class StudyValidationEntry(StrictSchemaModel):
    study: Literal["structural", "safety", "dc", "thermal", "si", "pi", "rf"]
    target: str
    status: Literal["VERIFIED_WITHIN_LIMIT", "MISSING_EVIDENCE_HELD", "NOT_APPLICABLE", "VIOLATED"]
    detail: str


class OperatingContract(StrictSchemaModel):
    schema_version: Literal["operating_contract.v1"] = "operating_contract.v1"
    status: Literal["draft", "sealed"] = "draft"
    source_ref: BoardSourceRef
    imported_board_ir_sha256: Sha256
    catalog_manifest_sha256: Sha256
    voltage_regime: VoltageRegime
    supply_entry_evidence: SupplyEntryEvidence | None = None
    isolation_boundary_review: IsolationBoundaryReview | None = None
    voltage_domains: VoltageDomainMap
    galvanic_barriers: list[GalvanicBarrierSpec] = Field(default_factory=list)
    component_bindings: list[ComponentOperatingSpec] = Field(default_factory=list)
    dc_rails: list[DcRailContract] = Field(default_factory=list)
    si_routes: list[SiRouteContract] = Field(default_factory=list)
    pdn_ports: list[PdnPortContract] = Field(default_factory=list)
    rf_ports: list[RfPortContract] = Field(default_factory=list)
    thermal_contract: ThermalContract | None = None
    thermal_boundary: ThermalBoundarySpec | None = None
    dielectric_overrides: list[DielectricOverrideSpec] = Field(default_factory=list)
    study_validations: list[StudyValidationEntry] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class CompiledContractReceipt(StrictSchemaModel):
    schema_version: Literal["compiled_contract_receipt.v1"] = "compiled_contract_receipt.v1"
    operating_contract_sha256: Sha256
    imported_board_ir_sha256: Sha256
    compiled_board_ir_sha256: Sha256
    catalog_manifest_sha256: Sha256
    preserved_expected_links: int = Field(ge=0)
    study_validations: list[StudyValidationEntry]
