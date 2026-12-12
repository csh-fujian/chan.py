# -*- coding: utf-8 -*-
"""
结构类工具 — 股票搜索与缠论结构上下文。

`build_structure_context` 自 `routers/qa.py` 原样迁入（裁剪常量 CTX_* 与
文本格式不变），qa.py 改为 import；Web 问答与企微 agent 共用同一实现。
"""

import logging
from datetime import datetime
from typing import Optional

from ... import stock_store
from ...chan_service import get_serialized_chan

log = logging.getLogger("agents.tools.chan_structure")

# 结构注入裁剪上限（design D8.4）
CTX_KLINES = 20
CTX_BI = 10
CTX_SEG = 3
CTX_ZS = 3
CTX_BSP = 5

_ERROR_TEXT = "数据暂时取不到，请稍后再试。"


def _fmt_ts(ms: int) -> str:
    """毫秒 epoch → 本地时间文本。"""
    return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M")


def _fmt_endpoints(item: dict) -> str:
    """笔/线段端点文本：起点 → 终点。"""
    return (
        f"{_fmt_ts(item['begin']['t'])} {item['begin']['v']} → "
        f"{_fmt_ts(item['end']['t'])} {item['end']['v']}"
    )


def _fmt_sure(item: dict) -> str:
    """未确认结构标注。"""
    return "" if item.get("is_sure") else "（未确认）"


def _fmt_kline(k: dict) -> str:
    """单根 K 线摘要：OHLCV + 成交额/换手率（缺失字段整段省略，不写 None/0）。"""
    line = (
        f"  {_fmt_ts(k['timestamp'])} O={k['open']} H={k['high']} "
        f"L={k['low']} C={k['close']} V={k['volume']}"
    )
    for label, key in (("额", "turnover"), ("换手", "turnover_rate")):
        value = k.get(key)
        if value is not None:
            line += f" {label}={value}"
    return line


def build_structure_context(code: str, period: Optional[str] = None) -> str:
    """
    取 code/period 的缠论结构并裁剪拼成独立 context 段；任何失败静默返回空串。
    裁剪：最近 20 K线（OHLC 摘要）/ 10 笔 / 3 段 / 3+3 中枢 / 5 买卖点；is_sure=false 标注「未确认」。
    """
    try:
        data = get_serialized_chan(code, period or "1d")
    except Exception:
        return ""

    try:
        lines: list[str] = []
        kl_lines = [
            _fmt_kline(k)
            for k in data.get("klines", [])[-CTX_KLINES:]
        ]
        if kl_lines:
            lines.append("一、最近K线（OHLC 摘要）:")
            lines.extend(kl_lines)

        bi_lines = []
        for i, bi in enumerate(data.get("bi", [])[-CTX_BI:], 1):
            bi_lines.append(f"  {i}. {bi['dir']} {_fmt_endpoints(bi)} {_fmt_sure(bi)}")
        if bi_lines:
            lines.append("二、笔:")
            lines.extend(bi_lines)

        seg_lines = []
        for i, seg in enumerate(data.get("seg", [])[-CTX_SEG:], 1):
            seg_lines.append(f"  {i}. {seg['dir']} {_fmt_endpoints(seg)} {_fmt_sure(seg)}")
        if seg_lines:
            lines.append("三、线段:")
            lines.extend(seg_lines)

        zs_lines = [
            f"  {i}. [{_fmt_ts(zs['begin_t'])} → {_fmt_ts(zs['end_t'])}] ZG={zs['high']} ZD={zs['low']} 中枢={zs['mid']}"
            for i, zs in enumerate(data.get("zs", [])[-CTX_ZS:], 1)
        ]
        if zs_lines:
            lines.append("四、笔中枢:")
            lines.extend(zs_lines)

        seg_zs_lines = [
            f"  {i}. [{_fmt_ts(zs['begin_t'])} → {_fmt_ts(zs['end_t'])}] ZG={zs['high']} ZD={zs['low']} 中枢={zs['mid']}"
            for i, zs in enumerate(data.get("seg_zs", [])[-CTX_ZS:], 1)
        ]
        if seg_zs_lines:
            lines.append("五、线段中枢:")
            lines.extend(seg_zs_lines)

        bsp_lines = []
        for i, bsp in enumerate(data.get("bsp", [])[-CTX_BSP:], 1):
            kind = "买" if bsp["is_buy"] else "卖"
            types = "/".join(bsp.get("types") or [])
            bsp_lines.append(f"  {i}. {kind} {types} @{_fmt_ts(bsp['t'])} 价格={bsp['v']}")
        if bsp_lines:
            lines.append("六、买卖点:")
            lines.extend(bsp_lines)

        if not lines:
            return ""
        head = (
            f"【缠论结构上下文】标的 {code} 周期 {period or '1d'}"
            "（自动注入的最近片段，仅作分析参考；「未确认」为动态未完成结构）"
        )
        return head + "\n" + "\n".join(lines)
    except Exception:
        return ""


def search_stock(query: str) -> str:
    """按代码/名称/拼音搜索股票：0 个提示未找到，1 个返回「code name」，多个列候选。"""
    try:
        q = (query or "").strip()
        items = (stock_store.list_stocks(q=q, page_size=5) or {}).get("items") or []
        if not items:
            return f"未找到与「{q}」匹配的股票，请确认代码或名称。"
        if len(items) == 1:
            item = items[0]
            return f"{item.get('code', '')} {item.get('name', '')}".strip()
        lines = [f"找到多个匹配（{len(items)} 个），请明确具体标的："]
        lines.extend(f"- {it.get('code', '')} {it.get('name', '')}" for it in items)
        return "\n".join(lines)
    except Exception:
        log.exception("search_stock 失败: query=%r", query)
        return _ERROR_TEXT


def get_chan_structure(code: str, period: str = "1d") -> str:
    """取单只股票的结构上下文；失败或为空时返回中文错误文案。"""
    try:
        context = build_structure_context(code, period)
        if not context:
            return f"暂时取不到 {code}（周期 {period or '1d'}）的缠论结构，请稍后再试。"
        return context
    except Exception:
        log.exception("get_chan_structure 失败: code=%r period=%r", code, period)
        return _ERROR_TEXT
