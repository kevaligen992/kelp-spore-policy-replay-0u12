"""End-to-end orchestration pipeline for kelp spore-curtain recall, quarantine, calibration, and dispatch."""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any

from kelp_spore_recall.curtain_quota_mixer.contracts import QuotaAllocationPlan
from kelp_spore_recall.curtain_quota_mixer.service import CurtainQuotaMixerService
from kelp_spore_recall.frond_ips_calibrator.service import FrondIpsCalibratorService
from kelp_spore_recall.kelp_dispatch_log.service import KelpDispatchLogService
from kelp_spore_recall.kelp_multi_recall.contracts import RecallFusionConfig, SporeCurtainLot
from kelp_spore_recall.kelp_multi_recall.service import KelpMultiRecallService
from kelp_spore_recall.quarantine_wal import QuarantineWalStore
from kelp_spore_recall.redtide_quarantine_gate.contracts import LotTelemetry, QuarantineRule
from kelp_spore_recall.redtide_quarantine_gate.service import RedtideQuarantineGateService
from kelp_spore_recall.redtide_rule_hub.service import RedtideRuleHubService
from kelp_spore_recall.spore_query_intake.contracts import SporeIntakeValidationError
from kelp_spore_recall.spore_query_intake.service import SporeQueryIntakeService
from kelp_spore_recall.spore_recall_eval.service import SporeRecallEvalService
from kelp_spore_recall.spore_replay_compare.service import SporeReplayCompareService
from kelp_spore_recall.spore_replay_compare.store import ReplayWalStore


def resolve_default_paths() -> tuple[Path, Path]:
    """Locate configs directory and default SQLite WAL path from environment or package root."""
    pkg_root = Path(__file__).resolve().parents[2]
    config_dir = Path(os.environ.get("KELP_CONFIG_DIR", str(pkg_root / "configs")))
    db_path = Path(os.environ.get("KELP_QUARANTINE_DB", "/tmp/kelp_quarantine.sqlite"))
    return config_dir, db_path


class KelpSporePipeline:
    """Coordinates intake, multi-channel recall, red-tide gate, IPS calibrator, mixer, and ledger."""

    def __init__(
        self,
        db_path: str | Path | None = None,
        config_dir: str | Path | None = None,
    ) -> None:
        default_cfg_dir, default_db_path = resolve_default_paths()
        self.config_dir = Path(config_dir) if config_dir is not None else default_cfg_dir
        self.store = QuarantineWalStore(db_path if db_path is not None else default_db_path)

        policy_path = self.config_dir / "kelp_policy.json"
        seed_path = self.config_dir / "nursery_curtains_seed.json"

        self.catalog: tuple[SporeCurtainLot, ...] = self._load_catalog(seed_path)
        self.intake = SporeQueryIntakeService()
        self.multi_recall = KelpMultiRecallService(self.catalog)
        self.quarantine_gate = RedtideQuarantineGateService()
        self.ips_calibrator = FrondIpsCalibratorService()
        self.quota_mixer = CurtainQuotaMixerService()
        self.dispatch_log = KelpDispatchLogService(self.store)
        self.rule_hub = RedtideRuleHubService(
            store=self.store,
            seed_policy_path=policy_path if policy_path.is_file() else None,
        )
        self.rule_hub.bind_downstream_services(
            quarantine_gate=self.quarantine_gate,
            ips_calibrator=self.ips_calibrator,
            dispatch_log=self.dispatch_log,
        )
        self.evaluator = SporeRecallEvalService()
        self._replay_services: dict[str, SporeReplayCompareService] = {}

    @staticmethod
    def _load_catalog(seed_path: Path) -> tuple[SporeCurtainLot, ...]:
        if not seed_path.is_file():
            return ()
        raw = json.loads(seed_path.read_text(encoding="utf-8"))
        return tuple(SporeCurtainLot.from_mapping(item) for item in raw.get("curtains", []))

    def close(self) -> None:
        for replay_service in self._replay_services.values():
            replay_service.close()
        self._replay_services.clear()
        self.store.close()

    def build_replay_service(self, replay_db_path: str | Path) -> SporeReplayCompareService:
        """Build an isolated two-policy replay service backed by its own replay WAL.

        The production policy store is passed only as a read-only source for freezing revision
        snapshots; the replay service never writes to it, the dispatch ledger, or catalog quotas.
        """
        replay_db_path = str(replay_db_path)
        existing = self._replay_services.get(replay_db_path)
        if existing is not None:
            return existing
        replay_store = ReplayWalStore(replay_db_path)
        service = SporeReplayCompareService(
            replay_store=replay_store,
            catalog=self.catalog,
            source_policy_store=self.store,
        )
        self._replay_services[replay_db_path] = service
        return service

    def dispatch_request(
        self,
        raw_payload: dict[str, Any],
        top_k: int = 8,
        channel_scales: tuple[float, float, float] = (1.0, 1.0, 1.0),
    ) -> dict[str, Any]:
        """Execute full mariculture recall, quarantine screening, calibration, and quota allocation."""
        query = self.intake.normalize(raw_payload)
        active_policy = self.rule_hub.active_policy()
        cfg_hash = str(active_policy["config_hash"])
        policy_body = active_policy["payload"]
        rules = self.rule_hub.active_rules()
        cal_params = self.rule_hub.active_calibration_params()

        fusion_cfg = RecallFusionConfig(
            rrf_k=int(policy_body.get("rrf_k", 60)),
            rrf_weight=float(policy_body.get("rrf_weight", 0.58)),
            zscore_weight=float(policy_body.get("zscore_weight", 0.42)),
            top_k=max(1, int(top_k)),
            channel_scales=channel_scales,
        )
        recall_result = self.multi_recall.recall(query=query, config=fusion_cfg)

        telemetry_lots = [
            LotTelemetry(
                curtain_id=cand.lot.curtain_id,
                sea_area=cand.lot.sea_area,
                cultivar=cand.lot.cultivar,
                sst_c=cand.lot.sst_c,
                pst_ug_100g=cand.lot.pst_ug_100g,
                algal_cells_per_l=cand.lot.algal_cells_per_l,
                observed_at_utc=query.observed_at_utc,
            )
            for cand in recall_result.candidates
        ]
        gate_report = self.quarantine_gate.screen_batch(telemetry_lots, rules, config_hash=cfg_hash)
        allowed_set = set(gate_report.allowed_ids)
        allowed_candidates = [
            cand for cand in recall_result.candidates if cand.lot.curtain_id in allowed_set
        ]

        calibration = self.ips_calibrator.calibrate_candidates(
            query_sst_c=query.sst_c,
            candidates=allowed_candidates,
            params=cal_params,
            config_hash=cfg_hash,
        )

        if calibration.ood_rejected or not calibration.candidates:
            quota_plan = QuotaAllocationPlan(
                requested_total=query.requested_quota,
                effective_target_total=0,
                allocated_total=0,
                unfulfilled_shortfall=query.requested_quota,
                conservation_verified=True,
                lines=(),
            )
            verdict = "OOD_REJECTED" if calibration.ood_rejected else "ALL_QUARANTINED"
        else:
            quota_plan = self.quota_mixer.allocate_from_calibrated(
                requested_total=query.requested_quota,
                calibrated_candidates=calibration.candidates,
            )
            verdict = "DISPATCH_APPROVED"

        ledger_record = self.dispatch_log.record_dispatch(
            sea_area=query.sea_area_code,
            cultivar=query.cultivar_code,
            config_hash=cfg_hash,
            verdict=verdict,
            total_allocated=quota_plan.allocated_total,
            body={
                "request_id": query.request_id,
                "allowed_ids": list(gate_report.allowed_ids),
                "blocked_ids": [b.curtain_id for b in gate_report.blocked_verdicts],
                "free_energy": round(calibration.free_energy, 6),
                "allocated_total": quota_plan.allocated_total,
            },
        )

        return {
            "verdict": verdict,
            "config_hash": cfg_hash,
            "revision": active_policy["revision"],
            "degraded_wal": self.store.degraded_mode,
            "normalized_query": query.to_dict(),
            "recall": recall_result.to_dict(),
            "quarantine": gate_report.to_dict(),
            "calibration": calibration.to_dict(),
            "quota_plan": quota_plan.to_dict(),
            "ledger_entry": ledger_record.to_dict(),
        }

    def screen_quarantine_payload(self, raw_payload: dict[str, Any]) -> dict[str, Any]:
        """Run standalone quarantine priority arbitration on explicit telemetry and optional rules."""
        raw_lots = raw_payload.get("lots")
        if not isinstance(raw_lots, list) or not raw_lots:
            raise ValueError("MISSING_LOTS: lots list is required")
        lots = [LotTelemetry.from_mapping(item) for item in raw_lots]
        raw_rules = raw_payload.get("rules")
        rules = (
            [QuarantineRule.from_mapping(r) for r in raw_rules]
            if isinstance(raw_rules, list)
            else self.rule_hub.active_rules()
        )
        cfg_hash = self.rule_hub.active_config_hash()
        report = self.quarantine_gate.screen_batch(lots, rules, config_hash=cfg_hash)
        return report.to_dict()

    def run_demo_scenarios(self) -> dict[str, Any]:
        """Run canonical clean, red-tide embargo, and OOD rejection demonstrations."""
        clean_res = self.dispatch_request(
            {
                "request_id": "DEMO-SGW-CLEAN",
                "sea_area": "荣成桑沟湾",
                "cultivar": "HJ-901",
                "sst_c": 11.4,
                "salinity_psu": 31.4,
                "raft_depth_m": 5.0,
                "requested_quota": 37,
                "observed_at": "2026-12-01T10:00:00+08:00",
                "keywords": ["deep-raft", "high-yield", "rongcheng"],
            }
        )
        ood_res = self.dispatch_request(
            {
                "request_id": "DEMO-OOD-WARM",
                "sea_area": "YTA",
                "cultivar": "ZK-1",
                "sst_c": 26.8,
                "salinity_psu": 38.5,
                "raft_depth_m": 1.5,
                "requested_quota": 12,
                "observed_at": "2026-12-01T08:00:00Z",
                "keywords": ["tropical-warm-reef"],
            }
        )
        chain_check = self.dispatch_log.verify_chain().to_dict()
        return {
            "clean_dispatch": clean_res,
            "ood_rejection": ood_res,
            "chain_verification": chain_check,
        }

    def run_degraded_scenarios(self, sample_dir: str | Path | None = None) -> dict[str, Any]:
        """Exercise dirty mariculture requests, conflicting rule order, and unwritable WAL fallback."""
        base = Path(sample_dir) if sample_dir is not None else self.config_dir.parent / "sample_data"
        dirty_req_path = base / "nursery_requests_dirty.json"
        conflict_path = base / "redtide_rules_conflicting.json"
        eval_path = base / "spore_eval_slices.json"

        request_outcomes: list[dict[str, Any]] = []
        if dirty_req_path.is_file():
            raw_reqs = json.loads(dirty_req_path.read_text(encoding="utf-8")).get("requests", [])
            for item in raw_reqs:
                req_id = str(item.get("request_id", "UNKNOWN"))
                try:
                    res = self.dispatch_request(item)
                    request_outcomes.append({"request_id": req_id, "status": res["verdict"], "allocated": res["quota_plan"]["allocated_total"]})
                except SporeIntakeValidationError as exc:
                    request_outcomes.append({"request_id": req_id, "status": "INTAKE_REJECTED", **exc.to_dict()})

        conflict_verdict: dict[str, Any] = {}
        if conflict_path.is_file():
            conflict_doc = json.loads(conflict_path.read_text(encoding="utf-8"))
            rules = [QuarantineRule.from_mapping(r) for r in conflict_doc.get("unordered_rules", [])]
            probe = LotTelemetry.from_mapping(conflict_doc["probe_lot"])
            forward = self.quarantine_gate.screen_one(probe, rules, config_hash="degraded-probe")
            reverse = self.quarantine_gate.screen_one(probe, list(reversed(rules)), config_hash="degraded-probe")
            conflict_verdict = {
                "forward_action": forward.action.value,
                "reverse_action": reverse.action.value,
                "order_invariant": forward.action == reverse.action and forward.winning_rule_id == reverse.winning_rule_id,
                "winning_rule_id": forward.winning_rule_id,
            }

        eval_summary = self.evaluator.evaluate_json_file(eval_path).to_dict() if eval_path.is_file() else {}

        # Demonstrate unwritable WAL path fallback using a regular blocker file.
        with tempfile.TemporaryDirectory() as tmp_dir:
            blocker = Path(tmp_dir) / "blocker_file"
            blocker.write_text("regular file blocking nested sqlite creation", encoding="utf-8")
            fallback_store = QuarantineWalStore(blocker / "nested.sqlite")
            wal_fallback_info = {
                "requested_path": fallback_store.requested_path,
                "degraded_mode": fallback_store.degraded_mode,
                "degraded_reason": fallback_store.degraded_reason,
            }
            fallback_store.close()

        return {
            "dirty_request_outcomes": request_outcomes,
            "conflicting_rule_arbitration": conflict_verdict,
            "eval_summary": eval_summary,
            "wal_fallback_probe": wal_fallback_info,
        }
