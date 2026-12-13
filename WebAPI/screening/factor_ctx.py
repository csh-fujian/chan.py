# ruff: noqa: BLE001
"""选股因子上下文（Phase 5 Task 5.3）。

只读 Phase 2 已落库的 ``factor_daily``（经 ``signals.kl_reader`` 统一入口），
**选股侧不发任何 HTTP 请求**：``/factor/batch`` 的 50×20 批量与计次已在
Phase 2 的采集脚本里承担。

返回结构::

    {
        "scope": "pool",              # 分位口径：股池内，不是全市场
        "trade_date": "2026-12-11",
        "factor_ids": ["mom20", ...], # 本次参与计算的因子（已剔除 north_*）
        "codes": {
            "sh.600000": {
                "mom20": {"value": 1.23, "pct": 0.87},
                ...
            }
        }
    }

- 缺省因子清单 = 该日 ``factor_daily`` 中实际存在的因子（不硬编码）；
- ``north_*`` 三字段按设计恒空，**一律不纳入**（即使调用方显式传入）；
- 值为 ``None`` 时 ``pct`` 也是 ``None``，不当 0；
- ``pct`` 用股池内中位秩分位（0~1），同值取平均秩；
- 当日无因子数据 → 返回 ``None``（失败开放，不猜中性）。
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from pathlib import Path
from typing import Any

#: 分位口径（写进返回值，避免下游误读为全市场分位）。
SCOPE = "pool"

#: 按设计恒空的北向因子前缀。
NORTH_PREFIX = "north_"


def _clean_codes(codes) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for code in codes or []:
        value = str(code or "").strip()
        if value and value not in seen:
            seen.add(value)
            out.append(value)
    return out


def _number(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def is_north_factor(factor_id: str) -> bool:
    """北向因子是否应排除（按设计恒空，不参与因子轴）。"""
    return str(factor_id or "").startswith(NORTH_PREFIX)


#: 共线因子清单（与 ``Script/check_factor_collinearity.py --json-out`` 配套）。
#: 优先级：显式 ``excluded`` 参数 > ``FACTOR_COLLINEAR_IDS``（逗号分隔）>
#: ``FACTOR_COLLINEAR_FILE``（JSON 的 ``collinear`` 数组）。
COLLINEAR_IDS_ENV = "FACTOR_COLLINEAR_IDS"
COLLINEAR_FILE_ENV = "FACTOR_COLLINEAR_FILE"
#: 默认共线清单文件（`check_factor_collinearity.py --json-out` 可写到这里）。
DEFAULT_COLLINEAR_FILE = (
    Path(__file__).resolve().parents[2] / "Data" / "factor_collinear.json"
)

#: 因子轴默认只取「动量 / 技术信号 / 情绪」类；其余类别（估值/质量/风险/
#: 规模/股息/资本）要么与本策略无关，要么与资金轴重复。可用 env 覆盖。
CATEGORIES_ENV = "FACTOR_CATEGORIES"
DEFAULT_CATEGORIES = ("momentum", "signal", "sentiment")


def _categories() -> tuple[str, ...]:
    import os

    raw = os.environ.get(CATEGORIES_ENV) or ""
    values = tuple(
        value.strip() for value in raw.split(",") if value.strip()
    )
    return values or DEFAULT_CATEGORIES


def _env_collinear_factor_ids() -> set[str]:
    import json
    import os

    ids: set[str] = set()
    raw = os.environ.get(COLLINEAR_IDS_ENV) or ""
    for value in raw.split(","):
        value = value.strip()
        if value:
            ids.add(value)

    paths = [
        value
        for value in (
            os.environ.get(COLLINEAR_FILE_ENV) or "",
            str(DEFAULT_COLLINEAR_FILE) if DEFAULT_COLLINEAR_FILE.exists() else "",
        )
        if value
    ]
    for path in paths:
        try:
            with open(path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, ValueError):
            continue
        values = payload.get("collinear") if isinstance(payload, dict) else payload
        if isinstance(values, list):
            ids.update(str(value) for value in values if value)
    return ids


def _clean_factor_ids(factor_ids, excluded=None) -> list[str]:
    blocked = _env_collinear_factor_ids()
    if excluded:
        blocked.update(str(value) for value in excluded if value)
    seen: set[str] = set()
    out: list[str] = []
    for factor_id in factor_ids or []:
        value = str(factor_id or "").strip()
        if (
            not value
            or is_north_factor(value)
            or value in blocked
            or value in seen
        ):
            continue
        seen.add(value)
        out.append(value)
    return out


def _percentile(values: list[float], value: float) -> float | None:
    """中位秩分位（0~1）；股池只有一个值时为 0.5（无法排序，不冒充 0/1）。"""
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return 0.5
    below = bisect_left(ordered, value)
    equal = bisect_right(ordered, value) - below
    rank = below + (equal - 1) / 2.0
    return max(0.0, min(1.0, rank / (len(ordered) - 1)))


def build_factor_context(
    codes: list[str],
    trade_date: str,
    factor_ids: list[str] | None = None,
    excluded: list[str] | None = None,
) -> dict[str, Any] | None:
    """从 ``factor_daily`` 组装因子上下文；无数据返回 ``None``。

    ``excluded`` 为显式剔除的因子（通常来自
    ``Script/check_factor_collinearity.py --json-out`` 的 ``collinear`` 数组）；
    未传时读 ``FACTOR_COLLINEAR_IDS`` / ``FACTOR_COLLINEAR_FILE``。
    """
    from ..signals import kl_reader

    clean_codes = _clean_codes(codes)
    date = str(trade_date or "")[:10]
    if not clean_codes or not date:
        return None

    explicit = bool(factor_ids)
    ids = _clean_factor_ids(factor_ids, excluded)
    if not ids:
        try:
            ids = _clean_factor_ids(kl_reader.factor_ids(date), excluded)
        except Exception:
            return None
        # 缺省清单按 category 取子集（不硬编码因子名）；显式传入时尊重调用方。
        if not explicit and ids:
            try:
                catalog = kl_reader.factor_catalog(date)
            except Exception:
                catalog = {}
            allowed = set(_categories())
            if catalog:
                ids = [
                    factor_id
                    for factor_id in ids
                    if factor_id not in catalog
                    or catalog[factor_id].get("category") in allowed
                ]
    if not ids:
        return None

    try:
        snapshot = kl_reader.factor_snapshot(clean_codes, ids, date)
    except Exception:
        return None
    if not snapshot:
        return None

    # 每个因子先收集股池内非缺失值，再算中位秩分位。
    pct_by_factor: dict[str, dict[str, float | None]] = {}
    for factor_id in ids:
        values: list[float] = []
        for mapping in snapshot.values():
            number = _number(mapping.get(factor_id))
            if number is not None:
                values.append(number)
        pct_map: dict[str, float | None] = {}
        for code, mapping in snapshot.items():
            number = _number(mapping.get(factor_id))
            pct_map[code] = (
                None if number is None else _percentile(values, number)
            )
        pct_by_factor[factor_id] = pct_map

    out: dict[str, dict[str, dict[str, float | None]]] = {}
    for code, mapping in snapshot.items():
        entry: dict[str, dict[str, float | None]] = {}
        for factor_id in ids:
            value = _number(mapping.get(factor_id))
            entry[factor_id] = {
                "value": value,
                "pct": None if value is None else pct_by_factor[factor_id].get(code),
            }
        out[str(code)] = entry

    if not out:
        return None
    return {
        "scope": SCOPE,
        "trade_date": date,
        "factor_ids": ids,
        "codes": out,
    }


__all__ = [
    "SCOPE",
    "build_factor_context",
    "is_north_factor",
]
