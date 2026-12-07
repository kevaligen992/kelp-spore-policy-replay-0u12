"""Unit tests for frond_ips_calibrator IPS debiasing, +-500 stability, and OOD rejection."""

import math
import unittest

from kelp_spore_recall.frond_ips_calibrator import (
    CalibrationParams,
    FrondIpsCalibratorService,
    compute_expected_calibration_error,
    compute_ips_weight,
    decimal_reference_logsumexp_softmax,
    shifted_logsumexp,
    shifted_softmax,
)
from kelp_spore_recall.kelp_multi_recall import KelpMultiRecallService, SporeCurtainLot
from kelp_spore_recall.spore_query_intake import SporeQueryIntakeService


class TestFrondIpsCalibrator(unittest.TestCase):
    def setUp(self) -> None:
        self.calibrator = FrondIpsCalibratorService(active_config_hash="cal-v1")

    def test_extreme_logits_stability_against_decimal(self) -> None:
        extreme_pos = [500.0, 499.2, 497.5, -500.0]
        extreme_neg = [-500.0, -501.4, -503.0]
        for logits in (extreme_pos, extreme_neg):
            lse = shifted_logsumexp(logits, temperature=1.25)
            probs = shifted_softmax(logits, temperature=1.25)
            ref_lse, ref_probs = decimal_reference_logsumexp_softmax(logits, temperature=1.25, precision=50)
            self.assertTrue(math.isfinite(lse))
            self.assertAlmostEqual(lse, ref_lse, delta=1e-6)
            self.assertAlmostEqual(sum(probs), 1.0, places=9)
            for p, rp in zip(probs, ref_probs):
                self.assertAlmostEqual(p, rp, delta=1e-6)

    def test_ips_debiasing_and_helmholtz_ood_rejection(self) -> None:
        lots = [
            SporeCurtainLot(
                curtain_id="LOT-TOP-POPULAR",
                nursery_id="NUR-1",
                sea_area="SGW",
                cultivar="HJ-901",
                substrate="polyamide_twine",
                raft_depth_m=5.0,
                ideal_sst_c=11.0,
                ideal_salinity_psu=31.5,
                spore_density_per_cm2=45.0,
                historical_survival_rate=0.90,
                exposure_propensity=0.90,
                exposure_position=1,
                available_curtains=30,
                sst_c=11.0,
                pst_ug_100g=10.0,
                algal_cells_per_l=2000,
                tags=("rongcheng",),
            ),
            SporeCurtainLot(
                curtain_id="LOT-RARE-DEEP",
                nursery_id="NUR-2",
                sea_area="SGW",
                cultivar="HJ-901",
                substrate="polyamide_twine",
                raft_depth_m=5.0,
                ideal_sst_c=11.0,
                ideal_salinity_psu=31.5,
                spore_density_per_cm2=45.0,
                historical_survival_rate=0.91,
                exposure_propensity=0.10,
                exposure_position=6,
                available_curtains=30,
                sst_c=11.0,
                pst_ug_100g=10.0,
                algal_cells_per_l=2000,
                tags=("rongcheng",),
            ),
        ]
        intake = SporeQueryIntakeService()
        recall_svc = KelpMultiRecallService(lots)

        cold_query = intake.normalize({"sea_area": "SGW", "cultivar": "HJ-901", "sst_c": 11.0})
        cold_res = recall_svc.recall(cold_query)
        in_dist = self.calibrator.calibrate_candidates(cold_query.sst_c, cold_res.candidates)
        self.assertFalse(in_dist.ood_rejected)
        self.assertEqual(in_dist.candidates[0].curtain_id, "LOT-RARE-DEEP")

        warm_ood_query = intake.normalize({"sea_area": "YTA", "cultivar": "ZK-1", "sst_c": 27.0})
        warm_res = recall_svc.recall(warm_ood_query)
        ood_out = self.calibrator.calibrate_candidates(
            warm_ood_query.sst_c,
            warm_res.candidates,
            params=CalibrationParams(ood_energy_cutoff=-1.15),
        )
        self.assertTrue(ood_out.ood_rejected)
        self.assertEqual(ood_out.status, "OOD_REJECTED")

    def test_propensity_clipping_bounds_rare_position_weight(self) -> None:
        self.assertAlmostEqual(compute_ips_weight(0.001, min_propensity=0.05), 20.0, places=6)
        self.assertAlmostEqual(compute_ips_weight(0.5, min_propensity=0.05), 2.0, places=6)

    def test_calibration_cache_hits_and_invalidation(self) -> None:
        first = self.calibrator.calibrate_logits([3.0, 2.0, 1.0], config_hash="h1")
        second = self.calibrator.calibrate_logits([3.0, 2.0, 1.0], config_hash="h1")
        self.assertFalse(first.cache_hit)
        self.assertTrue(second.cache_hit)
        self.assertEqual(self.calibrator.invalidate_cache("h2"), 1)
        third = self.calibrator.calibrate_logits([3.0, 2.0, 1.0], config_hash="h2")
        self.assertFalse(third.cache_hit)

    def test_expected_calibration_error_computation(self) -> None:
        ece = compute_expected_calibration_error([0.9, 0.8, 0.2, 0.1], [1, 1, 0, 0], num_bins=5)
        self.assertLess(ece, 0.2)

    def test_empty_candidate_list_returns_safe_rejected_outcome(self) -> None:
        res = self.calibrator.calibrate_candidates(11.0, [])
        self.assertEqual(res.status, "EMPTY_CANDIDATES")
        self.assertTrue(res.ood_rejected)


if __name__ == "__main__":
    unittest.main()
