"""批量行情请求的公共工具：交易所前缀、去重截断与分块。

腾讯与新浪的批量接口都限制单次 URL 长度：统一按 60 个代码分块，输入超过
200 个代码时截断并告警（避免一次请求拖垮上游或触发限流）。
"""

from __future__ import annotations

import logging

MAX_CODES = 200
CHUNK_SIZE = 60


def market_symbol(code: str) -> str:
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


def cap_codes(codes: list[str], log: logging.Logger, provider: str) -> list[str]:
    """保序去重并截断到 ``MAX_CODES``；超限只记一次警告。"""
    unique = list(dict.fromkeys(code for code in codes if code))
    if len(unique) > MAX_CODES:
        log.warning(
            "%s: 请求代码 %d 个，超过上限 %d，已截断",
            provider,
            len(unique),
            MAX_CODES,
        )
        unique = unique[:MAX_CODES]
    return unique


def chunked(items: list, size: int = CHUNK_SIZE) -> list[list]:
    """按固定大小切片（空列表返回空列表）。"""
    return [items[index : index + size] for index in range(0, len(items), size)]


__all__ = ["CHUNK_SIZE", "MAX_CODES", "cap_codes", "chunked", "market_symbol"]
