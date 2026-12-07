"""Contracts for three-channel kelp spore-curtain recall and RRF+Z-Score fusion."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class SporeCurtainLot:
    """Nursery spore-curtain lot metadata and oceanographic monitoring snapshot."""

    curtain_id: str
    nursery_id: str
    sea_area: str
    cultivar: str
    substrate: str
    raft_depth_m: float
    ideal_sst_c: float
    ideal_salinity_psu: float
    spore_density_per_cm2: float
    historical_survival_rate: float
    exposure_propensity: float
    exposure_position: int
    available_curtains: int
    sst_c: float
    pst_ug_100g: float
    algal_cells_per_l: int
    tags: tuple[str, ...] = ()

    @classmethod
    def from_mapping(cls, raw: dict[str, Any]) -> "SporeCurtainLot":
        return cls(
            curtain_id=str(raw["curtain_id"]),
            nursery_id=str(raw["nursery_id"]),
            sea_area=str(raw["sea_area"]).upper(),
            cultivar=str(raw["cultivar"]).upper(),
            substrate=str(raw.get("substrate", "polyamide_twine")),
            raft_depth_m=float(raw["raft_depth_m"]),
            ideal_sst_c=float(raw["ideal_sst_c"]),
            ideal_salinity_psu=float(raw["ideal_salinity_psu"]),
            spore_density_per_cm2=float(raw["spore_density_per_cm2"]),
            historical_survival_rate=float(raw["historical_survival_rate"]),
            exposure_propensity=float(raw.get("exposure_propensity", 0.5)),
            exposure_position=int(raw.get("exposure_position", 1)),
            available_curtains=int(raw.get("available_curtains", 20)),
            sst_c=float(raw["sst_c"]),
            pst_ug_100g=float(raw.get("pst_ug_100g", 0.0)),
            algal_cells_per_l=int(raw.get("algal_cells_per_l", 0)),
            tags=tuple(str(t).lower() for t in raw.get("tags", ())),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "curtain_id": self.curtain_id,
            "nursery_id": self.nursery_id,
            "sea_area": self.sea_area,
            "cultivar": self.cultivar,
            "substrate": self.substrate,
            "raft_depth_m": self.raft_depth_m,
            "ideal_sst_c": self.ideal_sst_c,
            "ideal_salinity_psu": self.ideal_salinity_psu,
            "spore_density_per_cm2": self.spore_density_per_cm2,
            "historical_survival_rate": self.historical_survival_rate,
            "exposure_propensity": self.exposure_propensity,
            "exposure_position": self.exposure_position,
            "available_curtains": self.available_curtains,
            "sst_c": self.sst_c,
            "pst_ug_100g": self.pst_ug_100g,
            "algal_cells_per_l": self.algal_cells_per_l,
            "tags": list(self.tags),
        }


@dataclass(frozen=True)
class RecallFusionConfig:
    """Hyperparameters controlling RRF damping and Z-Score blend weights."""

    rrf_k: int = 60
    rrf_weight: float = 0.58
    zscore_weight: float = 0.42
    top_k: int = 8
    channel_scales: tuple[float, float, float] = (1.0, 1.0, 1.0)


@dataclass(frozen=True)
class ChannelScoreBreakdown:
    """Per-channel raw scores, Z-normalized sigmoids, and rank positions."""

    dense_raw: float
    sparse_raw: float
    survival_raw: float
    dense_rank: int
    sparse_rank: int
    survival_rank: int
    dense_z_sig: float
    sparse_z_sig: float
    survival_z_sig: float
    rrf_score: float
    fused_score: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "dense_raw": round(self.dense_raw, 6),
            "sparse_raw": round(self.sparse_raw, 6),
            "survival_raw": round(self.survival_raw, 6),
            "dense_rank": self.dense_rank,
            "sparse_rank": self.sparse_rank,
            "survival_rank": self.survival_rank,
            "dense_z_sig": round(self.dense_z_sig, 6),
            "sparse_z_sig": round(self.sparse_z_sig, 6),
            "survival_z_sig": round(self.survival_z_sig, 6),
            "rrf_score": round(self.rrf_score, 6),
            "fused_score": round(self.fused_score, 6),
        }


@dataclass(frozen=True)
class MultiRecallCandidate:
    """Ranked spore-curtain candidate emitted by multi-channel fusion."""

    lot: SporeCurtainLot
    fused_score: float
    breakdown: ChannelScoreBreakdown

    def to_dict(self) -> dict[str, Any]:
        return {
            "curtain_id": self.lot.curtain_id,
            "nursery_id": self.lot.nursery_id,
            "sea_area": self.lot.sea_area,
            "cultivar": self.lot.cultivar,
            "fused_score": round(self.fused_score, 6),
            "breakdown": self.breakdown.to_dict(),
        }


@dataclass(frozen=True)
class MultiRecallResult:
    """Output bundle from three-channel recall and RRF+Z-Score fusion."""

    request_id: str
    candidates: tuple[MultiRecallCandidate, ...] = field(default_factory=tuple)
    total_catalog_size: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "total_catalog_size": self.total_catalog_size,
            "candidates": [cand.to_dict() for cand in self.candidates],
        }
