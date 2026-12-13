# ruff: noqa: BLE001
"""五个内置选股策略（纯函数）。

- 策略只读 ``StrategyContext``（codes / bars / signals），不查询任何 store，
  也不写任何表；信号由运行器按策略 key 预取后放进 ``signals``。
- 评分确定性：同一输入必得同一分数，统一 clamp 到 0–100 并保留两位小数；
  每条结果带 1–3 条中文理由。
- 每个代码至多一条结果（选股结果表以 ``(run_id, code)`` 唯一），多信号时
  取评分最高、时间最新、id 最大者，保证可重复。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Callable

from ..pattern_meta import PATTERN_META
from . import factors

# ---------------------------------------------------------------- 数据结构


@dataclass
class StrategyContext:
    """策略只读上下文（运行器填充）。

    四个新字段（Phase 5 Task 5.1）**全部默认 ``None``**：运行器只按
    ``StrategySpec.requires`` 预取，未声明的保持 ``None``（不猜、不用空字典
    冒充「没有数据」）。预取失败同样是 ``None``，不中断整次选股。
    """

    codes: list[str] = field(default_factory=list)
    bars: dict[str, list[dict]] = field(default_factory=dict)
    signals: dict[str, list[dict]] = field(default_factory=dict)
    money_flow: dict[str, dict] | None = None
    sectors: dict[str, dict] | None = None
    sentiment: dict | None = None
    factors: dict[str, dict] | None = None


@dataclass(frozen=True)
class StrategySpec:
    """策略定义：元数据 + 参数模式 + 纯函数 evaluate。

    ``requires`` 是声明式预取清单（Phase 5 Task 5.1），取值：

        signals:bsp / signals:pattern / signals:strategy
        money_flow / sectors / sentiment / factors

    必须带默认值：``StrategySpec`` 是 frozen dataclass，现有 5 个策略不写
    ``requires`` 也要能构造。
    """

    key: str
    name: str
    description: str
    params_schema: list[dict]
    evaluate: Callable[[StrategyContext, dict | None], list[dict]]
    requires: list[str] = field(default_factory=list)

    @property
    def defaults(self) -> dict:
        return {item["name"]: item["default"] for item in self.params_schema}


# ---------------------------------------------------------------- 公共工具

_BSP_TYPE_LABELS = {
    "1": {"buy": "一买", "sell": "一卖"},
    "2": {"buy": "二买", "sell": "二卖"},
    "2s": {"buy": "类二买", "sell": "类二卖"},
    "3a": {"buy": "三买(后)", "sell": "三卖(后)"},
    "3b": {"buy": "三买(内)", "sell": "三卖(内)"},
    "1p": {"buy": "盘整背驰", "sell": "盘整背驰"},
}

# 未登记的类型按方向给通用标签（不猜具体类型）。
_BSP_DIRECTION_FALLBACK = {"buy": "一类买点", "sell": "一类卖点"}

# 类型选项保持方向中立，买/卖标签只在结果理由里按事件方向展示。
_BSP_TYPE_OPTIONS = [
    {"label": "一类", "value": "1"},
    {"label": "二类", "value": "2"},
    {"label": "类二类", "value": "2s"},
    {"label": "三类(后)", "value": "3a"},
    {"label": "三类(内)", "value": "3b"},
    {"label": "盘整背驰", "value": "1p"},
]

# 硬过滤参数：所有策略共用（运行器读取后交给 apply_hard_filters），默认不过滤。
_HARD_FILTER_SCHEMA = [
    {
        "name": "min_price",
        "label": "最低价格（元）",
        "type": "float",
        "default": None,
        "min": 0,
    },
    {
        "name": "max_price",
        "label": "最高价格（元）",
        "type": "float",
        "default": None,
        "min": 0,
    },
    {
        "name": "min_mv",
        "label": "最低总市值（亿元）",
        "type": "float",
        "default": None,
        "min": 0,
    },
    {
        "name": "min_amount",
        "label": "最低成交额（万元）",
        "type": "float",
        "default": None,
        "min": 0,
    },
]


def _bsp_direction(event: dict) -> str:
    """买卖点方向：仅 ``sell`` 视为卖出，其余（buy/缺失/neutral）按买入。"""
    return "sell" if str(event.get("direction") or "").lower() == "sell" else "buy"


def _bsp_label(bsp_type: str, direction: str) -> str:
    labels = _BSP_TYPE_LABELS.get(str(bsp_type))
    if labels is None:
        return _BSP_DIRECTION_FALLBACK[direction]
    return labels[direction]


def _params(schema: list[dict], params: dict | None) -> dict:
    """合并默认值；只接受 schema 声明的键。"""
    resolved = {item["name"]: item["default"] for item in schema}
    for key, value in (params or {}).items():
        if key in resolved:
            resolved[key] = value
    return resolved


def _as_float(value, default=None):
    try:
        if isinstance(value, bool):
            return default
        result = float(value)
    except (TypeError, ValueError):
        return default
    return result if math.isfinite(result) else default


def _as_int(value, default=0) -> int:
    try:
        if isinstance(value, bool):
            return default
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _positive_bound(value) -> float | None:
    """数值门槛归一：``None``/非数字/``<=0`` 一律视为「未设置」。"""
    number = _as_float(value)
    return number if number is not None and number > 0 else None


def _clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    return max(low, min(high, value))


def _result(
    code: str, score: float, reasons: list[str], event_id: int | None = None
) -> dict:
    return {
        "code": str(code),
        "score": round(_clamp(score), 2),
        "reasons": [reason for reason in reasons if reason][:3],
        "signal_event_id": event_id,
    }


def _best_by_code(ranked: list[tuple[tuple, dict]]) -> list[dict]:
    """同一代码取最优候选（rank 元组越大越优），输出按评分降序、代码升序。"""
    best: dict[str, tuple[tuple, dict]] = {}
    for rank, item in ranked:
        code = item["code"]
        if code not in best or rank > best[code][0]:
            best[code] = (rank, item)
    results = [pair[1] for pair in best.values()]
    return sorted(results, key=lambda item: (-item["score"], item["code"]))


def _has_bars(ctx: StrategyContext, code: str, need: int) -> list[dict] | None:
    bars = ctx.bars.get(code)
    if not bars or len(bars) < need:
        return None
    return bars


def _closes(bars: list[dict]) -> list[float] | None:
    values: list[float] = []
    for bar in bars:
        value = _as_float(bar.get("close"))
        if value is None:
            return None
        values.append(value)
    return values


# ---------------------------------------------------------------- bsp_fresh

_BSP_FRESH_SCHEMA = [
    {
        "name": "days",
        "label": "新鲜度（天）",
        "type": "int",
        "default": 5,
        "min": 1,
        "max": 60,
    },
    {
        "name": "min_score",
        "label": "最低评分",
        "type": "int",
        "default": 0,
        "min": 0,
        "max": 100,
    },
    {
        "name": "types",
        "label": "买卖点类型",
        "type": "multi",
        "default": None,
        "options": _BSP_TYPE_OPTIONS,
    },
]


def _eval_bsp_fresh(ctx: StrategyContext, params: dict | None = None) -> list[dict]:
    """近期仍有效的缠论买卖点。

    ``days``（新鲜度）由运行器换算成 ``date_from`` 后再预取 ``signals["bsp"]``；
    策略是纯函数，不接触 store，也不在此重复做日期过滤。运行器换算见
    ``runner._load_bsp_signals``（``as_of - days``）。
    """
    resolved = _params(_BSP_FRESH_SCHEMA, params)
    types = {str(value) for value in (resolved.get("types") or [])}
    min_score = _as_float(resolved.get("min_score"), 0.0) or 0.0

    ranked: list[tuple[tuple, dict]] = []
    for event in ctx.signals.get("bsp") or []:
        code = str(event.get("code") or "")
        if not code or event.get("status") != "active":
            continue
        bsp_type = str(event.get("type") or "")
        if types and bsp_type not in types:
            continue
        grade = _as_float(event.get("grade_score"))
        # 未评分信号按 0 参与门槛过滤，展示分按 50 处理（不猜高低）。
        if (grade if grade is not None else 0.0) < min_score:
            continue
        score = grade if grade is not None else 50.0
        direction = _bsp_direction(event)
        label = _bsp_label(bsp_type, direction)
        event_id = _as_int(event.get("id", event.get("signal_event_id")), 0)
        reasons = [
            f"买卖点类型：{label}",
            f"方向：{'买入' if direction == 'buy' else '卖出'}",
            f"评分：{score:.0f}",
        ]
        result = _result(code, score, reasons, event_id or None)
        rank = (result["score"], str(event.get("time_key") or ""), event_id)
        ranked.append((rank, result))
    return _best_by_code(ranked)


# ---------------------------------------------------------------- pattern_pending

_PATTERN_SCHEMA = [
    {
        "name": "min_score",
        "label": "最低置信分",
        "type": "int",
        "default": 60,
        "min": 0,
        "max": 100,
    },
    {
        "name": "direction",
        "label": "方向",
        "type": "select",
        "default": "any",
        "options": [
            {"label": "不限", "value": "any"},
            {"label": "买入", "value": "buy"},
            {"label": "卖出", "value": "sell"},
        ],
    },
]


def _eval_pattern_pending(
    ctx: StrategyContext, params: dict | None = None
) -> list[dict]:
    resolved = _params(_PATTERN_SCHEMA, params)
    min_score = _as_float(resolved.get("min_score"), 60.0) or 0.0
    direction = str(resolved.get("direction") or "any")

    ranked: list[tuple[tuple, dict]] = []
    for row in ctx.signals.get("pattern") or []:
        code = str(row.get("code") or "")
        if not code or row.get("invalid"):
            continue
        if direction != "any" and str(row.get("direction") or "") != direction:
            continue
        score = _as_float(row.get("score"))
        if score is None or score < min_score:
            continue
        pattern_type = str(row.get("pattern_type") or "")
        meta = PATTERN_META.get(pattern_type) or {}
        name = str(meta.get("name") or pattern_type or "形态")
        detail = row.get("detail") if isinstance(row.get("detail"), dict) else {}
        predict = detail.get("predict") if isinstance(detail.get("predict"), dict) else {}
        # 只有明确处于 pending 的预测才算「待确认」；缺少 predict 的行不猜。
        if str(predict.get("outcome") or "") != "pending":
            continue
        state_text = "待确认"
        reasons = [f"形态：{name}", f"预测状态：{state_text}"]
        result = _result(code, score, reasons, row.get("signal_event_id"))
        rank = (result["score"], str(row.get("confirm_time_key") or ""), str(code))
        ranked.append((rank, result))
    return _best_by_code(ranked)


# ---------------------------------------------------------------- strategy_active

_STRATEGY_STATE_LABELS = {
    "triggered": "已触发",
    "running": "进行中",
    "expired": "已失效",
    "watching": "观察中",
}

_STRATEGY_SCHEMA = [
    {
        "name": "states",
        "label": "信号状态",
        "type": "multi",
        "default": None,
        "options": [
            {"label": "已触发", "value": "triggered"},
            {"label": "进行中", "value": "running"},
            {"label": "已失效", "value": "expired"},
            {"label": "观察中", "value": "watching"},
        ],
    },
    {
        "name": "is_buy",
        "label": "方向",
        "type": "bool",
        "default": None,
    },
]


def _eval_strategy_active(
    ctx: StrategyContext, params: dict | None = None
) -> list[dict]:
    resolved = _params(_STRATEGY_SCHEMA, params)
    states = {str(value) for value in (resolved.get("states") or [])}
    is_buy = resolved.get("is_buy")

    ranked: list[tuple[tuple, dict]] = []
    for row in ctx.signals.get("strategy") or []:
        code = str(row.get("code") or "")
        if not code:
            continue
        state = str(row.get("state") or "")
        if states and state not in states:
            continue
        row_buy = bool(row.get("is_buy"))
        if is_buy is not None and row_buy != bool(is_buy):
            continue
        payload = row.get("payload") if isinstance(row.get("payload"), dict) else {}
        payload_score = payload.get("score")
        # 仅当 payload.score 是数值时采用，否则默认满分 100（不猜信号强弱）。
        if isinstance(payload_score, (int, float)) and not isinstance(
            payload_score, bool
        ):
            score = _as_float(payload_score, 100.0)
        else:
            score = 100.0
        state_label = _STRATEGY_STATE_LABELS.get(state, state or "未知")
        reasons = [
            f"信号状态：{state_label}",
            f"方向：{'买入' if row_buy else '卖出'}",
        ]
        result = _result(code, score, reasons, row.get("signal_event_id"))
        rank = (
            result["score"],
            str(row.get("signal_date") or ""),
            _as_int(row.get("id"), 0),
        )
        ranked.append((rank, result))
    return _best_by_code(ranked)


# ---------------------------------------------------------------- ma_trend

_MA_TREND_SCHEMA = [
    {
        "name": "fast",
        "label": "快线周期",
        "type": "int",
        "default": 5,
        "min": 1,
        "max": 120,
    },
    {
        "name": "mid",
        "label": "中线周期",
        "type": "int",
        "default": 10,
        "min": 1,
        "max": 180,
    },
    {
        "name": "slow",
        "label": "慢线周期",
        "type": "int",
        "default": 20,
        "min": 1,
        "max": 250,
    },
]


def _eval_ma_trend(ctx: StrategyContext, params: dict | None = None) -> list[dict]:
    resolved = _params(_MA_TREND_SCHEMA, params)
    fast = _as_int(resolved.get("fast"), 5)
    mid = _as_int(resolved.get("mid"), 10)
    slow = _as_int(resolved.get("slow"), 20)
    if min(fast, mid, slow) <= 0:
        return []

    # 需要 max(slow+5, fast, mid) 根：slow+5 供「慢线 5 日前」均线，
    # fast/mid 周期也不能超过可用根数，否则计算恒为 None。
    need = max(slow + 5, fast, mid)
    results: list[dict] = []
    for code in ctx.codes:
        bars = _has_bars(ctx, code, need)
        if bars is None:
            continue
        closes = _closes(bars)
        if closes is None:
            continue
        ma_fast = factors.compute_ma(closes, fast)
        ma_mid = factors.compute_ma(closes, mid)
        ma_slow = factors.compute_ma(closes, slow)
        ma_slow_prev = factors.compute_ma(closes[:-5], slow)
        if any(value is None for value in (ma_fast, ma_mid, ma_slow, ma_slow_prev)):
            continue
        close = closes[-1]
        if not (ma_fast > ma_mid > ma_slow and close > ma_slow):
            continue
        slope_pct = (
            (ma_slow / ma_slow_prev - 1) * 100 if ma_slow_prev > 0 else 0.0
        )
        score = 50 + _clamp(slope_pct * 5, 0, 50)
        if slope_pct > 0:
            slope_text = f"上行 {slope_pct:.2f}%"
        elif slope_pct < 0:
            slope_text = f"下行 {abs(slope_pct):.2f}%"
        else:
            slope_text = "走平 0.00%"
        reasons = [
            f"均线多头排列 MA{fast}>MA{mid}>MA{slow}",
            f"收盘价站上 MA{slow}",
            f"MA{slow} 近 5 日{slope_text}",
        ]
        results.append(_result(code, score, reasons))
    return _best_by_code([((item["score"],), item) for item in results])


# ---------------------------------------------------------------- volume_breakout

_VOLUME_BREAKOUT_SCHEMA = [
    {
        "name": "lookback",
        "label": "突破回看天数",
        "type": "int",
        "default": 20,
        "min": 5,
        "max": 120,
    },
    {
        "name": "vol_ratio",
        "label": "放量倍数",
        "type": "float",
        "default": 1.5,
        "min": 0.1,
        "max": 10.0,
    },
]


def _eval_volume_breakout(
    ctx: StrategyContext, params: dict | None = None
) -> list[dict]:
    resolved = _params(_VOLUME_BREAKOUT_SCHEMA, params)
    lookback = _as_int(resolved.get("lookback"), 20)
    min_ratio = _as_float(resolved.get("vol_ratio"), 1.5) or 0.0
    if lookback <= 0:
        return []

    # 突破需 lookback+1 根（含前 lookback 根 high），量比需 vol_window+1=6 根。
    need = max(lookback + 1, 6)
    results: list[dict] = []
    for code in ctx.codes:
        bars = _has_bars(ctx, code, need)
        if bars is None:
            continue
        close = _as_float(bars[-1].get("close"))
        if close is None:
            continue
        flags = factors.breakout_flags(bars, lookback=lookback, vol_window=5)
        high_20 = flags.get("high_20")
        ratio = flags.get("vol_ratio_5")
        if high_20 is None or ratio is None:
            continue
        if not (close > high_20 and ratio > min_ratio):
            continue
        score = 50 + min(50, ratio * 10)
        reasons = [
            f"放量突破 {lookback} 日最高 {high_20:.2f}",
            f"量比 {ratio:.2f} > {min_ratio:.2f}",
        ]
        results.append(_result(code, score, reasons))
    return _best_by_code([((item["score"],), item) for item in results])


# ---------------------------------------------------------------- multi_axis

_MULTI_AXIS_SCHEMA = [
    {
        "name": "min_score",
        "label": "最低总分",
        "type": "int",
        "default": 0,
        "min": 0,
        "max": 100,
    },
    {
        "name": "bsp_days",
        "label": "买卖点回看天数",
        "type": "int",
        "default": 5,
        "min": 1,
        "max": 60,
    },
]

#: 五轴上限（合计 100）。
_MULTI_AXIS_MAX = {
    "structure": 40.0,
    "money_flow": 20.0,
    "sectors": 20.0,
    "factors": 10.0,
    "sentiment": 10.0,
}

#: 买卖点类型对结构轴的固定加分（与 grade_score 折算的 28 分合计 40）。
_BSP_STRUCTURE_BONUS = {
    "1": 12.0,
    "2": 11.0,
    "2s": 10.0,
    "3a": 9.0,
    "3b": 9.0,
    "1p": 7.0,
}

#: 买点有利的情绪周期（与 bsp_context 的买点档保持一致）。
_BUY_FRIENDLY_CYCLES = frozenset(
    {"冰点", "修复", "发酵", "ice", "recovery", "expansion"}
)


def _axis_has_data(data) -> bool:
    """轴数据是否至少有一个非 None 值（全 None 视为未取到）。"""
    if not isinstance(data, dict):
        return False
    return any(value is not None for value in data.values())


def _score_structure_axis(event: dict) -> tuple[float, str]:
    """结构轴 0~40：评级折算 28 分 + 买卖点类型固定加分 12 分。"""
    grade = _as_float(event.get("grade_score"))
    bsp_type = str(event.get("type") or "")
    bonus = _BSP_STRUCTURE_BONUS.get(bsp_type, 5.0)
    base = 0.0 if grade is None else _clamp(grade) / 100.0 * 28.0
    label = _bsp_label(bsp_type, "buy")
    if grade is None:
        reason = f"结构：{label}（未评分）"
    else:
        reason = f"结构：{label}（评级 {grade:.0f}）"
    return round(base + bonus, 2), reason


def _score_money_axis(flow) -> tuple[float, str] | None:
    """资金轴 0~20（买点口径）；无数据返回 None。"""
    if not _axis_has_data(flow):
        return None
    score = 0.0
    notes: list[str] = []
    main_net = _as_float(flow.get("main_net"))
    ratio = _as_float(flow.get("main_net_ratio"))
    days = _as_int(flow.get("consecutive_days"), 0)
    retail = _as_float(flow.get("retail_net"))

    if main_net is not None and main_net > 0:
        score += 6
        notes.append("主力净流入")
    if ratio is not None:
        if ratio >= 0.05:
            score += 6
            notes.append("净流入占比≥5%")
        elif ratio >= 0.02:
            score += 4
        elif ratio > 0:
            score += 2
    if days >= 3:
        score += 5
        notes.append("连续流入≥3天")
    elif days == 2:
        score += 3
    elif days == 1:
        score += 1
    if (
        main_net is not None
        and main_net > 0
        and retail is not None
        and retail < 0
    ):
        score += 3
        notes.append("主力散户背离")
    return min(score, _MULTI_AXIS_MAX["money_flow"]), "、".join(notes) or "资金未见流入"


def _score_sector_axis(sector) -> tuple[float, str] | None:
    """板块轴 0~20；无数据返回 None。"""
    if not _axis_has_data(sector):
        return None
    score = 0.0
    notes: list[str] = []
    if sector.get("is_mainline") is True:
        score += 10
        notes.append("主线板块")
    if sector.get("trend_aligned") is True:
        score += 6
        notes.append("板块同向")
    rank_pct = _as_float(sector.get("rank_pct"))
    if rank_pct is not None:
        if rank_pct <= 0.10:
            score += 4
            notes.append("板块强度前10%")
        elif rank_pct <= 0.30:
            score += 2
            notes.append("板块强度前30%")
    return min(score, _MULTI_AXIS_MAX["sectors"]), "、".join(notes) or "板块非主线"


def _score_factor_axis(factor_values) -> tuple[float, str] | None:
    """因子轴 0~10：股池内分位均值 × 10；无有效分位返回 None。"""
    if not isinstance(factor_values, dict) or not factor_values:
        return None
    pcts: list[float] = []
    for item in factor_values.values():
        if not isinstance(item, dict):
            continue
        pct = _as_float(item.get("pct"))
        if pct is not None:
            pcts.append(pct)
    if not pcts:
        return None
    average = sum(pcts) / len(pcts)
    average = max(0.0, min(1.0, average))
    return round(average * _MULTI_AXIS_MAX["factors"], 2), f"因子分位均值 {average:.0%}"


def _score_sentiment_axis(sentiment) -> tuple[float, str] | None:
    """情绪轴 0~10；无数据返回 None。"""
    if not _axis_has_data(sentiment):
        return None
    score = 0.0
    notes: list[str] = []
    cycle = str(sentiment.get("cycle") or "").strip().lower()
    if cycle:
        if cycle in _BUY_FRIENDLY_CYCLES:
            score += 6
            notes.append("情绪周期有利")
        else:
            notes.append("情绪周期不利")
    broken_ratio = _as_float(sentiment.get("broken_ratio"))
    if broken_ratio is not None:
        if broken_ratio <= 0.20:
            score += 4
            notes.append("炸板率≤20%")
        elif broken_ratio <= 0.35:
            score += 2
            notes.append("炸板率≤35%")
    return min(score, _MULTI_AXIS_MAX["sentiment"]), "、".join(notes) or "情绪中性"


def _eval_multi_axis(
    ctx: StrategyContext, params: dict | None = None
) -> list[dict]:
    """五轴打分（结构 40 + 资金 20 + 板块 20 + 因子 10 + 情绪 10）。

    **缺轴处理**：任一轴数据为 ``None`` → 该轴计 0，并在 ``reasons`` 里写明
    「缺 X 轴数据」；**总分不做归一**。理由：选股结果是排序用途，归一会让
    「五轴齐全的票」与「只有两三轴的票」不可比——缺数据就是缺证据，不能
    用归一后的高分掩盖。这是有意的显式取舍（Q5 §1）。
    """
    resolved = _params(_MULTI_AXIS_SCHEMA, params)
    min_score = _as_float(resolved.get("min_score"), 0.0) or 0.0

    money_map = ctx.money_flow if isinstance(ctx.money_flow, dict) else {}
    sector_map = ctx.sectors if isinstance(ctx.sectors, dict) else {}
    factor_map = ctx.factors if isinstance(ctx.factors, dict) else {}

    ranked: list[tuple[tuple, dict]] = []
    for event in ctx.signals.get("bsp") or []:
        code = str(event.get("code") or "")
        if not code or event.get("status") != "active":
            continue
        # 选股只取买点；卖点是持仓管理信号，不属于选股候选。
        if _bsp_direction(event) != "buy":
            continue

        structure_score, structure_reason = _score_structure_axis(event)
        axes = {
            "structure": structure_score,
            "money_flow": 0.0,
            "sectors": 0.0,
            "factors": 0.0,
            "sentiment": 0.0,
        }
        missing: list[str] = []

        money = _score_money_axis(money_map.get(code))
        if money is None:
            missing.append("资金")
        else:
            axes["money_flow"] = money[0]
        sector = _score_sector_axis(sector_map.get(code))
        if sector is None:
            missing.append("板块")
        else:
            axes["sectors"] = sector[0]
        factor_axis = _score_factor_axis(factor_map.get(code))
        if factor_axis is None:
            missing.append("因子")
        else:
            axes["factors"] = factor_axis[0]
        sentiment_axis = _score_sentiment_axis(ctx.sentiment)
        if sentiment_axis is None:
            missing.append("情绪")
        else:
            axes["sentiment"] = sentiment_axis[0]

        total = round(sum(axes.values()), 2)
        if total < min_score:
            continue

        summary = (
            f"资金 {axes['money_flow']:.0f}/20、板块 {axes['sectors']:.0f}/20、"
            f"因子 {axes['factors']:.0f}/10、情绪 {axes['sentiment']:.0f}/10"
        )
        reasons = [
            structure_reason,
            summary,
            f"缺 {'/'.join(missing)} 轴数据" if missing else "五轴数据齐备",
        ]

        event_id = _as_int(event.get("id", event.get("signal_event_id")), 0)
        payload = (
            event.get("payload") if isinstance(event.get("payload"), dict) else {}
        )
        result = _result(code, total, reasons, event_id or None)
        result.update(
            {
                "stop": _as_float(payload.get("stop")),
                "target": _as_float(payload.get("target")),
                "direction": "buy",
                "time_key": str(event.get("time_key") or ""),
                "axes": axes,
            }
        )
        rank = (total, str(event.get("time_key") or ""), event_id)
        ranked.append((rank, result))
    return _best_by_code(ranked)


# ---------------------------------------------------------------- 注册表

STRATEGIES: dict[str, StrategySpec] = {
    "bsp_fresh": StrategySpec(
        key="bsp_fresh",
        name="新鲜买卖点",
        description="近期出现且仍有效的缠论买卖点，按评级分排序。",
        params_schema=_BSP_FRESH_SCHEMA + _HARD_FILTER_SCHEMA,
        evaluate=_eval_bsp_fresh,
        requires=["signals:bsp"],
    ),
    "pattern_pending": StrategySpec(
        key="pattern_pending",
        name="待确认形态",
        description="已确认形态上仍处于待验证预测状态的标的。",
        params_schema=_PATTERN_SCHEMA + _HARD_FILTER_SCHEMA,
        evaluate=_eval_pattern_pending,
        requires=["signals:pattern"],
    ),
    "strategy_active": StrategySpec(
        key="strategy_active",
        name="策略在途信号",
        description="现有策略任务中仍处于在途状态的信号。",
        params_schema=_STRATEGY_SCHEMA + _HARD_FILTER_SCHEMA,
        evaluate=_eval_strategy_active,
        requires=["signals:strategy"],
    ),
    "ma_trend": StrategySpec(
        key="ma_trend",
        name="均线多头趋势",
        description="短期均线在长期均线之上且收盘价站上慢线，按慢线上行斜率加分。",
        params_schema=_MA_TREND_SCHEMA + _HARD_FILTER_SCHEMA,
        evaluate=_eval_ma_trend,
    ),
    "volume_breakout": StrategySpec(
        key="volume_breakout",
        name="放量突破",
        description="收盘突破前 N 日最高且成交量显著高于 5 日均量。",
        params_schema=_VOLUME_BREAKOUT_SCHEMA + _HARD_FILTER_SCHEMA,
        evaluate=_eval_volume_breakout,
    ),
    "multi_axis": StrategySpec(
        key="multi_axis",
        name="多轴共振",
        description=(
            "缠论买点结构（40）+ 主力资金（20）+ 板块主线（20）+ "
            "因子分位（10）+ 市场情绪（10）；缺轴显式说明、不做归一。"
        ),
        params_schema=_MULTI_AXIS_SCHEMA + _HARD_FILTER_SCHEMA,
        evaluate=_eval_multi_axis,
        requires=[
            "signals:bsp",
            "money_flow",
            "sectors",
            "sentiment",
            "factors",
        ],
    ),
}


# ---------------------------------------------------------------- 硬过滤


def apply_hard_filters(
    candidates: list[dict],
    *,
    bars: dict[str, list[dict]],
    stocks: dict[str, dict] | None = None,
    st_codes: set[str] | None = None,
    min_price: float | None = None,
    max_price: float | None = None,
    min_mv: float | None = None,
    min_amount: float | None = None,
) -> list[dict]:
    """策略之外的硬过滤（ST/价格/总市值/成交额），保持输入顺序。

    - ``st_codes`` 由调用方用 ``stock_store.exclude_st_codes`` 的差集构造；
    - 价格优先取 ``stocks[code]["price"]``（行情快照），缺失时回退最新收盘；
    - 四个数值门槛（``min_price``/``max_price``/``min_mv``/``min_amount``）
      的 ``None`` 或 ``<=0`` 都表示「未设置」：0 不是有意义的上下界，
      前端空输入/历史参数里的 0 不得把整批结果过滤空；
    - ``min_mv`` 单位亿元：元数据缺失时保留（与 SQL ``NULL < x`` 的语义一致）；
    - ``min_amount`` 单位万元：比较 ``kline.turnover``（元），缺失时剔除
      （流动性门槛失败关闭；门槛未设置时不要求 turnover）。
    """
    stocks = stocks or {}
    st_codes = {str(code) for code in (st_codes or set())}
    kept: list[dict] = []
    min_price = _positive_bound(min_price)
    max_price = _positive_bound(max_price)
    min_mv = _positive_bound(min_mv)
    min_amount = _positive_bound(min_amount)

    for candidate in candidates or []:
        code = str(candidate.get("code") or "")
        if not code or code in st_codes:
            continue
        bar = (bars.get(code) or [{}])[-1]
        meta = stocks.get(code) or {}

        price = _as_float(meta.get("price"))
        if price is None:
            price = _as_float(bar.get("close"))
        if min_price is not None and (price is None or price < min_price):
            continue
        if max_price is not None and (price is None or price > max_price):
            continue

        if min_mv is not None:
            total_mv = _as_float(meta.get("total_mv"))
            if total_mv is not None and total_mv < min_mv:
                continue

        if min_amount is not None:
            turnover = _as_float(bar.get("turnover"))
            if turnover is None or turnover / 10000.0 < min_amount:
                continue

        kept.append(candidate)
    return kept


__all__ = [
    "STRATEGIES",
    "StrategyContext",
    "StrategySpec",
    "apply_hard_filters",
]
