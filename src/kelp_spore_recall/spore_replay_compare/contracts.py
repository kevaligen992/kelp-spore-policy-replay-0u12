"""Contracts for two-policy offline replay, withdrawal fan-out, and sea-area comparison."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class ReplayArm(str, Enum):
    """The two rule/recall versions replayed against the same historical request batch."""

    BASELINE = "BASELINE"
    CANDIDATE = "CANDIDATE"


class ReplayRunStatus(str, Enum):
    """Lifecycle of a resumable replay run persisted in the replay WAL."""

    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"


class ReplayOutcomeStatus(str, Enum):
    """Per-request replay verdict, including shadow intake rejection without raising."""

    DISPATCH_APPROVED = "DISPATCH_APPROVED"
    ALL_QUARANTINED = "ALL_QUARANTINED"
    OOD_REJECTED = "OOD_REJECTED"
    INTAKE_REJECTED = "INTAKE_REJECTED"


class ConclusionStatus(str, Enum):
    """A sea-area conclusion is usable only while every supporting survival record is active."""

    ACTIVE = "ACTIVE"
    SUSPENDED = "SUSPENDED"


@dataclass(frozen=True)
class PolicySnapshot:
    """Immutable copy of a policy revision taken at run start; immune to later online rollback."""

    arm: ReplayArm
    revision: int
    policy_id: str
    config_hash: str
    payload: dict[str, Any]

    @classmethod
    def from_policy_row(cls, arm: ReplayArm, policy_row: dict[str, Any]) -> "PolicySnapshot":
        return cls(
            arm=arm,
            revision=int(policy_row["revision"]),
            policy_id=str(policy_row["policy_id"]),
            config_hash=str(policy_row["config_hash"]),
            payload=dict(policy_row["payload"]),
        )

    @classmethod
    def from_mapping(cls, raw: dict[str, Any]) -> "PolicySnapshot":
        return cls(
            arm=ReplayArm(str(raw["arm"]).strip().upper()),
            revision=int(raw.get("revision", 0)),
            policy_id=str(raw.get("policy_id", "")),
            config_hash=str(raw["config_hash"]),
            payload=dict(raw["payload"]),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "arm": self.arm.value,
            "revision": self.revision,
            "policy_id": self.policy_id,
            "config_hash": self.config_hash,
            "payload": dict(self.payload),
        }


@dataclass(frozen=True)
class ReplayRunRequest:
    """Declarative replay run: a historical request batch replayed under two frozen policy snapshots."""

    run_id: str
    requests: tuple[dict[str, Any], ...]
    baseline_snapshot: PolicySnapshot
    candidate_snapshot: PolicySnapshot
    top_k: int = 8
    eval_k: int = 3
    channel_scales: tuple[float, float, float] = (1.0, 1.0, 1.0)
    created_by: str = "replay-operator"

    @classmethod
    def from_mapping(cls, raw: dict[str, Any]) -> "ReplayRunRequest":
        requests_raw = raw.get("requests", [])
        if not isinstance(requests_raw, list) or not requests_raw:
            raise ValueError("MISSING_REPLAY_REQUESTS: non-empty requests array required")
        baseline = PolicySnapshot.from_mapping(raw["baseline_snapshot"])
        candidate = PolicySnapshot.from_mapping(raw["candidate_snapshot"])
        if baseline.arm != ReplayArm.BASELINE or candidate.arm != ReplayArm.CANDIDATE:
            raise ValueError("SNAPSHOT_ARM_MISMATCH: baseline/candidate arm labels are fixed")
        scales_raw = raw.get("channel_scales", (1.0, 1.0, 1.0))
        scales = tuple(float(v) for v in scales_raw)
        if len(scales) != 3:
            raise ValueError("CHANNEL_SCALES_MUST_BE_TRIPLE")
        return cls(
            run_id=str(raw["run_id"]).strip(),
            requests=tuple(dict(item) for item in requests_raw),
            baseline_snapshot=baseline,
            candidate_snapshot=candidate,
            top_k=int(raw.get("top_k", 8)),
            eval_k=int(raw.get("eval_k", 3)),
            channel_scales=(scales[0], scales[1], scales[2]),
            created_by=str(raw.get("created_by", "replay-operator")).strip() or "replay-operator",
        )


@dataclass(frozen=True)
class ArmReplayOutcome:
    """Shadow replay result of one historical request under one frozen policy snapshot."""

    run_id: str
    arm: ReplayArm
    request_id: str
    sea_area: str
    status: ReplayOutcomeStatus
    config_hash: str
    revision: int
    recalled_ids: tuple[str, ...]
    allowed_ids: tuple[str, ...]
    blocked_ids: tuple[str, ...]
    blocked_rule_ids: tuple[str, ...]
    quota_plan_total: int
    requested_quota: int
    survival_evidence_ids: tuple[str, ...]
    ood_rejected: bool
    free_energy: float | None
    error_code: str | None = None
    error_message: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "arm": self.arm.value,
            "request_id": self.request_id,
            "sea_area": self.sea_area,
            "status": self.status.value,
            "config_hash": self.config_hash,
            "revision": self.revision,
            "recalled_ids": list(self.recalled_ids),
            "allowed_ids": list(self.allowed_ids),
            "blocked_ids": list(self.blocked_ids),
            "blocked_rule_ids": list(self.blocked_rule_ids),
            "quota_plan_total": self.quota_plan_total,
            "requested_quota": self.requested_quota,
            "survival_evidence_ids": list(self.survival_evidence_ids),
            "ood_rejected": self.ood_rejected,
            "free_energy": round(self.free_energy, 6) if self.free_energy is not None else None,
            "error_code": self.error_code,
            "error_message": self.error_message,
        }


@dataclass(frozen=True)
class WithdrawalMessage:
    """Late-arriving notification that a survival record (one record may fan out to many areas)."""

    survival_record_id: str
    withdrawn_at_utc: str
    reason: str = ""
    source: str = "nursery-survival-feed"

    @classmethod
    def from_mapping(cls, raw: dict[str, Any]) -> "WithdrawalMessage":
        return cls(
            survival_record_id=str(raw["survival_record_id"]).strip(),
            withdrawn_at_utc=str(raw["withdrawn_at_utc"]).strip(),
            reason=str(raw.get("reason", "")).strip(),
            source=str(raw.get("source", "nursery-survival-feed")).strip(),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "survival_record_id": self.survival_record_id,
            "withdrawn_at_utc": self.withdrawn_at_utc,
            "reason": self.reason,
            "source": self.source,
        }


@dataclass(frozen=True)
class SeaAreaConclusion:
    """Per-arm verified sea-area conclusion backed by one or more survival records."""

    conclusion_id: str
    run_id: str
    sea_area: str
    arm: ReplayArm
    status: ConclusionStatus
    request_ids: tuple[str, ...]
    evidence_record_ids: tuple[str, ...]
    withdrawn_evidence_ids: tuple[str, ...] = ()
    withdrawn_at_utc: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "conclusion_id": self.conclusion_id,
            "run_id": self.run_id,
            "sea_area": self.sea_area,
            "arm": self.arm.value,
            "status": self.status.value,
            "request_ids": list(self.request_ids),
            "evidence_record_ids": list(self.evidence_record_ids),
            "withdrawn_evidence_ids": list(self.withdrawn_evidence_ids),
            "withdrawn_at_utc": self.withdrawn_at_utc,
        }


@dataclass(frozen=True)
class EvalAlignment:
    """Reuse of the offline evaluator to measure candidate-vs-baseline ranking alignment."""

    k: int
    status: str
    evaluated_slices: int
    recall_at_k: float | None
    ndcg_at_k: float | None
    mrr: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "k": self.k,
            "status": self.status,
            "evaluated_slices": self.evaluated_slices,
            "recall_at_k": round(self.recall_at_k, 6) if self.recall_at_k is not None else None,
            "ndcg_at_k": round(self.ndcg_at_k, 6) if self.ndcg_at_k is not None else None,
            "mrr": round(self.mrr, 6) if self.mrr is not None else None,
        }


@dataclass(frozen=True)
class AreaArmSummary:
    """Aggregated shadow-replay counters for one arm within one sea area."""

    requests: int
    approved: int
    blocked: int
    ood_rejected: int
    intake_rejected: int
    requested_total: int
    allocated_total: int
    unique_evidence: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "requests": self.requests,
            "approved": self.approved,
            "blocked": self.blocked,
            "ood_rejected": self.ood_rejected,
            "intake_rejected": self.intake_rejected,
            "requested_total": self.requested_total,
            "allocated_total": self.allocated_total,
            "unique_evidence": self.unique_evidence,
        }


@dataclass(frozen=True)
class SeaAreaComparison:
    """Per-sea-area side-by-side baseline vs candidate replay, conclusions, and usable scope."""

    sea_area: str
    usable: bool
    usability_reason: str
    baseline: AreaArmSummary
    candidate: AreaArmSummary
    delta: dict[str, int]
    alignment: EvalAlignment
    conclusions: tuple[SeaAreaConclusion, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "sea_area": self.sea_area,
            "usable": self.usable,
            "usability_reason": self.usability_reason,
            "baseline": self.baseline.to_dict(),
            "candidate": self.candidate.to_dict(),
            "delta": dict(self.delta),
            "alignment": self.alignment.to_dict(),
            "conclusions": [c.to_dict() for c in self.conclusions],
        }


class RunUsableScope(str, Enum):
    """System-judged extent to which the run report remains usable after withdrawals."""

    FULLY_USABLE = "FULLY_USABLE"
    PARTIALLY_USABLE = "PARTIALLY_USABLE"
    UNUSABLE = "UNUSABLE"


@dataclass(frozen=True)
class ReplayRunReport:
    """Full replay comparison report with frozen snapshots, progress, and sea-area usability."""

    run_id: str
    status: ReplayRunStatus
    top_k: int
    eval_k: int
    total_requests: int
    processed_requests: int
    pending_requests: int
    usable_scope: RunUsableScope
    usable_sea_areas: tuple[str, ...]
    suspended_sea_areas: tuple[str, ...]
    withdrawal_count: int
    baseline_snapshot: PolicySnapshot
    candidate_snapshot: PolicySnapshot
    sea_area_comparisons: tuple[SeaAreaComparison, ...] = field(default_factory=tuple)
    arm_outcomes: tuple[ArmReplayOutcome, ...] = field(default_factory=tuple)
    withdrawals: tuple[WithdrawalMessage, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "status": self.status.value,
            "top_k": self.top_k,
            "eval_k": self.eval_k,
            "total_requests": self.total_requests,
            "processed_requests": self.processed_requests,
            "pending_requests": self.pending_requests,
            "usable_scope": self.usable_scope.value,
            "usable_sea_areas": list(self.usable_sea_areas),
            "suspended_sea_areas": list(self.suspended_sea_areas),
            "withdrawal_count": self.withdrawal_count,
            "baseline_snapshot": self.baseline_snapshot.to_dict(),
            "candidate_snapshot": self.candidate_snapshot.to_dict(),
            "sea_area_comparisons": [item.to_dict() for item in self.sea_area_comparisons],
            "arm_outcomes": [item.to_dict() for item in self.arm_outcomes],
            "withdrawals": [item.to_dict() for item in self.withdrawals],
        }
