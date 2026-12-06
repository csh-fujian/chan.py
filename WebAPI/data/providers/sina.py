"""新浪实时行情提供者（``hq.sinajs.cn``，GBK 文本协议）。

响应形如::

    var hq_str_sz000001="平安银行,11.05,11.00,11.20,11.50,10.90,...,12345678,138000000.00,...";

字段（逗号分隔）：名称[0]、今开[1]、昨收[2]、现价[3]、最高[4]、最低[5]、
成交量[8]（股）、成交额[9]（元）。新浪本身已是「股/元」，不做换算。

请求需带 ``Referer: https://finance.sina.com.cn`` 且按 GBK 解码；批量请求
按 60 个代码分块，输入上限 200。仅支持个股行情，指数/板块/涨停池由 AkShare
提供。
"""

from __future__ import annotations

import logging
import re
import time

import requests

from ..base import QUOTE_TIMEOUT_SECONDS, Provider, ProviderError
from ._batch import cap_codes, chunked, market_symbol

log = logging.getLogger("data.sina")

_URL = "https://hq.sinajs.cn/list="
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0 Safari/537.36"
    ),
    "Referer": "https://finance.sina.com.cn",
}

# ``var hq_str_sz000001="...";``：组 1 为新浪代码，组 2 为逗号分隔字段。
_LINE_RE = re.compile(r'var hq_str_([A-Za-z0-9]+)="([^"]*)"')

_FIELDS = {
    "name": 0,
    "open": 1,
    "pre_close": 2,
    "price": 3,
    "high": 4,
    "low": 5,
    "volume": 8,
    "amount": 9,
}

# 至少要有成交额字段（索引 9）。
_MIN_FIELDS = 10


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


class SinaProvider(Provider):
    """新浪批量行情：一次请求多个代码，按 GBK 解码。"""

    name = "sina"
    markets = {"cn"}

    def get_quotes(self, codes: list[str]) -> dict[str, dict]:
        originals = cap_codes(
            [str(code or "").strip() for code in codes or []], log, self.name
        )
        if not originals:
            return {}

        wanted = [(code, market_symbol(code)) for code in originals]
        symbols = list(dict.fromkeys(symbol for _, symbol in wanted))

        parsed: dict[str, dict] = {}
        for group in chunked(symbols):
            body = self._fetch(group)
            matches = list(_LINE_RE.finditer(body))
            if not matches:
                # 零 var hq_str_* 行（HTML/反爬/截断）：结构错误，参与熔断。
                raise ProviderError(
                    "sina response has no quote lines"
                )
            for match in matches:
                quote = _parse_line(match.group(2))
                if quote is not None:
                    parsed[match.group(1).lower()] = quote
        if not parsed:
            # 行存在但全部无效：正常无行情，不计入熔断。
            raise ProviderError(
                "sina response has no valid quote",
                counts_for_breaker=False,
            )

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

    def _fetch(self, symbols: list[str]) -> str:
        try:
            resp = requests.get(
                _URL + ",".join(symbols),
                timeout=QUOTE_TIMEOUT_SECONDS,
                headers=_HEADERS,
            )
            resp.raise_for_status()
            return resp.content.decode("gbk", errors="replace")
        except Exception as e:
            raise ProviderError(f"sina request failed: {e}") from e


def _parse_line(payload: str) -> dict | None:
    """把一行逗号字段解析为行情字典；字段不足或现价无效返回 ``None``。"""
    fields = payload.split(",")
    if len(fields) < _MIN_FIELDS:
        return None

    price = _to_float(fields[_FIELDS["price"]])
    # 停牌/未开盘/无成交时源站常给 0：不是有效行情，整条丢弃。
    if price is None or price <= 0:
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


__all__ = ["SinaProvider"]
