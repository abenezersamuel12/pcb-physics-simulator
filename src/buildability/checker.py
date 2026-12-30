"""Public B3 entrypoint. All findings propagate without rule filtering."""

from hashlib import sha256

from schemas.board_ir import BoardIR, dumps_canonical_board_ir
from schemas.build_facts import BuildFacts
from schemas.canonical_board import CanonicalBoard
from schemas.errors import AssumptionViolation, HypothesisId, SkipReason, Verdict
from schemas.tokens import VerifiedBuildFacts

from .connectivity import check_connectivity
from .dfm_checker import check_dfm
from .insulation_25d import check_insulation
from .rf_keepouts import check_rf_keepouts


def check_buildability(board: BoardIR, canonical: CanonicalBoard) -> BuildFacts:
    if board.board_id != canonical.board_id:
        raise AssumptionViolation(HypothesisId.H05, "Canonical board identity mismatch")
    if canonical.board_ir_sha256 != sha256(dumps_canonical_board_ir(board)).hexdigest():
        raise AssumptionViolation(HypothesisId.H05, "Stale canonical BoardIR digest")
    connectivity = check_connectivity(board, canonical)
    insulation = check_insulation(board, canonical)
    dfm = check_dfm(board, canonical)
    rf = check_rf_keepouts(board, canonical)
    violations = connectivity.violations + insulation.violations + dfm.violations + rf.violations
    required = [connectivity, dfm, rf]
    if not (
        insulation.verdict == Verdict.SKIPPED
        and insulation.skip_reason == SkipReason.NOT_APPLICABLE_SELV
        and insulation.voltage_regime == "SELV_NO_BARRIER"
    ):
        required.append(insulation)
    overall = Verdict.VERIFIED
    if any(v.severity == "fatal" for v in violations) or any(f.verdict == Verdict.FAILED for f in required):
        overall = Verdict.FAILED
    elif any(f.verdict != Verdict.VERIFIED for f in required):
        overall = Verdict.INCONCLUSIVE
    return BuildFacts(
        board_id=board.board_id,
        board_ir_sha256=canonical.board_ir_sha256,
        build_token=VerifiedBuildFacts(),
        connectivity=connectivity,
        insulation=insulation,
        dfm=dfm,
        rf_keepouts=rf,
        all_violations=violations,
        overall_verdict=overall,
    )
