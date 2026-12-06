"""市场识别与代码归一（Phase 4）。

统一 A 股 / 港股 / 美股代码的识别、归一与数据源代码转换：

- ``detect_market``：先看前缀（``sh./sz./bj./hk./us.``）与后缀
  （``.SH/.SZ/.BJ/.HK/.US``），再按形态判断——5 位纯数字为港股，
  字母/点号/连字符组成的代码为美股；无法判断时按 A 股兜底；
- ``normalize_code``：输出 ``<market>.<symbol>`` 规范代码（``sz.000001``、
  ``hk.00700``、``us.AAPL``）；显式前缀/后缀优先于数字推断，非法输入返回
  空串；
- ``provider_code``：去掉市场前缀，得到数据源源代码（A 股 6 位、港股 5 位
  零填充、美股大写简称）；
- ``currency``：市场本币（CNY/HKD/USD），供行情字典的 ``currency`` 字段。

纯字符串处理，不依赖网络与第三方库。
"""

from __future__ import annotations

import re

MARKETS = ("cn", "hk", "us")

_CURRENCIES = {"cn": "CNY", "hk": "HKD", "us": "USD"}

_CN_EXCHANGES = ("sh", "sz", "bj")

# 前缀 → 市场；``sh/sz/bj`` 同时是 A 股交易所前缀。
_MARKET_PREFIXES = {
    "sh": "cn",
    "sz": "cn",
    "bj": "cn",
    "hk": "hk",
    "us": "us",
}

# 后缀 → 市场（``000001.SZ`` / ``00700.HK`` / ``AAPL.US``）。
_MARKET_SUFFIXES = {
    "sh": "cn",
    "sz": "cn",
    "bj": "cn",
    "hk": "hk",
    "us": "us",
}

# 美股简称：字母开头，允许字母、数字、点号与连字符（如 BRK.B）。
_TICKER_RE = re.compile(r"[A-Za-z][A-Za-z0-9.\-]*")

# A 股裸代码按首位推断交易所：5/6/9 → 沪市，其余 → 深市（与批量行情一致）。
_SH_PREFIXES = ("5", "6", "9")


def _split_code(code) -> tuple[str | None, str, str | None]:
    """拆出（显式市场, 简称, 显式交易所）。

    ``sz.000001`` / ``000001.SZ`` / ``sz000001`` 都能拆出 A 股交易所；
    无法确定显式市场时第一项为 ``None``，由后续形态判断兜底。
    """
    text = str(code or "").strip().lower()
    if not text:
        return None, "", None

    if "." in text:
        prefix, _, suffix = text.partition(".")
        if prefix in _MARKET_PREFIXES:
            exchange = prefix if prefix in _CN_EXCHANGES else None
            return _MARKET_PREFIXES[prefix], suffix, exchange
        if suffix in _MARKET_SUFFIXES:
            exchange = suffix if suffix in _CN_EXCHANGES else None
            return _MARKET_SUFFIXES[suffix], prefix, exchange

    for exchange in _CN_EXCHANGES:
        rest = text[len(exchange) :]
        if text.startswith(exchange) and rest.isdigit():
            return "cn", rest, exchange

    if text.startswith("hk") and text[2:].isdigit():
        return "hk", text[2:], None

    if text.startswith("us") and len(text) > 2 and _TICKER_RE.fullmatch(
        text[2:]
    ):
        return "us", text[2:], None

    return None, text, None


def detect_market(code) -> str:
    """识别代码所属市场：``cn`` / ``hk`` / ``us``；无法识别时按 A 股兜底。"""
    text = str(code or "").strip().lower()
    if not text:
        return "cn"

    explicit, _symbol, _exchange = _split_code(text)
    if explicit is not None:
        return explicit

    if text.isdigit():
        return "hk" if len(text) == 5 else "cn"
    if _TICKER_RE.fullmatch(text):
        return "us"
    return "cn"


def _format_cn(symbol: str, exchange: str | None) -> str:
    symbol = symbol.strip().lower()
    # ``sh600000`` 这类粘在前面的交易所前缀（仅在显式市场为 cn 时可能出现）。
    if symbol[:2] in _CN_EXCHANGES and symbol[2:].isdigit():
        exchange = symbol[:2]
        symbol = symbol[2:]
    if len(symbol) != 6 or not symbol.isdigit():
        return ""
    if exchange is None:
        exchange = "sh" if symbol[0] in _SH_PREFIXES else "sz"
    if exchange not in _CN_EXCHANGES:
        return ""
    return f"{exchange}.{symbol}"


def _format_hk(symbol: str) -> str:
    symbol = symbol.strip().lower()
    if not symbol.isdigit() or len(symbol) > 5:
        return ""
    return f"hk.{symbol.zfill(5)}"


def _format_us(symbol: str) -> str:
    symbol = symbol.strip().upper()
    if not _TICKER_RE.fullmatch(symbol):
        return ""
    return f"us.{symbol}"


def normalize_code(code, market: str | None = None) -> str:
    """归一为 ``<market>.<symbol>``；无法识别或与 ``market`` 不符时返回空串。"""
    text = str(code or "").strip()
    if not text:
        return ""

    explicit, symbol, exchange = _split_code(text)
    if market is None:
        target = explicit or detect_market(text)
    else:
        target = str(market).strip().lower()
        if target not in MARKETS:
            return ""

    if target == "cn":
        return _format_cn(symbol, exchange)
    if target == "hk":
        return _format_hk(symbol)
    return _format_us(symbol)


def provider_code(code) -> str:
    """数据源源代码：A 股 6 位、港股 5 位、美股大写简称；非法返回空串。"""
    normalized = normalize_code(code)
    if not normalized:
        return ""
    return normalized.split(".", 1)[1]


def currency(market) -> str:
    """市场本币：``cn``→CNY、``hk``→HKD、``us``→USD；未知返回空串。"""
    return _CURRENCIES.get(str(market or "").strip().lower(), "")


__all__ = [
    "MARKETS",
    "currency",
    "detect_market",
    "normalize_code",
    "provider_code",
]
