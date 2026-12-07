"""Offline retrieval metric evaluator with empty-set and all-negative bucket safety."""

from __future__ import annotations

import json
import math
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Sequence

from kelp_spore_recall.spore_recall_eval.contracts import (
    EvalBatchSummary,
    EvalSliceInput,
    EvalSliceStatus,
    SliceEvalResult,
)


def _dedupe_preserve_order(items: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            ordered.append(item)
    return ordered


def compute_recall_at_k(predicted: Sequence[str], relevant: set[str], k: int) -> float:
    """Compute Recall@k assuming relevant is non-empty."""
    top_k = _dedupe_preserve_order(predicted)[: max(1, k)]
    hits = sum(1 for item in top_k if item in relevant)
    return hits / len(relevant)


def compute_ndcg_at_k(predicted: Sequence[str], relevant: set[str], k: int) -> float:
    """Compute binary-relevance NDCG@k assuming relevant is non-empty."""
    cutoff = max(1, k)
    top_k = _dedupe_preserve_order(predicted)[:cutoff]
    dcg = 0.0
    for rank_idx, item in enumerate(top_k, start=1):
        if item in relevant:
            dcg += 1.0 / math.log2(rank_idx + 1)
    ideal_hits = min(len(relevant), cutoff)
    idcg = sum(1.0 / math.log2(idx + 1) for idx in range(1, ideal_hits + 1))
    if idcg <= 0.0:
        return 0.0
    return dcg / idcg


def compute_mrr(predicted: Sequence[str], relevant: set[str]) -> float:
    """Compute Mean Reciprocal Rank over deduplicated predicted ordering."""
    for rank_idx, item in enumerate(_dedupe_preserve_order(predicted), start=1):
        if item in relevant:
            return 1.0 / rank_idx
    return 0.0


class SporeRecallEvalService:
    """Evaluates spore-curtain recall slices without divide-by-zero on degenerate slices."""

    def evaluate_slice(self, slice_input: EvalSliceInput, k: int = 3) -> SliceEvalResult:
        if k <= 0:
            raise ValueError(f"INVALID_CUTOFF_K: {k}")
        rel_set = set(slice_input.relevant_ids)
        preds = _dedupe_preserve_order(slice_input.predicted_ids)

        if not rel_set:
            return SliceEvalResult(
                slice_id=slice_input.slice_id,
                sea_area=slice_input.sea_area,
                status=EvalSliceStatus.EMPTY_RELEVANT_SET,
                k=k,
                hit_count=0,
                relevant_count=0,
                predicted_count=len(preds),
                recall_at_k=None,
                ndcg_at_k=None,
                mrr=None,
            )

        if not preds:
            return SliceEvalResult(
                slice_id=slice_input.slice_id,
                sea_area=slice_input.sea_area,
                status=EvalSliceStatus.EMPTY_PREDICTIONS,
                k=k,
                hit_count=0,
                relevant_count=len(rel_set),
                predicted_count=0,
                recall_at_k=0.0,
                ndcg_at_k=0.0,
                mrr=0.0,
            )

        top_k = preds[:k]
        hits_at_k = sum(1 for item in top_k if item in rel_set)
        total_hits = sum(1 for item in preds if item in rel_set)

        if total_hits == 0:
            return SliceEvalResult(
                slice_id=slice_input.slice_id,
                sea_area=slice_input.sea_area,
                status=EvalSliceStatus.ALL_NEGATIVE_BUCKET,
                k=k,
                hit_count=0,
                relevant_count=len(rel_set),
                predicted_count=len(preds),
                recall_at_k=0.0,
                ndcg_at_k=0.0,
                mrr=0.0,
            )

        recall = compute_recall_at_k(preds, rel_set, k)
        ndcg = compute_ndcg_at_k(preds, rel_set, k)
        mrr = compute_mrr(preds, rel_set)
        return SliceEvalResult(
            slice_id=slice_input.slice_id,
            sea_area=slice_input.sea_area,
            status=EvalSliceStatus.OK,
            k=k,
            hit_count=hits_at_k,
            relevant_count=len(rel_set),
            predicted_count=len(preds),
            recall_at_k=recall,
            ndcg_at_k=ndcg,
            mrr=mrr,
        )

    def evaluate_batch(self, slices: Sequence[EvalSliceInput], k: int = 3) -> EvalBatchSummary:
        if k <= 0:
            raise ValueError(f"INVALID_CUTOFF_K: {k}")
        status_counts: Counter[str] = Counter({status.value: 0 for status in EvalSliceStatus})
        results: list[SliceEvalResult] = []
        evaluable: list[SliceEvalResult] = []
        area_buckets: dict[str, list[SliceEvalResult]] = defaultdict(list)

        for slice_item in slices:
            res = self.evaluate_slice(slice_item, k=k)
            results.append(res)
            status_counts[res.status.value] += 1
            if res.status != EvalSliceStatus.EMPTY_RELEVANT_SET:
                evaluable.append(res)
                area_buckets[res.sea_area].append(res)

        if evaluable:
            macro_recall = sum(r.recall_at_k or 0.0 for r in evaluable) / len(evaluable)
            macro_ndcg = sum(r.ndcg_at_k or 0.0 for r in evaluable) / len(evaluable)
            macro_mrr = sum(r.mrr or 0.0 for r in evaluable) / len(evaluable)
        else:
            macro_recall = 0.0
            macro_ndcg = 0.0
            macro_mrr = 0.0

        by_area: dict[str, dict[str, float | int]] = {}
        for area, items in sorted(area_buckets.items()):
            by_area[area] = {
                "evaluated_slices": len(items),
                "recall_at_k": round(sum(r.recall_at_k or 0.0 for r in items) / len(items), 6),
                "ndcg_at_k": round(sum(r.ndcg_at_k or 0.0 for r in items) / len(items), 6),
                "mrr": round(sum(r.mrr or 0.0 for r in items) / len(items), 6),
            }

        return EvalBatchSummary(
            k=k,
            total_slices=len(slices),
            evaluated_slices=len(evaluable),
            status_counts=dict(status_counts),
            macro_recall_at_k=macro_recall,
            macro_ndcg_at_k=macro_ndcg,
            macro_mrr=macro_mrr,
            by_sea_area=by_area,
            slice_results=tuple(results),
        )

    def evaluate_from_payload(self, payload: dict[str, Any], default_k: int = 3) -> EvalBatchSummary:
        k = int(payload.get("k", default_k))
        raw_slices = payload.get("slices", [])
        parsed = [EvalSliceInput.from_mapping(item) for item in raw_slices]
        return self.evaluate_batch(parsed, k=k)

    def evaluate_json_file(self, json_path: str | Path, default_k: int = 3) -> EvalBatchSummary:
        data = json.loads(Path(json_path).read_text(encoding="utf-8"))
        return self.evaluate_from_payload(data, default_k=default_k)
