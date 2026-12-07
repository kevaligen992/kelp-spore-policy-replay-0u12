"""Three-channel heterogeneous spore-curtain recall fused with Z-Score calibration and RRF."""

from __future__ import annotations

import math
from collections import Counter
from typing import Sequence

from kelp_spore_recall.kelp_multi_recall.contracts import (
    ChannelScoreBreakdown,
    MultiRecallCandidate,
    MultiRecallResult,
    RecallFusionConfig,
    SporeCurtainLot,
)
from kelp_spore_recall.spore_query_intake.contracts import NormalizedSporeQuery

_CULTIVAR_EMBEDDING_CODE: dict[str, float] = {
    "HJ-901": 0.90,
    "DF-2": 0.45,
    "RN-1": 0.70,
    "ZK-1": 0.25,
    "B013": 0.55,
    "ANY": 0.60,
}


def _cosine_similarity(vec_a: Sequence[float], vec_b: Sequence[float]) -> float:
    dot = sum(a * b for a, b in zip(vec_a, vec_b))
    norm_a = math.sqrt(sum(a * a for a in vec_a))
    norm_b = math.sqrt(sum(b * b for b in vec_b))
    if norm_a < 1e-12 or norm_b < 1e-12:
        return 0.0
    sim = dot / (norm_a * norm_b)
    return max(0.0, min(1.0, sim))


def _query_feature_vector(query: NormalizedSporeQuery) -> tuple[float, ...]:
    cultivar_val = _CULTIVAR_EMBEDDING_CODE.get(query.cultivar_code, 0.5)
    return (
        max(0.0, 1.0 - abs(query.sst_c - 11.0) / 18.0),
        max(0.0, 1.0 - abs(query.salinity_psu - 31.5) / 10.0),
        max(0.0, 1.0 - abs(query.raft_depth_m - 6.0) / 24.0),
        cultivar_val,
        0.85,
    )


def _lot_feature_vector(lot: SporeCurtainLot) -> tuple[float, ...]:
    cultivar_val = _CULTIVAR_EMBEDDING_CODE.get(lot.cultivar, 0.5)
    density_norm = min(1.0, max(0.0, lot.spore_density_per_cm2 / 55.0))
    return (
        max(0.0, 1.0 - abs(lot.ideal_sst_c - 11.0) / 18.0),
        max(0.0, 1.0 - abs(lot.ideal_salinity_psu - 31.5) / 10.0),
        max(0.0, 1.0 - abs(lot.raft_depth_m - 6.0) / 24.0),
        cultivar_val,
        density_norm,
    )


def _lot_tokens(lot: SporeCurtainLot) -> list[str]:
    depth_bucket = "shallow-raft" if lot.raft_depth_m < 4.5 else ("deep-raft" if lot.raft_depth_m >= 6.5 else "mid-depth")
    tokens = [
        lot.sea_area.lower(),
        lot.cultivar.lower(),
        lot.substrate.lower(),
        depth_bucket,
    ]
    tokens.extend(tag.lower() for tag in lot.tags)
    return tokens


def _query_tokens(query: NormalizedSporeQuery) -> list[str]:
    depth_bucket = "shallow-raft" if query.raft_depth_m < 4.5 else ("deep-raft" if query.raft_depth_m >= 6.5 else "mid-depth")
    tokens = [
        query.sea_area_code.lower(),
        depth_bucket,
    ]
    if query.cultivar_code != "ANY":
        tokens.append(query.cultivar_code.lower())
    tokens.extend(query.keywords)
    return tokens


def _compute_sparse_bm25_scores(
    query: NormalizedSporeQuery,
    catalog: Sequence[SporeCurtainLot],
    k1: float = 1.5,
    b: float = 0.75,
) -> list[float]:
    docs = [_lot_tokens(lot) for lot in catalog]
    n_docs = len(docs)
    if n_docs == 0:
        return []
    avgdl = sum(len(d) for d in docs) / max(1, n_docs)
    df: Counter[str] = Counter()
    for doc in docs:
        for tok in set(doc):
            df[tok] += 1
    q_tokens = _query_tokens(query)
    scores: list[float] = []
    for doc in docs:
        tf = Counter(doc)
        doc_len = len(doc)
        score = 0.0
        for qtok in q_tokens:
            freq = tf.get(qtok, 0)
            if freq <= 0:
                continue
            idf = math.log(1.0 + (n_docs - df[qtok] + 0.5) / (df[qtok] + 0.5))
            denom = freq + k1 * (1.0 - b + b * (doc_len / max(avgdl, 1e-9)))
            score += idf * (freq * (k1 + 1.0)) / max(denom, 1e-9)
        scores.append(score)
    return scores


def _compute_dense_scores(
    query: NormalizedSporeQuery,
    catalog: Sequence[SporeCurtainLot],
) -> list[float]:
    q_vec = _query_feature_vector(query)
    results: list[float] = []
    for lot in catalog:
        vec_sim = _cosine_similarity(q_vec, _lot_feature_vector(lot))
        temp_fit = math.exp(-((query.sst_c - lot.ideal_sst_c) ** 2) / 18.0)
        sal_fit = math.exp(-((query.salinity_psu - lot.ideal_salinity_psu) ** 2) / 8.0)
        cultivar_bonus = 0.15 if (query.cultivar_code == "ANY" or query.cultivar_code == lot.cultivar) else 0.0
        results.append(0.50 * vec_sim + 0.25 * temp_fit + 0.10 * sal_fit + cultivar_bonus)
    return results


def _compute_survival_prior_scores(
    query: NormalizedSporeQuery,
    catalog: Sequence[SporeCurtainLot],
) -> list[float]:
    results: list[float] = []
    for lot in catalog:
        area_bonus = 0.12 if lot.sea_area == query.sea_area_code else 0.0
        density_factor = min(1.0, lot.spore_density_per_cm2 / 50.0)
        results.append(0.75 * lot.historical_survival_rate + 0.13 * density_factor + area_bonus)
    return results


def _zscore_sigmoid_normalize(raw_values: Sequence[float]) -> list[float]:
    n = len(raw_values)
    if n == 0:
        return []
    mean = sum(raw_values) / n
    variance = sum((x - mean) ** 2 for x in raw_values) / n
    std = math.sqrt(variance)
    if std < 1e-9:
        return [0.5 for _ in raw_values]
    normalized: list[float] = []
    for val in raw_values:
        z = max(-20.0, min(20.0, (val - mean) / std))
        normalized.append(1.0 / (1.0 + math.exp(-z)))
    return normalized


def _assign_ranks(raw_values: Sequence[float], curtain_ids: Sequence[str]) -> list[int]:
    order = sorted(
        range(len(raw_values)),
        key=lambda idx: (-raw_values[idx], curtain_ids[idx]),
    )
    ranks = [0] * len(raw_values)
    for rank_pos, idx in enumerate(order, start=1):
        ranks[idx] = rank_pos
    return ranks


class KelpMultiRecallService:
    """Executes three-channel spore-curtain recall and scale-invariant RRF + Z-Score fusion."""

    def __init__(self, catalog: Sequence[SporeCurtainLot] | None = None) -> None:
        self._catalog: tuple[SporeCurtainLot, ...] = tuple(catalog or ())

    def set_catalog(self, catalog: Sequence[SporeCurtainLot]) -> None:
        self._catalog = tuple(catalog)

    def recall(
        self,
        query: NormalizedSporeQuery,
        catalog: Sequence[SporeCurtainLot] | None = None,
        config: RecallFusionConfig | None = None,
    ) -> MultiRecallResult:
        pool = tuple(catalog) if catalog is not None else self._catalog
        cfg = config or RecallFusionConfig()
        if not pool:
            return MultiRecallResult(request_id=query.request_id, candidates=(), total_catalog_size=0)

        scale_d, scale_s, scale_h = cfg.channel_scales
        dense_raw = [val * scale_d for val in _compute_dense_scores(query, pool)]
        sparse_raw = [val * scale_s for val in _compute_sparse_bm25_scores(query, pool)]
        survival_raw = [val * scale_h for val in _compute_survival_prior_scores(query, pool)]

        ids = [lot.curtain_id for lot in pool]
        dense_ranks = _assign_ranks(dense_raw, ids)
        sparse_ranks = _assign_ranks(sparse_raw, ids)
        survival_ranks = _assign_ranks(survival_raw, ids)

        dense_z = _zscore_sigmoid_normalize(dense_raw)
        sparse_z = _zscore_sigmoid_normalize(sparse_raw)
        survival_z = _zscore_sigmoid_normalize(survival_raw)

        rrf_raw = [
            (1.0 / (cfg.rrf_k + dense_ranks[i]))
            + (1.0 / (cfg.rrf_k + sparse_ranks[i]))
            + (1.0 / (cfg.rrf_k + survival_ranks[i]))
            for i in range(len(pool))
        ]
        max_rrf = max(rrf_raw) if rrf_raw else 1.0
        total_w = max(cfg.rrf_weight + cfg.zscore_weight, 1e-9)
        w_rrf = cfg.rrf_weight / total_w
        w_z = cfg.zscore_weight / total_w

        candidates: list[MultiRecallCandidate] = []
        for i, lot in enumerate(pool):
            rrf_norm = rrf_raw[i] / max(max_rrf, 1e-12)
            z_mean = (dense_z[i] + sparse_z[i] + survival_z[i]) / 3.0
            fused = w_rrf * rrf_norm + w_z * z_mean
            breakdown = ChannelScoreBreakdown(
                dense_raw=dense_raw[i],
                sparse_raw=sparse_raw[i],
                survival_raw=survival_raw[i],
                dense_rank=dense_ranks[i],
                sparse_rank=sparse_ranks[i],
                survival_rank=survival_ranks[i],
                dense_z_sig=dense_z[i],
                sparse_z_sig=sparse_z[i],
                survival_z_sig=survival_z[i],
                rrf_score=rrf_raw[i],
                fused_score=fused,
            )
            candidates.append(MultiRecallCandidate(lot=lot, fused_score=fused, breakdown=breakdown))

        candidates.sort(key=lambda item: (-round(item.fused_score, 10), item.lot.curtain_id))
        top_n = max(1, cfg.top_k)
        return MultiRecallResult(
            request_id=query.request_id,
            candidates=tuple(candidates[:top_n]),
            total_catalog_size=len(pool),
        )
