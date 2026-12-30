"""Three-view CanonicalBoard & 1 nm CW-Complex topology schemas (`canonical_board.v1`, H-05)."""

from __future__ import annotations

from typing import Literal

from pydantic import Field

from schemas.board_ir import ArcSegmentNm, BoardOutline, PointNm, StackupSpec
from schemas.tokens import CanonicalMetalBoard, StrictBoardIRToken, StrictSchemaModel


class IntPolygonNm(StrictSchemaModel):
    """Exact integer-nanometre polygon with optional interior holes."""

    exterior: list[PointNm] = Field(min_length=3)
    holes: list[list[PointNm]] = Field(default_factory=list)


class LayerNetCopperRegion(StrictSchemaModel):
    """Clipper2 exact integer-nm copper region on one (layer_id, net_id)."""

    region_id: int = Field(ge=1)
    layer_id: int = Field(ge=1)
    net_id: int = Field(ge=0)
    polygons: list[IntPolygonNm] = Field(default_factory=list)
    total_area_nm2: int = Field(ge=0)


class PreDrillPthShortWitness(StrictSchemaModel):
    """Solid-disc closed-set (distance == 0) cross-net PTH short detected BEFORE drill cut."""

    drill_id: int = Field(ge=1)
    drill_net_id: int = Field(ge=0)
    layer_id: int = Field(ge=1)
    contacted_net_id: int = Field(ge=0)
    drill_outer_radius_nm: int = Field(gt=0)
    min_distance_nm: int = Field(ge=0)


class ExactFabView(StrictSchemaModel):
    """Unmodified exact fab geometry view — sole geometric input to B3 (zero simplification)."""

    outline: BoardOutline
    pre_drill_copper: list[LayerNetCopperRegion] = Field(default_factory=list)
    post_drill_copper: list[LayerNetCopperRegion] = Field(default_factory=list)
    pre_drill_pth_shorts: list[PreDrillPthShortWitness] = Field(default_factory=list)
    preserved_arcs: list[ArcSegmentNm] = Field(default_factory=list)
    max_arc_chord_margin_nm: int = Field(default=0, ge=0)


class ResolvedTerminalPad(StrictSchemaModel):
    """Dynamically resolved pad coordinate for a logical terminal group."""

    terminal_group_id: int = Field(ge=1)
    component_id: int = Field(ge=1)
    logical_pin_group_id: int = Field(ge=1)
    pad_id: int = Field(ge=1)
    net_id: int = Field(ge=0)
    layer_ids: list[int] = Field(min_length=1)
    center: PointNm
    polygon: IntPolygonNm
    topology_component_id: int | None = None


class ConductorComponent(StrictSchemaModel):
    """Single 3D physically connected copper island in PhysicalTopologyGraph."""

    topology_component_id: int = Field(ge=1)
    net_ids_present: list[int] = Field(default_factory=list)
    layer_ids_present: list[int] = Field(default_factory=list)
    pad_ids: list[int] = Field(default_factory=list)
    drill_ids: list[int] = Field(default_factory=list)
    terminal_group_ids: list[int] = Field(default_factory=list)
    total_area_nm2: int = Field(ge=0)


class NetShortPair(StrictSchemaModel):
    """Ordered pair of distinct nets found in electrical contact."""

    net_a_id: int = Field(ge=0)
    net_b_id: int = Field(ge=0)
    layer_id: int | None = Field(default=None, ge=1)


class CwComplexH1Witness(StrictSchemaModel):
    """Independent 1 nm 2.5D CW-complex + H_1 Betti topology witness (H-05)."""

    grid_resolution_nm: int = Field(default=1, ge=1, le=1)
    num_vertices: int = Field(ge=0)
    num_edges: int = Field(ge=0)
    num_faces: int = Field(ge=0)
    betti_0_components: int = Field(ge=0)
    betti_1_loops: int = Field(ge=0)
    euler_characteristic: int
    cross_net_short_pairs: list[NetShortPair] = Field(default_factory=list)
    independent_graph_matches: bool


class ComponentAttachmentFlag(StrictSchemaModel):
    """Per-component physical attachment flag (cut decaps/parts -> attached=False)."""

    component_id: int = Field(ge=1)
    attached: bool
    attached_pad_count: int = Field(ge=0)
    total_pad_count: int = Field(ge=0)


class PhysicalTopologyGraph(StrictSchemaModel):
    """Independently reconstructed 3D conductor connectivity graph (passed B2 -> B3/B4/B5)."""

    components: list[ConductorComponent] = Field(default_factory=list)
    resolved_terminals: list[ResolvedTerminalPad] = Field(default_factory=list)
    component_attachments: list[ComponentAttachmentFlag] = Field(default_factory=list)
    cross_net_shorts: list[NetShortPair] = Field(default_factory=list)
    cw_h1_witness: CwComplexH1Witness


class GeometryApproximationWitness(StrictSchemaModel):
    """Signed delta witness guarding every SolverGeometryView against silent erosion (BP-6A)."""

    view_name: str = Field(min_length=1)
    shorts_delta: int
    opens_delta: int
    max_area_delta_pct: float = Field(ge=0.0)
    max_width_delta_nm: int = Field(ge=0)
    max_inter_conductor_gap_delta_nm: int = Field(ge=0)
    passed: bool


class SolverViaBarrel(StrictSchemaModel):
    """8-to-16 sided hollow plated barrel primitive for SIwave DC / 3D extraction (H-09)."""

    drill_id: int = Field(ge=1)
    net_id: int = Field(ge=0)
    center: PointNm
    drill_diameter_nm: int = Field(gt=0)
    pad_diameter_nm: int = Field(ge=0)
    plating_thickness_nm: int = Field(gt=0)
    start_layer_id: int = Field(ge=1)
    end_layer_id: int = Field(ge=1)
    polygon_sides: int = Field(ge=8, le=16)
    barrel_ring_polygon: IntPolygonNm
    outer_disc_polygon: IntPolygonNm


class DcSolverView(StrictSchemaModel):
    """Solver-ready integer-nm copper sheets + hollow via barrels for B4[dc-2d]."""

    copper_sheets: list[LayerNetCopperRegion] = Field(default_factory=list)
    via_barrels: list[SolverViaBarrel] = Field(default_factory=list)
    via_polygon_sides: int = Field(ge=8, le=16)
    witness: GeometryApproximationWitness


class SolverGeometryViews(StrictSchemaModel):
    """Bounded, witnessed solver geometry projections (separated from ExactFabView)."""

    dc_view: DcSolverView
    thermal_view_ready: bool = False
    rf_roi_view_ready: bool = False


class CanonicalBoard(StrictSchemaModel):
    """Complete B2 output (`canonical_board.v1`) consumed by B3 and B4."""

    schema_version: Literal["canonical_board.v1"] = "canonical_board.v1"
    board_id: str = Field(min_length=1)
    board_ir_sha256: str = Field(min_length=64, max_length=64)
    input_token: StrictBoardIRToken | None = None
    metal_token: CanonicalMetalBoard | None = None
    stackup: StackupSpec
    exact_fab_view: ExactFabView
    topology: PhysicalTopologyGraph
    solver_views: SolverGeometryViews
    render_artifacts: list[str] = Field(default_factory=list)
