"""Unit tests for passive schemas/, strict canonical JSON decoding, and disjoint error contracts."""

from __future__ import annotations

import json
import pytest

from schemas.board_ir import (
    BoardIR,
    BoardOutline,
    DcRailContract,
    LayerSpec,
    NetSpec,
    PointNm,
    SchematicAndTerminalContract,
    StackupSpec,
    TerminalGroupSpec,
    VoltageDomainMap,
    VoltageDomainSpec,
    dumps_canonical_board_ir,
    loads_strict_board_ir,
)
from schemas.errors import (
    AssumptionViolation,
    CandidateViolation,
    CandidateViolationCode,
    FidelityMode,
    HypothesisId,
    SkipReason,
    Verdict,
)
from schemas.facts_bundle import (
    AccountingLedger,
    DeterministicReceipt,
    FactsBundle,
    seal_facts_bundle,
)
from schemas.field_model import ErrorDecomposition
from schemas.tokens import SupervisedExecutionReceipt, ThinWaistEnvelope


def _minimal_board() -> BoardIR:
    return BoardIR(
        board_id="minimal_board",
        source_format="easyeda_pro",
        stackup=StackupSpec(
            layers=[
                LayerSpec(layer_id=1, name="L1", kind="copper", thickness_nm=35_000, z_bottom_nm=1_565_000),
                LayerSpec(
                    layer_id=2,
                    name="CORE",
                    kind="dielectric",
                    thickness_nm=1_530_000,
                    z_bottom_nm=35_000,
                    er_ppm=4_400_000,
                    tan_delta_ppm=20_000,
                ),
                LayerSpec(layer_id=3, name="L2", kind="copper", thickness_nm=35_000, z_bottom_nm=0),
            ]
        ),
        outline=BoardOutline(
            outer_ring=[
                PointNm(x_nm=0, y_nm=0),
                PointNm(x_nm=10_000_000, y_nm=0),
                PointNm(x_nm=10_000_000, y_nm=10_000_000),
                PointNm(x_nm=0, y_nm=10_000_000),
            ]
        ),
        nets=[
            NetSpec(net_id=1, name="GND", is_ground=True),
            NetSpec(net_id=2, name="VCC5V", is_power=True),
        ],
        voltage_domains=VoltageDomainMap(
            domains=[
                VoltageDomainSpec(
                    domain_id=1,
                    name="SELV_5V",
                    net_ids=[1, 2],
                    min_voltage_mv=0,
                    max_voltage_mv=5_000,
                    nominal_voltage_mv=5_000,
                )
            ]
        ),
    )


def test_canonical_board_ir_roundtrip() -> None:
    board = _minimal_board()
    raw = dumps_canonical_board_ir(board)
    decoded, sha = loads_strict_board_ir(raw, require_canonical_bytes=True)
    assert decoded == board
    assert len(sha) == 64


def test_board_ir_rejects_floats() -> None:
    raw = dumps_canonical_board_ir(_minimal_board()).decode("utf-8")
    mutated = raw.replace("10000000", "10000000.0", 1)
    with pytest.raises(CandidateViolation) as exc_info:
        loads_strict_board_ir(mutated)
    assert exc_info.value.violation_code == CandidateViolationCode.CV_SCHEMA


def test_board_ir_rejects_unknown_field() -> None:
    payload = json.loads(dumps_canonical_board_ir(_minimal_board()))
    payload["unexpected_extra_field"] = 42
    with pytest.raises(CandidateViolation) as exc_info:
        loads_strict_board_ir(json.dumps(payload))
    assert exc_info.value.violation_code == CandidateViolationCode.CV_SCHEMA


def test_board_ir_rejects_duplicate_json_key() -> None:
    raw = dumps_canonical_board_ir(_minimal_board()).decode("utf-8")
    # Inject duplicate key at top level
    mutated = raw[:-1] + ',"board_id":"spoofed"}'
    with pytest.raises(CandidateViolation) as exc_info:
        loads_strict_board_ir(mutated)
    assert exc_info.value.violation_code == CandidateViolationCode.CV_SCHEMA


def test_board_ir_rejects_duplicate_net_id() -> None:
    payload = json.loads(dumps_canonical_board_ir(_minimal_board()))
    payload["nets"].append({"is_ground": False, "is_power": False, "name": "DUP", "net_id": 1})
    with pytest.raises(CandidateViolation) as exc_info:
        loads_strict_board_ir(json.dumps(payload))
    assert exc_info.value.violation_code == CandidateViolationCode.CV_SCHEMA


def test_board_ir_rejects_missing_voltage_domain() -> None:
    payload = json.loads(dumps_canonical_board_ir(_minimal_board()))
    payload["voltage_domains"]["domains"][0]["net_ids"] = [1]
    with pytest.raises(AssumptionViolation) as exc_info:
        loads_strict_board_ir(json.dumps(payload))
    assert exc_info.value.hypothesis_id == HypothesisId.H08


def test_board_ir_rejects_oversized_payload() -> None:
    raw = dumps_canonical_board_ir(_minimal_board())
    with pytest.raises(CandidateViolation) as exc_info:
        loads_strict_board_ir(raw, max_bytes=128)
    assert exc_info.value.violation_code == CandidateViolationCode.CV_COMPLEXITY


def test_error_decomposition_consistency() -> None:
    ok = ErrorDecomposition(
        e_numerical=0.003,
        e_model=0.004,
        e_dimensional=0.0,
        e_input=0.0,
        e_total=0.005,
        unit="ohm",
    )
    assert ok.e_total == pytest.approx(0.005)
    with pytest.raises(ValueError):
        ErrorDecomposition(
            e_numerical=0.003,
            e_model=0.004,
            e_dimensional=0.0,
            e_input=0.0,
            e_total=0.001,
            unit="ohm",
        )


def test_accounting_ledger_and_seal_determinism() -> None:
    ledger = AccountingLedger(
        expected_ids=["build:connectivity", "dc:VCC5V"],
        verified_ids=["build:connectivity"],
        held_ids=["dc:VCC5V"],
        skip_reasons={"dc:VCC5V": SkipReason.SKIPPED_BY_CONNECTIVITY_FAILURE},
    )
    bundle = FactsBundle(
        board_id="minimal_board",
        envelope=ThinWaistEnvelope(trace_id="trace-1", causal_assumptions=[HypothesisId.H04, HypothesisId.H07]),
        overall_verdict=Verdict.FAILED,
        accounting=ledger,
        receipt=DeterministicReceipt(
            platform_arch="arm64",
            container_digest="sha256:test",
            git_commit_sha="bc0f333",
            board_ir_sha256="a" * 64,
            config_sha256="b" * 64,
            fidelity_mode=FidelityMode.TWO_D_ONLY,
        ),
        supervisor_token=SupervisedExecutionReceipt(network_disabled=True, orphan_processes_detected=0),
    )
    s1, b1, h1 = seal_facts_bundle(bundle)
    s2, b2, h2 = seal_facts_bundle(bundle)
    assert b1 == b2
    assert h1 == h2
    assert s1.sealed_token is not None
    assert s1.sealed_token.bundle_sha256 == h1

    with pytest.raises(ValueError):
        AccountingLedger(
            expected_ids=["a", "b"],
            verified_ids=["a"],
            held_ids=[],
        )
