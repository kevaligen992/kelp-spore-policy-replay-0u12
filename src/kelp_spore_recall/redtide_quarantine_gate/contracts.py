"""Contracts and priority definitions for red-tide and thermal quarantine arbitration."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class QuarantineAction(str, Enum):
    """Quarantine verdict categories ordered from strictest ban to open release."""

    EMBARGO_BAN = "EMBARGO_BAN"
    TOXIN_OVERLIMIT = "TOXIN_OVERLIMIT"
    THERMAL_BLEACH_CUTOFF = "THERMAL_BLEACH_CUTOFF"
    QUARANTINE_HOLD = "QUARANTINE_HOLD"
    CONDITIONAL_RELEASE = "CONDITIONAL_RELEASE"
    ALLOW = "ALLOW"


ACTION_PRIORITY_ORDER: dict[QuarantineAction, int] = {
    QuarantineAction.EMBARGO_BAN: 500,
    QuarantineAction.TOXIN_OVERLIMIT: 400,
    QuarantineAction.THERMAL_BLEACH_CUTOFF: 300,
    QuarantineAction.QUARANTINE_HOLD: 200,
    QuarantineAction.CONDITIONAL_RELEASE: 100,
    QuarantineAction.ALLOW: 0,
}

BLOCKING_ACTIONS: frozenset[QuarantineAction] = frozenset(
    {
        QuarantineAction.EMBARGO_BAN,
        QuarantineAction.TOXIN_OVERLIMIT,
        QuarantineAction.THERMAL_BLEACH_CUTOFF,
        QuarantineAction.QUARANTINE_HOLD,
    }
)


@dataclass(frozen=True)
class QuarantineRule:
    """Single red-tide algal toxin, thermal cutoff, or regional embargo rule."""

    rule_id: str
    sea_area: str
    cultivar: str
    action: QuarantineAction
    priority_tier: int
    max_sst_c: float
    max_pst_ug_100g: float
    max_algal_cells_per_l: int
    effective_from_utc: str
    effective_until_utc: str
    reason: str = ""

    @classmethod
    def from_mapping(cls, raw: dict[str, Any]) -> "QuarantineRule":
        action_raw = str(raw["action"]).strip().upper()
        return cls(
            rule_id=str(raw["rule_id"]).strip(),
            sea_area=str(raw.get("sea_area", "*")).strip().upper(),
            cultivar=str(raw.get("cultivar", "*")).strip().upper(),
            action=QuarantineAction(action_raw),
            priority_tier=int(raw.get("priority_tier", 50)),
            max_sst_c=float(raw.get("max_sst_c", 20.0)),
            max_pst_ug_100g=float(raw.get("max_pst_ug_100g", 80.0)),
            max_algal_cells_per_l=int(raw.get("max_algal_cells_per_l", 50000)),
            effective_from_utc=str(raw["effective_from_utc"]).strip(),
            effective_until_utc=str(raw["effective_until_utc"]).strip(),
            reason=str(raw.get("reason", "")).strip(),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "sea_area": self.sea_area,
            "cultivar": self.cultivar,
            "action": self.action.value,
            "priority_tier": self.priority_tier,
            "max_sst_c": self.max_sst_c,
            "max_pst_ug_100g": self.max_pst_ug_100g,
            "max_algal_cells_per_l": self.max_algal_cells_per_l,
            "effective_from_utc": self.effective_from_utc,
            "effective_until_utc": self.effective_until_utc,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class LotTelemetry:
    """Water-quality and biological telemetry evaluated against quarantine rules."""

    curtain_id: str
    sea_area: str
    cultivar: str
    sst_c: float
    pst_ug_100g: float
    algal_cells_per_l: int
    observed_at_utc: str

    @classmethod
    def from_mapping(cls, raw: dict[str, Any]) -> "LotTelemetry":
        return cls(
            curtain_id=str(raw["curtain_id"]),
            sea_area=str(raw["sea_area"]).upper(),
            cultivar=str(raw.get("cultivar", "ANY")).upper(),
            sst_c=float(raw["sst_c"]),
            pst_ug_100g=float(raw.get("pst_ug_100g", 0.0)),
            algal_cells_per_l=int(raw.get("algal_cells_per_l", 0)),
            observed_at_utc=str(raw.get("observed_at_utc", raw.get("observed_at", "2026-12-01T00:00:00Z"))),
        )


@dataclass(frozen=True)
class LotScreeningVerdict:
    """Deterministic quarantine decision for a single spore-curtain lot."""

    curtain_id: str
    sea_area: str
    cultivar: str
    action: QuarantineAction
    blocked: bool
    winning_rule_id: str | None
    matched_rule_ids: tuple[str, ...]
    reason: str
    config_hash: str
    cache_hit: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "curtain_id": self.curtain_id,
            "sea_area": self.sea_area,
            "cultivar": self.cultivar,
            "action": self.action.value,
            "blocked": self.blocked,
            "winning_rule_id": self.winning_rule_id,
            "matched_rule_ids": list(self.matched_rule_ids),
            "reason": self.reason,
            "config_hash": self.config_hash,
            "cache_hit": self.cache_hit,
        }


@dataclass(frozen=True)
class QuarantineBatchReport:
    """Partitioned passable vs blocked spore-curtain lots after rule arbitration."""

    config_hash: str
    allowed_ids: tuple[str, ...] = field(default_factory=tuple)
    blocked_verdicts: tuple[LotScreeningVerdict, ...] = field(default_factory=tuple)
    all_verdicts: tuple[LotScreeningVerdict, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "config_hash": self.config_hash,
            "allowed_ids": list(self.allowed_ids),
            "blocked_verdicts": [v.to_dict() for v in self.blocked_verdicts],
            "all_verdicts": [v.to_dict() for v in self.all_verdicts],
        }
