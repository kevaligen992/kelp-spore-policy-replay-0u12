"""Public facade for spore_recall_eval subpackage."""

from kelp_spore_recall.spore_recall_eval.contracts import (
    EvalBatchSummary,
    EvalSliceInput,
    EvalSliceStatus,
    SliceEvalResult,
)
from kelp_spore_recall.spore_recall_eval.service import (
    SporeRecallEvalService,
    compute_mrr,
    compute_ndcg_at_k,
    compute_recall_at_k,
)

__all__ = [
    "EvalBatchSummary",
    "EvalSliceInput",
    "EvalSliceStatus",
    "SliceEvalResult",
    "SporeRecallEvalService",
    "compute_mrr",
    "compute_ndcg_at_k",
    "compute_recall_at_k",
]
