"""Offline B1 Pre-Flight evidence and compilation receipt (ADR-011)."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, SerializerFunctionWrapHandler, field_validator, model_serializer, model_validator

from schemas.board_ir import (
    DcRailContract,
    GalvanicBarrierSpec,
    PdnPortContract,
    RfPortContract,
    SiRouteContract,
    TerminalGroupSpec,
    ThermalBoundarySpec,
    ThermalContract,
    VoltageDomainMap,
    VoltageRegime,
)
from schemas.tokens import StrictSchemaModel

Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class BoardSourceRef(StrictSchemaModel):
    archive_relpath: str = Field(min_length=1)
    archive_sha256: Sha256
    project_member: str = Field(min_length=1)
    pcb_ordinal: int = Field(ge=1)
    scenario_id: str = Field(min_length=1)


class EvidenceCitation(StrictSchemaModel):
    source_kind: Literal[
        "schematic_png", "bom_csv", "connectivity_csv", "datasheet_pdf", "fab_stackup", "engineering_analysis"
    ]
    reference: str = Field(min_length=1)
    rationale: str = Field(min_length=1)


class SupplyEntryEvidence(StrictSchemaModel):
    input_refdes: list[Annotated[str, Field(min_length=1)]] = Field(min_length=1)
    input_nets: list[Annotated[str, Field(min_length=1)]] = Field(min_length=1)
    max_source_voltage_mv: int = Field(ge=0)
    evidence: EvidenceCitation


class SlotDisposition(StrictSchemaModel):
    slot_id: int = Field(ge=1)
    kind: Literal["mechanical_mounting", "creepage_slot"]
    rationale: str = Field(min_length=1)


class IsolationComponentDisposition(StrictSchemaModel):
    refdes: str = Field(min_length=1)
    role: Literal[
        "mains_bridge",
        "isolated_converter",
        "optocoupler",
        "transformer",
        "line_choke",
        "bulk_hv_cap",
        "non_isolating",
    ]
    rationale: str = Field(min_length=1)


class IsolationBoundaryReview(StrictSchemaModel):
    slot_dispositions: list[SlotDisposition]
    component_dispositions: list[IsolationComponentDisposition]
    summary_rationale: str = Field(min_length=1)


class DielectricOverrideSpec(StrictSchemaModel):
    layer_id: int = Field(ge=1)
    material: str = Field(min_length=1)
    er_ppm: int = Field(gt=0)
    tan_delta_ppm: int = Field(ge=0)
    evidence: EvidenceCitation


class ComponentOperatingSpec(StrictSchemaModel):
    refdes: str = Field(min_length=1)
    part_id: str | None = Field(default=None, min_length=1)
    dissipation_uw: int = Field(default=0, ge=0)
    r_theta_jc_bot_mk_per_w: int | None = Field(default=None, gt=0)
    r_theta_jb_mk_per_w: int | None = Field(default=None, gt=0)
    r_theta_jc_top_mk_per_w: int | None = Field(default=None, gt=0)
    tj_max_mk: int | None = Field(default=None, gt=273_150, lt=600_000)
    height_nm: int | None = Field(default=None, ge=0)
    power_temp_coeff_ppm_per_k: int = 0
    thermal_pad_group_id: int | None = Field(default=None, ge=1)
    thermal_model_kind: Literal["junction_2r", "pad_surface_only"] | None = None
    variant_max_voltage_mv: int | None = Field(default=None, gt=0)
    variant_max_current_ua: int | None = Field(default=None, gt=0)
    evidence: EvidenceCitation


class StudyValidationEntry(StrictSchemaModel):
    study: Literal["structural", "safety", "dc", "thermal", "si", "pi", "rf"]
    target: str = Field(min_length=1)
    status: Literal["VERIFIED_WITHIN_LIMIT", "MISSING_EVIDENCE_HELD", "NOT_APPLICABLE", "VIOLATED"]
    detail: str = Field(min_length=1)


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
    spice_component_refdes: list[str] | None = None
    terminals: list[TerminalGroupSpec] = Field(default_factory=list)
    dc_rails: list[DcRailContract] = Field(default_factory=list)
    si_routes: list[SiRouteContract] = Field(default_factory=list)
    pdn_ports: list[PdnPortContract] = Field(default_factory=list)
    rf_ports: list[RfPortContract] = Field(default_factory=list)
    thermal_contract: ThermalContract | None = None
    thermal_boundary: ThermalBoundarySpec | None = None
    dielectric_overrides: list[DielectricOverrideSpec] = Field(default_factory=list)
    study_validations: list[StudyValidationEntry] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)

    @field_validator("spice_component_refdes")
    @classmethod
    def validate_spice_refdes(cls, refs: list[str] | None) -> list[str] | None:
        if refs is not None:
            if any(not ref.strip() for ref in refs):
                raise ValueError("SPICE reference designators must be non-empty")
            if len(set(refs)) != len(refs):
                raise ValueError("Duplicate SPICE reference designator")
        return refs

    @model_serializer(mode="wrap", when_used="json")
    def _serialize_contract(self, handler: SerializerFunctionWrapHandler):
        # B1 hashes this JSON projection for CompiledContractReceipt.
        payload = handler(self)
        if payload.get("spice_component_refdes") is None:
            payload.pop("spice_component_refdes", None)
        for binding in payload.get("component_bindings", []):
            if binding.get("thermal_model_kind") is None:
                binding.pop("thermal_model_kind", None)
        return payload

    @model_validator(mode="after")
    def validate_voltage_consistency(self) -> OperatingContract:
        if self.voltage_domains.voltage_regime != self.voltage_regime:
            raise ValueError("voltage_regime must match voltage_domains.voltage_regime")
        barriers = self.galvanic_barriers
        domain_barriers = self.voltage_domains.galvanic_barriers
        if self.voltage_regime == "SELV_NO_BARRIER" and (barriers or domain_barriers):
            raise ValueError("SELV_NO_BARRIER requires empty galvanic_barriers in both locations")
        if barriers and domain_barriers and barriers != domain_barriers:
            raise ValueError(
                "galvanic_barriers must match voltage_domains.galvanic_barriers when both are set"
            )
        return self


class CompiledContractReceipt(StrictSchemaModel):
    schema_version: Literal["compiled_contract_receipt.v1"] = "compiled_contract_receipt.v1"
    operating_contract_sha256: Sha256
    imported_board_ir_sha256: Sha256
    compiled_board_ir_sha256: Sha256
    catalog_manifest_sha256: Sha256
    preserved_expected_links: int = Field(ge=0)
    study_validations: list[StudyValidationEntry]
