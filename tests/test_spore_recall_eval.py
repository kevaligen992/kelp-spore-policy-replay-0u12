"""Unit tests for spore_recall_eval offline metrics and degenerate slice guards."""

import math
import unittest
from pathlib import Path

from kelp_spore_recall.spore_recall_eval import (
    EvalSliceInput,
    EvalSliceStatus,
    SporeRecallEvalService,
)

SAMPLE_EVAL_PATH = Path(__file__).resolve().parents[1] / "sample_data" / "spore_eval_slices.json"


class TestSporeRecallEval(unittest.TestCase):
    def setUp(self) -> None:
        self.evaluator = SporeRecallEvalService()

    def test_empty_and_all_negative_slices_safe(self) -> None:
        slices = [
            EvalSliceInput("S-EMPTY-REL", "GWU", ("LOT-1",), ()),
            EvalSliceInput("S-EMPTY-PRED", "SSA", (), ("LOT-2",)),
            EvalSliceInput("S-ALL-NEG", "ZZD", ("LOT-X", "LOT-Y"), ("LOT-Z",)),
        ]
        summary = self.evaluator.evaluate_batch(slices, k=3)
        self.assertEqual(summary.status_counts["EMPTY_RELEVANT_SET"], 1)
        self.assertEqual(summary.status_counts["EMPTY_PREDICTIONS"], 1)
        self.assertEqual(summary.status_counts["ALL_NEGATIVE_BUCKET"], 1)
        self.assertEqual(summary.evaluated_slices, 2)
        self.assertEqual(summary.macro_recall_at_k, 0.0)
        self.assertIsNone(summary.slice_results[0].recall_at_k)
        self.assertEqual(summary.slice_results[1].recall_at_k, 0.0)
        self.assertEqual(summary.slice_results[2].status, EvalSliceStatus.ALL_NEGATIVE_BUCKET)

    def test_normal_slice_computes_exact_recall_ndcg_mrr(self) -> None:
        slice_in = EvalSliceInput(
            "S-OK",
            "SGW",
            ("LOT-A", "LOT-OTHER", "LOT-B"),
            ("LOT-A", "LOT-B"),
        )
        res = self.evaluator.evaluate_slice(slice_in, k=3)
        self.assertEqual(res.status, EvalSliceStatus.OK)
        self.assertAlmostEqual(res.recall_at_k or 0.0, 1.0, places=6)
        expected_dcg = 1.0 / math.log2(2) + 1.0 / math.log2(4)
        expected_idcg = 1.0 / math.log2(2) + 1.0 / math.log2(3)
        self.assertAlmostEqual(res.ndcg_at_k or 0.0, expected_dcg / expected_idcg, places=6)
        self.assertAlmostEqual(res.mrr or 0.0, 1.0, places=6)

    def test_empty_relevant_excluded_from_macro_denominator(self) -> None:
        slices = [
            EvalSliceInput("S-OK", "SGW", ("LOT-1",), ("LOT-1",)),
            EvalSliceInput("S-NONE", "GWU", ("LOT-2",), ()),
        ]
        summary = self.evaluator.evaluate_batch(slices, k=3)
        self.assertEqual(summary.evaluated_slices, 1)
        self.assertAlmostEqual(summary.macro_recall_at_k, 1.0, places=6)
        self.assertAlmostEqual(summary.macro_mrr, 1.0, places=6)

    def test_duplicate_predictions_deduplicated_before_scoring(self) -> None:
        slice_in = EvalSliceInput(
            "S-DUP",
            "SGW",
            ("LOT-1", "LOT-1", "LOT-2"),
            ("LOT-1", "LOT-2"),
        )
        res = self.evaluator.evaluate_slice(slice_in, k=2)
        self.assertEqual(res.hit_count, 2)
        self.assertAlmostEqual(res.recall_at_k or 0.0, 1.0, places=6)

    def test_per_sea_area_breakdown_and_json_file_eval(self) -> None:
        summary = self.evaluator.evaluate_json_file(SAMPLE_EVAL_PATH, default_k=3)
        self.assertEqual(summary.total_slices, 4)
        self.assertEqual(summary.evaluated_slices, 3)
        self.assertIn("SGW", summary.by_sea_area)
        self.assertNotIn("GWU", summary.by_sea_area)

    def test_invalid_cutoff_k_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            self.evaluator.evaluate_slice(EvalSliceInput("S1", "SGW", ("L1",), ("L1",)), k=0)


if __name__ == "__main__":
    unittest.main()
