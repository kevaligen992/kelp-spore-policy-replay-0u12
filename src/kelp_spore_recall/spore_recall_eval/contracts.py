"""Contracts for offline spore-curtain recall evaluation with empty/negative bucket guards."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class EvalSliceStatus(str, Enum):
    """Explicit semantic status codes preventing silent divide-by-zero in offline eval."""

    OK = "OK"
    EMPTY_RELEVANT_SET = "EMPTY_RELEVANT_SET"
    EMPTY_PREDICTIONS = "EMPTY_PREDICTIONS"
    ALL_NEGATIVE_BUCKET = "ALL_NEGATIVE_BUCKET"


@dataclass(frozen=True)
class EvalSliceInput:
    """Single sea-area/cultivar offline retrieval slice."""

    slice_id: str
    sea_area: str
    predicted_ids: tuple[str, ...]
    relevant_ids: tuple[str, ...]

    @classmethod
    def from_mapping(cls, raw: dict[str, Any]) -> "EvalSliceInput":
        return cls(
            slice_id=str(raw["slice_id"]).strip(),
            sea_area=str(raw.get("sea_area", "ANY")).strip().upper(),
            predicted_ids=tuple(str(item) for item in raw.get("predicted_ids", ())),
            relevant_ids=tuple(str(item) for item in raw.get("relevant_ids", ())),
        )


@dataclass(frozen=True)
class SliceEvalResult:
    """Per-slice Recall@k, NDCG@k, MRR, and empty/all-negative bucket classification."""

    slice_id: str
    sea_area: str
    status: EvalSliceStatus
    k: int
    hit_count: int
    relevant_count: int
    predicted_count: int
    recall_at_k: float | None
    ndcg_at_k: float | None
    mrr: float | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "slice_id": self.slice_id,
            "sea_area": self.sea_area,
            "status": self.status.value,
            "k": self.k,
            "hit_count": self.hit_count,
            "relevant_count": self.relevant_count,
            "predicted_count": self.predicted_count,
            "recall_at_k": round(self.recall_at_k, 6) if self.recall_at_k is not None else None,
            "ndcg_at_k": round(self.ndcg_at_k, 6) if self.ndcg_at_k is not None else None,
            "mrr": round(self.mrr, 6) if self.mrr is not None else None,
        }


@dataclass(frozen=True)
class EvalBatchSummary:
    """Aggregated offline evaluation metrics across mariculture query slices."""

    k: int
    total_slices: int
    evaluated_slices: int
    status_counts: dict[str, int]
    macro_recall_at_k: float
    macro_ndcg_at_k: float
    macro_mrr: float
    by_sea_area: dict[str, dict[str, float | int]] = field(default_factory=dict)
    slice_results: tuple[SliceEvalResult, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "k": self.k,
            "total_slices": self.total_slices,
            "evaluated_slices": self.evaluated_slices,
            "status_counts": dict(self.status_counts),
            "macro_recall_at_k": round(self.macro_recall_at_k, 6),
            "macro_ndcg_at_k": round(self.macro_ndcg_at_k, 6),
            "macro_mrr": round(self.macro_mrr, 6),
            "by_sea_area": dict(self.by_sea_area),
            "slice_results": [item.to_dict() for item in self.slice_results],
        }
