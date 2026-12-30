"""Strict BoardIR decoding and canonical geometry compilation."""

from __future__ import annotations

from hashlib import sha256

from schemas.board_ir import MAX_BOARD_IR_BYTES, BoardIR, dumps_canonical_board_ir, loads_strict_board_ir
from schemas.canonical_board import CanonicalBoard, SolverGeometryViews
from schemas.errors import AssumptionViolation, CandidateViolation, CandidateViolationCode, HypothesisId


def board_size_violation(byte_length: int) -> CandidateViolation:
    """The wire limit is a schema constraint, independent of caller-supplied complexity caps."""
    return CandidateViolation(
        CandidateViolationCode.CV_SCHEMA,
        f"BoardIR byte size {byte_length} exceeds hard cap {MAX_BOARD_IR_BYTES}",
        context={"byte_length": byte_length, "max_bytes": MAX_BOARD_IR_BYTES},
    )


def decode_board_ir(
    raw: bytes | str,
    *,
    max_bytes: int = MAX_BOARD_IR_BYTES,
    max_primitives: int = 250_000,
    max_vias: int = 20_000,
    require_canonical_bytes: bool = False,
) -> BoardIR:
    board, _ = _decode_with_digest(
        raw,
        max_bytes=max_bytes,
        max_primitives=max_primitives,
        max_vias=max_vias,
        require_canonical_bytes=require_canonical_bytes,
    )
    return board


def _decode_with_digest(
    raw: bytes | str,
    *,
    max_bytes: int,
    max_primitives: int,
    max_vias: int,
    require_canonical_bytes: bool,
) -> tuple[BoardIR, str]:
    """Keep the strict decoder's canonical digest for immediate compilation."""
    byte_length = len(raw.encode() if isinstance(raw, str) else raw)
    if byte_length > MAX_BOARD_IR_BYTES:
        raise board_size_violation(byte_length)
    try:
        board, digest = loads_strict_board_ir(
            raw, max_bytes=max_bytes, require_canonical_bytes=require_canonical_bytes
        )
    except (ValueError, RecursionError) as exc:
        raise CandidateViolation(CandidateViolationCode.CV_SCHEMA, "Invalid BoardIR JSON") from exc
    if len(board.copper) > max_primitives or len(board.drills) > max_vias:
        raise CandidateViolation(
            CandidateViolationCode.CV_COMPLEXITY,
            "BoardIR geometry cap exceeded",
            context={"primitives": len(board.copper), "drills": len(board.drills)},
        )
    return board, digest


def compile_board(
    board: BoardIR,
    *,
    via_polygon_sides: int = 12,
    render_out_dir: str | None = None,
    require_dc_witness: bool = True,
) -> CanonicalBoard:
    """Hash the current board, including any edits to nested lists since decoding."""
    digest = sha256(dumps_canonical_board_ir(board)).hexdigest()
    return _compile_verified(board, digest, via_polygon_sides, render_out_dir, require_dc_witness)


def _compile_verified(
    board: BoardIR,
    digest: str,
    via_polygon_sides: int,
    render_out_dir: str | None,
    require_dc_witness: bool,
) -> CanonicalBoard:
    from .clipper2_bridge import geometry_session
    from .lowerer import lower_board
    from .topology_witness import reconstruct

    with geometry_session():
        sources = {}
        fab = lower_board(board, sources=sources)
        # Use the same expanded vertices in the topology witness without changing the input.
        physical = board.model_copy(update={"outline": fab.outline})
        topology, dc = reconstruct(physical, fab, via_polygon_sides, sources=sources)
    if require_dc_witness and (dc.witness.shorts_delta != 0 or not dc.witness.passed):
        raise AssumptionViolation(HypothesisId.H05, "Canonical geometry failed its topology witness")
    canonical = CanonicalBoard(
        board_id=board.board_id,
        board_ir_sha256=digest,
        stackup=board.stackup,
        exact_fab_view=fab,
        topology=topology,
        solver_views=SolverGeometryViews(dc_view=dc),
    )
    if render_out_dir is not None:
        from .renderer import render_board_views

        paths = render_board_views(board, canonical, render_out_dir)
        canonical = canonical.model_copy(update={"render_artifacts": paths})
    return canonical


def compile_board_bytes(
    raw: bytes | str,
    *,
    max_bytes: int = MAX_BOARD_IR_BYTES,
    max_primitives: int = 250_000,
    max_vias: int = 20_000,
    via_polygon_sides: int = 12,
    render_out_dir: str | None = None,
    require_canonical_bytes: bool = False,
    require_dc_witness: bool = True,
) -> tuple[BoardIR, CanonicalBoard]:
    """Decode and compile in one pass. Disable the DC witness requirement only for diagnostics."""
    board, digest = _decode_with_digest(
        raw,
        max_bytes=max_bytes,
        max_primitives=max_primitives,
        max_vias=max_vias,
        require_canonical_bytes=require_canonical_bytes,
    )
    return board, _compile_verified(board, digest, via_polygon_sides, render_out_dir, require_dc_witness)
