"""Contracts for Hamilton largest-remainder spore-curtain quota allocation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class NurseryQuotaSlot:
    """Eligible nursery/sea-block supply slot participating in quota allocation."""

    curtain_id: str
    nursery_id: str
    sea_area: str
    cultivar: str
    utility_weight: float
    max_capacity: int
    min_floor: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "curtain_id": self.curtain_id,
            "nursery_id": self.nursery_id,
            "sea_area": self.sea_area,
            "cultivar": self.cultivar,
            "utility_weight": round(self.utility_weight, 6),
            "max_capacity": self.max_capacity,
            "min_floor": self.min_floor,
        }


@dataclass(frozen=True)
class AllocationLine:
    """Integer spore-curtain allocation assigned to one nursery lot."""

    curtain_id: str
    nursery_id: str
    sea_area: str
    cultivar: str
    allocated_curtains: int
    max_capacity: int
    min_floor: int
    exact_share: float
    remainder: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "curtain_id": self.curtain_id,
            "nursery_id": self.nursery_id,
            "sea_area": self.sea_area,
            "cultivar": self.cultivar,
            "allocated_curtains": self.allocated_curtains,
            "max_capacity": self.max_capacity,
            "min_floor": self.min_floor,
            "exact_share": round(self.exact_share, 6),
            "remainder": round(self.remainder, 6),
        }


@dataclass(frozen=True)
class QuotaAllocationPlan:
    """Capacity-bounded Hamilton quota allocation output with conservation metadata."""

    requested_total: int
    effective_target_total: int
    allocated_total: int
    unfulfilled_shortfall: int
    conservation_verified: bool
    lines: tuple[AllocationLine, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "requested_total": self.requested_total,
            "effective_target_total": self.effective_target_total,
            "allocated_total": self.allocated_total,
            "unfulfilled_shortfall": self.unfulfilled_shortfall,
            "conservation_verified": self.conservation_verified,
            "lines": [line.to_dict() for line in self.lines],
        }
