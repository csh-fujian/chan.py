# -*- coding: utf-8 -*-
"""多级别联立结构工具 — 一次把多个周期（如日线 + 30 分 + 5 分）的结构给 LLM。

逐周期调用 ``build_structure_context``，拼成带周期标题的文本。单个周期无数据、
周期名不支持或取数异常都只影响该周期（失败开放，绝不向调用方抛异常）；
总长超过 8000 字符时按周期顺序截断（与 runner 的工具结果上限一致）。

每个周期都是一次完整 ``CChan`` 计算（10~15 秒），因此：
- 最多接受 ``_MAX_PERIODS`` 个周期，超出直接返回引导提示（不抛异常）；
- 同级别别名（``1d`` / ``D``、``1h`` / ``60m``）按 ``KL_TYPE`` 去重，只算一次。
"""

from __future__ import annotations

import logging

from ...chan_service import PERIOD_MAP
from . import chan_structure

log = logging.getLogger("agents.tools.multi_level")

# 返回给 LLM 的文本硬上限（与 runner 的工具结果截断上限一致）
_MAX_CHARS = 8000
_TRUNCATED_SUFFIX = "\n……（多周期输出过长，已按周期顺序截断）"
_NO_DATA_TEXT = "（该周期暂无数据）"

# 单次工具调用的周期上限：每周期都是完整 CChan 计算，4 个已接近
# runner 的单工具预算（整轮 agent 预算 180s）。
_MAX_PERIODS = 4
_TOO_MANY_TEXT = (
    f"最多支持 {_MAX_PERIODS} 个周期（如 1d、30m、5m、1m），请精简后重试。"
)


def _fit(text: str) -> str:
    """保证总长 ≤ ``_MAX_CHARS``；超长时保留前段（即靠前的周期）并注明已截断。"""
    if len(text) <= _MAX_CHARS:
        return text
    room = _MAX_CHARS - len(_TRUNCATED_SUFFIX)
    return text[:room].rstrip() + _TRUNCATED_SUFFIX


def _period_block(code: str, period: str) -> str:
    """单个周期的段落；未知周期 / 无数据 / 异常都落成该周期自己的一句提示。"""
    heading = f"【周期 {period}】"
    if period not in PERIOD_MAP:
        return f"{heading}\n（不支持的周期，可选：{'/'.join(PERIOD_MAP)}）"

    try:
        context = chan_structure.build_structure_context(code, period)
    except Exception:
        log.exception("多周期结构取数失败: code=%r period=%r", code, period)
        context = ""

    return f"{heading}\n{(context or '').strip() or _NO_DATA_TEXT}"


def _dedupe_periods(periods: list[str]) -> list[str]:
    """按 ``KL_TYPE`` 去重（``1d``/``D`` 同级别只算一次），保留首次出现顺序。

    未知周期按原始字符串去重，保证每一条「不支持的周期」提示都还能出现一次。
    """
    seen: set[object] = set()
    unique: list[str] = []
    for period in periods:
        kl_type = PERIOD_MAP.get(period)
        key: object = ("kl", kl_type) if kl_type is not None else ("raw", period)
        if key in seen:
            continue
        seen.add(key)
        unique.append(period)
    return unique


def get_multi_level_structure(code: str, periods: list[str]) -> str:
    """返回同一标的多个周期的结构摘要，按 ``periods`` 顺序拼接。

    参数只含业务字段；``user_role`` 由 runner 按签名注入，LLM 无法伪造。
    """
    code_text = (code or "").strip()
    if not code_text:
        return "请提供股票代码（如 sz.000001）。"

    # LLM 可能把单个周期当字符串传；统一成列表，避免逐字符遍历
    if isinstance(periods, str):
        periods = [periods]
    wanted = [
        str(period).strip() for period in (periods or []) if str(period or "").strip()
    ]
    if not wanted:
        return "请至少提供一个周期（如 1d、30m、5m）。"

    # 同级别别名先合并（["1d","D"] → 只算一次），再判断是否超限：
    # 超限只返回引导提示，让 LLM 自行精简，不消耗 4×10s 的计算预算。
    wanted = _dedupe_periods(wanted)
    if len(wanted) > _MAX_PERIODS:
        return _TOO_MANY_TEXT

    blocks = [_period_block(code_text, period) for period in wanted]
    return _fit(f"【多级别联立结构】标的 {code_text}\n" + "\n".join(blocks))
