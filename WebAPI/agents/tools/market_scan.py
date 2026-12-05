# -*- coding: utf-8 -*-
"""市场扫描工具 — 全市场近期买卖点与形态信号摘要。"""

import logging
from datetime import date, timedelta

from ... import bsp_store, pattern_store

log = logging.getLogger("agents.tools.market_scan")

_ERROR_TEXT = "数据暂时取不到，请稍后再试。"
_PAGE_SIZE = 50
_SHOW_LIMIT = 20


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
) -> str:
    """查询近 N 日买卖点，输出前 20 条摘要（code/名称/日期/类型/分数/确认态）。"""
    try:
        date_from = _date_from(days)
        types = None
        buy = is_buy
        if bsp_type:
            # 方向化标签（2B/3S...）→ 原始枚举集合 + 方向约束
            types, dir_buy = bsp_store.resolve_bsp_type(bsp_type)
            if buy is None:
                buy = dir_buy
        result = bsp_store.query_bsp(
            date_from=date_from,
            bsp_types=types,
            is_buy=buy,
            page_size=_PAGE_SIZE,
        )
        items = (result or {}).get("items") or []
        if min_grade:
            # grade_score 为空表示未评估，不参与分数过滤
            items = [it for it in items if (it.get("grade_score") or 0) >= min_grade]
        if not items:
            return f"最近 {days} 天没有符合条件的买卖点。"

        lines = [f"最近 {days} 天买卖点（共 {len(items)} 条，显示前 {_SHOW_LIMIT} 条）:"]
        for i, it in enumerate(items[:_SHOW_LIMIT], 1):
            kind = "买" if it.get("is_buy") else "卖"
            score = it.get("grade_score")
            score_text = str(score) if score is not None else "未评估"
            sure = "已确认" if it.get("is_sure") else "未确认"
            lines.append(
                f"{i}. {it.get('code', '')} {it.get('name', '')} "
                f"{it.get('bsp_date', '')} {kind}{it.get('bsp_type', '')} "
                f"分数={score_text} {sure}"
            )
        return "\n".join(lines)
    except Exception:
        log.exception("query_recent_bsp 失败: days=%r", days)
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
