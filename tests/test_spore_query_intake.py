"""Unit tests for spore_query_intake normalization and boundary validation."""

import unittest

from kelp_spore_recall.spore_query_intake import (
    SporeIntakeValidationError,
    SporeQueryIntakeService,
)


class TestSporeQueryIntake(unittest.TestCase):
    def setUp(self) -> None:
        self.service = SporeQueryIntakeService()

    def test_chinese_aliases_and_nfkc_normalization(self) -> None:
        raw = {
            "request_id": "\ufeffＲＥＱ－０１\u200b",
            "sea_area": "荣成桑沟湾",
            "cultivar": "黄海一号",
            "sst_c": 11.5,
            "salinity_psu": 31.2,
            "raft_depth_m": 5.5,
            "requested_quota": 30,
            "observed_at": "2026-12-01T08:00:00+08:00",
            "keywords": ["Deep-Raft", " HIGH-YIELD "],
        }
        norm = self.service.normalize(raw)
        self.assertEqual(norm.request_id, "REQ-01")
        self.assertEqual(norm.sea_area_code, "SGW")
        self.assertEqual(norm.cultivar_code, "HJ-901")
        self.assertEqual(norm.keywords, ("deep-raft", "high-yield"))
        self.assertEqual(norm.observed_at_utc, "2026-12-01T00:00:00Z")

    def test_fahrenheit_and_kelvin_conversion_with_warnings(self) -> None:
        norm_f = self.service.normalize(
            {
                "request_id": "REQ-F",
                "sea_area": "ZZD",
                "cultivar": "DF-2",
                "sst_value": 50.0,
                "sst_unit": "F",
                "salinity_psu": 32.0,
                "raft_depth_m": 6.0,
                "requested_quota": 10,
            }
        )
        self.assertAlmostEqual(norm_f.sst_c, 10.0, places=4)
        self.assertTrue(any("converted_sst_from_F" in w for w in norm_f.warnings))

        norm_k = self.service.normalize(
            {
                "request_id": "REQ-K",
                "sea_area": "LSH",
                "cultivar": "B013",
                "sst_value": 283.15,
                "sst_unit": "K",
            }
        )
        self.assertAlmostEqual(norm_k.sst_c, 10.0, places=4)
        self.assertTrue(any("converted_sst_from_K" in w for w in norm_k.warnings))

    def test_rejects_out_of_bounds_temperature_and_non_finite(self) -> None:
        for bad_temp in (-5.5, 34.0, float("nan"), float("inf")):
            with self.assertRaises(SporeIntakeValidationError) as ctx:
                self.service.normalize({"sea_area": "SGW", "sst_c": bad_temp})
            self.assertEqual(ctx.exception.code, "INVALID_TEMP_BOUND")

    def test_rejects_malformed_salinity_and_depth_bounds(self) -> None:
        with self.assertRaises(SporeIntakeValidationError) as sal_ctx:
            self.service.normalize({"sea_area": "SGW", "sst_c": 11.0, "salinity_psu": 6.0})
        self.assertEqual(sal_ctx.exception.code, "INVALID_SALINITY_BOUND")

        with self.assertRaises(SporeIntakeValidationError) as dep_ctx:
            self.service.normalize({"sea_area": "SGW", "sst_c": 11.0, "raft_depth_m": 42.0})
        self.assertEqual(dep_ctx.exception.code, "INVALID_DEPTH_BOUND")

    def test_utc_timestamp_offset_normalization(self) -> None:
        norm = self.service.normalize(
            {
                "sea_area": "GWU",
                "sst_c": 14.0,
                "observed_at": "2026-12-02T01:30:00+09:00",
            }
        )
        self.assertEqual(norm.observed_at_utc, "2026-12-01T16:30:00Z")

    def test_batch_normalization_isolates_dirty_rows(self) -> None:
        accepted, rejected = self.service.normalize_batch(
            [
                {"request_id": "GOOD-1", "sea_area": "SGW", "sst_c": 11.0},
                {"request_id": "BAD-AREA", "sea_area": "MARS", "sst_c": 11.0},
                {"request_id": "BAD-QUOTA", "sea_area": "ZZD", "sst_c": 10.0, "requested_quota": 0},
            ]
        )
        self.assertEqual(len(accepted), 1)
        self.assertEqual(accepted[0].request_id, "GOOD-1")
        self.assertEqual(len(rejected), 2)
        self.assertEqual({row["error_code"] for row in rejected}, {"UNKNOWN_SEA_AREA", "INVALID_QUOTA"})


if __name__ == "__main__":
    unittest.main()
