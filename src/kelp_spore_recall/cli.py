"""CLI entrypoint for kelp_spore_recall supporting demo, degraded, recall, rules, and eval."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Sequence

from kelp_spore_recall.quarantine_wal import StalePolicyRevisionError
from kelp_spore_recall.pipeline import KelpSporePipeline
from kelp_spore_recall.redtide_rule_hub.contracts import RulePublishRequest, RuleRollbackRequest
from kelp_spore_recall.spore_query_intake.contracts import SporeIntakeValidationError
from kelp_spore_recall.spore_replay_compare.contracts import (
    ReplayArm,
    ReplayRunRequest,
    WithdrawalMessage,
)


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

    replay_parser = subparsers.add_parser(
        "replay", help="Replay historical dispatch requests under two frozen recall/quarantine policies"
    )
    replay_parser.add_argument(
        "--action", choices=["run", "resume", "report", "withdraw"], default="run"
    )
    replay_parser.add_argument("--run-id", default="REPLAY-BATCH-01")
    replay_parser.add_argument("--request-file", default="sample_data/historical_dispatch_requests.json")
    replay_parser.add_argument("--replay-db", default="", help="Dedicated replay WAL SQLite path")
    replay_parser.add_argument(
        "--baseline-revision", type=int, default=1, help="Source policy-store revision for the baseline arm"
    )
    replay_parser.add_argument(
        "--candidate-revision",
        type=int,
        default=0,
        help="Source policy-store revision for the candidate arm (0 falls back to --candidate-policy-file)",
    )
    replay_parser.add_argument(
        "--candidate-policy-file",
        default="configs/kelp_policy_candidate.json",
        help="Self-contained candidate policy payload when the revision is absent from the store",
    )
    replay_parser.add_argument(
        "--baseline-policy-file",
        default="",
        help="Optional self-contained baseline policy payload overriding the revision lookup",
    )
    replay_parser.add_argument("--withdrawal-file", default="sample_data/survival_withdrawals.json")
    replay_parser.add_argument("--top-k", type=int, default=8)
    replay_parser.add_argument("--eval-k", type=int, default=3)
    replay_parser.add_argument("--report-file", default="", help="Optional path to atomically write the report JSON")

    return parser


def _open_pipeline(args: argparse.Namespace) -> tuple[KelpSporePipeline, tempfile.TemporaryDirectory[str] | None]:
    cfg_dir = args.config_dir or None
    if args.db_path:
        return KelpSporePipeline(db_path=args.db_path, config_dir=cfg_dir), None
    temp_ctx = tempfile.TemporaryDirectory(prefix="kelp_cli_")
    db_file = Path(temp_ctx.name) / "cli_wal.sqlite"
    return KelpSporePipeline(db_path=db_file, config_dir=cfg_dir), temp_ctx


def _resolve_repo_path(raw_path: str) -> Path:
    path = Path(raw_path)
    if path.is_file():
        return path
    pkg_root = Path(__file__).resolve().parents[2]
    return pkg_root / raw_path


def _freeze_snapshots(replay_service, args: argparse.Namespace):
    """Freeze baseline/candidate policy snapshots from revisions or self-contained payload files."""
    if args.baseline_policy_file:
        baseline_payload = json.loads(_resolve_repo_path(args.baseline_policy_file).read_text(encoding="utf-8"))
        baseline_snapshot = replay_service.snapshot_policy_payload(ReplayArm.BASELINE, baseline_payload)
    else:
        baseline_snapshot = replay_service.snapshot_policy_revision(
            ReplayArm.BASELINE, args.baseline_revision
        )

    if args.candidate_revision and args.candidate_revision > 0:
        candidate_snapshot = replay_service.snapshot_policy_revision(
            ReplayArm.CANDIDATE, args.candidate_revision
        )
    else:
        candidate_path = _resolve_repo_path(args.candidate_policy_file)
        if not candidate_path.is_file():
            raise FileNotFoundError(f"CANDIDATE_POLICY_FILE_NOT_FOUND:{candidate_path}")
        candidate_payload = json.loads(candidate_path.read_text(encoding="utf-8"))
        candidate_snapshot = replay_service.snapshot_policy_payload(
            ReplayArm.CANDIDATE, candidate_payload
        )
    return baseline_snapshot, candidate_snapshot


def _handle_replay(pipeline: KelpSporePipeline, args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    replay_db = args.replay_db or str(
        Path(tempfile.gettempdir()) / "kelp_replay" / f"{args.run_id}.sqlite"
    )
    Path(replay_db).parent.mkdir(parents=True, exist_ok=True)
    replay_service = pipeline.build_replay_service(replay_db)

    try:
        if args.action in {"run", "resume"}:
            request_path = _resolve_repo_path(args.request_file)
            if not request_path.is_file():
                return 2, {
                    "ok": False,
                    "command": "replay",
                    "error": {"error_code": "REPLAY_REQUEST_FILE_NOT_FOUND", "path": args.request_file},
                }
            request_doc = json.loads(request_path.read_text(encoding="utf-8"))
            baseline_snapshot, candidate_snapshot = _freeze_snapshots(replay_service, args)
            run_request = ReplayRunRequest(
                run_id=args.run_id,
                requests=tuple(request_doc.get("requests", [])),
                baseline_snapshot=baseline_snapshot,
                candidate_snapshot=candidate_snapshot,
                top_k=args.top_k,
                eval_k=args.eval_k,
            )
            report = replay_service.start_or_resume_run(run_request)
            payload = {"ok": True, "command": "replay", "action": args.action, "replay_db": replay_db, "report": report.to_dict()}
            if args.report_file:
                _atomic_write_report(args.report_file, payload)
            return 0, payload

        if args.action == "withdraw":
            withdrawal_path = _resolve_repo_path(args.withdrawal_file)
            if not withdrawal_path.is_file():
                return 2, {
                    "ok": False,
                    "command": "replay",
                    "error": {"error_code": "WITHDRAWAL_FILE_NOT_FOUND", "path": args.withdrawal_file},
                }
            withdrawal_doc = json.loads(withdrawal_path.read_text(encoding="utf-8"))
            messages = [WithdrawalMessage.from_mapping(item) for item in withdrawal_doc.get("withdrawals", [])]
            report = replay_service.register_withdrawals(args.run_id, messages)
            return 0, {"ok": True, "command": "replay", "action": "withdraw", "report": report.to_dict()}

        report = replay_service.get_run_report(args.run_id)
        payload = {"ok": True, "command": "replay", "action": "report", "report": report.to_dict()}
        if args.report_file:
            _atomic_write_report(args.report_file, payload)
        return 0, payload
    except LookupError as exc:
        return 2, {"ok": False, "command": "replay", "error": {"error_code": "REPLAY_RUN_NOT_FOUND", "message": str(exc)}}
    except (OSError, ValueError, KeyError) as exc:
        return 2, {"ok": False, "command": "replay", "error": {"error_code": "REPLAY_INPUT_INVALID", "message": str(exc)}}


def _atomic_write_report(raw_target: str, payload: dict[str, Any]) -> None:
    target = Path(raw_target)
    target.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=str(target.parent), prefix=f".{target.stem}_", suffix=".tmp", delete=False
        ) as tmp_file:
            tmp_path = tmp_file.name
            tmp_file.write(serialized)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None and os.path.exists(tmp_path):
            os.unlink(tmp_path)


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

        if args.command == "replay":
            return _handle_replay(pipeline, args)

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
