"""Upfront Verified Parts Library schemas (`part_bundle.v1`, ADR-004, H-02)."""

from __future__ import annotations

from pathlib import PurePosixPath
from typing import Annotated, Literal

from pydantic import Field, model_validator

from schemas.tokens import StrictProvenanceTier, StrictSchemaModel, StrictVerdict


class SourceProvenance(StrictSchemaModel):
    """Explicit licensing & origin tag preserved for future commercial clearance."""

    source_kind: Literal["official_oem", "unofficial_community", "open_hardware", "internal_authored"]
    source_name: str = Field(min_length=1)
    source_path: str = Field(min_length=1)
    sha256: str = Field(min_length=64, max_length=64)
    rights_tag: Literal[
        "redistributable",
        "oem_public_unspecified",
        "oem_terms_restricted",
        "community_unverified_license",
    ]
    license_notes: str = ""


class PackagePinSpec(StrictSchemaModel):
    """Explicit physical package pinout entry extracted visually from OEM PDF."""

    pin_number: str = Field(min_length=1)
    pin_name: str = Field(min_length=1)
    role: str = Field(min_length=1)
    unit_index: int = Field(default=1, ge=1)


class SubcktPinBinding(StrictSchemaModel):
    """Verified binding between one SPICE subcircuit/model terminal and physical package pins."""

    subckt_terminal: str = Field(min_length=1)
    role: str = Field(min_length=1)
    package_pin_numbers: list[str] = Field(default_factory=list)
    unit_index: int = Field(default=1, ge=1)
    reference_kind: Literal["package_pin", "spice_ground_ref"] = "package_pin"

    @model_validator(mode="after")
    def validate_ground_reference(self) -> SubcktPinBinding:
        if self.reference_kind == "spice_ground_ref" and self.package_pin_numbers:
            raise ValueError("spice_ground_ref requires empty package_pin_numbers")
        return self


class DatasheetSpec(StrictSchemaModel):
    """Method B2 extracted datasheet specs (NO board-coupled R_theta_JA allowed)."""

    pdf_provenance: SourceProvenance
    package_name: str = Field(min_length=1)
    extraction_method: Literal["method_b2_hybrid_vision", "manual_verified", "structured_text_routed"]
    document_kind: Literal[
        "datasheet",
        "hardware_design_guide",
        "migration_guide",
        "mechanical_drawing",
        "application_note",
        "other",
    ] = "datasheet"
    pages_routed: list[int] = Field(default_factory=list)
    total_pages: int = Field(ge=1)
    pin_count: int | None = Field(default=None, ge=1)
    pinout: list[PackagePinSpec] = Field(default_factory=list)
    engineering_notes: list[str] = Field(default_factory=list)
    dielectric_class: Literal[
        "C0G_NP0",
        "X5R",
        "X7R",
        "X7S",
        "Y5V",
        "polymer",
        "tantalum",
        "electrolytic",
        "film",
        "na",
    ] = "na"
    height_nm: int | None = Field(default=None, ge=0)
    body_length_nm: int | None = Field(default=None, gt=0)
    body_width_nm: int | None = Field(default=None, gt=0)
    r_theta_jc_bot_k_per_w: float | None = Field(default=None, gt=0.0)
    r_theta_jc_top_k_per_w: float | None = Field(default=None, gt=0.0)
    r_theta_jb_k_per_w: float | None = Field(default=None, gt=0.0)
    psi_jt_k_per_w: float | None = Field(default=None, gt=0.0)
    psi_jb_k_per_w: float | None = Field(default=None, gt=0.0)
    tj_max_k: float | None = Field(default=None, gt=273.15, lt=600.0)
    operating_temp_min_k: float | None = Field(default=None, gt=0.0)
    operating_temp_max_k: float | None = Field(default=None, gt=0.0)
    max_current_a: float | None = Field(default=None, gt=0.0)
    max_voltage_v: float | None = Field(default=None, gt=0.0)
    rating_scope: Literal["variant_exact", "family_envelope", "unspecified"] = "unspecified"
    withstand_voltage_v: float | None = Field(default=None, gt=0.0)
    variant_ratings: dict[str, dict[str, float]] = Field(default_factory=dict)
    rds_on_ohm: float | None = Field(default=None, gt=0.0)
    esr_ohm: float | None = Field(default=None, ge=0.0)
    nominal_capacitance_f: float | None = Field(default=None, gt=0.0)
    nominal_inductance_h: float | None = Field(default=None, gt=0.0)
    nominal_resistance_ohm: float | None = Field(default=None, ge=0.0)
    page_citations: dict[str, list[int]] = Field(default_factory=dict)
    verdict: StrictVerdict


class SpiceModelSpec(StrictSchemaModel):
    """Behavioral ngspice 44.2 qualified SPICE model (syntax-only NEVER promoted)."""

    model_provenance: SourceProvenance
    subckt_name: str = Field(min_length=1)
    subckt_terminals: list[str] = Field(default_factory=list)
    pin_bindings: list[SubcktPinBinding] = Field(default_factory=list)
    pin_binding_verified: bool = False
    transitive_closure_files: list[str] = Field(default_factory=list)
    transitive_closure_sha256: dict[str, Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]] = Field(
        default_factory=dict
    )
    security_scan_passed: bool
    security_flags: list[str] = Field(default_factory=list)
    ngspice_version: str = Field(min_length=1)
    behavioral_fixture: str = Field(min_length=1)
    behavioral_measurements: dict[str, float] = Field(default_factory=dict)
    qualification_status: Literal["pass_behavioral", "syntax_only_held", "failed", "quarantined"]
    verdict: StrictVerdict

    @model_validator(mode="after")
    def validate_closure_keys(self) -> SpiceModelSpec:
        declared = set(self.transitive_closure_files)
        for rel in self.transitive_closure_sha256:
            path = PurePosixPath(rel)
            if not path.parts or "\\" in rel or path.is_absolute() or ".." in path.parts or path.as_posix() != rel:
                raise ValueError(f"Invalid relative path in transitive_closure_sha256: {rel!r}")
            if rel not in declared:
                raise ValueError(f"Undeclared file in transitive_closure_sha256: {rel!r}")
        return self


class IbisEndpointSpec(StrictSchemaModel):
    """IBISCHK + Vcc-Vpin + 50-ohm load-line verified IBIS endpoint."""

    ibis_provenance: SourceProvenance
    ibis_version: str = Field(min_length=1)
    component_name: str = Field(min_length=1)
    model_name: str = Field(min_length=1)
    pin_name: str = Field(min_length=1)
    direction: Literal["input", "output", "io", "series", "terminator"]
    corner: Literal["typ", "min", "max"] = "typ"
    vcc_v: float = Field(gt=0.0)
    ibischk_executed: bool
    ibischk_version: str = ""
    ibischk_errors: int = Field(ge=0)
    ibischk_warnings: int = Field(ge=0)
    power_clamp_vcc_minus_vpin_verified: bool
    load_line_r_on_ohm: float | None = Field(default=None, gt=0.0)
    pullup_r_on_ohm: float | None = Field(default=None, gt=0.0)
    pulldown_r_on_ohm: float | None = Field(default=None, gt=0.0)
    r_pkg_ohm: float | None = Field(default=None, ge=0.0)
    l_pkg_h: float | None = Field(default=None, ge=0.0)
    c_pkg_f: float | None = Field(default=None, ge=0.0)
    t_rise_s: float | None = Field(default=None, gt=0.0)
    t_fall_s: float | None = Field(default=None, gt=0.0)
    c_comp_f: float | None = Field(default=None, gt=0.0)
    vi_vt_consistency_passed: bool
    verdict: StrictVerdict


class TouchstoneSpec(StrictSchemaModel):
    """scikit-rf frequency-domain Touchstone model (vector_fit.py permanently retired)."""

    touchstone_provenance: SourceProvenance
    port_count: int = Field(ge=1)
    port_z0_ohm: list[float] = Field(min_length=1)
    freq_count: int = Field(ge=1)
    freq_min_hz: float = Field(ge=0.0)
    freq_max_hz: float = Field(gt=0.0)
    measurement_topology: Literal[
        "one_port",
        "two_port_series_thru",
        "two_port_shunt_thru",
        "multi_port_coupled",
        "unspecified",
    ] = "unspecified"
    dc_bias_v: float | None = None
    temp_c: float | None = None
    dielectric_class: Literal[
        "C0G_NP0",
        "X5R",
        "X7R",
        "X7S",
        "Y5V",
        "polymer",
        "tantalum",
        "electrolytic",
        "film",
        "na",
    ] = "na"
    utf8_comment_hygiene_ok: bool
    kurokawa_max_sv: float = Field(ge=0.0)
    kurokawa_passive: bool
    reciprocity_max_err: float = Field(ge=0.0)
    bilinear_s_to_y_max_err: float | None = Field(default=None, ge=0.0)
    verdict: StrictVerdict


class PartBundle(StrictSchemaModel):
    """Unified verified part record stored in pcb-data/parts_library/ (`part_bundle.v1`)."""

    schema_version: Literal["part_bundle.v1"] = "part_bundle.v1"
    part_id: str = Field(min_length=1)
    mpn: str = Field(min_length=1)
    manufacturer: str = Field(min_length=1)
    category: str = Field(min_length=1)
    package_name: str = Field(min_length=1)
    provenance_tier: StrictProvenanceTier
    datasheets: list[DatasheetSpec] = Field(default_factory=list)
    spice_models: list[SpiceModelSpec] = Field(default_factory=list)
    ibis_endpoints: list[IbisEndpointSpec] = Field(default_factory=list)
    touchstones: list[TouchstoneSpec] = Field(default_factory=list)
    package_pin_map: list[PackagePinSpec] = Field(default_factory=list)
    logical_pin_groups: dict[str, list[str]] = Field(default_factory=dict)
    engineering_notes: list[str] = Field(default_factory=list)
    aliases: list[str] = Field(default_factory=list)
    overall_verdict: StrictVerdict
    notes: list[str] = Field(default_factory=list)


class PartCatalogEntry(StrictSchemaModel):
    """Lightweight index entry for fast `parts-query` search over pcb-data/."""

    part_id: str = Field(min_length=1)
    mpn: str = Field(min_length=1)
    manufacturer: str = Field(min_length=1)
    category: str = Field(min_length=1)
    package_name: str = Field(min_length=1)
    provenance_tier: StrictProvenanceTier
    overall_verdict: StrictVerdict
    has_datasheet: bool
    has_behavioral_spice: bool
    has_verified_ibis: bool
    has_verified_touchstone: bool
    bundle_relpath: str = Field(min_length=1)
    bundle_sha256: str = Field(min_length=64, max_length=64)


class PartCatalogManifest(StrictSchemaModel):
    """Top-level manifest for the upfront verified parts catalog."""

    schema_version: Literal["part_catalog.v1"] = "part_catalog.v1"
    total_parts: int = Field(ge=0)
    verified_parts: int = Field(ge=0)
    failed_parts: int = Field(ge=0)
    inconclusive_parts: int = Field(ge=0)
    entries: list[PartCatalogEntry] = Field(default_factory=list)
