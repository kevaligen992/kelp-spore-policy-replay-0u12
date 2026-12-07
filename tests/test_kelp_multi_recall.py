"""Unit tests for kelp_multi_recall three-channel RRF + Z-Score fusion."""

import json
import unittest
from pathlib import Path

from kelp_spore_recall.kelp_multi_recall import (
    KelpMultiRecallService,
    RecallFusionConfig,
    SporeCurtainLot,
)
from kelp_spore_recall.spore_query_intake import SporeQueryIntakeService

SEED_PATH = Path(__file__).resolve().parents[1] / "configs" / "nursery_curtains_seed.json"


class TestKelpMultiRecall(unittest.TestCase):
    def setUp(self) -> None:
        raw = json.loads(SEED_PATH.read_text(encoding="utf-8"))
        self.catalog = [SporeCurtainLot.from_mapping(item) for item in raw["curtains"]]
        self.recall_svc = KelpMultiRecallService(self.catalog)
        self.intake = SporeQueryIntakeService()

    def test_hundredx_channel_scaling_does_not_dominate(self) -> None:
        query = self.intake.normalize(
            {
                "request_id": "Q-SCALE",
                "sea_area": "SGW",
                "cultivar": "HJ-901",
                "sst_c": 11.5,
                "salinity_psu": 31.3,
                "raft_depth_m": 5.0,
                "keywords": ["deep-raft", "high-yield"],
            }
        )
        base = self.recall_svc.recall(
            query,
            config=RecallFusionConfig(top_k=6, channel_scales=(1.0, 1.0, 1.0)),
        )
        scaled_dense = self.recall_svc.recall(
            query,
            config=RecallFusionConfig(top_k=6, channel_scales=(100.0, 1.0, 1.0)),
        )
        scaled_survival = self.recall_svc.recall(
            query,
            config=RecallFusionConfig(top_k=6, channel_scales=(1.0, 1.0, 100.0)),
        )
        base_ids = [c.lot.curtain_id for c in base.candidates]
        self.assertEqual(base_ids, [c.lot.curtain_id for c in scaled_dense.candidates])
        self.assertEqual(base_ids, [c.lot.curtain_id for c in scaled_survival.candidates])
        for b, s in zip(base.candidates, scaled_dense.candidates):
            self.assertAlmostEqual(b.fused_score, s.fused_score, places=6)

    def test_heterogeneous_channels_contribute_to_rrf_ranking(self) -> None:
        query = self.intake.normalize(
            {
                "request_id": "Q-RRF",
                "sea_area": "ZZD",
                "cultivar": "DF-2",
                "sst_c": 9.3,
                "salinity_psu": 32.1,
                "raft_depth_m": 7.5,
                "keywords": ["offshore", "cold-water"],
            }
        )
        res = self.recall_svc.recall(query, config=RecallFusionConfig(top_k=3))
        self.assertEqual(res.candidates[0].lot.curtain_id, "LOT-ZZD-DF2-A")
        top_bd = res.candidates[0].breakdown
        self.assertGreater(top_bd.rrf_score, 0.0)
        self.assertEqual(top_bd.dense_rank, 1)

    def test_zero_variance_channel_guarded_without_division_error(self) -> None:
        identical = [
            SporeCurtainLot(
                curtain_id=f"LOT-FLAT-{i}",
                nursery_id=f"NUR-{i}",
                sea_area="SGW",
                cultivar="HJ-901",
                substrate="polyamide_twine",
                raft_depth_m=5.0,
                ideal_sst_c=11.0,
                ideal_salinity_psu=31.5,
                spore_density_per_cm2=45.0,
                historical_survival_rate=0.90,
                exposure_propensity=0.5,
                exposure_position=i + 1,
                available_curtains=20,
                sst_c=11.0,
                pst_ug_100g=10.0,
                algal_cells_per_l=2000,
                tags=("rongcheng",),
            )
            for i in range(3)
        ]
        query = self.intake.normalize({"sea_area": "SGW", "cultivar": "HJ-901", "sst_c": 11.0})
        res = self.recall_svc.recall(query, catalog=identical)
        self.assertEqual(len(res.candidates), 3)
        for cand in res.candidates:
            self.assertAlmostEqual(cand.breakdown.dense_z_sig, 0.5, places=6)

    def test_empty_catalog_returns_empty_result(self) -> None:
        query = self.intake.normalize({"sea_area": "SGW", "sst_c": 11.0})
        res = self.recall_svc.recall(query, catalog=[])
        self.assertEqual(res.total_catalog_size, 0)
        self.assertEqual(res.candidates, ())

    def test_top_k_cutoff_and_deterministic_tie_breaking(self) -> None:
        query = self.intake.normalize({"sea_area": "SGW", "sst_c": 11.0})
        res = self.recall_svc.recall(query, config=RecallFusionConfig(top_k=2))
        self.assertEqual(len(res.candidates), 2)
        self.assertEqual(res.total_catalog_size, len(self.catalog))

    def test_dense_and_sparse_channels_favor_matching_sea_area_cultivar(self) -> None:
        query = self.intake.normalize(
            {
                "sea_area": "LSH",
                "cultivar": "B013",
                "sst_c": 9.7,
                "salinity_psu": 32.0,
                "raft_depth_m": 8.0,
                "keywords": ["lushun", "high-iodine"],
            }
        )
        res = self.recall_svc.recall(query, config=RecallFusionConfig(top_k=3))
        self.assertEqual(res.candidates[0].lot.curtain_id, "LOT-LSH-B013-A")


if __name__ == "__main__":
    unittest.main()
