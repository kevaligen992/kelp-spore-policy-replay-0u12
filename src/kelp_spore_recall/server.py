"""Stdlib ThreadingHTTPServer JSON API for kelp_spore_recall."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from kelp_spore_recall.pipeline import KelpSporePipeline
from kelp_spore_recall.quarantine_wal import StalePolicyRevisionError
from kelp_spore_recall.redtide_rule_hub.contracts import RulePublishRequest, RuleRollbackRequest
from kelp_spore_recall.spore_query_intake.contracts import SporeIntakeValidationError
from kelp_spore_recall.spore_replay_compare.contracts import (
    ReplayArm,
    ReplayRunRequest,
    WithdrawalMessage,
)

ROUTE_CATALOG: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "Service health and active config_hash"},
    {"method": "GET", "path": "/routes", "summary": "Available JSON API routes"},
    {"method": "GET", "path": "/api/rules/active", "summary": "Active red-tide quarantine policy and revisions"},
    {"method": "GET", "path": "/api/ledger/entries", "summary": "Hash-chained dispatch/quarantine ledger entries"},
    {"method": "POST", "path": "/api/recall/dispatch", "summary": "Intake, multi-recall, quarantine, IPS calibration, and quota allocation"},
    {"method": "POST", "path": "/api/quarantine/screen", "summary": "Standalone red-tide and thermal quarantine screening"},
    {"method": "POST", "path": "/api/rules/publish", "summary": "Optimistic-locked red-tide rule publish"},
    {"method": "POST", "path": "/api/rules/rollback", "summary": "Optimistic-locked red-tide rule rollback"},
    {"method": "POST", "path": "/api/ledger/export", "summary": "Atomic JSON snapshot export of hash-chained ledger"},
    {"method": "POST", "path": "/api/eval/metrics", "summary": "Offline Recall@k, NDCG@k, and MRR evaluation"},
    {"method": "POST", "path": "/api/replay/runs", "summary": "Start or resume a frozen two-policy historical-request replay"},
    {"method": "GET", "path": "/api/replay/runs", "summary": "Fetch a replay comparison report with sea-area usable scope"},
    {"method": "POST", "path": "/api/replay/withdrawals", "summary": "Apply late survival-record withdrawals and suspend fan-out conclusions"},
)


class KelpHttpServer(ThreadingHTTPServer):
    """ThreadingHTTPServer carrying a shared KelpSporePipeline instance."""

    allow_reuse_address = True

    def __init__(
        self,
        server_address: tuple[str, int],
        pipeline: KelpSporePipeline,
        export_dir: str | Path | None = None,
    ) -> None:
        self.pipeline = pipeline
        self.export_dir = Path(export_dir) if export_dir else Path(tempfile.gettempdir()) / "kelp_exports"
        super().__init__(server_address, KelpRequestHandler)


class KelpRequestHandler(BaseHTTPRequestHandler):
    """JSON request dispatcher for kelp spore-curtain recall and quarantine routes."""

    server_version = "KelpSporeRecallHTTP/1.0"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, status_code: int, body: dict[str, Any]) -> None:
        encoded = json.dumps(body, ensure_ascii=False, sort_keys=True).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def _envelope(self, data: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "service": "kelp_spore_recall",
            "config_hash": self.server.pipeline.rule_hub.active_config_hash(),
            "data": data,
        }

    def _error_envelope(self, code: str, message: str, details: dict[str, Any] | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "ok": False,
            "service": "kelp_spore_recall",
            "error": {
                "error_code": code,
                "message": message,
            },
        }
        if details:
            payload["error"]["details"] = details
        return payload

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length", "0")
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ValueError("INVALID_CONTENT_LENGTH") from exc
        if length <= 0:
            raise ValueError("EMPTY_REQUEST_BODY")
        raw_bytes = self.rfile.read(length)
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"MALFORMED_JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("JSON_BODY_MUST_BE_OBJECT")
        return parsed

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        query_params = parse_qs(parsed.query)
        pipeline: KelpSporePipeline = self.server.pipeline

        if path == "/healthz":
            active = pipeline.rule_hub.active_policy()
            self._send_json(
                HTTPStatus.OK,
                self._envelope(
                    {
                        "status": "healthy",
                        "active_revision": active["revision"],
                        "degraded_wal": pipeline.store.degraded_mode,
                        "catalog_lots": len(pipeline.catalog),
                    }
                ),
            )
            return

        if path == "/routes":
            self._send_json(HTTPStatus.OK, self._envelope({"routes": list(ROUTE_CATALOG)}))
            return

        if path == "/api/rules/active":
            active = pipeline.rule_hub.active_policy()
            revisions = [item.to_dict() for item in pipeline.rule_hub.list_revision_summaries()]
            self._send_json(HTTPStatus.OK, self._envelope({"active_policy": active, "revisions": revisions}))
            return

        if path == "/api/ledger/entries":
            try:
                limit = int(query_params.get("limit", ["100"])[0])
                if limit <= 0:
                    raise ValueError("limit must be positive")
            except ValueError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, self._error_envelope("INVALID_QUERY_PARAM", str(exc)))
                return
            sea_area = query_params.get("sea_area", [None])[0]
            records = [rec.to_dict() for rec in pipeline.dispatch_log.list_records(limit=limit, sea_area=sea_area)]
            chain = pipeline.dispatch_log.verify_chain().to_dict()
            self._send_json(
                HTTPStatus.OK,
                self._envelope({"records": records, "chain_verification": chain}),
            )
            return

        if path == "/api/replay/runs":
            try:
                run_id = query_params.get("run_id", [None])[0]
                if not run_id:
                    raise ValueError("run_id query parameter is required")
                replay_db = query_params.get("replay_db", [None])[0] or str(
                    Path(tempfile.gettempdir()) / "kelp_replay" / f"{run_id}.sqlite"
                )
                replay_service = pipeline.build_replay_service(replay_db)
                report = replay_service.get_run_report(run_id)
                self._send_json(HTTPStatus.OK, self._envelope(report.to_dict()))
            except LookupError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, self._error_envelope("REPLAY_RUN_NOT_FOUND", str(exc)))
            except (ValueError, TypeError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, self._error_envelope("INVALID_REPLAY_QUERY", str(exc)))
            return

        self._send_json(HTTPStatus.NOT_FOUND, self._error_envelope("ROUTE_NOT_FOUND", f"unknown GET route: {path}"))

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        pipeline: KelpSporePipeline = self.server.pipeline

        try:
            body = self._read_json_body()
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, self._error_envelope("INVALID_JSON_PAYLOAD", str(exc)))
            return

        if path == "/api/recall/dispatch":
            try:
                top_k = int(body.get("top_k", 8))
                if top_k <= 0:
                    raise ValueError("top_k must be positive")
                result = pipeline.dispatch_request(body, top_k=top_k)
                self._send_json(HTTPStatus.OK, self._envelope(result))
            except SporeIntakeValidationError as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, self._error_envelope(exc.code, exc.message, exc.to_dict()))
            except (ValueError, TypeError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, self._error_envelope("INVALID_DISPATCH_INPUT", str(exc)))
            return

        if path == "/api/quarantine/screen":
            try:
                result = pipeline.screen_quarantine_payload(body)
                self._send_json(HTTPStatus.OK, self._envelope(result))
            except (KeyError, ValueError, TypeError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, self._error_envelope("INVALID_QUARANTINE_INPUT", str(exc)))
            return

        if path == "/api/rules/publish":
            try:
                req = RulePublishRequest.from_mapping(body)
                outcome = pipeline.rule_hub.publish(req)
                self._send_json(HTTPStatus.OK, self._envelope(outcome.to_dict()))
            except StalePolicyRevisionError as exc:
                self._send_json(HTTPStatus.CONFLICT, self._error_envelope(exc.code, str(exc)))
            except (KeyError, ValueError, TypeError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, self._error_envelope("INVALID_PUBLISH_INPUT", str(exc)))
            return

        if path == "/api/rules/rollback":
            try:
                req = RuleRollbackRequest.from_mapping(body)
                outcome = pipeline.rule_hub.rollback(req)
                self._send_json(HTTPStatus.OK, self._envelope(outcome.to_dict()))
            except StalePolicyRevisionError as exc:
                self._send_json(HTTPStatus.CONFLICT, self._error_envelope(exc.code, str(exc)))
            except (KeyError, ValueError, TypeError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, self._error_envelope("INVALID_ROLLBACK_INPUT", str(exc)))
            return

        if path == "/api/ledger/export":
            try:
                filename = Path(str(body.get("filename", "kelp_ledger_export.json"))).name
                if not filename.endswith(".json"):
                    raise ValueError("filename must end with .json")
                target = self.server.export_dir / filename
                receipt = pipeline.dispatch_log.export_ledger_atomic(target, limit=int(body.get("limit", 500)))
                self._send_json(HTTPStatus.OK, self._envelope(receipt.to_dict()))
            except (ValueError, TypeError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, self._error_envelope("INVALID_EXPORT_INPUT", str(exc)))
            return

        if path == "/api/eval/metrics":
            try:
                if not isinstance(body.get("slices"), list):
                    raise ValueError("slices must be a JSON array")
                summary = pipeline.evaluator.evaluate_from_payload(body)
                self._send_json(HTTPStatus.OK, self._envelope(summary.to_dict()))
            except (KeyError, ValueError, TypeError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, self._error_envelope("INVALID_EVAL_INPUT", str(exc)))
            return

        if path == "/api/replay/runs":
            try:
                run_id = str(body["run_id"]).strip()
                replay_db = str(body.get("replay_db") or (
                    Path(tempfile.gettempdir()) / "kelp_replay" / f"{run_id}.sqlite"
                ))
                replay_service = pipeline.build_replay_service(replay_db)
                baseline_snapshot, candidate_snapshot = _freeze_http_snapshots(replay_service, body)
                run_request = ReplayRunRequest(
                    run_id=run_id,
                    requests=tuple(body["requests"]),
                    baseline_snapshot=baseline_snapshot,
                    candidate_snapshot=candidate_snapshot,
                    top_k=int(body.get("top_k", 8)),
                    eval_k=int(body.get("eval_k", 3)),
                )
                report = replay_service.start_or_resume_run(run_request)
                self._send_json(
                    HTTPStatus.OK,
                    self._envelope({"replay_db": replay_db, "report": report.to_dict()}),
                )
            except LookupError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, self._error_envelope("POLICY_REVISION_NOT_FOUND", str(exc)))
            except (KeyError, ValueError, TypeError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, self._error_envelope("INVALID_REPLAY_INPUT", str(exc)))
            return

        if path == "/api/replay/withdrawals":
            try:
                run_id = str(body["run_id"]).strip()
                replay_db = str(body.get("replay_db") or (
                    Path(tempfile.gettempdir()) / "kelp_replay" / f"{run_id}.sqlite"
                ))
                replay_service = pipeline.build_replay_service(replay_db)
                messages = [WithdrawalMessage.from_mapping(item) for item in body.get("withdrawals", [])]
                if not messages:
                    raise ValueError("withdrawals must be a non-empty JSON array")
                report = replay_service.register_withdrawals(run_id, messages)
                self._send_json(HTTPStatus.OK, self._envelope(report.to_dict()))
            except LookupError as exc:
                self._send_json(HTTPStatus.NOT_FOUND, self._error_envelope("REPLAY_RUN_NOT_FOUND", str(exc)))
            except (KeyError, ValueError, TypeError) as exc:
                self._send_json(HTTPStatus.BAD_REQUEST, self._error_envelope("INVALID_WITHDRAWAL_INPUT", str(exc)))
            return

        self._send_json(HTTPStatus.NOT_FOUND, self._error_envelope("ROUTE_NOT_FOUND", f"unknown POST route: {path}"))


def _freeze_http_snapshots(replay_service, body: dict[str, Any]):
    """Resolve baseline/candidate snapshots from revision pointers or inline policy payloads."""
    baseline_raw = body.get("baseline_snapshot")
    if isinstance(baseline_raw, dict):
        baseline_snapshot = replay_service.snapshot_policy_payload(
            ReplayArm.BASELINE,
            baseline_raw.get("payload", baseline_raw),
            revision=int(baseline_raw.get("revision", 0)),
            policy_id=str(baseline_raw.get("policy_id", "")),
        )
    else:
        baseline_snapshot = replay_service.snapshot_policy_revision(
            ReplayArm.BASELINE, int(body.get("baseline_revision", 1))
        )

    candidate_raw = body.get("candidate_snapshot")
    if isinstance(candidate_raw, dict):
        candidate_snapshot = replay_service.snapshot_policy_payload(
            ReplayArm.CANDIDATE,
            candidate_raw.get("payload", candidate_raw),
            revision=int(candidate_raw.get("revision", 0)),
            policy_id=str(candidate_raw.get("policy_id", "")),
        )
    elif body.get("candidate_revision"):
        candidate_snapshot = replay_service.snapshot_policy_revision(
            ReplayArm.CANDIDATE, int(body["candidate_revision"])
        )
    else:
        raise ValueError("MISSING_CANDIDATE_POLICY: candidate_snapshot payload or candidate_revision required")
    return baseline_snapshot, candidate_snapshot


def main() -> None:
    parser = argparse.ArgumentParser(description="Run kelp_spore_recall HTTP API server")
    parser.add_argument("--host", default=os.environ.get("KELP_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("KELP_PORT", "8000")))
    parser.add_argument("--db-path", default="")
    parser.add_argument("--config-dir", default="")
    args = parser.parse_args()

    pipeline = KelpSporePipeline(
        db_path=args.db_path or None,
        config_dir=args.config_dir or None,
    )
    server = KelpHttpServer((args.host, args.port), pipeline=pipeline)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        pipeline.close()


if __name__ == "__main__":
    main()
