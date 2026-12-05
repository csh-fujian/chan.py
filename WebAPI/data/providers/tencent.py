"""腾讯实时行情提供者（``qt.gtimg.cn``，GBK 文本协议）。

响应形如 ``v_sz000001="51~平安银行~000001~11.20~...";``，字段以 ``~`` 分隔。
按真实响应取：名称[1]、现价[3]、昨收[4]、今开[5]、成交量[6]（手）、
最高[33]、最低[34]、成交额[37]（万元）。本模块只依赖 ``requests``，不引入
akshare。
"""

from __future__ import annotations

import logging
import re
import time

import requests

from ..base import Provider, ProviderError

log = logging.getLogger("data.tencent")

_URL = "https://qt.gtimg.cn/q="
_TIMEOUT_SECONDS = 5.0
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0 Safari/537.36"
    ),
    "Referer": "https://gu.qq.com/",
}

# ``v_sz000001="...";``：组 1 为腾讯代码，组 2 为 ``~`` 分隔的原始字段。
_LINE_RE = re.compile(r'v_([A-Za-z0-9]+)="([^"]*)"')

# 统一行情字段 → 腾讯响应索引。
_FIELDS = {
    "name": 1,
    "price": 3,
    "pre_close": 4,
    "open": 5,
    "volume": 6,
    "high": 33,
    "low": 34,
    "amount": 37,
}

# 有效行情至少需要的字段数（最高/最低/成交额在 33/34/37）。
_MIN_FIELDS = 38


def _tencent_symbol(code: str) -> str:
    """``sz.000001`` → ``sz000001``；裸代码按交易所规则补前缀。"""
    text = str(code or "").strip().lower()
    if "." in text:
        market, _, symbol = text.partition(".")
        return f"{market}{symbol}"
    if text[:2] in ("sh", "sz", "bj"):
        return text
    if text.startswith(("5", "6", "9")):
        return "sh" + text
    return "sz" + text


def _to_float(value) -> float | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        number = float(text)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


class TencentProvider(Provider):
    """腾讯批量行情：一次请求多个代码，按 GBK 解码。"""

    name = "tencent"

    def get_quotes(self, codes: list[str]) -> dict[str, dict]:
        wanted: list[tuple[str, str]] = []
        for code in codes or []:
            text = str(code or "").strip()
            if text:
                wanted.append((text, _tencent_symbol(text)))
        if not wanted:
            return {}

        symbols = list(dict.fromkeys(symbol for _, symbol in wanted))
        try:
            resp = requests.get(
                _URL + ",".join(symbols),
                timeout=_TIMEOUT_SECONDS,
                headers=_HEADERS,
            )
            resp.raise_for_status()
            body = resp.content.decode("gbk", errors="replace")
        except Exception as e:
            raise ProviderError(f"tencent request failed: {e}") from e

        parsed: dict[str, dict] = {}
        for match in _LINE_RE.finditer(body):
            quote = _parse_line(match.group(2))
            if quote is not None:
                parsed[match.group(1).lower()] = quote
        if not parsed:
            raise ProviderError("tencent response has no valid quote")

        as_of = int(time.time() * 1000)
        out: dict[str, dict] = {}
        for original, symbol in wanted:
            quote = parsed.get(symbol)
            if quote is None:
                continue
            out[original] = {
                **quote,
                "code": original,
                "provider": self.name,
                "as_of": as_of,
            }
        return out

    def get_index_quotes(self) -> list[dict]:
        """Task 1 暂不支持指数；由 AkShare 在 Task 2 接入。"""
        return []


def _parse_line(payload: str) -> dict | None:
    """把一行 ``~`` 字段解析为行情字典；字段不足或现价无效返回 ``None``。"""
    fields = payload.split("~")
    if len(fields) < _MIN_FIELDS:
        return None

    price = _to_float(fields[_FIELDS["price"]])
    if price is None:
        return None
    pre_close = _to_float(fields[_FIELDS["pre_close"]])

    change_pct = None
    if pre_close:
        change_pct = (price / pre_close - 1) * 100

    return {
        "name": fields[_FIELDS["name"]].strip() or None,
        "price": price,
        "pre_close": pre_close,
        "open": _to_float(fields[_FIELDS["open"]]),
        "volume": _to_float(fields[_FIELDS["volume"]]),
        "high": _to_float(fields[_FIELDS["high"]]),
        "low": _to_float(fields[_FIELDS["low"]]),
        "amount": _to_float(fields[_FIELDS["amount"]]),
        "change_pct": change_pct,
    }


__all__ = ["TencentProvider"]
