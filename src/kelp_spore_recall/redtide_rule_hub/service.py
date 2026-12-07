"""Optimistic-locked red-tide rule hub with downstream cache invalidation broadcast."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from kelp_spore_recall.frond_ips_calibrator.contracts import CalibrationParams
from kelp_spore_recall.frond_ips_calibrator.service import FrondIpsCalibratorService
from kelp_spore_recall.kelp_dispatch_log.service import KelpDispatchLogService
from kelp_spore_recall.quarantine_wal import QuarantineWalStore
from kelp_spore_recall.redtide_quarantine_gate.contracts import QuarantineRule
from kelp_spore_recall.redtide_quarantine_gate.service import (
    RedtideQuarantineGateService,
    parse_utc_instant,
)
from kelp_spore_recall.redtide_rule_hub.contracts import (
    RulePublishRequest,
    RuleRollbackRequest,
    RuleUpdateOutcome,
    RuleVersionSummary,
)


def validate_policy_payload(payload: dict[str, Any]) -> list[QuarantineRule]:
    """Validate policy hyperparameters and quarantine rule windows before committing."""
    if not isinstance(payload, dict):
        raise ValueError("INVALID_POLICY_PAYLOAD: must be object")
    temp = float(payload.get("calibration_temperature", 1.25))
    if temp <= 0.0:
        raise ValueError("INVALID_CALIBRATION_TEMPERATURE")
    min_prop = float(payload.get("ips_min_propensity", 0.05))
    if min_prop <= 0.0 or min_prop > 1.0:
        raise ValueError("INVALID_IPS_MIN_PROPENSITY")
    raw_rules = payload.get("default_rules", [])
    if not isinstance(raw_rules, list):
        raise ValueError("INVALID_DEFAULT_RULES")
    parsed_rules: list[QuarantineRule] = []
    seen_ids: set[str] = set()
    for raw_rule in raw_rules:
        rule = QuarantineRule.from_mapping(raw_rule)
        if rule.rule_id in seen_ids:
            raise ValueError(f"DUPLICATE_RULE_ID:{rule.rule_id}")
        seen_ids.add(rule.rule_id)
        start_dt = parse_utc_instant(rule.effective_from_utc)
        end_dt = parse_utc_instant(rule.effective_until_utc)
        if end_dt <= start_dt:
            raise ValueError(f"INVALID_HALF_OPEN_WINDOW:{rule.rule_id}")
        parsed_rules.append(rule)
    return parsed_rules


class RedtideRuleHubService:
    """Publishes and rolls back red-tide policies and invalidates downstream caches."""

    def __init__(
        self,
        store: QuarantineWalStore,
        seed_policy_path: str | Path | None = None,
        seed_policy_payload: dict[str, Any] | None = None,
    ) -> None:
        self.store = store
        self._quarantine_gate: RedtideQuarantineGateService | None = None
        self._ips_calibrator: FrondIpsCalibratorService | None = None
        self._dispatch_log: KelpDispatchLogService | None = None

        initial_payload = seed_policy_payload
        if initial_payload is None and seed_policy_path is not None:
            initial_payload = json.loads(Path(seed_policy_path).read_text(encoding="utf-8"))
        if initial_payload is None:
            initial_payload = {
                "revision": 1,
                "policy_id": "kelp-policy-default",
                "rrf_k": 60,
                "rrf_weight": 0.58,
                "zscore_weight": 0.42,
                "ips_min_propensity": 0.05,
                "calibration_temperature": 1.25,
                "ood_energy_cutoff": -1.15,
                "default_rules": [],
            }
        validate_policy_payload(initial_payload)
        self.store.bootstrap_policy(initial_payload)

    def bind_downstream_services(
        self,
        quarantine_gate: RedtideQuarantineGateService | None = None,
        ips_calibrator: FrondIpsCalibratorService | None = None,
        dispatch_log: KelpDispatchLogService | None = None,
    ) -> None:
        """Bind downstream caches and sync them immediately to the active config_hash."""
        self._quarantine_gate = quarantine_gate
        self._ips_calibrator = ips_calibrator
        self._dispatch_log = dispatch_log
        active_hash = self.active_config_hash()
        self._broadcast_invalidation(active_hash)

    def _broadcast_invalidation(self, new_config_hash: str) -> dict[str, int]:
        counts: dict[str, int] = {}
        if self._quarantine_gate is not None:
            counts["redtide_quarantine_gate"] = self._quarantine_gate.invalidate_cache(new_config_hash)
        if self._ips_calibrator is not None:
            counts["frond_ips_calibrator"] = self._ips_calibrator.invalidate_cache(new_config_hash)
        if self._dispatch_log is not None:
            counts["kelp_dispatch_log"] = self._dispatch_log.invalidate_cache(new_config_hash)
        return counts

    def active_policy(self) -> dict[str, Any]:
        return self.store.get_active_policy()

    def active_config_hash(self) -> str:
        return str(self.store.get_active_policy()["config_hash"])

    def active_rules(self) -> list[QuarantineRule]:
        payload = self.store.get_active_policy()["payload"]
        return [QuarantineRule.from_mapping(item) for item in payload.get("default_rules", [])]

    def active_calibration_params(self) -> CalibrationParams:
        payload = self.store.get_active_policy()["payload"]
        return CalibrationParams(
            temperature=float(payload.get("calibration_temperature", 1.25)),
            min_propensity=float(payload.get("ips_min_propensity", 0.05)),
            ood_energy_cutoff=float(payload.get("ood_energy_cutoff", -1.15)),
        )

    def list_revision_summaries(self) -> list[RuleVersionSummary]:
        rows = self.store.list_revisions()
        summaries: list[RuleVersionSummary] = []
        for row in rows:
            payload = row["payload"]
            summaries.append(
                RuleVersionSummary(
                    revision=row["revision"],
                    policy_id=row["policy_id"],
                    config_hash=row["config_hash"],
                    published_by=row["published_by"],
                    published_at_utc=row["published_at_utc"],
                    parent_revision=row["parent_revision"],
                    rule_count=len(payload.get("default_rules", [])),
                    ood_energy_cutoff=float(payload.get("ood_energy_cutoff", -1.15)),
                )
            )
        return summaries

    def publish(self, request: RulePublishRequest) -> RuleUpdateOutcome:
        validate_policy_payload(request.policy_payload)
        before = self.store.get_active_policy()
        ts_utc = request.published_at_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        after = self.store.commit_policy_revision(
            expected_revision=request.expected_revision,
            policy_payload=request.policy_payload,
            published_by=request.published_by,
            published_at_utc=ts_utc,
        )
        inv_counts = self._broadcast_invalidation(after["config_hash"])
        return RuleUpdateOutcome(
            action="PUBLISH",
            previous_revision=before["revision"],
            active_revision=after["revision"],
            previous_config_hash=before["config_hash"],
            active_config_hash=after["config_hash"],
            invalidation_counts=inv_counts,
            degraded_wal=self.store.degraded_mode,
        )

    def rollback(self, request: RuleRollbackRequest) -> RuleUpdateOutcome:
        before = self.store.get_active_policy()
        ts_utc = request.rollback_at_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        after = self.store.rollback_policy_revision(
            expected_revision=request.expected_revision,
            target_revision=request.target_revision,
            operator=request.operator,
            rollback_at_utc=ts_utc,
        )
        inv_counts = self._broadcast_invalidation(after["config_hash"])
        return RuleUpdateOutcome(
            action="ROLLBACK",
            previous_revision=before["revision"],
            active_revision=after["revision"],
            previous_config_hash=before["config_hash"],
            active_config_hash=after["config_hash"],
            invalidation_counts=inv_counts,
            degraded_wal=self.store.degraded_mode,
        )
