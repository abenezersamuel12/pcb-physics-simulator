"""Public B2 boundary, including validation of the H-04 capability at use."""

from __future__ import annotations

from hashlib import sha256

from schemas.board_ir import MAX_BOARD_IR_BYTES, BoardIR, dumps_canonical_board_ir, loads_strict_board_ir
from schemas.canonical_board import CanonicalBoard, SolverGeometryViews
from schemas.errors import AssumptionViolation, CandidateViolation, CandidateViolationCode, HypothesisId
from schemas.tokens import CanonicalMetalBoard, StrictBoardIRToken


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
) -> tuple[BoardIR, StrictBoardIRToken]:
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
    return board, StrictBoardIRToken(canonical_sha256=digest, byte_length=byte_length)


def compile_board(
    board: BoardIR,
    token: StrictBoardIRToken,
    *,
    via_polygon_sides: int = 12,
    render_out_dir: str | None = None,
) -> CanonicalBoard:
    raw = dumps_canonical_board_ir(board)
    digest = sha256(raw).hexdigest()
    # A separately supplied board can have mutated nested lists since decode.
    # byte_length denotes the original wire input, which may contain whitespace.
    if (
        token.canonical_sha256 != digest
        or token.hypothesis != HypothesisId.H04
        or not token.zero_floats_verified
    ):
        raise AssumptionViolation(HypothesisId.H04, "Stale or mismatched BoardIR token")
    return _compile_verified(board, token, via_polygon_sides, render_out_dir)


def _compile_verified(board, token, via_polygon_sides, render_out_dir):
    from .clipper2_bridge import geometry_session
    from .lowerer import lower_board
    from .topology_witness import reconstruct

    digest = token.canonical_sha256
    with geometry_session():
        sources = {}
        fab = lower_board(board, sources=sources)
        # Use the same expanded vertices in the topology witness without changing the signed input.
        physical = board.model_copy(update={"outline": fab.outline})
        topology, dc = reconstruct(physical, fab, via_polygon_sides, sources=sources)
    canonical = CanonicalBoard(
        board_id=board.board_id,
        board_ir_sha256=digest,
        input_token=token,
        metal_token=CanonicalMetalBoard(board_sha256=digest, shorts_delta=dc.witness.shorts_delta),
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
    via_polygon_sides: int = 12,
    render_out_dir: str | None = None,
    require_canonical_bytes: bool = False,
) -> tuple[BoardIR, CanonicalBoard]:
    board, token = decode_board_ir(raw, require_canonical_bytes=require_canonical_bytes)
    return board, _compile_verified(board, token, via_polygon_sides, render_out_dir)
