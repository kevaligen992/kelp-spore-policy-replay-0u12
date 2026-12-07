"""Order-independent red-tide & thermal quarantine arbitration with config_hash caching."""

from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Sequence

from kelp_spore_recall.redtide_quarantine_gate.contracts import (
    ACTION_PRIORITY_ORDER,
    BLOCKING_ACTIONS,
    LotScreeningVerdict,
    LotTelemetry,
    QuarantineAction,
    QuarantineBatchReport,
    QuarantineRule,
)


def parse_utc_instant(raw_ts: str) -> datetime:
    """Normalize an ISO-8601 timestamp string to timezone-aware UTC datetime."""
    text = raw_ts.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _rule_matches_scope(rule: QuarantineRule, lot: LotTelemetry) -> bool:
    if rule.sea_area not in {"*", "ANY", lot.sea_area}:
        return False
    if rule.cultivar not in {"*", "ANY", lot.cultivar}:
        return False
    obs_dt = parse_utc_instant(lot.observed_at_utc)
    start_dt = parse_utc_instant(rule.effective_from_utc)
    end_dt = parse_utc_instant(rule.effective_until_utc)
    return start_dt <= obs_dt < end_dt


def _evaluate_rule_trigger(rule: QuarantineRule, lot: LotTelemetry) -> tuple[bool, float]:
    """Return (triggered, severity_margin) for deterministic tie-breaking."""
    sst_excess = lot.sst_c - rule.max_sst_c
    pst_excess = lot.pst_ug_100g - rule.max_pst_ug_100g
    cell_excess = (lot.algal_cells_per_l - rule.max_algal_cells_per_l) / 1000.0
    max_margin = max(sst_excess, pst_excess / 10.0, cell_excess)

    if rule.action == QuarantineAction.EMBARGO_BAN:
        return True, max(1.0, max_margin + 100.0)
    if rule.action == QuarantineAction.TOXIN_OVERLIMIT:
        triggered = lot.pst_ug_100g > rule.max_pst_ug_100g or lot.algal_cells_per_l > rule.max_algal_cells_per_l
        return triggered, max(pst_excess / 10.0, cell_excess)
    if rule.action == QuarantineAction.THERMAL_BLEACH_CUTOFF:
        return lot.sst_c >= rule.max_sst_c, sst_excess
    if rule.action == QuarantineAction.QUARANTINE_HOLD:
        triggered = (
            lot.sst_c >= rule.max_sst_c
            or lot.pst_ug_100g >= rule.max_pst_ug_100g
            or lot.algal_cells_per_l >= rule.max_algal_cells_per_l
        )
        return triggered, max_margin
    if rule.action == QuarantineAction.CONDITIONAL_RELEASE:
        within_limits = (
            lot.sst_c < rule.max_sst_c
            and lot.pst_ug_100g <= rule.max_pst_ug_100g
            and lot.algal_cells_per_l <= rule.max_algal_cells_per_l
        )
        return within_limits, 0.0
    return False, 0.0


def _rules_digest(rules: Sequence[QuarantineRule]) -> str:
    canonical = sorted((r.to_dict() for r in rules), key=lambda item: (item["rule_id"], item["priority_tier"]))
    encoded = json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


class RedtideQuarantineGateService:
    """Screens spore-curtain lots against red-tide and thermal rules using priority ranking."""

    def __init__(self, active_config_hash: str = "init") -> None:
        self.active_config_hash = active_config_hash
        self._cache: dict[tuple[str, str, str, str, float, float, int, str], LotScreeningVerdict] = {}
        self.hits = 0
        self.misses = 0

    def invalidate_cache(self, new_config_hash: str) -> int:
        """Clear cached verdicts whenever policy rules publish or roll back."""
        cleared = len(self._cache)
        self._cache.clear()
        self.active_config_hash = new_config_hash
        return cleared

    def cache_stats(self) -> dict[str, Any]:
        return {
            "active_config_hash": self.active_config_hash,
            "entries": len(self._cache),
            "hits": self.hits,
            "misses": self.misses,
        }

    def screen_one(
        self,
        lot: LotTelemetry,
        rules: Sequence[QuarantineRule],
        config_hash: str | None = None,
    ) -> LotScreeningVerdict:
        effective_hash = config_hash or self.active_config_hash
        rule_sig = _rules_digest(rules)
        cache_key = (
            effective_hash,
            rule_sig,
            lot.curtain_id,
            lot.sea_area,
            round(lot.sst_c, 4),
            round(lot.pst_ug_100g, 4),
            lot.algal_cells_per_l,
            lot.observed_at_utc,
        )
        cached = self._cache.get(cache_key)
        if cached is not None:
            self.hits += 1
            return replace(cached, cache_hit=True)

        self.misses += 1
        triggered_entries: list[tuple[tuple[int, int, float, str, str], QuarantineRule]] = []
        for rule in rules:
            if not _rule_matches_scope(rule, lot):
                continue
            triggered, margin = _evaluate_rule_trigger(rule, lot)
            if not triggered:
                continue
            rank_key = (
                -ACTION_PRIORITY_ORDER[rule.action],
                -int(rule.priority_tier),
                -round(margin, 6),
                parse_utc_instant(rule.effective_from_utc).isoformat(),
                rule.rule_id,
            )
            triggered_entries.append((rank_key, rule))

        triggered_entries.sort(key=lambda item: item[0])
        matched_ids = tuple(item[1].rule_id for item in triggered_entries)

        if not triggered_entries:
            verdict = LotScreeningVerdict(
                curtain_id=lot.curtain_id,
                sea_area=lot.sea_area,
                cultivar=lot.cultivar,
                action=QuarantineAction.ALLOW,
                blocked=False,
                winning_rule_id=None,
                matched_rule_ids=(),
                reason="water quality and SST within safe mariculture envelope",
                config_hash=effective_hash,
                cache_hit=False,
            )
        else:
            winner = triggered_entries[0][1]
            is_blocked = winner.action in BLOCKING_ACTIONS
            verdict = LotScreeningVerdict(
                curtain_id=lot.curtain_id,
                sea_area=lot.sea_area,
                cultivar=lot.cultivar,
                action=winner.action,
                blocked=is_blocked,
                winning_rule_id=winner.rule_id,
                matched_rule_ids=matched_ids,
                reason=winner.reason or winner.action.value,
                config_hash=effective_hash,
                cache_hit=False,
            )

        self._cache[cache_key] = verdict
        return verdict

    def screen_batch(
        self,
        lots: Sequence[LotTelemetry],
        rules: Sequence[QuarantineRule],
        config_hash: str | None = None,
    ) -> QuarantineBatchReport:
        effective_hash = config_hash or self.active_config_hash
        verdicts: list[LotScreeningVerdict] = []
        allowed: list[str] = []
        blocked: list[LotScreeningVerdict] = []
        for lot in lots:
            verdict = self.screen_one(lot, rules, config_hash=effective_hash)
            verdicts.append(verdict)
            if verdict.blocked:
                blocked.append(verdict)
            else:
                allowed.append(lot.curtain_id)
        return QuarantineBatchReport(
            config_hash=effective_hash,
            allowed_ids=tuple(allowed),
            blocked_verdicts=tuple(blocked),
            all_verdicts=tuple(verdicts),
        )
