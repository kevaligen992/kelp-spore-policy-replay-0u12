"""Contracts for IPS position-bias debiasing, shifted Softmax calibration, and OOD rejection."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class CalibrationParams:
    """Calibration hyperparameters for IPS clipping, temperature scaling, and OOD energy."""

    temperature: float = 1.25
    min_propensity: float = 0.05
    max_ips_multiplier: float = 4.0
    ood_energy_cutoff: float = -1.15

    def to_dict(self) -> dict[str, float]:
        return {
            "temperature": self.temperature,
            "min_propensity": self.min_propensity,
            "max_ips_multiplier": self.max_ips_multiplier,
            "ood_energy_cutoff": self.ood_energy_cutoff,
        }


@dataclass(frozen=True)
class CalibratedCandidate:
    """IPS-debiased and temperature-calibrated candidate utility record."""

    curtain_id: str
    nursery_id: str
    sea_area: str
    cultivar: str
    available_curtains: int
    exposure_position: int
    raw_propensity: float
    clipped_ips_weight: float
    normalized_ips_weight: float
    raw_logit: float
    calibrated_prob: float
    debiased_utility: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "curtain_id": self.curtain_id,
            "nursery_id": self.nursery_id,
            "sea_area": self.sea_area,
            "cultivar": self.cultivar,
            "available_curtains": self.available_curtains,
            "exposure_position": self.exposure_position,
            "raw_propensity": round(self.raw_propensity, 6),
            "clipped_ips_weight": round(self.clipped_ips_weight, 6),
            "normalized_ips_weight": round(self.normalized_ips_weight, 6),
            "raw_logit": round(self.raw_logit, 6),
            "calibrated_prob": round(self.calibrated_prob, 8),
            "debiased_utility": round(self.debiased_utility, 6),
        }


@dataclass(frozen=True)
class CalibrationOutcome:
    """Result of shifted Softmax calibration and Helmholtz free-energy OOD check."""

    status: str
    ood_rejected: bool
    free_energy: float
    logsumexp_value: float
    temperature: float
    config_hash: str
    candidates: tuple[CalibratedCandidate, ...] = field(default_factory=tuple)
    probabilities: tuple[float, ...] = field(default_factory=tuple)
    cache_hit: bool = False
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "ood_rejected": self.ood_rejected,
            "free_energy": round(self.free_energy, 8),
            "logsumexp_value": round(self.logsumexp_value, 8),
            "temperature": self.temperature,
            "config_hash": self.config_hash,
            "cache_hit": self.cache_hit,
            "reason": self.reason,
            "probabilities": [round(p, 8) for p in self.probabilities],
            "candidates": [c.to_dict() for c in self.candidates],
        }
