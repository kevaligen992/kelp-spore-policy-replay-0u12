"""Dedicated SQLite WAL persistence for offline replay runs, checkpoints, conclusions, withdrawals.

This store is deliberately separate from the production ``QuarantineWalStore``: replay must never
share tables with the live dispatch ledger or the online rule pointer, so an interrupted replay or
an online rule rollback cannot contaminate formal quotas or audit records.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any, Sequence

from kelp_spore_recall.spore_replay_compare.contracts import (
    ArmReplayOutcome,
    ConclusionStatus,
    PolicySnapshot,
    ReplayArm,
    ReplayOutcomeStatus,
    ReplayRunStatus,
    SeaAreaConclusion,
    WithdrawalMessage,
)


class ReplayRunNotFoundError(LookupError):
    """Raised when a replay run id does not exist in the replay WAL."""


class ReplayWalStore:
    """Thread-safe SQLite WAL backend for resumable two-policy replay runs with memory fallback."""

    def __init__(self, db_path: str | Path) -> None:
        self.requested_path = str(db_path)
        self.degraded_mode = False
        self.degraded_reason: str | None = None
        self._lock = threading.RLock()
        self._conn = self._open_connection(self.requested_path)
        self._ensure_schema()

    def _open_connection(self, raw_path: str) -> sqlite3.Connection:
        if raw_path == ":memory:":
            conn = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
            conn.row_factory = sqlite3.Row
            return conn
        target = Path(raw_path)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(target), check_same_thread=False, isolation_level=None)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA busy_timeout=3000;")
            conn.execute("CREATE TABLE IF NOT EXISTS _replay_wal_probe (probe_id INTEGER PRIMARY KEY);")
            conn.execute("DROP TABLE _replay_wal_probe;")
            return conn
        except (OSError, sqlite3.Error) as exc:
            self.degraded_mode = True
            self.degraded_reason = f"REPLAY_WAL_PATH_UNWRITABLE:{exc}"
            mem = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
            mem.row_factory = sqlite3.Row
            return mem

    def _ensure_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS replay_runs (
                    run_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    top_k INTEGER NOT NULL,
                    eval_k INTEGER NOT NULL,
                    channel_scales_json TEXT NOT NULL,
                    created_by TEXT NOT NULL,
                    created_at_utc TEXT NOT NULL,
                    updated_at_utc TEXT NOT NULL,
                    total_requests INTEGER NOT NULL,
                    baseline_snapshot_json TEXT NOT NULL,
                    candidate_snapshot_json TEXT NOT NULL,
                    request_payloads_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS replay_outcomes (
                    run_id TEXT NOT NULL,
                    arm TEXT NOT NULL,
                    request_id TEXT NOT NULL,
                    seq_no INTEGER NOT NULL,
                    sea_area TEXT NOT NULL,
                    outcome_json TEXT NOT NULL,
                    PRIMARY KEY (run_id, arm, request_id)
                );
                CREATE TABLE IF NOT EXISTS replay_conclusions (
                    conclusion_id TEXT PRIMARY KEY,
                    run_id TEXT NOT NULL,
                    sea_area TEXT NOT NULL,
                    arm TEXT NOT NULL,
                    status TEXT NOT NULL,
                    request_ids_json TEXT NOT NULL,
                    evidence_ids_json TEXT NOT NULL,
                    withdrawn_evidence_json TEXT NOT NULL,
                    withdrawn_at_utc TEXT
                );
                CREATE TABLE IF NOT EXISTS replay_conclusion_evidence (
                    run_id TEXT NOT NULL,
                    sea_area TEXT NOT NULL,
                    arm TEXT NOT NULL,
                    conclusion_id TEXT NOT NULL,
                    survival_record_id TEXT NOT NULL,
                    PRIMARY KEY (conclusion_id, survival_record_id)
                );
                CREATE TABLE IF NOT EXISTS replay_withdrawals (
                    run_id TEXT NOT NULL,
                    survival_record_id TEXT NOT NULL,
                    withdrawn_at_utc TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    source TEXT NOT NULL,
                    PRIMARY KEY (run_id, survival_record_id)
                );
                """
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ------------------------------------------------------------------ runs
    def create_run(
        self,
        run_id: str,
        baseline_snapshot: PolicySnapshot,
        candidate_snapshot: PolicySnapshot,
        request_payloads: Sequence[dict[str, Any]],
        top_k: int,
        eval_k: int,
        channel_scales: tuple[float, float, float],
        created_by: str,
        created_at_utc: str,
    ) -> ReplayRunStatus:
        """Insert a new run row; return the existing status if the run already exists (resume)."""
        with self._lock:
            existing = self._conn.execute(
                "SELECT status FROM replay_runs WHERE run_id = ?", (run_id,)
            ).fetchone()
            if existing is not None:
                return ReplayRunStatus(str(existing["status"]))
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    """
                    INSERT INTO replay_runs (
                        run_id, status, top_k, eval_k, channel_scales_json, created_by,
                        created_at_utc, updated_at_utc, total_requests,
                        baseline_snapshot_json, candidate_snapshot_json, request_payloads_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        ReplayRunStatus.PENDING.value,
                        int(top_k),
                        int(eval_k),
                        json.dumps(list(channel_scales), ensure_ascii=False),
                        created_by,
                        created_at_utc,
                        created_at_utc,
                        len(request_payloads),
                        json.dumps(baseline_snapshot.to_dict(), ensure_ascii=False, sort_keys=True),
                        json.dumps(candidate_snapshot.to_dict(), ensure_ascii=False, sort_keys=True),
                        json.dumps(list(request_payloads), ensure_ascii=False, sort_keys=True),
                    ),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            return ReplayRunStatus.PENDING

    def update_run_status(self, run_id: str, status: ReplayRunStatus, updated_at_utc: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE replay_runs SET status = ?, updated_at_utc = ? WHERE run_id = ?",
                (status.value, updated_at_utc, run_id),
            )

    def get_run_row(self, run_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM replay_runs WHERE run_id = ?", (run_id,)).fetchone()
            if row is None:
                raise ReplayRunNotFoundError(run_id)
            return dict(row)

    def list_run_ids(self) -> list[str]:
        with self._lock:
            rows = self._conn.execute("SELECT run_id FROM replay_runs ORDER BY created_at_utc ASC").fetchall()
            return [str(r["run_id"]) for r in rows]

    def load_run_request_payloads(self, run_id: str) -> list[dict[str, Any]]:
        row = self.get_run_row(run_id)
        return list(json.loads(str(row["request_payloads_json"])))

    def load_snapshots(self, run_id: str) -> tuple[PolicySnapshot, PolicySnapshot]:
        row = self.get_run_row(run_id)
        baseline = PolicySnapshot.from_mapping(json.loads(str(row["baseline_snapshot_json"])))
        candidate = PolicySnapshot.from_mapping(json.loads(str(row["candidate_snapshot_json"])))
        return baseline, candidate

    # --------------------------------------------------------------- outcomes
    def has_outcome(self, run_id: str, arm: ReplayArm, request_id: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM replay_outcomes WHERE run_id = ? AND arm = ? AND request_id = ?",
                (run_id, arm.value, request_id),
            ).fetchone()
            return row is not None

    def save_outcome(self, outcome: ArmReplayOutcome, seq_no: int) -> None:
        """Idempotent checkpoint insert; a duplicated replay segment never creates double rows."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    """
                    INSERT OR IGNORE INTO replay_outcomes (
                        run_id, arm, request_id, seq_no, sea_area, outcome_json
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        outcome.run_id,
                        outcome.arm.value,
                        outcome.request_id,
                        int(seq_no),
                        outcome.sea_area,
                        json.dumps(outcome.to_dict(), ensure_ascii=False, sort_keys=True),
                    ),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def count_outcomes(self, run_id: str, arm: ReplayArm) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS n FROM replay_outcomes WHERE run_id = ? AND arm = ?",
                (run_id, arm.value),
            ).fetchone()
            return int(row["n"])

    def load_outcomes(self, run_id: str) -> list[ArmReplayOutcome]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT outcome_json FROM replay_outcomes WHERE run_id = ? ORDER BY seq_no ASC, arm ASC",
                (run_id,),
            ).fetchall()
        return [_outcome_from_json(str(r["outcome_json"])) for r in rows]

    # ------------------------------------------------------------- conclusions
    def replace_conclusions(self, run_id: str, conclusions: Sequence[SeaAreaConclusion]) -> None:
        """Persist the idempotent conclusion projection derived from current outcomes + withdrawals."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute("DELETE FROM replay_conclusions WHERE run_id = ?", (run_id,))
                self._conn.execute("DELETE FROM replay_conclusion_evidence WHERE run_id = ?", (run_id,))
                for conclusion in conclusions:
                    self._conn.execute(
                        """
                        INSERT INTO replay_conclusions (
                            conclusion_id, run_id, sea_area, arm, status, request_ids_json,
                            evidence_ids_json, withdrawn_evidence_json, withdrawn_at_utc
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            conclusion.conclusion_id,
                            run_id,
                            conclusion.sea_area,
                            conclusion.arm.value,
                            conclusion.status.value,
                            json.dumps(list(conclusion.request_ids), ensure_ascii=False),
                            json.dumps(list(conclusion.evidence_record_ids), ensure_ascii=False),
                            json.dumps(list(conclusion.withdrawn_evidence_ids), ensure_ascii=False),
                            conclusion.withdrawn_at_utc,
                        ),
                    )
                    for evidence_id in conclusion.evidence_record_ids:
                        self._conn.execute(
                            """
                            INSERT OR IGNORE INTO replay_conclusion_evidence (
                                run_id, sea_area, arm, conclusion_id, survival_record_id
                            ) VALUES (?, ?, ?, ?, ?)
                            """,
                            (
                                run_id,
                                conclusion.sea_area,
                                conclusion.arm.value,
                                conclusion.conclusion_id,
                                evidence_id,
                            ),
                        )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def load_conclusions(self, run_id: str) -> list[SeaAreaConclusion]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM replay_conclusions WHERE run_id = ? ORDER BY sea_area ASC, arm ASC",
                (run_id,),
            ).fetchall()
        return [
            SeaAreaConclusion(
                conclusion_id=str(r["conclusion_id"]),
                run_id=run_id,
                sea_area=str(r["sea_area"]),
                arm=ReplayArm(str(r["arm"])),
                status=ConclusionStatus(str(r["status"])),
                request_ids=tuple(json.loads(str(r["request_ids_json"]))),
                evidence_record_ids=tuple(json.loads(str(r["evidence_ids_json"]))),
                withdrawn_evidence_ids=tuple(json.loads(str(r["withdrawn_evidence_json"]))),
                withdrawn_at_utc=r["withdrawn_at_utc"],
            )
            for r in rows
        ]

    def find_conclusions_using_evidence(self, run_id: str, survival_record_id: str) -> list[SeaAreaConclusion]:
        conclusions = self.load_conclusions(run_id)
        return [c for c in conclusions if survival_record_id in c.evidence_record_ids]

    # -------------------------------------------------------------- withdrawals
    def record_withdrawal(self, run_id: str, message: WithdrawalMessage) -> bool:
        """Insert a withdrawal idempotently; return False when this record was already withdrawn."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cursor = self._conn.execute(
                    """
                    INSERT OR IGNORE INTO replay_withdrawals (
                        run_id, survival_record_id, withdrawn_at_utc, reason, source
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        message.survival_record_id,
                        message.withdrawn_at_utc,
                        message.reason,
                        message.source,
                    ),
                )
                inserted = cursor.rowcount > 0
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return inserted

    def load_withdrawals(self, run_id: str) -> list[WithdrawalMessage]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM replay_withdrawals WHERE run_id = ? ORDER BY withdrawn_at_utc ASC",
                (run_id,),
            ).fetchall()
        return [
            WithdrawalMessage(
                survival_record_id=str(r["survival_record_id"]),
                withdrawn_at_utc=str(r["withdrawn_at_utc"]),
                reason=str(r["reason"]),
                source=str(r["source"]),
            )
            for r in rows
        ]

    def withdrawn_record_ids(self, run_id: str) -> set[str]:
        return {item.survival_record_id for item in self.load_withdrawals(run_id)}


def _outcome_from_json(raw: str) -> ArmReplayOutcome:
    data = json.loads(raw)
    return ArmReplayOutcome(
        run_id=str(data["run_id"]),
        arm=ReplayArm(str(data["arm"])),
        request_id=str(data["request_id"]),
        sea_area=str(data["sea_area"]),
        status=ReplayOutcomeStatus(str(data["status"])),
        config_hash=str(data["config_hash"]),
        revision=int(data["revision"]),
        recalled_ids=tuple(data.get("recalled_ids", ())),
        allowed_ids=tuple(data.get("allowed_ids", ())),
        blocked_ids=tuple(data.get("blocked_ids", ())),
        blocked_rule_ids=tuple(data.get("blocked_rule_ids", ())),
        quota_plan_total=int(data.get("quota_plan_total", 0)),
        requested_quota=int(data.get("requested_quota", 0)),
        survival_evidence_ids=tuple(data.get("survival_evidence_ids", ())),
        ood_rejected=bool(data.get("ood_rejected", False)),
        free_energy=data.get("free_energy"),
        error_code=data.get("error_code"),
        error_message=data.get("error_message"),
    )
