"""CLI entrypoint for kelp_spore_recall supporting demo, degraded, recall, rules, and eval."""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path
from typing import Any, Sequence

from kelp_spore_recall.quarantine_wal import StalePolicyRevisionError
from kelp_spore_recall.pipeline import KelpSporePipeline
from kelp_spore_recall.redtide_rule_hub.contracts import RulePublishRequest, RuleRollbackRequest
from kelp_spore_recall.spore_query_intake.contracts import SporeIntakeValidationError


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="kelp_spore_recall",
        description="Deep-sea kelp spore-curtain multi-channel recall and red-tide quarantine CLI",
    )
    parser.add_argument("--db-path", default="", help="Optional SQLite WAL path (defaults to temp or env)")
    parser.add_argument("--config-dir", default="", help="Optional config directory path")

    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("demo", help="Run clean, quarantine, and OOD rejection demonstrations")

    deg_parser = subparsers.add_parser("degraded", help="Run dirty input and WAL fallback scenarios")
    deg_parser.add_argument("--sample-dir", default="", help="Optional sample_data directory override")

    rec_parser = subparsers.add_parser("recall", help="Run end-to-end spore-curtain recall and quota allocation")
    rec_parser.add_argument("--request-id", default="CLI-REQ-01")
    rec_parser.add_argument("--sea-area", required=True, help="Sea-area code or Chinese alias (e.g. SGW)")
    rec_parser.add_argument("--cultivar", default="ANY", help="Cultivar code (e.g. HJ-901, DF-2)")
    rec_parser.add_argument("--sst", type=float, required=True, help="Sea-surface temperature")
    rec_parser.add_argument("--sst-unit", default="C", help="Temperature unit: C, F, or K")
    rec_parser.add_argument("--salinity", type=float, default=31.5, help="Salinity in PSU")
    rec_parser.add_argument("--depth", type=float, default=5.0, help="Raft suspension depth in meters")
    rec_parser.add_argument("--quota", type=int, default=20, help="Requested spore curtains")
    rec_parser.add_argument("--top-k", type=int, default=8, help="Max recalled candidates")
    rec_parser.add_argument("--observed-at", default="", help="ISO-8601 observation timestamp")
    rec_parser.add_argument("--keywords", default="", help="Comma-separated search keywords")

    rules_parser = subparsers.add_parser("rules", help="Inspect, publish, or rollback quarantine policy revisions")
    rules_parser.add_argument("--action", choices=["status", "publish", "rollback"], default="status")
    rules_parser.add_argument("--expected-revision", type=int, default=1)
    rules_parser.add_argument("--target-revision", type=int, default=1)
    rules_parser.add_argument("--rule-file", default="", help="JSON policy file for publish")
    rules_parser.add_argument("--operator", default="cli-operator")

    eval_parser = subparsers.add_parser("eval", help="Evaluate offline spore-curtain recall slices")
    eval_parser.add_argument("--eval-file", default="sample_data/spore_eval_slices.json")
    eval_parser.add_argument("--k", type=int, default=3)

    return parser


def _open_pipeline(args: argparse.Namespace) -> tuple[KelpSporePipeline, tempfile.TemporaryDirectory[str] | None]:
    cfg_dir = args.config_dir or None
    if args.db_path:
        return KelpSporePipeline(db_path=args.db_path, config_dir=cfg_dir), None
    temp_ctx = tempfile.TemporaryDirectory(prefix="kelp_cli_")
    db_file = Path(temp_ctx.name) / "cli_wal.sqlite"
    return KelpSporePipeline(db_path=db_file, config_dir=cfg_dir), temp_ctx


def execute_cli(argv: Sequence[str] | None = None) -> tuple[int, dict[str, Any]]:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    pipeline, temp_ctx = _open_pipeline(args)
    try:
        if args.command == "demo":
            return 0, {"ok": True, "command": "demo", "result": pipeline.run_demo_scenarios()}

        if args.command == "degraded":
            sample_dir = args.sample_dir or None
            return 0, {"ok": True, "command": "degraded", "result": pipeline.run_degraded_scenarios(sample_dir)}

        if args.command == "recall":
            keywords = [kw.strip() for kw in args.keywords.split(",") if kw.strip()]
            payload = {
                "request_id": args.request_id,
                "sea_area": args.sea_area,
                "cultivar": args.cultivar,
                "sst_value": args.sst,
                "sst_unit": args.sst_unit,
                "salinity_psu": args.salinity,
                "raft_depth_m": args.depth,
                "requested_quota": args.quota,
                "observed_at": args.observed_at,
                "keywords": keywords,
            }
            try:
                result = pipeline.dispatch_request(payload, top_k=args.top_k)
                return 0, {"ok": True, "command": "recall", "result": result}
            except SporeIntakeValidationError as exc:
                return 2, {"ok": False, "command": "recall", "error": exc.to_dict()}

        if args.command == "rules":
            if args.action == "status":
                active = pipeline.rule_hub.active_policy()
                history = [item.to_dict() for item in pipeline.rule_hub.list_revision_summaries()]
                return 0, {
                    "ok": True,
                    "command": "rules",
                    "action": "status",
                    "active_policy": active,
                    "revisions": history,
                }
            if args.action == "publish":
                if not args.rule_file:
                    return 2, {"ok": False, "command": "rules", "error": {"error_code": "MISSING_RULE_FILE"}}
                policy_payload = json.loads(Path(args.rule_file).read_text(encoding="utf-8"))
                try:
                    outcome = pipeline.rule_hub.publish(
                        RulePublishRequest(
                            expected_revision=args.expected_revision,
                            policy_payload=policy_payload,
                            published_by=args.operator,
                        )
                    )
                    return 0, {"ok": True, "command": "rules", "outcome": outcome.to_dict()}
                except StalePolicyRevisionError as exc:
                    return 2, {"ok": False, "command": "rules", "error": {"error_code": exc.code, "message": str(exc)}}

            if args.action == "rollback":
                try:
                    outcome = pipeline.rule_hub.rollback(
                        RuleRollbackRequest(
                            expected_revision=args.expected_revision,
                            target_revision=args.target_revision,
                            operator=args.operator,
                        )
                    )
                    return 0, {"ok": True, "command": "rules", "outcome": outcome.to_dict()}
                except (StalePolicyRevisionError, ValueError) as exc:
                    return 2, {"ok": False, "command": "rules", "error": {"error_code": "ROLLBACK_FAILED", "message": str(exc)}}

        if args.command == "eval":
            eval_path = Path(args.eval_file)
            if not eval_path.is_file():
                pkg_root = Path(__file__).resolve().parents[2]
                candidate = pkg_root / args.eval_file
                if candidate.is_file():
                    eval_path = candidate
                else:
                    return 2, {"ok": False, "command": "eval", "error": {"error_code": "EVAL_FILE_NOT_FOUND", "path": args.eval_file}}
            summary = pipeline.evaluator.evaluate_json_file(eval_path, default_k=args.k)
            return 0, {"ok": True, "command": "eval", "summary": summary.to_dict()}

        return 2, {"ok": False, "error": {"error_code": "UNKNOWN_COMMAND"}}
    finally:
        pipeline.close()
        if temp_ctx is not None:
            temp_ctx.cleanup()


def main(argv: Sequence[str] | None = None) -> int:
    code, payload = execute_cli(argv)
    print(json.dumps(payload, indent=2, ensure_ascii=False))
    return code


if __name__ == "__main__":
    sys.exit(main())
