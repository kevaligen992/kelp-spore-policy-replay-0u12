"""SHA-256 hash-chained dispatch/quarantine ledger with config_hash cache and atomic JSON export."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import uuid
from collections import Counter
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from kelp_spore_recall.kelp_dispatch_log.contracts import (
    AtomicExportReceipt,
    ChainVerificationReport,
    DispatchLogRecord,
    LedgerSummarySnapshot,
)
from kelp_spore_recall.quarantine_wal import (
    GENESIS_CHAIN_HASH,
    QuarantineWalStore,
    compute_chain_entry_hash,
)


class KelpDispatchLogService:
    """Manages tamper-evident dispatch records, config_hash summary cache, and atomic exports."""

    def __init__(self, store: QuarantineWalStore, active_config_hash: str = "init") -> None:
        self.store = store
        self.active_config_hash = active_config_hash
        self._summary_cache: dict[tuple[str, str], LedgerSummarySnapshot] = {}
        self.cache_hits = 0
        self.cache_misses = 0

    def invalidate_cache(self, new_config_hash: str) -> int:
        cleared = len(self._summary_cache)
        self._summary_cache.clear()
        self.active_config_hash = new_config_hash
        return cleared

    def cache_stats(self) -> dict[str, Any]:
        return {
            "active_config_hash": self.active_config_hash,
            "entries": len(self._summary_cache),
            "hits": self.cache_hits,
            "misses": self.cache_misses,
        }

    def record_dispatch(
        self,
        sea_area: str,
        cultivar: str,
        config_hash: str,
        verdict: str,
        total_allocated: int,
        body: dict[str, Any],
        entry_id: str | None = None,
        created_at_utc: str | None = None,
    ) -> DispatchLogRecord:
        assigned_id = entry_id or f"DSP-{uuid.uuid4().hex[:12].upper()}"
        ts_utc = created_at_utc or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        row = self.store.append_dispatch_record(
            entry_id=assigned_id,
            sea_area=sea_area.upper(),
            cultivar=cultivar.upper(),
            config_hash=config_hash,
            verdict=verdict,
            total_allocated=int(total_allocated),
            created_at_utc=ts_utc,
            body=body,
        )
        # Clear cached summaries on write so new dispatches reflect immediately.
        self._summary_cache.clear()
        return DispatchLogRecord.from_store_row(row)

    def list_records(self, limit: int = 200, sea_area: str | None = None) -> list[DispatchLogRecord]:
        raw_rows = self.store.fetch_dispatch_records(limit=limit)
        records = [DispatchLogRecord.from_store_row(r) for r in raw_rows]
        if sea_area:
            target = sea_area.strip().upper()
            records = [rec for rec in records if rec.sea_area == target]
        return records

    def summarize(self, config_hash: str | None = None, sea_area_filter: str | None = None) -> LedgerSummarySnapshot:
        eff_hash = config_hash or self.active_config_hash
        area_key = (sea_area_filter or "*").upper()
        cache_key = (eff_hash, area_key)
        cached = self._summary_cache.get(cache_key)
        if cached is not None:
            self.cache_hits += 1
            return replace(cached, cache_hit=True)

        self.cache_misses += 1
        records = self.list_records(limit=10000, sea_area=sea_area_filter)
        verdict_counts: Counter[str] = Counter()
        area_counts: Counter[str] = Counter()
        allocated_sum = 0
        for rec in records:
            verdict_counts[rec.verdict] += 1
            area_counts[rec.sea_area] += 1
            allocated_sum += rec.total_allocated

        snapshot = LedgerSummarySnapshot(
            config_hash=eff_hash,
            total_records=len(records),
            total_allocated_curtains=allocated_sum,
            verdict_counts=dict(sorted(verdict_counts.items())),
            sea_area_counts=dict(sorted(area_counts.items())),
            cache_hit=False,
        )
        self._summary_cache[cache_key] = snapshot
        return snapshot

    def verify_chain(self) -> ChainVerificationReport:
        rows = self.store.fetch_dispatch_records(limit=100000)
        if not rows:
            return ChainVerificationReport(
                valid=True,
                checked_count=0,
                head_hash=GENESIS_CHAIN_HASH,
                broken_seq=None,
                reason="EMPTY_CHAIN",
            )

        expected_prev = GENESIS_CHAIN_HASH
        expected_seq = 1
        head_hash = GENESIS_CHAIN_HASH
        for row in rows:
            seq_no = int(row["seq_no"])
            if seq_no != expected_seq:
                return ChainVerificationReport(
                    valid=False,
                    checked_count=expected_seq - 1,
                    head_hash=head_hash,
                    broken_seq=seq_no,
                    reason=f"SEQUENCE_GAP: expected {expected_seq}, got {seq_no}",
                )
            if str(row["prev_hash"]) != expected_prev:
                return ChainVerificationReport(
                    valid=False,
                    checked_count=seq_no - 1,
                    head_hash=head_hash,
                    broken_seq=seq_no,
                    reason=f"PREV_HASH_MISMATCH at seq {seq_no}",
                )
            recomputed = compute_chain_entry_hash(
                seq_no=seq_no,
                entry_id=str(row["entry_id"]),
                sea_area=str(row["sea_area"]),
                cultivar=str(row["cultivar"]),
                config_hash=str(row["config_hash"]),
                verdict=str(row["verdict"]),
                total_allocated=int(row["total_allocated"]),
                prev_hash=str(row["prev_hash"]),
                created_at_utc=str(row["created_at_utc"]),
                body_json=str(row["body_json"]),
            )
            if recomputed != str(row["entry_hash"]):
                return ChainVerificationReport(
                    valid=False,
                    checked_count=seq_no - 1,
                    head_hash=head_hash,
                    broken_seq=seq_no,
                    reason=f"ENTRY_HASH_TAMPERED at seq {seq_no}",
                )
            expected_prev = str(row["entry_hash"])
            head_hash = expected_prev
            expected_seq += 1

        return ChainVerificationReport(
            valid=True,
            checked_count=len(rows),
            head_hash=head_hash,
            broken_seq=None,
            reason="CHAIN_INTACT",
        )

    def export_ledger_atomic(self, target_path: str | Path, limit: int = 500) -> AtomicExportReceipt:
        destination = Path(target_path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        records = self.list_records(limit=limit)
        chain_status = self.verify_chain()
        exported_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        document = {
            "exported_at_utc": exported_at,
            "active_config_hash": self.active_config_hash,
            "chain_verification": chain_status.to_dict(),
            "records": [rec.to_dict() for rec in records],
        }
        serialized = json.dumps(document, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
        digest = hashlib.sha256(serialized.encode("utf-8")).hexdigest()

        tmp_path: str | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=str(destination.parent),
                prefix=f".{destination.stem}_",
                suffix=".tmp",
                delete=False,
            ) as tmp_file:
                tmp_path = tmp_file.name
                tmp_file.write(serialized)
                tmp_file.flush()
                os.fsync(tmp_file.fileno())
            os.replace(tmp_path, destination)
            tmp_path = None
        finally:
            if tmp_path is not None and os.path.exists(tmp_path):
                os.unlink(tmp_path)

        return AtomicExportReceipt(
            export_path=str(destination),
            record_count=len(records),
            chain_valid=chain_status.valid,
            export_sha256=digest,
            exported_at_utc=exported_at,
        )
