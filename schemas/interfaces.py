"""Passive protocols mirroring public subsystem entrypoints and their invocation config."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Literal, Protocol

from pydantic import Field

from schemas import board_ir as ir
from schemas.board_ir import (
    MAX_BOARD_IR_BYTES,
    BoardIR,
    SchematicAndTerminalContract,
    StackupSpec,
    VoltageDomainMap,
    VoltageRegime,
)
from schemas.build_facts import BuildFacts
from schemas.canonical_board import CanonicalBoard
from schemas.coupled_state import CoupledIterationState, PhysicsMetrics
from schemas.errors import FidelityMode
from schemas.facts_bundle import FactsBundle, RuntimeTelemetry
from schemas.field_model import FieldModel
from schemas.part_bundle import PartBundle, PartCatalogEntry, PartCatalogManifest
from schemas.tokens import StrictFidelityMode, StrictSchemaModel


class SimulationRequestConfig(StrictSchemaModel):
    """Frozen configuration passed to B6 supervisor and worker pipes."""

    fidelity_mode: StrictFidelityMode = FidelityMode.TWO_D_ONLY
    domain_fidelity: dict[Literal["dc", "thermal", "pi", "si", "rf"], StrictFidelityMode] = Field(
        default_factory=dict
    )
    via_polygon_sides: int = Field(default=12, ge=8, le=16)
    barrel_only: bool = True
    adaptive_max_passes: int = Field(default=4, ge=1, le=8)
    convergence_tol: float = Field(default=1e-3, gt=0.0)
    max_electrothermal_iters: int = Field(default=12, ge=1, le=40)
    electrothermal_tol_k: float = Field(default=1e-3, gt=0.0)
    damping_alpha: float = Field(default=0.6, gt=0.0, le=1.0)
    parts_catalog_dir: str | None = None
    require_canonical_bytes: bool = False
    render_out_dir: str | None = None
    timeout_s: float = Field(default=120.0, gt=0.0)
    fault_injection: Literal["none", "hang_dc_2d", "unavailable_dc_2d"] = "none"


class GeometryCompilerProtocol(Protocol):
    def decode_board_ir(
        self,
        raw: bytes | str,
        *,
        max_bytes: int = MAX_BOARD_IR_BYTES,
        max_primitives: int = 250_000,
        max_vias: int = 20_000,
        require_canonical_bytes: bool = False,
    ) -> BoardIR: ...

    def compile_board(
        self,
        board: BoardIR,
        *,
        via_polygon_sides: int = 12,
        render_out_dir: str | None = None,
        require_dc_witness: bool = True,
    ) -> CanonicalBoard: ...

    def compile_board_bytes(
        self,
        raw: bytes | str,
        *,
        max_bytes: int = MAX_BOARD_IR_BYTES,
        max_primitives: int = 250_000,
        max_vias: int = 20_000,
        via_polygon_sides: int = 12,
        render_out_dir: str | None = None,
        require_canonical_bytes: bool = False,
        require_dc_witness: bool = True,
    ) -> tuple[BoardIR, CanonicalBoard]: ...


class BuildabilityCheckerProtocol(Protocol):
    def check_buildability(self, board: BoardIR, canonical: CanonicalBoard) -> BuildFacts: ...


class FieldExtractorProtocol(Protocol):
    def extract_fields(
        self,
        board: BoardIR,
        canonical: CanonicalBoard,
        build_facts: BuildFacts,
        *,
        fidelity_mode: FidelityMode = FidelityMode.TWO_D_ONLY,
        domain_fidelity: dict[str, FidelityMode] | None = None,
        coupled_state: CoupledIterationState | None = None,
        adaptive_max_passes: int = 4,
        convergence_tol: float = 1e-3,
        barrel_only: bool = True,
        via_polygon_sides: int = 12,
    ) -> FieldModel: ...


class OperatingSimProtocol(Protocol):
    def simulate_operating_point(
        self,
        board: BoardIR,
        canonical: CanonicalBoard,
        field_model: FieldModel,
        *,
        parts: dict[str, PartBundle] | None = None,
        prior_state: CoupledIterationState | None = None,
        max_iterations: int = 12,
        damping_alpha: float = 0.6,
        tol_k: float = 1e-3,
    ) -> PhysicsMetrics: ...


class ImporterProtocol(Protocol):
    def import_easyeda_to_board_ir(
        self,
        path: str | Path,
        *,
        voltage_domains: VoltageDomainMap | None = None,
        explicit_voltage_mv: Mapping[str, int] | None = None,
        voltage_regime: VoltageRegime = "UNSPECIFIED",
        selv_max_voltage_mv: int = 5_000,
        galvanic_barriers: list[ir.GalvanicBarrierSpec] | None = None,
        contract: SchematicAndTerminalContract | None = None,
        board_id: str | None = None,
        fab_process_calibration: ir.FabProcessCalibration | None = None,
        thermal_boundary: ir.ThermalBoundarySpec | None = None,
        library_zip: str | Path | None = None,
    ) -> BoardIR: ...

    def import_kicad_pcb_to_board_ir(
        self,
        path: str | Path,
        *,
        voltage_domains: VoltageDomainMap | None = None,
        explicit_voltage_mv: Mapping[str, int] | None = None,
        voltage_regime: VoltageRegime = "UNSPECIFIED",
        selv_max_voltage_mv: int = 5_000,
        galvanic_barriers: list[ir.GalvanicBarrierSpec] | None = None,
        contract: SchematicAndTerminalContract | None = None,
        board_id: str | None = None,
        fab_process_calibration: ir.FabProcessCalibration | None = None,
        thermal_boundary: ir.ThermalBoundarySpec | None = None,
    ) -> BoardIR: ...

    def import_gerber_dir_to_board_ir(
        self,
        gerber_dir: str | Path,
        *,
        stackup: StackupSpec | None = None,
        voltage_domains: VoltageDomainMap | None = None,
        explicit_voltage_mv: Mapping[str, int] | None = None,
        voltage_regime: VoltageRegime = "UNSPECIFIED",
        selv_max_voltage_mv: int = 5_000,
        galvanic_barriers: list[ir.GalvanicBarrierSpec] | None = None,
        board_id: str | None = None,
        fab_process_calibration: ir.FabProcessCalibration | None = None,
        thermal_boundary: ir.ThermalBoundarySpec | None = None,
    ) -> BoardIR: ...


class PartsCatalogProtocol(Protocol):
    def build_verified_parts_library(
        self,
        pcb_data_dir: str | Path,
        *,
        out_dir: str | Path | None = None,
        parts_metadata: dict | None = None,
    ) -> PartCatalogManifest: ...

    def query_parts(
        self,
        catalog_path: str | Path,
        *,
        mpn: str | None = None,
        category: str | None = None,
        verdict: str | None = None,
        provenance: str | None = None,
        has_spice: bool | None = None,
        has_ibis: bool | None = None,
        has_touchstone: bool | None = None,
        has_datasheet: bool | None = None,
        search: str | None = None,
    ) -> list[PartCatalogEntry]: ...


class SupervisorProtocol(Protocol):
    def simulate_board_bytes(
        self,
        raw_board_ir: bytes,
        *,
        config: SimulationRequestConfig | None = None,
        execution_mode: Literal["inprocess", "subprocess", "docker"] = "subprocess",
        docker_image: str = "blank-slate-pcb-sim:m1",
        docker_host: str | None = None,
        pipeline_fn: Callable | None = None,
    ) -> tuple[FactsBundle, RuntimeTelemetry]: ...

    def close_shared_pools(self) -> None: ...
