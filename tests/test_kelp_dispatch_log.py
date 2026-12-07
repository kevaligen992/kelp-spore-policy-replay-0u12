"""Unit tests for kelp_dispatch_log SHA-256 hash chain, cache, and atomic export."""

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from kelp_spore_recall.kelp_dispatch_log import KelpDispatchLogService
from kelp_spore_recall.quarantine_wal import GENESIS_CHAIN_HASH, QuarantineWalStore


class TestKelpDispatchLog(unittest.TestCase):
    def test_hash_chain_links_consecutive_records(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = QuarantineWalStore(Path(tmp) / "chain.sqlite")
            try:
                log = KelpDispatchLogService(store, active_config_hash="cfg-1")
                r1 = log.record_dispatch("SGW", "HJ-901", "cfg-1", "DISPATCH_APPROVED", 20, {"batch": 1})
                r2 = log.record_dispatch("ZZD", "DF-2", "cfg-1", "DISPATCH_APPROVED", 15, {"batch": 2})
                self.assertEqual(r1.prev_hash, GENESIS_CHAIN_HASH)
                self.assertEqual(r2.prev_hash, r1.entry_hash)
                report = log.verify_chain()
                self.assertTrue(report.valid)
                self.assertEqual(report.checked_count, 2)
                self.assertEqual(report.head_hash, r2.entry_hash)
            finally:
                store.close()

    def test_tampered_record_detected_by_verify_chain(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "tamper.sqlite"
            store = QuarantineWalStore(db_path)
            try:
                log = KelpDispatchLogService(store, active_config_hash="cfg-1")
                log.record_dispatch("SGW", "HJ-901", "cfg-1", "DISPATCH_APPROVED", 20, {"note": "orig"})
                log.record_dispatch("LSH", "B013", "cfg-1", "DISPATCH_APPROVED", 12, {"note": "second"})

                with sqlite3.connect(str(db_path)) as raw_conn:
                    raw_conn.execute(
                        "UPDATE dispatch_chain_entries SET total_allocated = 999 WHERE seq_no = 1"
                    )
                    raw_conn.commit()

                report = log.verify_chain()
                self.assertFalse(report.valid)
                self.assertEqual(report.broken_seq, 1)
                self.assertIn("ENTRY_HASH_TAMPERED", report.reason)
            finally:
                store.close()

    def test_atomic_export_creates_valid_json_without_temp_residue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            store = QuarantineWalStore(tmp_dir / "export.sqlite")
            try:
                log = KelpDispatchLogService(store, active_config_hash="cfg-exp")
                log.record_dispatch("SGW", "HJ-901", "cfg-exp", "DISPATCH_APPROVED", 37, {"ok": True})
                export_file = tmp_dir / "out" / "ledger_snapshot.json"
                receipt = log.export_ledger_atomic(export_file)
                self.assertTrue(export_file.is_file())
                self.assertEqual(receipt.record_count, 1)
                self.assertTrue(receipt.chain_valid)
                parsed = json.loads(export_file.read_text(encoding="utf-8"))
                self.assertEqual(len(parsed["records"]), 1)
                leftover_tmps = list((tmp_dir / "out").glob("*.tmp"))
                self.assertEqual(leftover_tmps, [])
            finally:
                store.close()

    def test_summary_cache_hits_and_config_hash_invalidation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = QuarantineWalStore(Path(tmp) / "cache.sqlite")
            try:
                log = KelpDispatchLogService(store, active_config_hash="cfg-a")
                log.record_dispatch("SGW", "HJ-901", "cfg-a", "DISPATCH_APPROVED", 10, {})
                first = log.summarize(config_hash="cfg-a")
                second = log.summarize(config_hash="cfg-a")
                self.assertFalse(first.cache_hit)
                self.assertTrue(second.cache_hit)
                self.assertEqual(first.total_allocated_curtains, 10)

                cleared = log.invalidate_cache("cfg-b")
                self.assertEqual(cleared, 1)
                third = log.summarize(config_hash="cfg-b")
                self.assertFalse(third.cache_hit)
            finally:
                store.close()

    def test_sea_area_filter_returns_matching_records(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = QuarantineWalStore(Path(tmp) / "filter.sqlite")
            try:
                log = KelpDispatchLogService(store, active_config_hash="cfg-f")
                log.record_dispatch("SGW", "HJ-901", "cfg-f", "DISPATCH_APPROVED", 10, {})
                log.record_dispatch("GWU", "ZK-1", "cfg-f", "ALL_QUARANTINED", 0, {})
                gwu_only = log.list_records(sea_area="gwu")
                self.assertEqual(len(gwu_only), 1)
                self.assertEqual(gwu_only[0].verdict, "ALL_QUARANTINED")
            finally:
                store.close()

    def test_empty_ledger_verifies_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = QuarantineWalStore(Path(tmp) / "empty.sqlite")
            try:
                log = KelpDispatchLogService(store)
                report = log.verify_chain()
                self.assertTrue(report.valid)
                self.assertEqual(report.checked_count, 0)
                self.assertEqual(report.reason, "EMPTY_CHAIN")
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
