"""腾讯实时行情提供者（``qt.gtimg.cn``，GBK 文本协议）。

响应形如 ``v_sz000001="51~平安银行~000001~11.20~...";``，字段以 ``~`` 分隔。
按真实响应取：名称[1]、现价[3]、昨收[4]、今开[5]、成交量[6]（手）、
最高[33]、最低[34]、成交额[37]（万元）。

**单位**：按 ``base`` 契约统一换算——成交量 ×100（手→股）、成交额 ×10000
（万元→元）。批量请求按 60 个代码分块，输入上限 200。本模块只依赖
``requests``，不引入 akshare；指数/板块/涨停池不支持，由 AkShare 提供。
"""

from __future__ import annotations

import logging
import re
import time

import requests

from ..base import QUOTE_TIMEOUT_SECONDS, Provider, ProviderError
from ._batch import cap_codes, chunked, market_symbol

log = logging.getLogger("data.tencent")

_URL = "https://qt.gtimg.cn/q="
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

# 源单位换算系数：手→股、万元→元。
_VOLUME_SCALE = 100
_AMOUNT_SCALE = 10_000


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


def _scaled(value: float | None, scale: int) -> float | None:
    return None if value is None else value * scale


class TencentProvider(Provider):
    """腾讯批量行情：一次请求多个代码，按 GBK 解码。"""

    name = "tencent"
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
                # 零 v_* 行（HTML/反爬/截断）：结构错误，参与熔断。
                raise ProviderError(
                    "tencent response has no quote lines"
                )
            for match in matches:
                quote = _parse_line(match.group(2))
                if quote is not None:
                    parsed[match.group(1).lower()] = quote
        if not parsed:
            # 行存在但全部无效：正常无行情，不计入熔断。
            raise ProviderError(
                "tencent response has no valid quote",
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
            raise ProviderError(f"tencent request failed: {e}") from e


def _parse_line(payload: str) -> dict | None:
    """把一行 ``~`` 字段解析为行情字典；字段不足或现价无效返回 ``None``。"""
    fields = payload.split("~")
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
        "volume": _scaled(_to_float(fields[_FIELDS["volume"]]), _VOLUME_SCALE),
        "high": _to_float(fields[_FIELDS["high"]]),
        "low": _to_float(fields[_FIELDS["low"]]),
        "amount": _scaled(_to_float(fields[_FIELDS["amount"]]), _AMOUNT_SCALE),
        "change_pct": change_pct,
    }


__all__ = ["TencentProvider"]
