"""Mariculture spore-curtain intake contracts and sea-area/cultivar vocabularies."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

SEA_AREA_ALIASES: dict[str, str] = {
    "SGW": "SGW",
    "SANGGOU": "SGW",
    "SANGGOUWAN": "SGW",
    "RONGCHENG": "SGW",
    "荣成桑沟湾": "SGW",
    "桑沟湾": "SGW",
    "ZZD": "ZZD",
    "ZHANGZIDAO": "ZZD",
    "CHANGHAI": "ZZD",
    "长海獐子岛": "ZZD",
    "獐子岛": "ZZD",
    "GWU": "GWU",
    "GUANWU": "GWU",
    "LIANJIANG": "GWU",
    "连江官坞": "GWU",
    "官坞": "GWU",
    "SSA": "SSA",
    "SANSHA": "SSA",
    "XIAPU": "SSA",
    "霞浦三沙": "SSA",
    "三沙湾": "SSA",
    "LSH": "LSH",
    "LUSHUN": "LSH",
    "旅顺盐厂": "LSH",
    "旅顺": "LSH",
    "YTA": "YTA",
    "YANTAI": "YTA",
    "烟台外海": "YTA",
    "烟台": "YTA",
}

CULTIVAR_ALIASES: dict[str, str] = {
    "HJ-901": "HJ-901",
    "HJ901": "HJ-901",
    "HUANGHAI-1": "HJ-901",
    "黄海一号": "HJ-901",
    "DF-2": "DF-2",
    "DF2": "DF-2",
    "DONGFANG-2": "DF-2",
    "东方二号": "DF-2",
    "RN-1": "RN-1",
    "RN1": "RN-1",
    "RONGNONG-1": "RN-1",
    "荣农一号": "RN-1",
    "ZK-1": "ZK-1",
    "ZK1": "ZK-1",
    "ZHONGKE-1": "ZK-1",
    "中科一号": "ZK-1",
    "B013": "B013",
    "B-013": "B013",
    "海带B013": "B013",
    "ANY": "ANY",
    "*": "ANY",
}

SST_MIN_C = -2.0
SST_MAX_C = 28.0
SALINITY_MIN_PSU = 15.0
SALINITY_MAX_PSU = 40.0
DEPTH_MIN_M = 1.0
DEPTH_MAX_M = 30.0
QUOTA_MIN = 1
QUOTA_MAX = 5000


class SporeIntakeValidationError(ValueError):
    """Structured error raised when mariculture intake parameters violate physical bounds."""

    def __init__(self, code: str, field_name: str, message: str) -> None:
        self.code = code
        self.field_name = field_name
        self.message = message
        super().__init__(f"{code} [{field_name}]: {message}")

    def to_dict(self) -> dict[str, str]:
        return {
            "error_code": self.code,
            "field": self.field_name,
            "message": self.message,
        }


@dataclass(frozen=True)
class RawSporeQuery:
    """Unvalidated mariculture spore-curtain retrieval request payload."""

    request_id: str
    sea_area: str
    cultivar: str = "ANY"
    sst_value: float | None = None
    sst_unit: str = "C"
    salinity_psu: float = 31.5
    raft_depth_m: float = 5.0
    requested_quota: int = 20
    observed_at: str = ""
    keywords: tuple[str, ...] = ()

    @classmethod
    def from_mapping(cls, payload: dict[str, Any]) -> "RawSporeQuery":
        raw_sst = payload.get("sst_c", payload.get("sst_value"))
        if raw_sst is None:
            raise SporeIntakeValidationError("MISSING_SST", "sst_c", "sea-surface temperature is required")
        unit = str(payload.get("sst_unit", "C")).strip().upper()
        raw_keywords = payload.get("keywords", ())
        kw_tuple = tuple(str(item).strip().lower() for item in raw_keywords if str(item).strip())
        return cls(
            request_id=str(payload.get("request_id", "REQ-ANON")).strip() or "REQ-ANON",
            sea_area=str(payload.get("sea_area", "")).strip(),
            cultivar=str(payload.get("cultivar", "ANY")).strip(),
            sst_value=raw_sst,
            sst_unit=unit,
            salinity_psu=payload.get("salinity_psu", 31.5),
            raft_depth_m=payload.get("raft_depth_m", 5.0),
            requested_quota=payload.get("requested_quota", 20),
            observed_at=str(payload.get("observed_at", payload.get("observed_at_utc", ""))).strip(),
            keywords=kw_tuple,
        )


@dataclass(frozen=True)
class NormalizedSporeQuery:
    """Validated and unit-normalized mariculture query consumed by downstream recall and gates."""

    request_id: str
    sea_area_code: str
    cultivar_code: str
    sst_c: float
    salinity_psu: float
    raft_depth_m: float
    requested_quota: int
    observed_at_utc: str
    keywords: tuple[str, ...] = field(default_factory=tuple)
    warnings: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "sea_area_code": self.sea_area_code,
            "cultivar_code": self.cultivar_code,
            "sst_c": self.sst_c,
            "salinity_psu": self.salinity_psu,
            "raft_depth_m": self.raft_depth_m,
            "requested_quota": self.requested_quota,
            "observed_at_utc": self.observed_at_utc,
            "keywords": list(self.keywords),
            "warnings": list(self.warnings),
        }
