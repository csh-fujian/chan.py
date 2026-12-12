# -*- coding: utf-8 -*-
"""信号历史结果统计工具 — 让 LLM 引用 T+N 胜率 / 超额 / 止损止盈命中率。

数据来自 ``signal_outcome``（每信号每周期一行）。只做历史汇总，不给买卖建议；
PG 不可用或无样本时失败开放，返回「暂无历史统计数据」而不抛异常。
"""

from __future__ import annotations

import logging

from ...signals import signal_store

log = logging.getLogger("agents.tools.signal_outcome")

# 返回给 LLM 的文本硬上限（与 runner 的工具结果截断上限一致）
_MAX_CHARS = 8000
_DISCLAIMER = "以上为历史统计，不构成投资建议。"
_NO_DATA_TEXT = "暂无历史统计数据。\n" + _DISCLAIMER
_VALID_HORIZONS = (1, 3, 5, 10)
_KIND_LABELS = {
    "bsp": "买卖点",
    "pattern": "形态",
    "strategy": "策略",
    "monitor": "监控",
}


def _fit(body: str) -> str:
    """拼上免责声明并保证总长 ≤ ``_MAX_CHARS``（超长时截断正文、保留声明）。"""
    text = f"{body}\n{_DISCLAIMER}" if body else _DISCLAIMER
    if len(text) <= _MAX_CHARS:
        return text
    room = _MAX_CHARS - len(_DISCLAIMER) - 2  # 换行 + 省略号
    cut = body[: max(0, room)].rstrip()
    if not cut:
        return _DISCLAIMER
    return f"{cut}…\n{_DISCLAIMER}"


def _pct(value, *, scale: float = 1.0, signed: bool = False) -> str:
    """百分比文本；``None`` 显示「暂无」。"""
    if value is None:
        return "暂无"
    number = float(value) * scale
    sign = "+" if signed and number > 0 else ""
    return f"{sign}{number:.2f}%"


def _hit_rate(hits: int, known: int) -> str:
    if not known:
        return "暂无"
    return f"{hits / known * 100:.2f}%（已知 {known} 例）"


def _format(
    summary: dict, kind: str, bsp_type: str | None, horizon: int
) -> str:
    kind_label = _KIND_LABELS.get(kind, kind)
    type_label = bsp_type or "全部"
    return "\n".join(
        [
            f"【历史信号统计】来源={kind_label}({kind}) 类型={type_label} 持有期=T+{horizon}",
            f"样本数：{summary['samples']}（已评估收益 {summary['with_return']}）",
            (
                f"胜率：{_pct(summary['win_rate'], scale=100.0)}"
                f"（{summary['with_return']} 例）"
            ),
            f"平均收益：{_pct(summary['avg_return_pct'], signed=True)}",
            f"平均超额：{_pct(summary['avg_excess_pct'], signed=True)}",
            f"止损命中率：{_hit_rate(summary['stop_hits'], summary['stop_known'])}",
            f"止盈命中率：{_hit_rate(summary['target_hits'], summary['target_known'])}",
        ]
    )


def query_signal_outcome(
    kind: str, bsp_type: str | None = None, horizon: int = 5
) -> str:
    """按信号类别（可选买卖点类型）汇总指定 T+N 周期的历史表现。

    参数只含业务字段；``user_role`` 由 runner 按签名注入，LLM 无法伪造。
    """
    kind_text = (kind or "").strip().lower()
    if not kind_text:
        return _fit("请提供信号类型（bsp / pattern / strategy / monitor）。")

    try:
        horizon_value = int(horizon)
    except (TypeError, ValueError):
        horizon_value = 5
    if horizon_value not in _VALID_HORIZONS:
        return _fit(f"暂只支持 T+1 / T+3 / T+5 / T+10 持有期，收到 {horizon!r}。")

    try:
        summary = signal_store.outcome_summary(kind_text, bsp_type or "", horizon_value)
    except Exception:
        log.exception("query_signal_outcome 查询失败: kind=%r", kind_text)
        return _NO_DATA_TEXT

    if not summary or summary["samples"] <= 0:
        return _NO_DATA_TEXT

    return _fit(_format(summary, kind_text, bsp_type, horizon_value))
