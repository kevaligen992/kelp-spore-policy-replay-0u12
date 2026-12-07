"""IPS exposure debiasing, +-500 shifted LogSumExp/Softmax, and Helmholtz OOD rejection."""

from __future__ import annotations

import math
from dataclasses import replace
from decimal import Decimal, localcontext
from typing import Any, Sequence

from kelp_spore_recall.frond_ips_calibrator.contracts import (
    CalibratedCandidate,
    CalibrationOutcome,
    CalibrationParams,
)
from kelp_spore_recall.kelp_multi_recall.contracts import MultiRecallCandidate


def compute_ips_weight(propensity: float, min_propensity: float = 0.05) -> float:
    """Compute clipped inverse-propensity weight 1 / max(p, p_min) for exposure debiasing."""
    clipped_p = max(float(propensity), max(float(min_propensity), 1e-6))
    return 1.0 / clipped_p


def shifted_logsumexp(logits: Sequence[float], temperature: float = 1.0) -> float:
    """Compute T-scaled LogSumExp with max-shift to prevent overflow/underflow at +-500."""
    if not logits:
        raise ValueError("EMPTY_LOGITS: cannot compute logsumexp over empty sequence")
    temp = float(temperature)
    if temp <= 0.0 or not math.isfinite(temp):
        raise ValueError(f"INVALID_TEMPERATURE: {temperature}")
    scaled = [float(x) / temp for x in logits]
    if any(not math.isfinite(val) for val in scaled):
        raise ValueError("NON_FINITE_LOGIT")
    max_val = max(scaled)
    acc = sum(math.exp(val - max_val) for val in scaled)
    return max_val + math.log(acc)


def shifted_softmax(logits: Sequence[float], temperature: float = 1.0) -> tuple[float, ...]:
    """Compute temperature-scaled Softmax probabilities via max-shifted exponentials."""
    if not logits:
        return ()
    temp = float(temperature)
    if temp <= 0.0 or not math.isfinite(temp):
        raise ValueError(f"INVALID_TEMPERATURE: {temperature}")
    scaled = [float(x) / temp for x in logits]
    if any(not math.isfinite(val) for val in scaled):
        raise ValueError("NON_FINITE_LOGIT")
    max_val = max(scaled)
    exps = [math.exp(val - max_val) for val in scaled]
    denom = sum(exps)
    return tuple(val / denom for val in exps)


def decimal_reference_logsumexp_softmax(
    logits: Sequence[float],
    temperature: float = 1.0,
    precision: int = 50,
) -> tuple[float, tuple[float, ...]]:
    """50-digit Decimal oracle for verifying numerical precision of shifted float operations."""
    if not logits:
        raise ValueError("EMPTY_LOGITS")
    with localcontext() as ctx:
        ctx.prec = precision
        t_dec = Decimal(str(temperature))
        scaled = [Decimal(str(x)) / t_dec for x in logits]
        max_s = max(scaled)
        exps = [(val - max_s).exp() for val in scaled]
        sum_exp = sum(exps)
        lse_dec = max_s + sum_exp.ln()
        probs = tuple(float(e / sum_exp) for e in exps)
        return float(lse_dec), probs


def helmholtz_free_energy(logits: Sequence[float], temperature: float = 1.0) -> tuple[float, float]:
    """Compute (free_energy, logsumexp) where E(x) = -T * LogSumExp(x / T)."""
    lse = shifted_logsumexp(logits, temperature=temperature)
    free_energy = -float(temperature) * lse
    return free_energy, lse


def compute_expected_calibration_error(
    probabilities: Sequence[float],
    outcomes: Sequence[int],
    num_bins: int = 5,
) -> float:
    """Compute binned Expected Calibration Error (ECE) over predicted probabilities."""
    if not probabilities or len(probabilities) != len(outcomes):
        return 0.0
    n = len(probabilities)
    ece = 0.0
    for b in range(num_bins):
        low = b / num_bins
        high = (b + 1) / num_bins
        indices = [
            idx
            for idx, p in enumerate(probabilities)
            if (low <= p < high) or (b == num_bins - 1 and p == 1.0)
        ]
        if not indices:
            continue
        avg_conf = sum(probabilities[i] for i in indices) / len(indices)
        avg_acc = sum(float(outcomes[i]) for i in indices) / len(indices)
        ece += (len(indices) / n) * abs(avg_conf - avg_acc)
    return round(ece, 8)


class FrondIpsCalibratorService:
    """Applies IPS debiasing, shifted Softmax calibration, and Helmholtz free-energy OOD filtering."""

    def __init__(self, active_config_hash: str = "init") -> None:
        self.active_config_hash = active_config_hash
        self._cache: dict[tuple[Any, ...], CalibrationOutcome] = {}
        self.hits = 0
        self.misses = 0

    def invalidate_cache(self, new_config_hash: str) -> int:
        cleared = len(self._cache)
        self._cache.clear()
        self.active_config_hash = new_config_hash
        return cleared

    def cache_stats(self) -> dict[str, Any]:
        return {
            "active_config_hash": self.active_config_hash,
            "entries": len(self._cache),
            "hits": self.hits,
            "misses": self.misses,
        }

    def calibrate_logits(
        self,
        logits: Sequence[float],
        params: CalibrationParams | None = None,
        config_hash: str | None = None,
    ) -> CalibrationOutcome:
        cfg = params or CalibrationParams()
        eff_hash = config_hash or self.active_config_hash
        if not logits:
            return CalibrationOutcome(
                status="EMPTY_CANDIDATES",
                ood_rejected=True,
                free_energy=0.0,
                logsumexp_value=0.0,
                temperature=cfg.temperature,
                config_hash=eff_hash,
                reason="no candidate logits available for calibration",
            )
        key = (
            "logits",
            eff_hash,
            tuple(round(float(x), 8) for x in logits),
            cfg.temperature,
            cfg.ood_energy_cutoff,
        )
        cached = self._cache.get(key)
        if cached is not None:
            self.hits += 1
            return replace(cached, cache_hit=True)

        self.misses += 1
        free_energy, lse = helmholtz_free_energy(logits, temperature=cfg.temperature)
        probs = shifted_softmax(logits, temperature=cfg.temperature)
        is_ood = free_energy > cfg.ood_energy_cutoff
        outcome = CalibrationOutcome(
            status="OOD_REJECTED" if is_ood else "CALIBRATED",
            ood_rejected=is_ood,
            free_energy=free_energy,
            logsumexp_value=lse,
            temperature=cfg.temperature,
            config_hash=eff_hash,
            probabilities=probs,
            cache_hit=False,
            reason=(
                f"Helmholtz free energy {free_energy:.4f} exceeds cutoff {cfg.ood_energy_cutoff:.4f}"
                if is_ood
                else "in-distribution logit energy verified"
            ),
        )
        self._cache[key] = outcome
        return outcome

    def calibrate_candidates(
        self,
        query_sst_c: float,
        candidates: Sequence[MultiRecallCandidate],
        params: CalibrationParams | None = None,
        config_hash: str | None = None,
    ) -> CalibrationOutcome:
        cfg = params or CalibrationParams()
        eff_hash = config_hash or self.active_config_hash
        if not candidates:
            return CalibrationOutcome(
                status="EMPTY_CANDIDATES",
                ood_rejected=True,
                free_energy=0.0,
                logsumexp_value=0.0,
                temperature=cfg.temperature,
                config_hash=eff_hash,
                reason="all recalled lots were filtered prior to calibration",
            )

        key = (
            "cands",
            eff_hash,
            round(float(query_sst_c), 4),
            tuple((c.lot.curtain_id, round(c.fused_score, 8), c.lot.exposure_propensity) for c in candidates),
            cfg.temperature,
            cfg.min_propensity,
            cfg.ood_energy_cutoff,
        )
        cached = self._cache.get(key)
        if cached is not None:
            self.hits += 1
            return replace(cached, cache_hit=True)

        self.misses += 1
        raw_ips = [compute_ips_weight(c.lot.exposure_propensity, cfg.min_propensity) for c in candidates]
        mean_ips = sum(raw_ips) / len(raw_ips)
        norm_ips_list = [min(cfg.max_ips_multiplier, w / max(mean_ips, 1e-9)) for w in raw_ips]

        logits: list[float] = []
        for cand, norm_ips in zip(candidates, norm_ips_list):
            temp_gap = abs(float(query_sst_c) - cand.lot.ideal_sst_c)
            temp_penalty = 0.48 * temp_gap
            ips_lift = 0.70 * math.log(norm_ips + 0.5)
            logit = 4.2 * cand.fused_score + ips_lift - temp_penalty
            logits.append(logit)

        free_energy, lse = helmholtz_free_energy(logits, temperature=cfg.temperature)
        probs = shifted_softmax(logits, temperature=cfg.temperature)
        is_ood = free_energy > cfg.ood_energy_cutoff

        calibrated_rows: list[CalibratedCandidate] = []
        for idx, cand in enumerate(candidates):
            lot = cand.lot
            utility = probs[idx] * (0.65 + 0.35 * norm_ips_list[idx]) * lot.historical_survival_rate
            calibrated_rows.append(
                CalibratedCandidate(
                    curtain_id=lot.curtain_id,
                    nursery_id=lot.nursery_id,
                    sea_area=lot.sea_area,
                    cultivar=lot.cultivar,
                    available_curtains=lot.available_curtains,
                    exposure_position=lot.exposure_position,
                    raw_propensity=lot.exposure_propensity,
                    clipped_ips_weight=raw_ips[idx],
                    normalized_ips_weight=norm_ips_list[idx],
                    raw_logit=logits[idx],
                    calibrated_prob=probs[idx],
                    debiased_utility=utility,
                )
            )
        calibrated_rows.sort(key=lambda row: (-round(row.debiased_utility, 10), row.curtain_id))

        outcome = CalibrationOutcome(
            status="OOD_REJECTED" if is_ood else "CALIBRATED",
            ood_rejected=is_ood,
            free_energy=free_energy,
            logsumexp_value=lse,
            temperature=cfg.temperature,
            config_hash=eff_hash,
            candidates=tuple(calibrated_rows),
            probabilities=probs,
            cache_hit=False,
            reason=(
                f"Helmholtz free energy {free_energy:.4f} exceeds cutoff {cfg.ood_energy_cutoff:.4f}"
                if is_ood
                else "IPS debiased calibration passed free-energy OOD gate"
            ),
        )
        self._cache[key] = outcome
        return outcome
