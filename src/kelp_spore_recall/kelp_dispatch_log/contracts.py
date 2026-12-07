"""Contracts for SHA-256 hash-chained spore-curtain dispatch and quarantine logs."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class DispatchLogRecord:
    """Immutable hash-chained ledger record for a single mariculture recall or quarantine event."""

    seq_no: int
    entry_id: str
    sea_area: str
    cultivar: str
    config_hash: str
    verdict: str
    total_allocated: int
    prev_hash: str
    entry_hash: str
    created_at_utc: str
    body: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_store_row(cls, row: dict[str, Any]) -> "DispatchLogRecord":
        return cls(
            seq_no=int(row["seq_no"]),
            entry_id=str(row["entry_id"]),
            sea_area=str(row["sea_area"]),
            cultivar=str(row["cultivar"]),
            config_hash=str(row["config_hash"]),
            verdict=str(row["verdict"]),
            total_allocated=int(row["total_allocated"]),
            prev_hash=str(row["prev_hash"]),
            entry_hash=str(row["entry_hash"]),
            created_at_utc=str(row["created_at_utc"]),
            body=dict(row.get("body", {})),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq_no": self.seq_no,
            "entry_id": self.entry_id,
            "sea_area": self.sea_area,
            "cultivar": self.cultivar,
            "config_hash": self.config_hash,
            "verdict": self.verdict,
            "total_allocated": self.total_allocated,
            "prev_hash": self.prev_hash,
            "entry_hash": self.entry_hash,
            "created_at_utc": self.created_at_utc,
            "body": self.body,
        }


@dataclass(frozen=True)
class ChainVerificationReport:
    """Verification status over the full SHA-256 hash chain."""

    valid: bool
    checked_count: int
    head_hash: str
    broken_seq: int | None = None
    reason: str = "CHAIN_INTACT"

    def to_dict(self) -> dict[str, Any]:
        return {
            "valid": self.valid,
            "checked_count": self.checked_count,
            "head_hash": self.head_hash,
            "broken_seq": self.broken_seq,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class AtomicExportReceipt:
    """Receipt emitted after atomic temp-file fsync + os.replace JSON ledger export."""

    export_path: str
    record_count: int
    chain_valid: bool
    export_sha256: str
    exported_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "export_path": self.export_path,
            "record_count": self.record_count,
            "chain_valid": self.chain_valid,
            "export_sha256": self.export_sha256,
            "exported_at_utc": self.exported_at_utc,
        }


@dataclass(frozen=True)
class LedgerSummarySnapshot:
    """Cached config_hash-bound summary of recorded dispatches and quarantine blocks."""

    config_hash: str
    total_records: int
    total_allocated_curtains: int
    verdict_counts: dict[str, int]
    sea_area_counts: dict[str, int]
    cache_hit: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "config_hash": self.config_hash,
            "total_records": self.total_records,
            "total_allocated_curtains": self.total_allocated_curtains,
            "verdict_counts": dict(self.verdict_counts),
            "sea_area_counts": dict(self.sea_area_counts),
            "cache_hit": self.cache_hit,
        }
