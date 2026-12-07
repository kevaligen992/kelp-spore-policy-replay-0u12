"""Contracts for versioned red-tide quarantine policy hub and cache invalidation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class RulePublishRequest:
    """Payload submitted to atomically advance the active red-tide/temperature policy."""

    expected_revision: int
    policy_payload: dict[str, Any]
    published_by: str = "quarantine-operator"
    published_at_utc: str = ""

    @classmethod
    def from_mapping(cls, raw: dict[str, Any]) -> "RulePublishRequest":
        if "expected_revision" not in raw:
            raise ValueError("MISSING_EXPECTED_REVISION")
        if "policy_payload" not in raw or not isinstance(raw["policy_payload"], dict):
            raise ValueError("MISSING_POLICY_PAYLOAD")
        return cls(
            expected_revision=int(raw["expected_revision"]),
            policy_payload=dict(raw["policy_payload"]),
            published_by=str(raw.get("published_by", "quarantine-operator")).strip() or "quarantine-operator",
            published_at_utc=str(raw.get("published_at_utc", "")).strip(),
        )


@dataclass(frozen=True)
class RuleRollbackRequest:
    """Payload submitted to restore a previous policy revision under optimistic locking."""

    expected_revision: int
    target_revision: int
    operator: str = "quarantine-operator"
    rollback_at_utc: str = ""

    @classmethod
    def from_mapping(cls, raw: dict[str, Any]) -> "RuleRollbackRequest":
        if "expected_revision" not in raw or "target_revision" not in raw:
            raise ValueError("MISSING_REVISION_FIELDS")
        return cls(
            expected_revision=int(raw["expected_revision"]),
            target_revision=int(raw["target_revision"]),
            operator=str(raw.get("operator", "quarantine-operator")).strip() or "quarantine-operator",
            rollback_at_utc=str(raw.get("rollback_at_utc", "")).strip(),
        )


@dataclass(frozen=True)
class RuleVersionSummary:
    """Summary metadata for a stored red-tide quarantine policy revision."""

    revision: int
    policy_id: str
    config_hash: str
    published_by: str
    published_at_utc: str
    parent_revision: int | None
    rule_count: int
    ood_energy_cutoff: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "revision": self.revision,
            "policy_id": self.policy_id,
            "config_hash": self.config_hash,
            "published_by": self.published_by,
            "published_at_utc": self.published_at_utc,
            "parent_revision": self.parent_revision,
            "rule_count": self.rule_count,
            "ood_energy_cutoff": self.ood_energy_cutoff,
        }


@dataclass(frozen=True)
class RuleUpdateOutcome:
    """Outcome emitted after publishing or rolling back rules and invalidating downstream caches."""

    action: str
    previous_revision: int
    active_revision: int
    previous_config_hash: str
    active_config_hash: str
    invalidation_counts: dict[str, int] = field(default_factory=dict)
    degraded_wal: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "previous_revision": self.previous_revision,
            "active_revision": self.active_revision,
            "previous_config_hash": self.previous_config_hash,
            "active_config_hash": self.active_config_hash,
            "invalidation_counts": dict(self.invalidation_counts),
            "degraded_wal": self.degraded_wal,
        }
