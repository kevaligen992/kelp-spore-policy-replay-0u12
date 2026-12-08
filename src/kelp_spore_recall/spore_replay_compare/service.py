"""Two-policy offline replay service with frozen snapshots, resume, withdrawal fan-out, and area scope.

Safety model
------------
Replay is a *shadow* execution path. It reuses the same pure computation services as the live
pipeline (intake, multi-recall, quarantine gate, IPS calibrator, quota mixer) but:

* never calls ``KelpDispatchLogService.record_dispatch`` (the formal hash-chain ledger is untouched);
* never mutates ``SporeCurtainLot.available_curtains`` (formal quotas are untouched);
* owns a private quarantine gate / IPS calibrator so live policy cache invalidation cannot reach it;
* pins both arms to policy snapshots copied at run start, so an online rollback mid-run is irrelevant;
* checkpoints every per-request outcome into a separate replay WAL, making runs resumable.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from typing import Any, Sequence

from kelp_spore_recall.curtain_quota_mixer.service import CurtainQuotaMixerService
from kelp_spore_recall.frond_ips_calibrator.contracts import CalibrationParams
from kelp_spore_recall.frond_ips_calibrator.service import FrondIpsCalibratorService
from kelp_spore_recall.kelp_multi_recall.contracts import RecallFusionConfig, SporeCurtainLot
from kelp_spore_recall.kelp_multi_recall.service import KelpMultiRecallService
from kelp_spore_recall.quarantine_wal import QuarantineWalStore, compute_policy_hash
from kelp_spore_recall.redtide_quarantine_gate.contracts import LotTelemetry, QuarantineRule
from kelp_spore_recall.redtide_quarantine_gate.service import RedtideQuarantineGateService
from kelp_spore_recall.spore_query_intake.contracts import SporeIntakeValidationError
from kelp_spore_recall.spore_query_intake.service import SporeQueryIntakeService
from kelp_spore_recall.spore_recall_eval.contracts import EvalSliceInput, EvalSliceStatus
from kelp_spore_recall.spore_recall_eval.service import SporeRecallEvalService
from kelp_spore_recall.spore_replay_compare.contracts import (
    AreaArmSummary,
    ArmReplayOutcome,
    ConclusionStatus,
    EvalAlignment,
    PolicySnapshot,
    ReplayArm,
    ReplayOutcomeStatus,
    ReplayRunReport,
    ReplayRunRequest,
    ReplayRunStatus,
    RunUsableScope,
    SeaAreaComparison,
    SeaAreaConclusion,
    WithdrawalMessage,
)
from kelp_spore_recall.spore_replay_compare.store import ReplayWalStore


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def survival_record_id_for_lot(curtain_id: str) -> str:
    """Deterministic survival-record identifier backing one catalog lot's evidence."""
    return f"SURV-{curtain_id}"


class SporeReplayCompareService:
    """Replays one historical request batch under two frozen policies and judges report usability."""

    def __init__(
        self,
        replay_store: ReplayWalStore,
        catalog: Sequence[SporeCurtainLot],
        source_policy_store: QuarantineWalStore | None = None,
    ) -> None:
        self.store = replay_store
        self._catalog = tuple(catalog)
        self._source_policy_store = source_policy_store
        self.intake = SporeQueryIntakeService()
        self.recall = KelpMultiRecallService(self._catalog)
        # Private gate/calibrator: replay cache is fully isolated from live rule-hub broadcasts.
        self.gate = RedtideQuarantineGateService()
        self.calibrator = FrondIpsCalibratorService()
        self.quota_mixer = CurtainQuotaMixerService()
        self.evaluator = SporeRecallEvalService()

    def close(self) -> None:
        self.store.close()

    # -------------------------------------------------------- snapshot helpers
    def snapshot_policy_revision(self, arm: ReplayArm, revision: int) -> PolicySnapshot:
        """Freeze a policy revision from the source (production, read-only) policy store at run start."""
        if self._source_policy_store is None:
            raise ValueError("SOURCE_POLICY_STORE_UNAVAILABLE: cannot resolve revision without source store")
        row = self._source_policy_store.get_policy_revision(int(revision))
        if row is None:
            raise LookupError(f"POLICY_REVISION_NOT_FOUND:{revision}")
        return PolicySnapshot.from_policy_row(arm, row)

    def snapshot_policy_payload(
        self,
        arm: ReplayArm,
        payload: dict[str, Any],
        revision: int = 0,
        policy_id: str = "",
    ) -> PolicySnapshot:
        """Freeze an explicitly supplied policy payload (self-contained tests / offline bundles)."""
        body = dict(payload)
        resolved_revision = int(revision or body.get("revision", 0))
        resolved_policy_id = str(policy_id or body.get("policy_id", f"replay-{arm.value.lower()}-policy"))
        return PolicySnapshot(
            arm=arm,
            revision=resolved_revision,
            policy_id=resolved_policy_id,
            config_hash=compute_policy_hash(body),
            payload=body,
        )

    @staticmethod
    def _fusion_config(snapshot: PolicySnapshot, top_k: int, channel_scales: tuple[float, float, float]) -> RecallFusionConfig:
        body = snapshot.payload
        return RecallFusionConfig(
            rrf_k=int(body.get("rrf_k", 60)),
            rrf_weight=float(body.get("rrf_weight", 0.58)),
            zscore_weight=float(body.get("zscore_weight", 0.42)),
            top_k=max(1, int(top_k)),
            channel_scales=channel_scales,
        )

    @staticmethod
    def _rules(snapshot: PolicySnapshot) -> list[QuarantineRule]:
        return [QuarantineRule.from_mapping(item) for item in snapshot.payload.get("default_rules", [])]

    @staticmethod
    def _calibration_params(snapshot: PolicySnapshot) -> CalibrationParams:
        body = snapshot.payload
        return CalibrationParams(
            temperature=float(body.get("calibration_temperature", 1.25)),
            min_propensity=float(body.get("ips_min_propensity", 0.05)),
            ood_energy_cutoff=float(body.get("ood_energy_cutoff", -1.15)),
        )

    # ------------------------------------------------------------- run control
    def start_or_resume_run(self, request: ReplayRunRequest) -> ReplayRunReport:
        """Create (or resume) a replay run and execute every still-pending request under both arms."""
        run_id = request.run_id
        status = self.store.create_run(
            run_id=run_id,
            baseline_snapshot=request.baseline_snapshot,
            candidate_snapshot=request.candidate_snapshot,
            request_payloads=request.requests,
            top_k=request.top_k,
            eval_k=request.eval_k,
            channel_scales=request.channel_scales,
            created_by=request.created_by,
            created_at_utc=_utc_now(),
        )

        self.store.update_run_status(run_id, ReplayRunStatus.RUNNING, _utc_now())
        for seq_no, raw_request in enumerate(request.requests, start=1):
            request_id = str(raw_request.get("request_id", f"ROW-{seq_no}")).strip() or f"ROW-{seq_no}"
            for arm, snapshot in (
                (ReplayArm.BASELINE, request.baseline_snapshot),
                (ReplayArm.CANDIDATE, request.candidate_snapshot),
            ):
                # Checkpoint guard: a resumed run skips outcomes already durably replayed.
                if self.store.has_outcome(run_id, arm, request_id):
                    continue
                outcome = self._shadow_replay_one(
                    run_id=run_id,
                    arm=arm,
                    snapshot=snapshot,
                    raw_request=raw_request,
                    fallback_request_id=request_id,
                    top_k=request.top_k,
                    channel_scales=request.channel_scales,
                )
                self.store.save_outcome(outcome, seq_no=seq_no)

        processed_per_arm = self.store.count_outcomes(run_id, ReplayArm.BASELINE)
        total = len(request.requests)
        final_status = ReplayRunStatus.COMPLETED if processed_per_arm >= total else ReplayRunStatus.RUNNING
        self.store.update_run_status(run_id, final_status, _utc_now())
        self._rebuild_conclusions(run_id)
        return self.get_run_report(run_id)

    # ----------------------------------------------------------- shadow replay
    def _shadow_replay_one(
        self,
        run_id: str,
        arm: ReplayArm,
        snapshot: PolicySnapshot,
        raw_request: dict[str, Any],
        fallback_request_id: str,
        top_k: int,
        channel_scales: tuple[float, float, float],
    ) -> ArmReplayOutcome:
        """Recompute one request under a frozen snapshot without any production write side effects."""
        common: dict[str, Any] = {
            "run_id": run_id,
            "arm": arm,
            "config_hash": snapshot.config_hash,
            "revision": snapshot.revision,
        }
        try:
            query = self.intake.normalize(raw_request)
        except SporeIntakeValidationError as exc:
            return ArmReplayOutcome(
                **common,
                request_id=fallback_request_id,
                sea_area=str(raw_request.get("sea_area", "UNKNOWN")).upper()[:32] or "UNKNOWN",
                status=ReplayOutcomeStatus.INTAKE_REJECTED,
                recalled_ids=(),
                allowed_ids=(),
                blocked_ids=(),
                blocked_rule_ids=(),
                quota_plan_total=0,
                requested_quota=_safe_int(raw_request.get("requested_quota")),
                survival_evidence_ids=(),
                ood_rejected=False,
                free_energy=None,
                error_code=exc.code,
                error_message=exc.message,
            )

        recall_result = self.recall.recall(
            query=query,
            config=self._fusion_config(snapshot, top_k=top_k, channel_scales=channel_scales),
        )
        recalled_ids = tuple(cand.lot.curtain_id for cand in recall_result.candidates)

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
        gate_report = self.gate.screen_batch(
            telemetry_lots, self._rules(snapshot), config_hash=snapshot.config_hash
        )
        allowed_set = set(gate_report.allowed_ids)
        allowed_candidates = [
            cand for cand in recall_result.candidates if cand.lot.curtain_id in allowed_set
        ]
        blocked_ids = tuple(verdict.curtain_id for verdict in gate_report.blocked_verdicts)
        blocked_rule_ids = tuple(
            rule_id for verdict in gate_report.blocked_verdicts if (rule_id := verdict.winning_rule_id)
        )

        calibration = self.calibrator.calibrate_candidates(
            query_sst_c=query.sst_c,
            candidates=allowed_candidates,
            params=self._calibration_params(snapshot),
            config_hash=snapshot.config_hash,
        )

        if calibration.ood_rejected or not calibration.candidates:
            quota_plan = self.quota_mixer.allocate_from_calibrated(
                requested_total=0, calibrated_candidates=calibration.candidates
            )
            status = (
                ReplayOutcomeStatus.OOD_REJECTED
                if calibration.ood_rejected
                else ReplayOutcomeStatus.ALL_QUARANTINED
            )
        else:
            quota_plan = self.quota_mixer.allocate_from_calibrated(
                requested_total=query.requested_quota,
                calibrated_candidates=calibration.candidates,
            )
            status = ReplayOutcomeStatus.DISPATCH_APPROVED

        evidence_ids = tuple(
            sorted({survival_record_id_for_lot(cand.lot.curtain_id) for cand in recall_result.candidates})
        )

        return ArmReplayOutcome(
            **common,
            request_id=query.request_id,
            sea_area=query.sea_area_code,
            status=status,
            recalled_ids=recalled_ids,
            allowed_ids=tuple(gate_report.allowed_ids),
            blocked_ids=blocked_ids,
            blocked_rule_ids=blocked_rule_ids,
            quota_plan_total=quota_plan.allocated_total,
            requested_quota=query.requested_quota,
            survival_evidence_ids=evidence_ids,
            ood_rejected=calibration.ood_rejected,
            free_energy=calibration.free_energy,
        )

    # ------------------------------------------------------------ withdrawals
    def register_withdrawal(self, run_id: str, message: WithdrawalMessage) -> ReplayRunReport:
        """Apply a (possibly late) survival-record withdrawal and suspend every conclusion citing it."""
        self.store.get_run_row(run_id)  # raises ReplayRunNotFoundError when unknown
        self.store.record_withdrawal(run_id, message)
        self._rebuild_conclusions(run_id)
        return self.get_run_report(run_id)

    def register_withdrawals(self, run_id: str, messages: Sequence[WithdrawalMessage]) -> ReplayRunReport:
        self.store.get_run_row(run_id)
        for message in messages:
            self.store.record_withdrawal(run_id, message)
        self._rebuild_conclusions(run_id)
        return self.get_run_report(run_id)

    def _rebuild_conclusions(self, run_id: str) -> None:
        """Project per (sea_area, arm) conclusions from outcomes, applying withdrawal fan-out."""
        outcomes = self.store.load_outcomes(run_id)
        withdrawn = self.store.withdrawn_record_ids(run_id)

        grouped: dict[tuple[str, ReplayArm], list[ArmReplayOutcome]] = defaultdict(list)
        for outcome in outcomes:
            grouped[(outcome.sea_area, outcome.arm)].append(outcome)

        conclusions: list[SeaAreaConclusion] = []
        for (sea_area, arm), arm_outcomes in sorted(grouped.items()):
            request_ids = tuple(sorted({o.request_id for o in arm_outcomes}))
            evidence = tuple(sorted({eid for o in arm_outcomes for eid in o.survival_evidence_ids}))
            withdrawn_hits = tuple(sorted(set(evidence) & withdrawn))
            is_suspended = bool(withdrawn_hits)
            latest_withdrawn_at = None
            if is_suspended:
                latest_withdrawn_at = max(
                    msg.withdrawn_at_utc
                    for msg in self.store.load_withdrawals(run_id)
                    if msg.survival_record_id in set(withdrawn_hits)
                )
            conclusions.append(
                SeaAreaConclusion(
                    conclusion_id=f"CONC-{run_id}-{sea_area}-{arm.value}",
                    run_id=run_id,
                    sea_area=sea_area,
                    arm=arm,
                    status=ConclusionStatus.SUSPENDED if is_suspended else ConclusionStatus.ACTIVE,
                    request_ids=request_ids,
                    evidence_record_ids=evidence,
                    withdrawn_evidence_ids=withdrawn_hits,
                    withdrawn_at_utc=latest_withdrawn_at,
                )
            )
        self.store.replace_conclusions(run_id, conclusions)

    # ----------------------------------------------------------------- report
    def get_run_report(self, run_id: str) -> ReplayRunReport:
        row = self.store.get_run_row(run_id)
        baseline_snapshot, candidate_snapshot = self.store.load_snapshots(run_id)
        outcomes = self.store.load_outcomes(run_id)
        conclusions = self.store.load_conclusions(run_id)
        withdrawals = self.store.load_withdrawals(run_id)
        eval_k = int(row["eval_k"])
        total_requests = int(row["total_requests"])
        processed = self.store.count_outcomes(run_id, ReplayArm.BASELINE)

        comparisons = self._build_sea_area_comparisons(outcomes, conclusions, eval_k=eval_k)

        suspended_areas = tuple(
            sorted({c.sea_area for c in comparisons if not c.usable})
        )
        usable_areas = tuple(sorted(c.sea_area for c in comparisons if c.usable))
        if not comparisons:
            usable_scope = RunUsableScope.UNUSABLE
        elif not suspended_areas:
            usable_scope = RunUsableScope.FULLY_USABLE
        elif len(usable_areas) == 0:
            usable_scope = RunUsableScope.UNUSABLE
        else:
            usable_scope = RunUsableScope.PARTIALLY_USABLE

        return ReplayRunReport(
            run_id=run_id,
            status=ReplayRunStatus(str(row["status"])),
            top_k=int(row["top_k"]),
            eval_k=eval_k,
            total_requests=total_requests,
            processed_requests=processed,
            pending_requests=max(0, total_requests - processed),
            usable_scope=usable_scope,
            usable_sea_areas=usable_areas,
            suspended_sea_areas=suspended_areas,
            withdrawal_count=len(withdrawals),
            baseline_snapshot=baseline_snapshot,
            candidate_snapshot=candidate_snapshot,
            sea_area_comparisons=tuple(comparisons),
            arm_outcomes=tuple(outcomes),
            withdrawals=tuple(withdrawals),
        )

    def _build_sea_area_comparisons(
        self,
        outcomes: Sequence[ArmReplayOutcome],
        conclusions: Sequence[SeaAreaConclusion],
        eval_k: int,
    ) -> list[SeaAreaComparison]:
        by_area: dict[str, dict[ReplayArm, list[ArmReplayOutcome]]] = defaultdict(
            lambda: {ReplayArm.BASELINE: [], ReplayArm.CANDIDATE: []}
        )
        for outcome in outcomes:
            by_area[outcome.sea_area][outcome.arm].append(outcome)

        comparisons: list[SeaAreaComparison] = []
        for sea_area in sorted(by_area):
            baseline_items = by_area[sea_area][ReplayArm.BASELINE]
            candidate_items = by_area[sea_area][ReplayArm.CANDIDATE]
            baseline_summary = self._summarize_arm(baseline_items)
            candidate_summary = self._summarize_arm(candidate_items)
            alignment = self._alignment(baseline_items, candidate_items, k=eval_k)
            area_conclusions = tuple(c for c in conclusions if c.sea_area == sea_area)
            suspended = [c for c in area_conclusions if c.status == ConclusionStatus.SUSPENDED]
            usable = not suspended
            if usable:
                reason = "ALL_EVIDENCE_ACTIVE: both-arm conclusions verified for nursery same-day use"
            else:
                hits = sorted({eid for c in suspended for eid in c.withdrawn_evidence_ids})
                reason = f"EVIDENCE_WITHDRAWN: conclusions suspended due to {','.join(hits)}"
            comparisons.append(
                SeaAreaComparison(
                    sea_area=sea_area,
                    usable=usable,
                    usability_reason=reason,
                    baseline=baseline_summary,
                    candidate=candidate_summary,
                    delta={
                        "allocated_total": candidate_summary.allocated_total - baseline_summary.allocated_total,
                        "approved": candidate_summary.approved - baseline_summary.approved,
                        "blocked": candidate_summary.blocked - baseline_summary.blocked,
                        "ood_rejected": candidate_summary.ood_rejected - baseline_summary.ood_rejected,
                    },
                    alignment=alignment,
                    conclusions=area_conclusions,
                )
            )
        return comparisons

    @staticmethod
    def _summarize_arm(items: Sequence[ArmReplayOutcome]) -> AreaArmSummary:
        approved = sum(1 for o in items if o.status == ReplayOutcomeStatus.DISPATCH_APPROVED)
        blocked = sum(1 for o in items if o.status == ReplayOutcomeStatus.ALL_QUARANTINED)
        ood = sum(1 for o in items if o.status == ReplayOutcomeStatus.OOD_REJECTED)
        intake_rejected = sum(1 for o in items if o.status == ReplayOutcomeStatus.INTAKE_REJECTED)
        evidence = {eid for o in items for eid in o.survival_evidence_ids}
        return AreaArmSummary(
            requests=len(items),
            approved=approved,
            blocked=blocked,
            ood_rejected=ood,
            intake_rejected=intake_rejected,
            requested_total=sum(o.requested_quota for o in items),
            allocated_total=sum(o.quota_plan_total for o in items),
            unique_evidence=len(evidence),
        )

    def _alignment(
        self,
        baseline_items: Sequence[ArmReplayOutcome],
        candidate_items: Sequence[ArmReplayOutcome],
        k: int,
    ) -> EvalAlignment:
        """Reuse the offline evaluator: baseline allowed ordering is ground truth for the candidate."""
        baseline_by_req = {o.request_id: o for o in baseline_items}
        slices: list[EvalSliceInput] = []
        for cand_outcome in sorted(candidate_items, key=lambda o: o.request_id):
            base_outcome = baseline_by_req.get(cand_outcome.request_id)
            if base_outcome is None or not base_outcome.allowed_ids:
                # Baseline allowed nothing: degenerate empty-relevant slice handled by the evaluator.
                relevant: tuple[str, ...] = ()
            else:
                relevant = base_outcome.allowed_ids
            slices.append(
                EvalSliceInput(
                    slice_id=f"ALIGN-{cand_outcome.request_id}",
                    sea_area=cand_outcome.sea_area,
                    predicted_ids=cand_outcome.allowed_ids,
                    relevant_ids=relevant,
                )
            )
        if not slices:
            return EvalAlignment(
                k=k,
                status=EvalSliceStatus.EMPTY_RELEVANT_SET.value,
                evaluated_slices=0,
                recall_at_k=None,
                ndcg_at_k=None,
                mrr=None,
            )
        summary = self.evaluator.evaluate_batch(slices, k=max(1, k))
        return EvalAlignment(
            k=k,
            status="OK" if summary.evaluated_slices else EvalSliceStatus.EMPTY_RELEVANT_SET.value,
            evaluated_slices=summary.evaluated_slices,
            recall_at_k=summary.macro_recall_at_k,
            ndcg_at_k=summary.macro_ndcg_at_k,
            mrr=summary.macro_mrr,
        )


def _safe_int(raw: Any) -> int:
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0
