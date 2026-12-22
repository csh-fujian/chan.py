# -*- coding: utf-8 -*-
"""市场扫描工具 — 全市场近期买卖点与形态信号摘要。"""

import logging
from datetime import date, timedelta

from ... import bsp_store, pattern_store

log = logging.getLogger("agents.tools.market_scan")

_ERROR_TEXT = "数据暂时取不到，请稍后再试。"
_PAGE_SIZE = 50
_SHOW_LIMIT = 20

_PERIOD_ALIASES_EXACT: dict[str, str] = {
    "1M": "M",
    "M": "M",
}

_PERIOD_ALIASES_LOWER: dict[str, str] = {
    "d": "D",
    "1d": "D",
    "day": "D",
    "日": "D",
    "日线": "D",
    "w": "W",
    "1w": "W",
    "week": "W",
    "周": "W",
    "周线": "W",
    "month": "M",
    "月": "M",
    "月线": "M",
    "60m": "60m",
    "1h": "60m",
    "60分": "60m",
    "60分钟": "60m",
    "1小时": "60m",
    "30m": "30m",
    "30分": "30m",
    "30分钟": "30m",
    "15m": "15m",
    "15分": "15m",
    "15分钟": "15m",
    "5m": "5m",
    "5分": "5m",
    "5分钟": "5m",
}


def _normalize_bsp_period(period: str) -> str:
    """周期别名归一到 bsp_index.kl_type 规范值；空串表示全部周期，非法值抛 ValueError。"""
    raw = (period or "").strip()
    if not raw:
        return ""
    if raw in _PERIOD_ALIASES_EXACT:
        return _PERIOD_ALIASES_EXACT[raw]
    norm = _PERIOD_ALIASES_LOWER.get(raw.lower())
    if norm is None:
        raise ValueError(
            f"不支持的周期：{period}（可选：D/日线、W/周线、M/月线、60m、30m、15m、5m）"
        )
    return norm


def _format_bsp_time(item: dict) -> str:
    """格式化买卖点时间：分钟级保留 YYYY-MM-DD HH:MM，日线及以上返回 YYYY-MM-DD。"""
    time_key = str(item.get("time_key") or "").strip()
    if len(time_key) >= 16 and " " in time_key:
        time_part = time_key[11:]
        if not (time_part.startswith("00:00") and time_part in ("00:00", "00:00:00")):
            return time_key[:16]
    return str(item.get("bsp_date") or (time_key[:10] if time_key else ""))


def _date_from(days: int) -> str:
    """最近 N 个自然日（含今日）的起始日期 ISO 文本。"""
    try:
        n = int(days)
    except (TypeError, ValueError):
        n = 5
    n = max(1, n)
    return (date.today() - timedelta(days=n - 1)).isoformat()


def query_recent_bsp(
    days: int = 5,
    min_grade: int = 0,
    bsp_type: str = "",
    is_buy: bool | None = None,
    period: str = "",
    is_sure: bool | None = None,
) -> str:
    """查询近 N 日买卖点，输出前 20 条摘要（[周期] code/名称/时间/类型/分数/确认态）。"""
    try:
        kl_type = _normalize_bsp_period(period)
    except ValueError as exc:
        return str(exc)

    try:
        date_from = _date_from(days)
        types = None
        buy = is_buy
        if bsp_type:
            # 方向化标签（2B/3S...）→ 原始枚举集合 + 方向约束
            types, dir_buy = bsp_store.resolve_bsp_type(bsp_type)
            if buy is None:
                buy = dir_buy

        try:
            grade_val = int(min_grade) if min_grade else 0
            grade_min = grade_val if grade_val > 0 else None
        except (TypeError, ValueError):
            grade_min = None

        result = bsp_store.query_bsp(
            kl_type=kl_type,
            date_from=date_from,
            bsp_types=types,
            is_buy=buy,
            is_sure=is_sure,
            grade_score_min=grade_min,
            sort_specs=[("bsp_time", "desc"), ("grade_score", "desc")],
            page_size=_PAGE_SIZE,
        )
        raw_items = (result or {}).get("items") or []
        items = raw_items
        if grade_min is not None:
            # 防御性内存过滤：兼容忽略 grade_score_min 参数的旧测试桩
            items = [it for it in items if (it.get("grade_score") or 0) >= grade_min]

        period_desc = f"周期={kl_type}" if kl_type else "全周期"
        if not items:
            return f"最近 {days} 天（{period_desc}）没有符合条件的买卖点。"

        if len(items) < len(raw_items):
            total_count = len(items)
        else:
            total_count = int((result or {}).get("total") or len(items))

        lines = [
            f"最近 {days} 天买卖点（{period_desc}，共 {total_count} 条，显示前 {_SHOW_LIMIT} 条）:"
        ]
        for i, it in enumerate(items[:_SHOW_LIMIT], 1):
            kind = "买" if it.get("is_buy") else "卖"
            score = it.get("grade_score")
            score_text = str(score) if score is not None else "未评估"
            sure = "已确认" if it.get("is_sure") else "未确认"
            item_kl = str(it.get("kl_type") or kl_type or "").strip()
            kl_tag = f"[{item_kl}] " if item_kl else ""
            when = _format_bsp_time(it)
            lines.append(
                f"{i}. {kl_tag}{it.get('code', '')} {it.get('name', '')} "
                f"{when} {kind}{it.get('bsp_type', '')} "
                f"分数={score_text} {sure}"
            )
        return "\n".join(lines)
    except Exception:
        log.exception("query_recent_bsp 失败: days=%r period=%r", days, period)
        return _ERROR_TEXT


def query_recent_patterns(days: int = 5, direction: str = "") -> str:
    """查询近 N 日形态信号，输出前 20 条摘要。

    `direction` 直传 `pattern_store.query_patterns(direction=...)`：buy / sell /
    空串（全部）。预测信息只在行内 `detail.predict` 为 dict 时追加展示
    （基线 pattern_signal 无预测列，不假设该键存在）。
    """
    try:
        date_from = _date_from(days)
        direction_text = (direction or "").strip().lower()
        result = pattern_store.query_patterns(
            date_from=date_from,
            direction=direction_text,
            page_size=_PAGE_SIZE,
        )
        items = (result or {}).get("items") or []
        if not items:
            return f"最近 {days} 天没有符合条件的形态信号。"

        lines = [f"最近 {days} 天形态信号（共 {len(items)} 条，显示前 {_SHOW_LIMIT} 条）:"]
        for i, it in enumerate(items[:_SHOW_LIMIT], 1):
            detail = it.get("detail") if isinstance(it.get("detail"), dict) else {}
            name = detail.get("name") or ""
            score = it.get("score")
            score_text = str(score) if score is not None else "未评分"
            direction_label = "看多" if it.get("direction") == "buy" else "看空"
            state = "失效" if it.get("invalid") else "有效"
            line = (
                f"{i}. {it.get('code', '')} {name} {it.get('pattern_date', '')} "
                f"{it.get('pattern_type', '')} 方向={direction_label} "
                f"分数={score_text} {state}"
            )
            # 预测结论仅为可选展示：基线数据可能完全没有 detail.predict
            prediction = detail.get("predict")
            if isinstance(prediction, dict):
                prediction_text = (
                    prediction.get("state") or prediction.get("outcome") or "有"
                )
                line += f" 预测:{prediction_text}"
            lines.append(line)
        return "\n".join(lines)
    except Exception:
        log.exception("query_recent_patterns 失败: days=%r direction=%r", days, direction)
        return _ERROR_TEXT
