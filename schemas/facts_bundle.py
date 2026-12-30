"""Sealed FactsBundle & closed-world accounting schemas (`facts_bundle.v1`, B6, H-07, H-12)."""

from __future__ import annotations

import hashlib
import json
from typing import Literal

from pydantic import Field, model_validator

from schemas.build_facts import BuildFacts
from schemas.coupled_state import PhysicsMetric, PhysicsMetrics
from schemas.field_model import FieldModel
from schemas.tokens import (
    SealedFactsBundle,
    StrictFidelityMode,
    StrictInfraViolationCode,
    StrictSchemaModel,
    StrictSkipReason,
    StrictVerdict,
    SupervisedExecutionReceipt,
    ThinWaistEnvelope,
)


class AccountingLedger(StrictSchemaModel):
    """Closed-world ID partition: Expected == Verified U Failed U Held U ContractExcluded."""

    expected_ids: list[str] = Field(default_factory=list)
    verified_ids: list[str] = Field(default_factory=list)
    failed_ids: list[str] = Field(default_factory=list)
    held_ids: list[str] = Field(default_factory=list)
    contract_excluded_ids: list[str] = Field(default_factory=list)
    skip_reasons: dict[str, StrictSkipReason] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _enforce_exact_partition(self) -> AccountingLedger:
        buckets = {
            "verified_ids": self.verified_ids,
            "failed_ids": self.failed_ids,
            "held_ids": self.held_ids,
            "contract_excluded_ids": self.contract_excluded_ids,
        }
        seen: set[str] = set()
        for name, items in buckets.items():
            if len(items) != len(set(items)):
                raise ValueError(f"Duplicate IDs in {name}")
            overlap = seen & set(items)
            if overlap:
                raise ValueError(f"Overlapping IDs across accounting buckets ({name}): {sorted(overlap)}")
            seen.update(items)
        expected_set = set(self.expected_ids)
        if len(expected_set) != len(self.expected_ids):
            raise ValueError("Duplicate IDs in expected_ids")
        if seen != expected_set:
            missing = sorted(expected_set - seen)
            extra = sorted(seen - expected_set)
            raise ValueError(
                f"AccountingLedger partition mismatch (H-07): missing={missing}, extra={extra}"
            )
        return self


class ErrorBarGatingHook(StrictSchemaModel):
    """Read-only external-scorer contract metadata (ADR-005, H-03)."""

    enabled_by_default: bool = False
    gating_rule: str = "delta > 2 * e_total"
    all_metrics_carry_e_total: bool = True


class InfraEventRecord(StrictSchemaModel):
    """Explicit infrastructure / kill-switch / container fault record (IV-*)."""

    code: StrictInfraViolationCode
    stage: str = Field(min_length=1)
    message: str = Field(min_length=1)
    worker_killed_cleanly: bool = True
    zombies_remaining: int = Field(default=0, ge=0)


class DeterministicReceipt(StrictSchemaModel):
    """Deterministic provenance receipt embedded inside FactsBundle (zero wall-clock timestamps)."""

    platform_arch: str = Field(min_length=1)
    container_digest: str = Field(min_length=1)
    git_commit_sha: str = Field(min_length=1)
    board_ir_sha256: str = Field(min_length=64, max_length=64)
    config_sha256: str = Field(min_length=64, max_length=64)
    fidelity_mode: StrictFidelityMode
    requested_fidelity_mode: StrictFidelityMode | None = None
    network_disabled: bool = False
    orphan_processes_detected: int = Field(default=0, ge=0)
    error_bar_gating: ErrorBarGatingHook = Field(default_factory=ErrorBarGatingHook)
    render_artifact_relpaths: list[str] = Field(default_factory=list)


class RuntimeTelemetry(StrictSchemaModel):
    """Non-deterministic wall-clock telemetry stored strictly OUTSIDE sealed FactsBundle."""

    schema_version: Literal["runtime_telemetry.v1"] = "runtime_telemetry.v1"
    board_id: str = Field(min_length=1)
    facts_bundle_sha256: str = Field(min_length=64, max_length=64)
    started_utc: str = Field(min_length=1)
    finished_utc: str = Field(min_length=1)
    total_wall_ms: float = Field(ge=0.0)
    stage_wall_ms: dict[str, float] = Field(default_factory=dict)
    ipc_roundtrip_ms: float = Field(default=0.0, ge=0.0)


class FactsBundle(StrictSchemaModel):
    """Sealed, deterministic single-board simulation output (`facts_bundle.v1`)."""

    schema_version: Literal["facts_bundle.v1"] = "facts_bundle.v1"
    board_id: str = Field(min_length=1)
    envelope: ThinWaistEnvelope | None = None
    overall_verdict: StrictVerdict
    accounting: AccountingLedger
    receipt: DeterministicReceipt
    supervisor_token: SupervisedExecutionReceipt | None = None
    sealed_token: SealedFactsBundle | None = None
    build_facts: BuildFacts | None = None
    field_model: FieldModel | None = None
    physics_metrics: PhysicsMetrics | None = None
    metrics: list[PhysicsMetric] = Field(default_factory=list)
    candidate_violations: list[dict[str, object]] = Field(default_factory=list)
    assumption_violations: list[dict[str, object]] = Field(default_factory=list)
    infra_events: list[InfraEventRecord] = Field(default_factory=list)


def dumps_canonical_facts_bundle(bundle: FactsBundle) -> bytes:
    """Serialize FactsBundle deterministically for bit-exact cold replay checks."""
    text = json.dumps(
        bundle.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )
    return text.encode("utf-8")


def seal_facts_bundle(bundle: FactsBundle) -> tuple[FactsBundle, bytes, str]:
    """Compute canonical SHA-256 over payload (with sealed_token=None) and attach SealedFactsBundle."""
    unsealed = bundle.model_copy(update={"sealed_token": None})
    unsealed_bytes = dumps_canonical_facts_bundle(unsealed)
    digest = hashlib.sha256(unsealed_bytes).hexdigest()
    sealed = unsealed.model_copy(
        update={
            "sealed_token": SealedFactsBundle(
                bundle_sha256=digest,
                accounting_complete=True,
            )
        }
    )
    sealed_bytes = dumps_canonical_facts_bundle(sealed)
    return sealed, sealed_bytes, digest
