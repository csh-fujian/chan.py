# ruff: noqa: BLE001
"""A 股实时行情适配（Phase 1：akshare，与 ``wecom/pushers/common.py`` 同库）。

``fetch_quotes`` 每次调用只请求一次全市场快照，再按请求代码筛选；任何异常
记一条日志并返回 ``{}``，让调用方按「本轮无行情」跳过，不影响预警循环。
Phase 2 由 ``DataSourceManager`` 替换内部实现，**函数签名不变**。
"""

from __future__ import annotations

import logging
import math

log = logging.getLogger("alerts.quotes")

# akshare ``stock_zh_a_spot_em`` 的中文列名 → 规则快照字段。
_COLUMNS = {
    "最新价": "price",
    "昨收": "pre_close",
    "今开": "open",
    "最高": "high",
    "最低": "low",
    "成交量": "volume",
}


def normalize(code: str) -> str:
    """``sz.000001`` → ``000001``；无前缀原样返回（去空白、小写）。"""
    text = (code or "").strip().lower()
    if "." in text:
        return text.split(".", 1)[1]
    return text


def _to_float(value) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return number


def fetch_quotes(codes: list[str]) -> dict[str, dict]:
    """按原格式代码返回实时快照；键为传入代码，失败返回 ``{}``。

    ``{code, price, pre_close, open, high, low, volume}``：数值为 float，
    缺失字段为 None；快照中不存在的代码不返回。
    """
    wanted = [c for c in (codes or []) if c]
    if not wanted:
        return {}

    try:
        import akshare as ak

        frame = ak.stock_zh_a_spot_em()
        rows = frame.to_dict("records") if frame is not None else []
    except Exception as e:
        log.warning("拉取 A 股实时行情失败（本轮按空处理）: %s", type(e).__name__)
        return {}

    by_code: dict[str, dict] = {}
    for record in rows:
        key = normalize(str(record.get("代码") or ""))
        if key and key not in by_code:
            by_code[key] = record

    out: dict[str, dict] = {}
    for code in wanted:
        record = by_code.get(normalize(code))
        if record is None:
            continue
        quote = {"code": code}
        for column, field in _COLUMNS.items():
            quote[field] = _to_float(record.get(column))
        out[code] = quote
    return out
