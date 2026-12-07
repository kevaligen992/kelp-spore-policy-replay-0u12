"""Capacity-bounded Hamilton largest-remainder quota mixer for spore curtains."""

from __future__ import annotations

import math
from typing import Sequence

from kelp_spore_recall.curtain_quota_mixer.contracts import (
    AllocationLine,
    NurseryQuotaSlot,
    QuotaAllocationPlan,
)
from kelp_spore_recall.frond_ips_calibrator.contracts import CalibratedCandidate


def _validate_slots(slots: Sequence[NurseryQuotaSlot], effective_target: int) -> None:
    total_floor = 0
    for slot in slots:
        if slot.max_capacity < 0 or slot.min_floor < 0:
            raise ValueError(f"NEGATIVE_SLOT_BOUND: {slot.curtain_id}")
        if slot.min_floor > slot.max_capacity:
            raise ValueError(f"FLOOR_EXCEEDS_CAPACITY: {slot.curtain_id}")
        if not math.isfinite(slot.utility_weight) or slot.utility_weight < 0.0:
            raise ValueError(f"INVALID_UTILITY_WEIGHT: {slot.curtain_id}")
        total_floor += slot.min_floor
    if total_floor > effective_target:
        raise ValueError(
            f"TOTAL_FLOOR_EXCEEDS_TARGET: total_floor={total_floor} > effective_target={effective_target}"
        )


def hamilton_capacity_allocate(
    requested_total: int,
    slots: Sequence[NurseryQuotaSlot],
) -> QuotaAllocationPlan:
    """Allocate integer spore curtains via capacity-bounded largest-remainder (Hamilton) rule."""
    req_total = max(0, int(requested_total))
    if not slots or req_total == 0:
        return QuotaAllocationPlan(
            requested_total=req_total,
            effective_target_total=0,
            allocated_total=0,
            unfulfilled_shortfall=req_total,
            conservation_verified=True,
            lines=(),
        )

    total_cap = sum(max(0, s.max_capacity) for s in slots)
    effective_target = min(req_total, total_cap)
    _validate_slots(slots, effective_target)

    n = len(slots)
    allocations = [s.min_floor for s in slots]
    exact_shares = [float(s.min_floor) for s in slots]
    remainders = [0.0 for _ in slots]
    remaining = effective_target - sum(allocations)

    # Iteratively distribute proportional quotas while respecting per-nursery capacity caps.
    while remaining > 0:
        active_indices = [i for i in range(n) if allocations[i] < slots[i].max_capacity]
        if not active_indices:
            break
        weight_sum = sum(slots[i].utility_weight for i in active_indices)
        use_uniform = weight_sum <= 1e-12
        effective_weight_sum = float(len(active_indices)) if use_uniform else weight_sum

        round_quotas: dict[int, float] = {}
        round_floors: dict[int, int] = {}
        round_rems: dict[int, float] = {}
        added_this_round = 0
        saturated_overflow = False

        for idx in active_indices:
            w = 1.0 if use_uniform else slots[idx].utility_weight
            share = remaining * (w / effective_weight_sum)
            headroom = slots[idx].max_capacity - allocations[idx]
            if share >= headroom:
                allocations[idx] += headroom
                exact_shares[idx] += headroom
                remainders[idx] = 0.0
                remaining -= headroom
                saturated_overflow = True
                break
            floored = int(math.floor(share))
            round_quotas[idx] = share
            round_floors[idx] = floored
            round_rems[idx] = share - floored

        if saturated_overflow:
            continue

        for idx in active_indices:
            allocations[idx] += round_floors[idx]
            exact_shares[idx] = slots[idx].min_floor + round_quotas[idx]
            remainders[idx] = round_rems[idx]
            added_this_round += round_floors[idx]

        remaining -= added_this_round
        if remaining > 0:
            order = sorted(
                active_indices,
                key=lambda i: (
                    -round(remainders[i], 12),
                    -round(slots[i].utility_weight, 12),
                    slots[i].nursery_id,
                    slots[i].curtain_id,
                ),
            )
            for idx in order:
                if remaining <= 0:
                    break
                if allocations[idx] < slots[idx].max_capacity:
                    allocations[idx] += 1
                    remaining -= 1
        break

    lines = [
        AllocationLine(
            curtain_id=slots[i].curtain_id,
            nursery_id=slots[i].nursery_id,
            sea_area=slots[i].sea_area,
            cultivar=slots[i].cultivar,
            allocated_curtains=allocations[i],
            max_capacity=slots[i].max_capacity,
            min_floor=slots[i].min_floor,
            exact_share=exact_shares[i],
            remainder=remainders[i],
        )
        for i in range(n)
    ]
    lines.sort(key=lambda line: (-line.allocated_curtains, line.nursery_id, line.curtain_id))
    allocated_sum = sum(line.allocated_curtains for line in lines)
    return QuotaAllocationPlan(
        requested_total=req_total,
        effective_target_total=effective_target,
        allocated_total=allocated_sum,
        unfulfilled_shortfall=req_total - allocated_sum,
        conservation_verified=(allocated_sum == effective_target),
        lines=tuple(lines),
    )


class CurtainQuotaMixerService:
    """Distributes requested spore-curtain totals across nursery blocks with sum conservation."""

    def allocate(
        self,
        requested_total: int,
        slots: Sequence[NurseryQuotaSlot],
    ) -> QuotaAllocationPlan:
        return hamilton_capacity_allocate(requested_total=requested_total, slots=slots)

    def allocate_from_calibrated(
        self,
        requested_total: int,
        calibrated_candidates: Sequence[CalibratedCandidate],
        min_floor_per_slot: int = 0,
    ) -> QuotaAllocationPlan:
        slots = [
            NurseryQuotaSlot(
                curtain_id=cand.curtain_id,
                nursery_id=cand.nursery_id,
                sea_area=cand.sea_area,
                cultivar=cand.cultivar,
                utility_weight=max(0.0, cand.debiased_utility),
                max_capacity=max(0, cand.available_curtains),
                min_floor=min_floor_per_slot if cand.available_curtains >= min_floor_per_slot else 0,
            )
            for cand in calibrated_candidates
            if cand.available_curtains > 0
        ]
        return hamilton_capacity_allocate(requested_total=requested_total, slots=slots)
