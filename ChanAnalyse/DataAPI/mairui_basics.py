# -*- coding: utf-8 -*-
"""麦蕊股票基础信息（``/hsstock/instrument``）解析。

接口返回示例（实测）::

    {"ei":"SZ","ii":"000001","name":"平安银行","od":"1991-04-03",
     "pc":12.09,"up":13.3,"dp":10.88,"fv":19405684991,"tv":19405918198,
     "pk":0.01,"is":0}

字段映射（项目 ``stock`` 表）::

    up  -> up_price      涨停价
    dp  -> dp_price      跌停价
    is  -> is_suspended  停牌状态（0/1）
    fv  -> float_shares  流通股本
    tv  -> total_shares  总股本
    od  -> ipo_date      上市日

``limit_flag`` 首次赋值
------------------------
项目 ``CKLine_Unit.limit_flag`` 的约定是 ``0=普通 / -1=跌停 / 1=涨停``，但一直
没有任何数据源写入它。``/hsstock/instrument`` 只给**前收价** ``pc`` 与当日
涨跌停价 ``up``/``dp``，没有当日成交价，因此无法据此判定「今日是否涨停/跌停」；
可确定的是**停牌状态** ``is``。这里把 ``stock.limit_flag`` 定义为
``0=普通 / -1=跌停 / 1=涨停 / 2=停牌``，用 ``is`` 填充（``is=1`` → 2）。
后续若接入当日行情快照，可在 ``0/1/-1`` 维度继续细化，停牌仍用 2 表示。
"""

from __future__ import annotations

import logging
import os
from datetime import date, datetime

log = logging.getLogger("mairui_basics")

_LICENCE_ENV = "MAIRUI_LICENCE"

#: ``stock.limit_flag`` 取值（0/±1 与 ``CKLine_Unit.limit_flag`` 一致，另加 2=停牌）。
LIMIT_FLAG_NORMAL = 0
LIMIT_FLAG_UP = 1
LIMIT_FLAG_DOWN = -1
LIMIT_FLAG_SUSPENDED = 2

#: 基础信息中会写入 ``stock`` 表的字段（``name``/``is_index`` 由调用方处理）。
INSTRUMENT_WRITE_FIELDS: tuple[str, ...] = (
    "ipo_date",
    "up_price",
    "dp_price",
    "is_suspended",
    "float_shares",
    "total_shares",
    "limit_flag",
)


def _to_num(value) -> float | None:
    """数值化；空串/None/不可解析 → None（不编造）。"""
    if value is None:
        return None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return float(value)
    text = str(value).strip().replace(",", "")
    if not text or text in ("-", "--", "nan", "None", "null"):
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _to_int(value) -> int | None:
    num = _to_num(value)
    return None if num is None else int(num)


def _to_date(value) -> date | None:
    """``od`` 日期解析：``1991-04-03`` / ``19910403``。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip().replace("/", "-")
    if not text or text.lower() in ("nan", "none", "null", "nat"):
        return None
    digits = text.replace("-", "")
    for fmt, raw in (("%Y-%m-%d", text[:10]), ("%Y%m%d", digits[:8])):
        try:
            return datetime.strptime(raw, fmt).date()
        except ValueError:
            continue
    return None


def parse_instrument(data: dict) -> dict:
    """把麦蕊基础信息响应解析为 ``stock`` 表字段（缺失一律 None/0）。"""
    if not isinstance(data, dict):
        raise ValueError(f"股票基础信息响应不是对象：{type(data).__name__}")

    suspended_raw = _to_int(data.get("is"))
    is_suspended = None if suspended_raw is None else suspended_raw != 0
    if is_suspended is None:
        limit_flag = None  # 未知：保留库内既有值（COALESCE），不伪造「普通」
    else:
        limit_flag = LIMIT_FLAG_SUSPENDED if is_suspended else LIMIT_FLAG_NORMAL

    up_price = _to_num(data.get("up"))
    dp_price = _to_num(data.get("dp"))
    # 涨跌停价应为正；接口偶发 0/空时视为未知
    up_price = up_price if up_price is not None and up_price > 0 else None
    dp_price = dp_price if dp_price is not None and dp_price > 0 else None

    return {
        "name": str(data.get("name") or "").strip(),
        "ipo_date": _to_date(data.get("od")),
        "up_price": up_price,
        "dp_price": dp_price,
        "is_suspended": is_suspended,
        "float_shares": _to_int(data.get("fv")),
        "total_shares": _to_int(data.get("tv")),
        "limit_flag": limit_flag,
    }


def fetch_instrument(client, code: str, licence: str) -> dict:
    """取单只标的的基础信息并解析（``code`` 为项目格式 ``sz.000001``）。"""
    from .MairuiAPI import to_mairui_code

    mcode = to_mairui_code(code)
    data = client.get(f"/hsstock/instrument/{mcode}/{licence}")
    if not data:
        raise ValueError("股票基础信息为空响应")
    return parse_instrument(data)


def fetch_instruments(
    codes: list[str], *, client=None, licence: str | None = None
) -> dict[str, dict]:
    """批量取基础信息（逐只失败开放）；无证书时抛 ``RuntimeError``。"""
    if not codes:
        return {}
    licence = (licence or os.environ.get(_LICENCE_ENV, "")).strip()
    if not licence:
        raise RuntimeError(f"未配置 {_LICENCE_ENV}，无法获取股票基础信息")
    if client is None:
        from .mairui_client import MairuiClient

        client = MairuiClient(licence)

    out: dict[str, dict] = {}
    for code in codes:
        try:
            out[code] = fetch_instrument(client, code, licence)
        except Exception as e:
            log.debug("[%s] 麦蕊基础信息获取失败（跳过）：%s", code, e)
    return out
