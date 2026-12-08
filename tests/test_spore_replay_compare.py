"""Tests for two-policy offline replay, checkpoint resume, withdrawal fan-out, and safe shadow writes."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from kelp_spore_recall.pipeline import KelpSporePipeline
from kelp_spore_recall.quarantine_wal import QuarantineWalStore
from kelp_spore_recall.redtide_rule_hub.service import RedtideRuleHubService
from kelp_spore_recall.spore_replay_compare import (
    ConclusionStatus,
    ReplayArm,
    ReplayOutcomeStatus,
    ReplayRunRequest,
    ReplayRunStatus,
    ReplayWalStore,
    RunUsableScope,
    SporeReplayCompareService,
    WithdrawalMessage,
)
from kelp_spore_recall.spore_replay_compare.service import survival_record_id_for_lot

CONFIG_DIR = Path(__file__).resolve().parents[1] / "configs"
SAMPLE_DIR = Path(__file__).resolve().parents[1] / "sample_data"
BASELINE_POLICY_PATH = CONFIG_DIR / "kelp_policy.json"
CANDIDATE_POLICY_PATH = CONFIG_DIR / "kelp_policy_candidate.json"
HISTORY_PATH = SAMPLE_DIR / "historical_dispatch_requests.json"
WITHDRAWAL_PATH = SAMPLE_DIR / "survival_withdrawals.json"


def _load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


class _ReplayHarness:
    """Build an isolated replay service with a fresh production-like policy store and frozen snapshots."""

    def __init__(self, tmp_dir: Path) -> None:
        self.tmp_dir = tmp_dir
        self.policy_store = QuarantineWalStore(tmp_dir / "policy.sqlite")
        self.rule_hub = RedtideRuleHubService(
            store=self.policy_store, seed_policy_path=BASELINE_POLICY_PATH
        )
        catalog = [
            _lot(**item) for item in _load_json(CONFIG_DIR / "nursery_curtains_seed.json")["curtains"]
        ]
        self.replay_store = ReplayWalStore(tmp_dir / "replay.sqlite")
        self.service = SporeReplayCompareService(
            replay_store=self.replay_store,
            catalog=catalog,
            source_policy_store=self.policy_store,
        )
        self.requests = tuple(_load_json(HISTORY_PATH)["requests"])

    def close(self) -> None:
        self.service.close()
        self.policy_store.close()

    def baseline_snapshot(self):
        return self.service.snapshot_policy_revision(ReplayArm.BASELINE, 1)

    def candidate_snapshot(self):
        payload = _load_json(CANDIDATE_POLICY_PATH)
        return self.service.snapshot_policy_payload(ReplayArm.CANDIDATE, payload)

    def run_request(self, run_id: str = "RUN-1", top_k: int = 8) -> ReplayRunRequest:
        return ReplayRunRequest(
            run_id=run_id,
            requests=self.requests,
            baseline_snapshot=self.baseline_snapshot(),
            candidate_snapshot=self.candidate_snapshot(),
            top_k=top_k,
            eval_k=3,
        )


def _lot(**kwargs):
    from kelp_spore_recall.kelp_multi_recall.contracts import SporeCurtainLot

    return SporeCurtainLot.from_mapping(kwargs)


class TestReplayShadowSafetyAndSnapshots(unittest.TestCase):
    def test_replay_completes_with_two_distinct_pinned_arms(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            harness = _ReplayHarness(Path(tmp))
            try:
                report = harness.service.start_or_resume_run(harness.run_request())
                self.assertEqual(report.status, ReplayRunStatus.COMPLETED)
                self.assertEqual(report.processed_requests, len(harness.requests))
                self.assertEqual(report.pending_requests, 0)
                baseline_hashes = {o.config_hash for o in report.arm_outcomes if o.arm == ReplayArm.BASELINE}
                candidate_hashes = {o.config_hash for o in report.arm_outcomes if o.arm == ReplayArm.CANDIDATE}
                self.assertEqual(len(baseline_hashes), 1)
                self.assertEqual(len(candidate_hashes), 1)
                self.assertNotEqual(baseline_hashes.pop(), candidate_hashes.pop())
                self.assertGreater(len(report.sea_area_comparisons), 0)
            finally:
                harness.close()

    def test_replay_never_writes_production_ledger_or_mutates_quotas(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            pipe = KelpSporePipeline(
                db_path=tmp_path / "prod.sqlite", config_dir=CONFIG_DIR
            )
            try:
                replay_service = pipe.build_replay_service(tmp_path / "replay.sqlite")
                baseline = replay_service.snapshot_policy_revision(ReplayArm.BASELINE, 1)
                candidate_payload = _load_json(CANDIDATE_POLICY_PATH)
                candidate = replay_service.snapshot_policy_payload(ReplayArm.CANDIDATE, candidate_payload)
                requests = tuple(_load_json(HISTORY_PATH)["requests"])
                before_availability = {lot.curtain_id: lot.available_curtains for lot in pipe.catalog}
                ledger_before = len(pipe.dispatch_log.list_records(limit=1000))

                replay_service.start_or_resume_run(
                    ReplayRunRequest(
                        run_id="SAFE-1",
                        requests=requests,
                        baseline_snapshot=baseline,
                        candidate_snapshot=candidate,
                    )
                )

                ledger_after = len(pipe.dispatch_log.list_records(limit=1000))
                after_availability = {lot.curtain_id: lot.available_curtains for lot in pipe.catalog}
                self.assertEqual(ledger_before, ledger_after)
                self.assertEqual(before_availability, after_availability)
                self.assertTrue(pipe.dispatch_log.verify_chain().valid)
                # Replay WAL is a physically separate database file.
                self.assertTrue((tmp_path / "replay.sqlite").is_file())
            finally:
                pipe.close()

    def test_online_rollback_does_not_change_frozen_replay_results(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            harness = _ReplayHarness(Path(tmp))
            try:
                # Publish a second revision online, then roll back to revision 1 (creates revision 3).
                rev2_payload = dict(harness.rule_hub.active_policy()["payload"])
                rev2_payload["policy_id"] = "online-rev2"
                rev2_payload["ood_energy_cutoff"] = -0.5
                from kelp_spore_recall.redtide_rule_hub.contracts import (
                    RulePublishRequest,
                    RuleRollbackRequest,
                )

                harness.rule_hub.publish(RulePublishRequest(expected_revision=1, policy_payload=rev2_payload))
                run_request = harness.run_request("PINNED-1")
                first_report = harness.service.start_or_resume_run(run_request)
                first_outcomes = [(o.arm.value, o.request_id, o.config_hash, o.status.value)
                                  for o in first_report.arm_outcomes]

                harness.rule_hub.rollback(RuleRollbackRequest(expected_revision=2, target_revision=1))
                second_report = harness.service.start_or_resume_run(run_request)
                second_outcomes = [(o.arm.value, o.request_id, o.config_hash, o.status.value)
                                   for o in second_report.arm_outcomes]
                self.assertEqual(first_outcomes, second_outcomes)
                # Snapshot hashes remain the original pinned values, never the rolled-back pointer.
                self.assertEqual(
                    second_report.baseline_snapshot.config_hash,
                    run_request.baseline_snapshot.config_hash,
                )
            finally:
                harness.close()


class TestReplayCheckpointResume(unittest.TestCase):
    def test_resume_skips_completed_outcomes_and_finishes_remaining(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            harness = _ReplayHarness(tmp_path)
            try:
                run_request = harness.run_request("RESUME-1")
                partial_requests = run_request.requests[:3]
                partial = ReplayRunRequest(
                    run_id=run_request.run_id,
                    requests=partial_requests,
                    baseline_snapshot=run_request.baseline_snapshot,
                    candidate_snapshot=run_request.candidate_snapshot,
                    top_k=run_request.top_k,
                    eval_k=run_request.eval_k,
                )
                partial_report = harness.service.start_or_resume_run(partial)
                self.assertEqual(partial_report.processed_requests, 3)
                self.assertEqual(partial_report.status, ReplayRunStatus.COMPLETED)

                # Reopen the replay WAL from disk to simulate a process restart after interruption.
                harness.service.close()
                restarted_store = ReplayWalStore(tmp_path / "replay.sqlite")
                restarted = SporeReplayCompareService(
                    replay_store=restarted_store,
                    catalog=harness.service._catalog,
                    source_policy_store=harness.policy_store,
                )
                full_report = restarted.start_or_resume_run(run_request)
                self.assertEqual(full_report.processed_requests, len(run_request.requests))
                self.assertEqual(full_report.status, ReplayRunStatus.COMPLETED)
                # Each (arm, request) pair exists exactly once despite two runs.
                all_outcomes = full_report.arm_outcomes
                keys = [(o.arm, o.request_id) for o in all_outcomes]
                self.assertEqual(len(keys), len(set(keys)))
                self.assertEqual(len(all_outcomes), 2 * len(run_request.requests))
                restarted.close()
            finally:
                harness.close()

    def test_dirty_intake_request_is_checkpointed_as_rejected_not_raised(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            harness = _ReplayHarness(Path(tmp))
            try:
                report = harness.service.start_or_resume_run(harness.run_request("DIRTY-1"))
                dirty = [o for o in report.arm_outcomes if o.request_id == "HIST-DIRTY-01"]
                self.assertEqual(len(dirty), 2)
                for outcome in dirty:
                    self.assertEqual(outcome.status, ReplayOutcomeStatus.INTAKE_REJECTED)
                    self.assertEqual(outcome.error_code, "INVALID_TEMP_BOUND")
                    self.assertEqual(outcome.recalled_ids, ())
            finally:
                harness.close()


class TestWithdrawalFanOutAndUsableScope(unittest.TestCase):
    def test_withdrawn_survival_record_suspends_every_referencing_conclusion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            harness = _ReplayHarness(Path(tmp))
            try:
                # Selective top_k so one survival record fans out to a proper subset of sea areas.
                report = harness.service.start_or_resume_run(
                    harness.run_request("WITHDRAW-1", top_k=3)
                )
                self.assertEqual(report.usable_scope, RunUsableScope.FULLY_USABLE)
                self.assertEqual(report.suspended_sea_areas, ())

                target_record = survival_record_id_for_lot("LOT-SGW-901-A")
                updated = harness.service.register_withdrawal(
                    "WITHDRAW-1",
                    WithdrawalMessage(
                        survival_record_id=target_record,
                        withdrawn_at_utc="2026-12-03T09:20:00Z",
                        reason="sampling contamination",
                    ),
                )
                # Every conclusion (both arms, every area) citing the record is suspended by fan-out.
                affected_conclusions = [
                    c for c in (conc for area in updated.sea_area_comparisons for conc in area.conclusions)
                    if target_record in c.evidence_record_ids
                ]
                self.assertTrue(affected_conclusions)
                for conclusion in affected_conclusions:
                    self.assertEqual(conclusion.status, ConclusionStatus.SUSPENDED)
                    self.assertIn(target_record, conclusion.withdrawn_evidence_ids)
                # Areas not citing the withdrawn record stay usable; the report scope is partial.
                self.assertEqual(updated.suspended_sea_areas, ("LSH", "SGW", "SSA", "YTA"))
                self.assertEqual(updated.usable_sea_areas, ("GWU", "ZZD"))
                self.assertEqual(updated.usable_scope, RunUsableScope.PARTIALLY_USABLE)
            finally:
                harness.close()

    def test_late_withdrawal_after_completion_shrinks_usable_scope_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            harness = _ReplayHarness(tmp_path)
            try:
                run_id = "LATE-1"
                harness.service.start_or_resume_run(harness.run_request(run_id, top_k=3))
                messages = [
                    WithdrawalMessage.from_mapping(item)
                    for item in _load_json(WITHDRAWAL_PATH)["withdrawals"]
                ]
                first = harness.service.register_withdrawals(run_id, messages)
                withdrawal_count = first.withdrawal_count
                second = harness.service.register_withdrawals(run_id, messages)
                self.assertEqual(second.withdrawal_count, withdrawal_count)

                sgw_area = next(area for area in second.sea_area_comparisons if area.sea_area == "SGW")
                self.assertFalse(sgw_area.usable)
                self.assertIn("EVIDENCE_WITHDRAWN", sgw_area.usability_reason)
                # Unaffected sea areas remain available for nursery same-day decisions.
                unaffected = [area.sea_area for area in second.sea_area_comparisons if area.usable]
                self.assertIn("GWU", unaffected)
                self.assertNotIn("SGW", unaffected)
                self.assertEqual(second.usable_scope, RunUsableScope.PARTIALLY_USABLE)
            finally:
                harness.close()

    def test_single_evidence_record_can_back_multiple_sea_area_conclusions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            harness = _ReplayHarness(Path(tmp))
            try:
                report = harness.service.start_or_resume_run(
                    harness.run_request("FANOUT-1", top_k=3)
                )
                target = survival_record_id_for_lot("LOT-SGW-901-A")
                referencing_areas = {
                    area.sea_area
                    for area in report.sea_area_comparisons
                    for conc in area.conclusions
                    if target in conc.evidence_record_ids
                }
                self.assertGreaterEqual(len(referencing_areas), 2)
            finally:
                harness.close()


class TestSeaAreaComparisonAndAlignment(unittest.TestCase):
    def test_per_area_comparison_reuses_evaluator_and_reports_delta(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            harness = _ReplayHarness(Path(tmp))
            try:
                report = harness.service.start_or_resume_run(harness.run_request("COMPARE-1"))
                areas = {area.sea_area: area for area in report.sea_area_comparisons}
                self.assertIn("SGW", areas)
                sgw = areas["SGW"]
                self.assertEqual(sgw.alignment.k, 3)
                self.assertIn("allocated_total", sgw.delta)
                self.assertEqual(
                    sgw.delta["allocated_total"],
                    sgw.candidate.allocated_total - sgw.baseline.allocated_total,
                )
                for area in report.sea_area_comparisons:
                    self.assertEqual(area.baseline.requests, area.candidate.requests)
            finally:
                harness.close()

    def test_unwritable_replay_db_falls_back_to_memory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            blocker = Path(tmp) / "blocker_file"
            blocker.write_text("regular file blocks nested sqlite", encoding="utf-8")
            store = ReplayWalStore(blocker / "nested.sqlite")
            try:
                self.assertTrue(store.degraded_mode)
                self.assertIn("REPLAY_WAL_PATH_UNWRITABLE", store.degraded_reason or "")
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
