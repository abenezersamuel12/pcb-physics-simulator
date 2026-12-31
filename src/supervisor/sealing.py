"""Shared B6 accounting and sealing for pipeline and pre-transport failures."""

import json

from schemas.errors import AssumptionViolation, CandidateViolation, HypothesisId, SkipReason, Verdict
from schemas.facts_bundle import AccountingLedger, ErrorBarGatingHook, FactsBundle, seal_facts_bundle
from supervisor.multiphysics import collect_metrics


def seal_bundle(
    receipt,
    board,
    states,
    *,
    decoded_board_id="undecoded",
    build=None,
    fields=None,
    physics=None,
    error=None,
    events=(),
):
    skips = {key: value for key, value in states.items() if isinstance(value, SkipReason)}
    excluded = [
        key
        for key, reason in skips.items()
        if key == "build:insulation" and reason == SkipReason.NOT_APPLICABLE_SELV
    ]
    ledger = AccountingLedger(
        expected_ids=list(states),
        skip_reasons=skips,
        contract_excluded_ids=excluded,
        held_ids=[
            k for k, v in states.items() if v == Verdict.INCONCLUSIVE or (k in skips and k not in excluded)
        ],
        verified_ids=[key for key, value in states.items() if value == Verdict.VERIFIED],
        failed_ids=[key for key, value in states.items() if value == Verdict.FAILED],
    )
    verdicts = [x.overall_verdict for x in (build, fields, physics) if x is not None]
    if physics:
        verdicts.extend(r.verdict for r in physics.device_thermals)
        verdicts.extend(r.verdict for r in physics.pdn_impedances)
        for results in (physics.operating_points, physics.metrics):
            verdicts.extend(
                r.verdict for r in results
                if not (
                    r.verdict == Verdict.SKIPPED
                    and r.skip_reason == SkipReason.NOT_APPLICABLE_UNSTIMULATED
                )
            )
    if error or events or ledger.failed_ids or Verdict.FAILED in verdicts:
        verdict = Verdict.FAILED
    elif ledger.held_ids or any(v != Verdict.VERIFIED for v in verdicts):
        verdict = Verdict.INCONCLUSIVE
    else:
        verdict = Verdict.VERIFIED
    candidates = [v.model_dump(mode="json") for v in build.all_violations] if build else []
    if isinstance(error, CandidateViolation):
        candidates.append(error.to_dict())
    if physics:
        candidates.extend(physics.candidate_violations)
        candidates = list({json.dumps(v, sort_keys=True): v for v in candidates}.values())
    metrics = collect_metrics(fields, states, physics, board)
    verified_metrics = [m for m in metrics if m.verdict == Verdict.VERIFIED]
    for m in verified_metrics:
        if m.error_bounds is None:
            raise AssumptionViolation(HypothesisId.H03, f"Verified metric {m.key} missing error_bounds")
    gating = ErrorBarGatingHook(
        all_metrics_carry_e_total=all(m.error_bounds is not None for m in verified_metrics)
    )
    bundle = FactsBundle(
        metrics=metrics,
        receipt=receipt.model_copy(
            update={
                "error_bar_gating": gating,
                "orphan_processes_detected": sum(e.zombies_remaining for e in events),
            }
        ),
        board_id=board.board_id if board else decoded_board_id,
        accounting=ledger,
        overall_verdict=verdict,
        build_facts=build,
        field_model=fields,
        physics_metrics=physics,
        candidate_violations=candidates,
        infra_events=list(events),
        assumption_violations=[error.to_dict()] if isinstance(error, AssumptionViolation) else [],
    )
    return seal_facts_bundle(bundle)[0]


def seal_decode_failure(receipt, error):
    return seal_bundle(receipt, None, {"decode:board_ir": Verdict.FAILED}, error=error)
