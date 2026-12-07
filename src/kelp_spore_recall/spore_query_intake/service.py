"""Mariculture intake parser: normalizes sea-area/cultivar codes, units, and physical bounds."""

from __future__ import annotations

import math
import re
import unicodedata
from datetime import datetime, timezone
from typing import Any

from kelp_spore_recall.spore_query_intake.contracts import (
    CULTIVAR_ALIASES,
    DEPTH_MAX_M,
    DEPTH_MIN_M,
    QUOTA_MAX,
    QUOTA_MIN,
    SALINITY_MAX_PSU,
    SALINITY_MIN_PSU,
    SEA_AREA_ALIASES,
    SST_MAX_C,
    SST_MIN_C,
    NormalizedSporeQuery,
    RawSporeQuery,
    SporeIntakeValidationError,
)

_WHITESPACE_CONTROL_RE = re.compile(r"[\u200b-\u200d\ufeff\x00-\x1f]+")


def sanitize_mariculture_text(raw_text: str) -> str:
    """Fold fullwidth characters and remove invisible control/BOM characters."""
    cleaned = unicodedata.normalize("NFKC", str(raw_text))
    cleaned = _WHITESPACE_CONTROL_RE.sub("", cleaned)
    return " ".join(cleaned.strip().split())


def resolve_sea_area_code(raw_sea_area: str) -> str:
    """Resolve regional Chinese names or aliases into canonical 3-letter sea-area codes."""
    cleaned = sanitize_mariculture_text(raw_sea_area)
    if not cleaned:
        raise SporeIntakeValidationError("UNKNOWN_SEA_AREA", "sea_area", "sea_area cannot be empty")
    key_upper = cleaned.upper().replace(" ", "")
    if key_upper in SEA_AREA_ALIASES:
        return SEA_AREA_ALIASES[key_upper]
    if cleaned in SEA_AREA_ALIASES:
        return SEA_AREA_ALIASES[cleaned]
    for alias, canonical in SEA_AREA_ALIASES.items():
        if alias in cleaned or alias in key_upper:
            return canonical
    raise SporeIntakeValidationError(
        "UNKNOWN_SEA_AREA",
        "sea_area",
        f"unrecognized mariculture sea area: {cleaned}",
    )


def resolve_cultivar_code(raw_cultivar: str) -> str:
    """Resolve kelp cultivar aliases into canonical strain identifiers."""
    cleaned = sanitize_mariculture_text(raw_cultivar)
    if not cleaned:
        return "ANY"
    key_upper = cleaned.upper().replace(" ", "")
    if key_upper in CULTIVAR_ALIASES:
        return CULTIVAR_ALIASES[key_upper]
    if cleaned in CULTIVAR_ALIASES:
        return CULTIVAR_ALIASES[cleaned]
    raise SporeIntakeValidationError(
        "UNKNOWN_CULTIVAR",
        "cultivar",
        f"unsupported kelp cultivar code: {cleaned}",
    )


def _coerce_finite_float(raw_value: Any, field_name: str, error_code: str) -> float:
    if isinstance(raw_value, bool):
        raise SporeIntakeValidationError(error_code, field_name, f"{field_name} cannot be boolean")
    try:
        num = float(raw_value)
    except (TypeError, ValueError) as exc:
        raise SporeIntakeValidationError(error_code, field_name, f"non-numeric {field_name}: {raw_value}") from exc
    if not math.isfinite(num):
        raise SporeIntakeValidationError(error_code, field_name, f"non-finite {field_name}: {raw_value}")
    return num


def normalize_temperature_celsius(raw_value: Any, unit: str = "C") -> tuple[float, tuple[str, ...]]:
    """Convert Fahrenheit/Kelvin to Celsius and enforce kelp nursery physical SST limits."""
    value = _coerce_finite_float(raw_value, "sst_c", "INVALID_TEMP_BOUND")
    unit_norm = sanitize_mariculture_text(unit or "C").upper()
    warnings: list[str] = []
    if unit_norm in {"C", "CELSIUS", "°C"}:
        celsius = value
    elif unit_norm in {"F", "FAHRENHEIT", "°F"}:
        celsius = (value - 32.0) * 5.0 / 9.0
        warnings.append(f"converted_sst_from_F:{value:.2f}->{celsius:.2f}")
    elif unit_norm in {"K", "KELVIN"}:
        celsius = value - 273.15
        warnings.append(f"converted_sst_from_K:{value:.2f}->{celsius:.2f}")
    else:
        raise SporeIntakeValidationError("INVALID_TEMP_UNIT", "sst_unit", f"unsupported temperature unit: {unit}")

    if celsius < SST_MIN_C or celsius > SST_MAX_C:
        raise SporeIntakeValidationError(
            "INVALID_TEMP_BOUND",
            "sst_c",
            f"SST {celsius:.3f}C outside valid ocean range [{SST_MIN_C}, {SST_MAX_C}]",
        )
    return round(celsius, 4), tuple(warnings)


def normalize_salinity_psu(raw_value: Any) -> float:
    """Validate seawater salinity in practical salinity units (PSU)."""
    salinity = _coerce_finite_float(raw_value, "salinity_psu", "INVALID_SALINITY_BOUND")
    if salinity < SALINITY_MIN_PSU or salinity > SALINITY_MAX_PSU:
        raise SporeIntakeValidationError(
            "INVALID_SALINITY_BOUND",
            "salinity_psu",
            f"salinity {salinity:.3f} PSU outside valid range [{SALINITY_MIN_PSU}, {SALINITY_MAX_PSU}]",
        )
    return round(salinity, 4)


def normalize_raft_depth(raw_value: Any) -> float:
    """Validate floating-raft suspension depth in meters."""
    depth = _coerce_finite_float(raw_value, "raft_depth_m", "INVALID_DEPTH_BOUND")
    if depth < DEPTH_MIN_M or depth > DEPTH_MAX_M:
        raise SporeIntakeValidationError(
            "INVALID_DEPTH_BOUND",
            "raft_depth_m",
            f"raft_depth_m {depth:.3f}m outside valid range [{DEPTH_MIN_M}, {DEPTH_MAX_M}]",
        )
    return round(depth, 4)


def normalize_requested_quota(raw_value: Any) -> int:
    """Validate requested spore-curtain unit count."""
    if isinstance(raw_value, bool):
        raise SporeIntakeValidationError("INVALID_QUOTA", "requested_quota", "quota cannot be boolean")
    try:
        quota = int(raw_value)
    except (TypeError, ValueError) as exc:
        raise SporeIntakeValidationError("INVALID_QUOTA", "requested_quota", f"invalid quota: {raw_value}") from exc
    if float(raw_value) != float(quota):
        raise SporeIntakeValidationError("INVALID_QUOTA", "requested_quota", f"quota must be integer: {raw_value}")
    if quota < QUOTA_MIN or quota > QUOTA_MAX:
        raise SporeIntakeValidationError(
            "INVALID_QUOTA",
            "requested_quota",
            f"quota {quota} outside [{QUOTA_MIN}, {QUOTA_MAX}]",
        )
    return quota


def normalize_observed_utc(raw_timestamp: str) -> str:
    """Parse timezone-aware ISO-8601 timestamp into canonical UTC Z format."""
    cleaned = sanitize_mariculture_text(raw_timestamp)
    if not cleaned:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    iso_candidate = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
    try:
        parsed = datetime.fromisoformat(iso_candidate)
    except ValueError as exc:
        raise SporeIntakeValidationError(
            "INVALID_TIMESTAMP",
            "observed_at",
            f"invalid ISO-8601 timestamp: {cleaned}",
        ) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    else:
        parsed = parsed.astimezone(timezone.utc)
    return parsed.strftime("%Y-%m-%dT%H:%M:%SZ")


class SporeQueryIntakeService:
    """Validates and normalizes raw mariculture requests into canonical query contracts."""

    def normalize(self, payload: dict[str, Any] | RawSporeQuery) -> NormalizedSporeQuery:
        raw = payload if isinstance(payload, RawSporeQuery) else RawSporeQuery.from_mapping(payload)
        req_id = sanitize_mariculture_text(raw.request_id) or "REQ-ANON"
        sea_area = resolve_sea_area_code(raw.sea_area)
        cultivar = resolve_cultivar_code(raw.cultivar)
        sst_c, temp_warnings = normalize_temperature_celsius(raw.sst_value, raw.sst_unit)
        salinity = normalize_salinity_psu(raw.salinity_psu)
        depth = normalize_raft_depth(raw.raft_depth_m)
        quota = normalize_requested_quota(raw.requested_quota)
        observed_utc = normalize_observed_utc(raw.observed_at)
        keywords = tuple(sanitize_mariculture_text(kw).lower() for kw in raw.keywords if sanitize_mariculture_text(kw))
        return NormalizedSporeQuery(
            request_id=req_id,
            sea_area_code=sea_area,
            cultivar_code=cultivar,
            sst_c=sst_c,
            salinity_psu=salinity,
            raft_depth_m=depth,
            requested_quota=quota,
            observed_at_utc=observed_utc,
            keywords=keywords,
            warnings=temp_warnings,
        )

    def normalize_batch(self, payloads: list[dict[str, Any]]) -> tuple[list[NormalizedSporeQuery], list[dict[str, Any]]]:
        accepted: list[NormalizedSporeQuery] = []
        rejected: list[dict[str, Any]] = []
        for idx, item in enumerate(payloads):
            req_id = str(item.get("request_id", f"ROW-{idx}"))
            try:
                accepted.append(self.normalize(item))
            except SporeIntakeValidationError as exc:
                rejected.append({"request_id": req_id, **exc.to_dict()})
        return accepted, rejected
