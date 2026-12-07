"""Unit tests for curtain_quota_mixer Hamilton largest-remainder conservation."""

import unittest

from kelp_spore_recall.curtain_quota_mixer import (
    CurtainQuotaMixerService,
    NurseryQuotaSlot,
)


class TestCurtainQuotaMixer(unittest.TestCase):
    def setUp(self) -> None:
        self.mixer = CurtainQuotaMixerService()

    def test_hamilton_quota_exact_sum_conservation(self) -> None:
        slots = [
            NurseryQuotaSlot("L1", "NUR-A", "SGW", "HJ-901", 0.51, 50),
            NurseryQuotaSlot("L2", "NUR-B", "SGW", "HJ-901", 0.31, 50),
            NurseryQuotaSlot("L3", "NUR-C", "ZZD", "DF-2", 0.18, 50),
        ]
        for demand in (1, 7, 37, 100, 149):
            plan = self.mixer.allocate(demand, slots)
            self.assertTrue(plan.conservation_verified)
            self.assertEqual(plan.allocated_total, demand)
            self.assertEqual(sum(line.allocated_curtains for line in plan.lines), demand)

    def test_capacity_saturation_redistributes_overflow_without_loss(self) -> None:
        slots = [
            NurseryQuotaSlot("L-HIGH-CAP5", "NUR-1", "SGW", "HJ-901", 0.80, max_capacity=5),
            NurseryQuotaSlot("L-MID-CAP30", "NUR-2", "SGW", "HJ-901", 0.15, max_capacity=30),
            NurseryQuotaSlot("L-LOW-CAP30", "NUR-3", "ZZD", "DF-2", 0.05, max_capacity=30),
        ]
        plan = self.mixer.allocate(40, slots)
        self.assertTrue(plan.conservation_verified)
        self.assertEqual(plan.allocated_total, 40)
        by_id = {line.curtain_id: line.allocated_curtains for line in plan.lines}
        self.assertEqual(by_id["L-HIGH-CAP5"], 5)
        self.assertEqual(by_id["L-MID-CAP30"] + by_id["L-LOW-CAP30"], 35)

    def test_min_floor_guarantees_respected(self) -> None:
        slots = [
            NurseryQuotaSlot("L1", "NUR-1", "SGW", "HJ-901", 0.90, max_capacity=20, min_floor=2),
            NurseryQuotaSlot("L2", "NUR-2", "LSH", "B013", 0.10, max_capacity=20, min_floor=4),
        ]
        plan = self.mixer.allocate(15, slots)
        self.assertEqual(plan.allocated_total, 15)
        by_id = {line.curtain_id: line.allocated_curtains for line in plan.lines}
        self.assertGreaterEqual(by_id["L1"], 2)
        self.assertGreaterEqual(by_id["L2"], 4)

    def test_zero_utility_falls_back_to_uniform_allocation(self) -> None:
        slots = [
            NurseryQuotaSlot("L1", "NUR-1", "SGW", "HJ-901", 0.0, max_capacity=10),
            NurseryQuotaSlot("L2", "NUR-2", "SGW", "HJ-901", 0.0, max_capacity=10),
        ]
        plan = self.mixer.allocate(9, slots)
        self.assertEqual(plan.allocated_total, 9)
        counts = sorted(line.allocated_curtains for line in plan.lines)
        self.assertEqual(counts, [4, 5])

    def test_total_demand_exceeding_capacity_reports_shortfall(self) -> None:
        slots = [
            NurseryQuotaSlot("L1", "NUR-1", "SGW", "HJ-901", 0.6, max_capacity=10),
            NurseryQuotaSlot("L2", "NUR-2", "LSH", "B013", 0.4, max_capacity=8),
        ]
        plan = self.mixer.allocate(30, slots)
        self.assertEqual(plan.effective_target_total, 18)
        self.assertEqual(plan.allocated_total, 18)
        self.assertEqual(plan.unfulfilled_shortfall, 12)
        self.assertTrue(plan.conservation_verified)

    def test_invalid_floor_exceeding_capacity_raises_value_error(self) -> None:
        slots = [
            NurseryQuotaSlot("L-BAD", "NUR-1", "SGW", "HJ-901", 1.0, max_capacity=3, min_floor=5),
        ]
        with self.assertRaises(ValueError):
            self.mixer.allocate(3, slots)


if __name__ == "__main__":
    unittest.main()
