"""End-to-end integration tests for KelpSporePipeline, CLI, and ThreadingHTTPServer."""

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from kelp_spore_recall.cli import execute_cli
from kelp_spore_recall.pipeline import KelpSporePipeline
from kelp_spore_recall.server import KelpHttpServer


class TestEndToEnd(unittest.TestCase):
    def test_pipeline_clean_dispatch_and_conservation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = KelpSporePipeline(db_path=Path(tmp) / "e2e.sqlite")
            try:
                res = pipe.dispatch_request(
                    {
                        "request_id": "E2E-SGW-37",
                        "sea_area": "荣成桑沟湾",
                        "cultivar": "HJ-901",
                        "sst_c": 11.4,
                        "salinity_psu": 31.3,
                        "raft_depth_m": 5.0,
                        "requested_quota": 37,
                        "observed_at": "2026-12-01T10:00:00+08:00",
                        "keywords": ["deep-raft", "high-yield"],
                    }
                )
                self.assertEqual(res["verdict"], "DISPATCH_APPROVED")
                self.assertEqual(res["quota_plan"]["allocated_total"], 37)
                self.assertTrue(res["quota_plan"]["conservation_verified"])
                self.assertIn("LOT-GWU-ZK1-X", [b["curtain_id"] for b in res["quarantine"]["blocked_verdicts"]])
                self.assertTrue(pipe.dispatch_log.verify_chain().valid)
            finally:
                pipe.close()

    def test_pipeline_ood_tropical_query_rejected_and_logged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = KelpSporePipeline(db_path=Path(tmp) / "ood.sqlite")
            try:
                res = pipe.dispatch_request(
                    {
                        "request_id": "E2E-OOD",
                        "sea_area": "YTA",
                        "cultivar": "ZK-1",
                        "sst_c": 27.0,
                        "salinity_psu": 38.0,
                        "raft_depth_m": 2.0,
                        "requested_quota": 15,
                        "observed_at": "2026-12-01T08:00:00Z",
                    }
                )
                self.assertEqual(res["verdict"], "OOD_REJECTED")
                self.assertTrue(res["calibration"]["ood_rejected"])
                self.assertEqual(res["quota_plan"]["allocated_total"], 0)
            finally:
                pipe.close()

    def test_cli_demo_degraded_recall_rules_eval_subcommands(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "cli.sqlite")
            code_demo, out_demo = execute_cli(["--db-path", db, "demo"])
            self.assertEqual(code_demo, 0)
            self.assertTrue(out_demo["ok"])

            code_deg, out_deg = execute_cli(["--db-path", db, "degraded"])
            self.assertEqual(code_deg, 0)
            self.assertTrue(out_deg["result"]["wal_fallback_probe"]["degraded_mode"])

            code_rec, out_rec = execute_cli(
                ["--db-path", db, "recall", "--sea-area", "SGW", "--cultivar", "HJ-901", "--sst", "11.5", "--quota", "21"]
            )
            self.assertEqual(code_rec, 0)
            self.assertEqual(out_rec["result"]["quota_plan"]["allocated_total"], 21)

            code_rul, out_rul = execute_cli(["--db-path", db, "rules", "--action", "status"])
            self.assertEqual(code_rul, 0)
            self.assertEqual(out_rul["active_policy"]["revision"], 1)

            code_ev, out_ev = execute_cli(["--db-path", db, "eval", "--k", "3"])
            self.assertEqual(code_ev, 0)
            self.assertEqual(out_ev["summary"]["total_slices"], 4)

    def test_http_server_healthz_routes_dispatch_and_bad_input_400(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = KelpSporePipeline(db_path=Path(tmp) / "http.sqlite")
            srv = KelpHttpServer(("127.0.0.1", 0), pipeline=pipe, export_dir=Path(tmp) / "exports")
            port = srv.server_address[1]
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:
                    health = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(health["data"]["status"], "healthy")

                with urllib.request.urlopen(f"http://127.0.0.1:{port}/routes", timeout=3) as resp:
                    routes = json.loads(resp.read().decode("utf-8"))
                    self.assertGreaterEqual(len(routes["data"]["routes"]), 8)

                bad_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/recall/dispatch",
                    data=json.dumps({"sea_area": "SGW", "sst_c": 99.0}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as http_err:
                    urllib.request.urlopen(bad_req, timeout=3)
                self.assertEqual(http_err.exception.code, 400)
            finally:
                srv.shutdown()
                srv.server_close()
                pipe.close()
                thread.join(timeout=2)

    def test_http_server_rule_publish_stale_conflict_409_and_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = KelpSporePipeline(db_path=Path(tmp) / "http_rules.sqlite")
            srv = KelpHttpServer(("127.0.0.1", 0), pipeline=pipe, export_dir=Path(tmp) / "exports")
            port = srv.server_address[1]
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                base_policy = dict(pipe.rule_hub.active_policy()["payload"])
                base_policy["policy_id"] = "kelp-http-r2"
                pub_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/rules/publish",
                    data=json.dumps({"expected_revision": 1, "policy_payload": base_policy}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(pub_req, timeout=3) as resp:
                    pub_body = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(pub_body["data"]["active_revision"], 2)

                stale_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/rules/publish",
                    data=json.dumps({"expected_revision": 1, "policy_payload": base_policy}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as err:
                    urllib.request.urlopen(stale_req, timeout=3)
                self.assertEqual(err.exception.code, 409)

                rb_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/rules/rollback",
                    data=json.dumps({"expected_revision": 2, "target_revision": 1}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(rb_req, timeout=3) as resp:
                    rb_body = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(rb_body["data"]["active_revision"], 3)
            finally:
                srv.shutdown()
                srv.server_close()
                pipe.close()
                thread.join(timeout=2)

    def test_http_server_atomic_export_and_eval_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pipe = KelpSporePipeline(db_path=Path(tmp) / "http_exp.sqlite")
            export_dir = Path(tmp) / "exports"
            srv = KelpHttpServer(("127.0.0.1", 0), pipeline=pipe, export_dir=export_dir)
            port = srv.server_address[1]
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            try:
                disp_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/recall/dispatch",
                    data=json.dumps({"sea_area": "SGW", "cultivar": "HJ-901", "sst_c": 11.5, "requested_quota": 18}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(disp_req, timeout=3) as resp:
                    disp_body = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(disp_body["data"]["quota_plan"]["allocated_total"], 18)

                exp_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/ledger/export",
                    data=json.dumps({"filename": "audit_dump.json"}).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(exp_req, timeout=3) as resp:
                    exp_body = json.loads(resp.read().decode("utf-8"))
                    self.assertEqual(exp_body["data"]["record_count"], 1)
                    self.assertTrue((export_dir / "audit_dump.json").is_file())

                eval_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/eval/metrics",
                    data=json.dumps(
                        {
                            "k": 2,
                            "slices": [
                                {"slice_id": "S1", "sea_area": "SGW", "predicted_ids": ["A", "B"], "relevant_ids": ["A"]}
                            ],
                        }
                    ).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(eval_req, timeout=3) as resp:
                    ev_body = json.loads(resp.read().decode("utf-8"))
                    self.assertAlmostEqual(ev_body["data"]["macro_recall_at_k"], 1.0, places=6)
            finally:
                srv.shutdown()
                srv.server_close()
                pipe.close()
                thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
