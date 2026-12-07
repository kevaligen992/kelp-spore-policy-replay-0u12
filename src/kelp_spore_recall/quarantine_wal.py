"""SQLite WAL persistence layer for red-tide policy revisions and SHA-256 dispatch chains."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

GENESIS_CHAIN_HASH = "0" * 64


class StalePolicyRevisionError(RuntimeError):
    """Raised when an optimistic revision lock check fails inside BEGIN IMMEDIATE."""

    def __init__(self, expected_revision: int, actual_revision: int) -> None:
        self.code = "STALE_REVISION_CONFLICT"
        self.expected_revision = expected_revision
        self.actual_revision = actual_revision
        super().__init__(
            f"{self.code}: expected revision {expected_revision}, active revision is {actual_revision}"
        )


def compute_policy_hash(payload: dict[str, Any]) -> str:
    """Compute canonical SHA-256 digest of policy parameters and quarantine rules."""
    normalized = {
        "policy_id": payload.get("policy_id", ""),
        "rrf_k": int(payload.get("rrf_k", 60)),
        "rrf_weight": round(float(payload.get("rrf_weight", 0.58)), 6),
        "zscore_weight": round(float(payload.get("zscore_weight", 0.42)), 6),
        "ips_min_propensity": round(float(payload.get("ips_min_propensity", 0.05)), 6),
        "calibration_temperature": round(float(payload.get("calibration_temperature", 1.25)), 6),
        "ood_energy_cutoff": round(float(payload.get("ood_energy_cutoff", -1.15)), 6),
        "default_rules": sorted(
            payload.get("default_rules", []),
            key=lambda item: (str(item.get("rule_id", "")), int(item.get("priority_tier", 0))),
        ),
    }
    encoded = json.dumps(normalized, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def compute_chain_entry_hash(
    seq_no: int,
    entry_id: str,
    sea_area: str,
    cultivar: str,
    config_hash: str,
    verdict: str,
    total_allocated: int,
    prev_hash: str,
    created_at_utc: str,
    body_json: str,
) -> str:
    """Compute deterministic SHA-256 hash linking a dispatch ledger row to its predecessor."""
    envelope = json.dumps(
        {
            "seq_no": seq_no,
            "entry_id": entry_id,
            "sea_area": sea_area,
            "cultivar": cultivar,
            "config_hash": config_hash,
            "verdict": verdict,
            "total_allocated": total_allocated,
            "prev_hash": prev_hash,
            "created_at_utc": created_at_utc,
            "body_json": body_json,
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(envelope).hexdigest()


class QuarantineWalStore:
    """Thread-safe SQLite WAL backend with graceful in-memory fallback on unwritable paths."""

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
            conn.execute("CREATE TABLE IF NOT EXISTS _wal_probe (probe_id INTEGER PRIMARY KEY);")
            conn.execute("DROP TABLE _wal_probe;")
            return conn
        except (OSError, sqlite3.Error) as exc:
            self.degraded_mode = True
            self.degraded_reason = f"WAL_PATH_UNWRITABLE:{exc}"
            mem = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
            mem.row_factory = sqlite3.Row
            return mem

    def _ensure_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS policy_revisions (
                    revision INTEGER PRIMARY KEY,
                    policy_id TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    published_by TEXT NOT NULL,
                    published_at_utc TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    parent_revision INTEGER
                );
                CREATE TABLE IF NOT EXISTS active_policy_pointer (
                    slot_id INTEGER PRIMARY KEY CHECK (slot_id = 1),
                    active_revision INTEGER NOT NULL,
                    config_hash TEXT NOT NULL,
                    updated_at_utc TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS dispatch_chain_entries (
                    seq_no INTEGER PRIMARY KEY AUTOINCREMENT,
                    entry_id TEXT NOT NULL UNIQUE,
                    sea_area TEXT NOT NULL,
                    cultivar TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    verdict TEXT NOT NULL,
                    total_allocated INTEGER NOT NULL,
                    prev_hash TEXT NOT NULL,
                    entry_hash TEXT NOT NULL,
                    created_at_utc TEXT NOT NULL,
                    body_json TEXT NOT NULL
                );
                """
            )

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def bootstrap_policy(self, initial_payload: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT active_revision FROM active_policy_pointer WHERE slot_id = 1"
                ).fetchone()
                if row is not None:
                    self._conn.execute("COMMIT")
                    return self.get_active_policy()
                rev = int(initial_payload.get("revision", 1))
                policy_id = str(initial_payload.get("policy_id", "kelp-policy-base"))
                pub_by = str(initial_payload.get("published_by", "system-seed"))
                pub_at = str(
                    initial_payload.get("published_at_utc")
                    or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                )
                cfg_hash = compute_policy_hash(initial_payload)
                payload_copy = dict(initial_payload)
                payload_copy["revision"] = rev
                payload_json = json.dumps(payload_copy, sort_keys=True, ensure_ascii=False)
                self._conn.execute(
                    """
                    INSERT INTO policy_revisions (
                        revision, policy_id, config_hash, published_by, published_at_utc, payload_json, parent_revision
                    ) VALUES (?, ?, ?, ?, ?, ?, NULL)
                    """,
                    (rev, policy_id, cfg_hash, pub_by, pub_at, payload_json),
                )
                self._conn.execute(
                    """
                    INSERT INTO active_policy_pointer (slot_id, active_revision, config_hash, updated_at_utc)
                    VALUES (1, ?, ?, ?)
                    """,
                    (rev, cfg_hash, pub_at),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return self.get_active_policy()

    def get_active_policy(self) -> dict[str, Any]:
        with self._lock:
            ptr = self._conn.execute(
                "SELECT active_revision, config_hash, updated_at_utc FROM active_policy_pointer WHERE slot_id = 1"
            ).fetchone()
            if ptr is None:
                raise LookupError("NO_ACTIVE_POLICY")
            rev_row = self._conn.execute(
                "SELECT * FROM policy_revisions WHERE revision = ?",
                (int(ptr["active_revision"]),),
            ).fetchone()
            if rev_row is None:
                raise LookupError("MISSING_POLICY_REVISION")
            return self._row_to_policy_dict(rev_row)

    def get_policy_revision(self, revision: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM policy_revisions WHERE revision = ?",
                (int(revision),),
            ).fetchone()
            return self._row_to_policy_dict(row) if row is not None else None

    def list_revisions(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM policy_revisions ORDER BY revision ASC"
            ).fetchall()
            return [self._row_to_policy_dict(row) for row in rows]

    def commit_policy_revision(
        self,
        expected_revision: int,
        policy_payload: dict[str, Any],
        published_by: str,
        published_at_utc: str,
        parent_revision: int | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                ptr = self._conn.execute(
                    "SELECT active_revision FROM active_policy_pointer WHERE slot_id = 1"
                ).fetchone()
                actual_rev = int(ptr["active_revision"]) if ptr is not None else 0
                if actual_rev != int(expected_revision):
                    raise StalePolicyRevisionError(int(expected_revision), actual_rev)
                max_row = self._conn.execute(
                    "SELECT COALESCE(MAX(revision), 0) AS max_rev FROM policy_revisions"
                ).fetchone()
                next_rev = max(actual_rev, int(max_row["max_rev"])) + 1
                payload_copy = dict(policy_payload)
                payload_copy["revision"] = next_rev
                payload_copy["published_by"] = published_by
                payload_copy["published_at_utc"] = published_at_utc
                cfg_hash = compute_policy_hash(payload_copy)
                policy_id = str(payload_copy.get("policy_id", f"kelp-policy-r{next_rev}"))
                payload_json = json.dumps(payload_copy, sort_keys=True, ensure_ascii=False)
                self._conn.execute(
                    """
                    INSERT INTO policy_revisions (
                        revision, policy_id, config_hash, published_by, published_at_utc, payload_json, parent_revision
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (next_rev, policy_id, cfg_hash, published_by, published_at_utc, payload_json, parent_revision),
                )
                self._conn.execute(
                    """
                    UPDATE active_policy_pointer
                    SET active_revision = ?, config_hash = ?, updated_at_utc = ?
                    WHERE slot_id = 1
                    """,
                    (next_rev, cfg_hash, published_at_utc),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return self.get_active_policy()

    def rollback_policy_revision(
        self,
        expected_revision: int,
        target_revision: int,
        operator: str,
        rollback_at_utc: str,
    ) -> dict[str, Any]:
        target = self.get_policy_revision(target_revision)
        if target is None:
            raise ValueError(f"TARGET_REVISION_NOT_FOUND:{target_revision}")
        restored_payload = dict(target["payload"])
        restored_payload["policy_id"] = target["policy_id"]
        return self.commit_policy_revision(
            expected_revision=expected_revision,
            policy_payload=restored_payload,
            published_by=operator,
            published_at_utc=rollback_at_utc,
            parent_revision=target_revision,
        )

    def append_dispatch_record(
        self,
        entry_id: str,
        sea_area: str,
        cultivar: str,
        config_hash: str,
        verdict: str,
        total_allocated: int,
        created_at_utc: str,
        body: dict[str, Any],
    ) -> dict[str, Any]:
        body_json = json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                last_row = self._conn.execute(
                    "SELECT seq_no, entry_hash FROM dispatch_chain_entries ORDER BY seq_no DESC LIMIT 1"
                ).fetchone()
                prev_hash = str(last_row["entry_hash"]) if last_row is not None else GENESIS_CHAIN_HASH
                next_seq = (int(last_row["seq_no"]) + 1) if last_row is not None else 1
                entry_hash = compute_chain_entry_hash(
                    seq_no=next_seq,
                    entry_id=entry_id,
                    sea_area=sea_area,
                    cultivar=cultivar,
                    config_hash=config_hash,
                    verdict=verdict,
                    total_allocated=total_allocated,
                    prev_hash=prev_hash,
                    created_at_utc=created_at_utc,
                    body_json=body_json,
                )
                self._conn.execute(
                    """
                    INSERT INTO dispatch_chain_entries (
                        seq_no, entry_id, sea_area, cultivar, config_hash, verdict,
                        total_allocated, prev_hash, entry_hash, created_at_utc, body_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        next_seq,
                        entry_id,
                        sea_area,
                        cultivar,
                        config_hash,
                        verdict,
                        total_allocated,
                        prev_hash,
                        entry_hash,
                        created_at_utc,
                        body_json,
                    ),
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
            row = self._conn.execute(
                "SELECT * FROM dispatch_chain_entries WHERE seq_no = ?",
                (next_seq,),
            ).fetchone()
            return self._row_to_dispatch_dict(row)

    def fetch_dispatch_records(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM dispatch_chain_entries ORDER BY seq_no ASC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
            return [self._row_to_dispatch_dict(row) for row in rows]

    @staticmethod
    def _row_to_policy_dict(row: sqlite3.Row) -> dict[str, Any]:
        payload = json.loads(str(row["payload_json"]))
        return {
            "revision": int(row["revision"]),
            "policy_id": str(row["policy_id"]),
            "config_hash": str(row["config_hash"]),
            "published_by": str(row["published_by"]),
            "published_at_utc": str(row["published_at_utc"]),
            "parent_revision": row["parent_revision"],
            "payload": payload,
        }

    @staticmethod
    def _row_to_dispatch_dict(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "seq_no": int(row["seq_no"]),
            "entry_id": str(row["entry_id"]),
            "sea_area": str(row["sea_area"]),
            "cultivar": str(row["cultivar"]),
            "config_hash": str(row["config_hash"]),
            "verdict": str(row["verdict"]),
            "total_allocated": int(row["total_allocated"]),
            "prev_hash": str(row["prev_hash"]),
            "entry_hash": str(row["entry_hash"]),
            "created_at_utc": str(row["created_at_utc"]),
            "body_json": str(row["body_json"]),
            "body": json.loads(str(row["body_json"])),
        }
