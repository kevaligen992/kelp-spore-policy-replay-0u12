"""Unit tests for redtide_quarantine_gate priority arbitration and config_hash caching."""

import json
import unittest
from pathlib import Path

from kelp_spore_recall.redtide_quarantine_gate import (
    LotTelemetry,
    QuarantineAction,
    QuarantineRule,
    RedtideQuarantineGateService,
)

CONFLICT_PATH = Path(__file__).resolve().parents[1] / "sample_data" / "redtide_rules_conflicting.json"


class TestRedtideQuarantineGate(unittest.TestCase):
    def setUp(self) -> None:
        self.gate = RedtideQuarantineGateService(active_config_hash="cfg-v1")

    def test_rule_priority_order_independent(self) -> None:
        doc = json.loads(CONFLICT_PATH.read_text(encoding="utf-8"))
        rules = [QuarantineRule.from_mapping(r) for r in doc["unordered_rules"]]
        probe = LotTelemetry.from_mapping(doc["probe_lot"])

        forward = self.gate.screen_one(probe, rules, config_hash="cfg-order-a")
        self.gate.invalidate_cache("cfg-order-b")
        reversed_v = self.gate.screen_one(probe, list(reversed(rules)), config_hash="cfg-order-b")
        rotated = rules[2:] + rules[:2]
        self.gate.invalidate_cache("cfg-order-c")
        rotated_v = self.gate.screen_one(probe, rotated, config_hash="cfg-order-c")

        self.assertEqual(forward.action, QuarantineAction.EMBARGO_BAN)
        self.assertEqual(forward.action, reversed_v.action)
        self.assertEqual(forward.action, rotated_v.action)
        self.assertEqual(forward.winning_rule_id, "RULE-TOP-EMBARGO")
        self.assertEqual(forward.winning_rule_id, reversed_v.winning_rule_id)

    def test_half_open_utc_window_boundary_exclusion(self) -> None:
        rule = QuarantineRule(
            rule_id="RULE-WIN",
            sea_area="SGW",
            cultivar="*",
            action=QuarantineAction.EMBARGO_BAN,
            priority_tier=100,
            max_sst_c=20.0,
            max_pst_ug_100g=80.0,
            max_algal_cells_per_l=50000,
            effective_from_utc="2026-12-01T00:00:00Z",
            effective_until_utc="2026-12-02T00:00:00Z",
        )
        at_start = LotTelemetry("L1", "SGW", "HJ-901", 11.0, 5.0, 1000, "2026-12-01T08:00:00+08:00")
        at_end = LotTelemetry("L1", "SGW", "HJ-901", 11.0, 5.0, 1000, "2026-12-02T00:00:00Z")

        v_start = self.gate.screen_one(at_start, [rule])
        v_end = self.gate.screen_one(at_end, [rule])
        self.assertTrue(v_start.blocked)
        self.assertFalse(v_end.blocked)
        self.assertEqual(v_end.action, QuarantineAction.ALLOW)

    def test_toxin_and_algal_cell_thresholds_trigger_block(self) -> None:
        rule = QuarantineRule(
            rule_id="RULE-PST",
            sea_area="SGW",
            cultivar="*",
            action=QuarantineAction.TOXIN_OVERLIMIT,
            priority_tier=85,
            max_sst_c=16.5,
            max_pst_ug_100g=65.0,
            max_algal_cells_per_l=35000,
            effective_from_utc="2026-11-01T00:00:00Z",
            effective_until_utc="2027-01-01T00:00:00Z",
        )
        toxic_lot = LotTelemetry("L-TOX", "SGW", "HJ-901", 12.0, 78.0, 12000, "2026-12-01T00:00:00Z")
        verdict = self.gate.screen_one(toxic_lot, [rule])
        self.assertTrue(verdict.blocked)
        self.assertEqual(verdict.action, QuarantineAction.TOXIN_OVERLIMIT)

    def test_thermal_bleach_cutoff_blocks_overtemp_lot(self) -> None:
        rule = QuarantineRule(
            rule_id="RULE-TEMP",
            sea_area="ZZD",
            cultivar="DF-2",
            action=QuarantineAction.THERMAL_BLEACH_CUTOFF,
            priority_tier=70,
            max_sst_c=14.8,
            max_pst_ug_100g=80.0,
            max_algal_cells_per_l=40000,
            effective_from_utc="2026-11-01T00:00:00Z",
            effective_until_utc="2027-01-01T00:00:00Z",
        )
        hot_lot = LotTelemetry("L-HOT", "ZZD", "DF-2", 15.1, 10.0, 3000, "2026-12-01T00:00:00Z")
        verdict = self.gate.screen_one(hot_lot, [rule])
        self.assertTrue(verdict.blocked)
        self.assertEqual(verdict.action, QuarantineAction.THERMAL_BLEACH_CUTOFF)

    def test_config_hash_cache_hit_and_invalidation(self) -> None:
        lot = LotTelemetry("L-C", "SGW", "HJ-901", 11.0, 10.0, 2000, "2026-12-01T00:00:00Z")
        first = self.gate.screen_one(lot, [], config_hash="hash-1")
        second = self.gate.screen_one(lot, [], config_hash="hash-1")
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)

        cleared = self.gate.invalidate_cache("hash-2")
        self.assertEqual(cleared, 1)
        third = self.gate.screen_one(lot, [], config_hash="hash-2")
        self.assertFalse(third.cache_hit)
        self.assertEqual(third.config_hash, "hash-2")

    def test_batch_screening_partitions_allowed_and_blocked(self) -> None:
        rule = QuarantineRule(
            rule_id="RULE-GWU",
            sea_area="GWU",
            cultivar="*",
            action=QuarantineAction.EMBARGO_BAN,
            priority_tier=100,
            max_sst_c=19.0,
            max_pst_ug_100g=80.0,
            max_algal_cells_per_l=50000,
            effective_from_utc="2026-11-01T00:00:00Z",
            effective_until_utc="2027-01-01T00:00:00Z",
        )
        lots = [
            LotTelemetry("LOT-SAFE", "SGW", "HJ-901", 11.5, 10.0, 3000, "2026-12-01T00:00:00Z"),
            LotTelemetry("LOT-BAN", "GWU", "ZK-1", 19.5, 95.0, 70000, "2026-12-01T00:00:00Z"),
        ]
        report = self.gate.screen_batch(lots, [rule])
        self.assertEqual(report.allowed_ids, ("LOT-SAFE",))
        self.assertEqual(len(report.blocked_verdicts), 1)
        self.assertEqual(report.blocked_verdicts[0].curtain_id, "LOT-BAN")


if __name__ == "__main__":
    unittest.main()
