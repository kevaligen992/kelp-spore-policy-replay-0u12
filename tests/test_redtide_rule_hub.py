"""Unit tests for redtide_rule_hub WAL optimistic locking and cache invalidation broadcast."""

import tempfile
import unittest
from pathlib import Path

from kelp_spore_recall.frond_ips_calibrator import FrondIpsCalibratorService
from kelp_spore_recall.kelp_dispatch_log import KelpDispatchLogService
from kelp_spore_recall.quarantine_wal import QuarantineWalStore, StalePolicyRevisionError
from kelp_spore_recall.redtide_quarantine_gate import LotTelemetry, RedtideQuarantineGateService
from kelp_spore_recall.redtide_rule_hub import (
    RedtideRuleHubService,
    RulePublishRequest,
    RuleRollbackRequest,
)

POLICY_PATH = Path(__file__).resolve().parents[1] / "configs" / "kelp_policy.json"


class TestRedtideRuleHub(unittest.TestCase):
    def test_optimistic_lock_rejects_stale_revision(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = QuarantineWalStore(Path(tmp) / "hub.sqlite")
            try:
                hub = RedtideRuleHubService(store, seed_policy_path=POLICY_PATH)
                base_payload = dict(hub.active_policy()["payload"])
                base_payload["policy_id"] = "kelp-policy-rev2"
                outcome = hub.publish(RulePublishRequest(expected_revision=1, policy_payload=base_payload))
                self.assertEqual(outcome.active_revision, 2)

                stale_payload = dict(base_payload)
                stale_payload["policy_id"] = "kelp-policy-stale"
                with self.assertRaises(StalePolicyRevisionError) as ctx:
                    hub.publish(RulePublishRequest(expected_revision=1, policy_payload=stale_payload))
                self.assertEqual(ctx.exception.code, "STALE_REVISION_CONFLICT")
                self.assertEqual(hub.active_policy()["revision"], 2)
            finally:
                store.close()

    def test_publish_and_rollback_invalidate_downstream_caches(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = QuarantineWalStore(Path(tmp) / "broadcast.sqlite")
            try:
                hub = RedtideRuleHubService(store, seed_policy_path=POLICY_PATH)
                gate = RedtideQuarantineGateService()
                cal = FrondIpsCalibratorService()
                log = KelpDispatchLogService(store)
                hub.bind_downstream_services(quarantine_gate=gate, ips_calibrator=cal, dispatch_log=log)

                lot = LotTelemetry("L1", "SGW", "HJ-901", 11.5, 10.0, 2000, "2026-12-01T00:00:00Z")
                hash_v1 = hub.active_config_hash()
                gate.screen_one(lot, hub.active_rules(), config_hash=hash_v1)
                cal.calibrate_logits([3.0, 1.5], config_hash=hash_v1)
                log.summarize(config_hash=hash_v1)
                self.assertEqual(gate.cache_stats()["entries"], 1)
                self.assertEqual(cal.cache_stats()["entries"], 1)
                self.assertEqual(log.cache_stats()["entries"], 1)

                new_payload = dict(hub.active_policy()["payload"])
                new_payload["ood_energy_cutoff"] = -0.95
                pub_out = hub.publish(RulePublishRequest(expected_revision=1, policy_payload=new_payload))
                self.assertEqual(pub_out.invalidation_counts["redtide_quarantine_gate"], 1)
                self.assertEqual(pub_out.invalidation_counts["frond_ips_calibrator"], 1)
                self.assertEqual(pub_out.invalidation_counts["kelp_dispatch_log"], 1)
                self.assertEqual(gate.active_config_hash, pub_out.active_config_hash)
                self.assertEqual(cal.active_config_hash, pub_out.active_config_hash)
                self.assertEqual(log.active_config_hash, pub_out.active_config_hash)

                hash_v2 = pub_out.active_config_hash
                gate.screen_one(lot, hub.active_rules(), config_hash=hash_v2)
                cal.calibrate_logits([3.0, 1.5], config_hash=hash_v2)
                log.summarize(config_hash=hash_v2)
                rb_out = hub.rollback(RuleRollbackRequest(expected_revision=2, target_revision=1))
                self.assertEqual(rb_out.active_revision, 3)
                self.assertEqual(rb_out.active_config_hash, hash_v1)
                self.assertEqual(rb_out.invalidation_counts["redtide_quarantine_gate"], 1)
                self.assertEqual(rb_out.invalidation_counts["frond_ips_calibrator"], 1)
                self.assertEqual(rb_out.invalidation_counts["kelp_dispatch_log"], 1)
            finally:
                store.close()

    def test_unwritable_path_blocker_file_falls_back_gracefully(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "blocker_file"
            blocker.write_text("blocks directory creation", encoding="utf-8")
            store = QuarantineWalStore(blocker / "nested.sqlite")
            try:
                self.assertTrue(store.degraded_mode)
                self.assertIn("WAL_PATH_UNWRITABLE", store.degraded_reason or "")
                hub = RedtideRuleHubService(store, seed_policy_path=POLICY_PATH)
                self.assertEqual(hub.active_policy()["revision"], 1)
                payload = dict(hub.active_policy()["payload"])
                payload["ood_energy_cutoff"] = -1.05
                out = hub.publish(RulePublishRequest(expected_revision=1, policy_payload=payload))
                self.assertTrue(out.degraded_wal)
                self.assertEqual(out.active_revision, 2)
            finally:
                store.close()

    def test_rollback_advances_revision_monotonically_with_parent_link(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = QuarantineWalStore(Path(tmp) / "mono.sqlite")
            try:
                hub = RedtideRuleHubService(store, seed_policy_path=POLICY_PATH)
                p2 = dict(hub.active_policy()["payload"])
                p2["calibration_temperature"] = 1.6
                hub.publish(RulePublishRequest(expected_revision=1, policy_payload=p2))
                rb = hub.rollback(RuleRollbackRequest(expected_revision=2, target_revision=1))
                self.assertEqual(rb.active_revision, 3)
                summaries = hub.list_revision_summaries()
                self.assertEqual([s.revision for s in summaries], [1, 2, 3])
                self.assertEqual(summaries[-1].parent_revision, 1)
            finally:
                store.close()

    def test_invalid_half_open_rule_window_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = QuarantineWalStore(Path(tmp) / "win.sqlite")
            try:
                hub = RedtideRuleHubService(store, seed_policy_path=POLICY_PATH)
                bad_payload = dict(hub.active_policy()["payload"])
                bad_payload["default_rules"] = [
                    {
                        "rule_id": "RULE-BAD-WIN",
                        "sea_area": "SGW",
                        "cultivar": "*",
                        "action": "EMBARGO_BAN",
                        "priority_tier": 90,
                        "max_sst_c": 16.0,
                        "max_pst_ug_100g": 50.0,
                        "max_algal_cells_per_l": 20000,
                        "effective_from_utc": "2026-12-10T00:00:00Z",
                        "effective_until_utc": "2026-12-01T00:00:00Z",
                    }
                ]
                with self.assertRaises(ValueError):
                    hub.publish(RulePublishRequest(expected_revision=1, policy_payload=bad_payload))
            finally:
                store.close()

    def test_revision_history_preserves_audit_trail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = QuarantineWalStore(Path(tmp) / "hist.sqlite")
            try:
                hub = RedtideRuleHubService(store, seed_policy_path=POLICY_PATH)
                p2 = dict(hub.active_policy()["payload"])
                p2["policy_id"] = "kelp-policy-winter"
                hub.publish(RulePublishRequest(expected_revision=1, policy_payload=p2, published_by="inspector-li"))
                summaries = hub.list_revision_summaries()
                self.assertEqual(len(summaries), 2)
                self.assertEqual(summaries[1].published_by, "inspector-li")
                self.assertEqual(summaries[1].policy_id, "kelp-policy-winter")
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
