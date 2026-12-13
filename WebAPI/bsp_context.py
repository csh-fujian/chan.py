# -*- coding: utf-8 -*-
"""买卖点独立上下文轴（Phase 5 Task 5.5）。

给每个买卖点额外算一个 **0~30 的上下文分**，与既有 ``grade_score``
（0~100 的判据证据分）**完全独立**：

    资金轴 0~15   主力资金方向 / 强度 / 连续性 / 主力散户背离
    板块轴 0~10   所属板块是否主线 / 板块缠论是否同向 / 板块强度分位
    情绪轴 0~ 5   情绪周期位置 + 炸板率（情绪健康度）

## 为什么独立

``grade_score`` 衡量的是「**这个买卖点自身的判据链走了多远**」；
资金/板块/情绪是**外部环境**，不是买卖点成立与否的成分。把外部轴混进
``grade_score`` 会改变存量分数的含义、触发全量重算，也违反 Phase 5 的
裁定。因此新轴单独落 ``bsp_index.context_score`` / ``context_json``：

- ``grade_score`` / 三道边界 / ``grade_qual`` / 文案 **逐字不变**；
- ``config_fingerprint.LADDER_SCHEMA_VERSION`` **不 bump**；
- 存量行 ``context_score IS NULL`` = 未评估（与 ``grade_score`` 的
  NULL 语义一致），由读取侧显示「未评估」。

## 缺失语义

**缺失是 ``None``，不是 0。** 任一轴取数失败（``None`` / 非映射 / 所有值
均为 ``None``）时，该轴 0 分并在 ``context_json['missing']`` 记录轴名；三轴
全缺失时 ``context_score`` 返回 ``None``（不写 0），与「数据没取到」保持可
区分。轴内部分字段缺失时，该子项不加分并记在 ``axes[轴]['missing']``。

## 输入契约（由 Task 2.8 统一 reader 填充）

本模块是**纯函数**，不打开任何连接；三轴数据由调用方取好传入。
在线链路的取数接线在 ``incremental_engine._context_inputs``（资金/板块/情绪
全部来自已落库数据）；``context_score`` 未通过 Task 5.6 守门前只积累、
不展示，``BSP_CONTEXT_WRITE=0`` 可停写。

``money_flow``::

    {
        "main_net": float,          # 主力净流入额（元），**有符号**：正=流入、负=流出
        "main_net_ratio": float,    # 主力净流入 / 成交额，**有符号小数**（幅值约 0~1）
        "consecutive_days": int,    # 主力连续净流入天数；净流出为负
        "retail_net": float,        # 散户净流入额（元）
    }

``sector``::

    {
        "is_mainline": bool,        # 所属板块是否当前主线
        "trend_aligned": bool,      # 板块缠论方向与本买卖点方向一致
        "rank_pct": float,          # 板块强度分位（0=最强，1=最弱）
    }

``sentiment``::

    {
        "cycle": str,               # 冰点 / 修复 / 发酵 / 高潮 / 退潮 / 分化
        "broken_ratio": float,      # 炸板率（0~1）
    }

每个键都允许为 ``None``（该子项不计分并记 missing）。
"""

from typing import Any, Dict, List, Mapping, Optional, Tuple

MONEY_AXIS_MAX = 15
SECTOR_AXIS_MAX = 10
SENTIMENT_AXIS_MAX = 5
CONTEXT_MAX = MONEY_AXIS_MAX + SECTOR_AXIS_MAX + SENTIMENT_AXIS_MAX

# 情绪周期 → 对买点有利 / 对卖点有利。
# 「发酵」「修复」是主升/回暖阶段，买点环境最好；「高潮」「退潮」是卖点
# 的兑现窗口。其余（分化）不加分，未知值同样不加分。
_BUY_FAVORABLE_CYCLES = frozenset(
    {"冰点", "修复", "发酵", "ice", "recovery", "expansion"}
)
_SELL_FAVORABLE_CYCLES = frozenset({"高潮", "退潮", "climax", "decline"})

_AXIS_NAMES = ("money_flow", "sector", "sentiment")

_MONEY_FIELDS = ("main_net", "main_net_ratio", "consecutive_days", "retail_net")
_SECTOR_FIELDS = ("is_mainline", "trend_aligned", "rank_pct")
_SENTIMENT_FIELDS = ("cycle", "broken_ratio")


def _is_missing(data: Any) -> bool:
    """轴数据是否算「没取到」：None / 非映射 / 所有值都是 None。"""
    if data is None or not isinstance(data, Mapping):
        return True
    return all(v is None for v in data.values())


def _missing_fields(data: Mapping, expected: Tuple[str, ...] = ()) -> List[str]:
    """轴内缺失字段名（值为 None 或键不存在；排序输出保证 JSON 稳定）。

    只统计契约声明的 ``expected`` 键；数据里额外的非契约键不进入 ``missing``
    （避免 ``context_json`` 被无关键污染）。
    """
    keys = set(expected) if expected else set(data)
    return sorted(str(k) for k in keys if data.get(k) is None)


def _as_float(value: Any) -> Optional[float]:
    """宽容地把数值转 float；不可转换（含 None）返回 None。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_int(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def score_money_axis(
    money_flow: Mapping, is_buy: bool
) -> Tuple[int, List[str], List[str]]:
    """资金轴 0~15（只加分，不扣分）。

    分档（买点；卖点取镜像——主力净流出为顺向）：
      方向顺向                          +5
      净流入占成交额 >=5% / >=2% / >0    +4 / +2 / +1
      连续顺向 >=3 天 / 2 天 / 1 天     +3 / +2 / +1
      主力散户背离（主力顺向、散户逆向）+3
    上限 15。返回 ``(score, signals, missing_fields)``。
    """
    score = 0
    signals: List[str] = []

    main_net = _as_float(money_flow.get("main_net"))
    ratio = _as_float(money_flow.get("main_net_ratio"))
    days = _as_int(money_flow.get("consecutive_days"))
    retail_net = _as_float(money_flow.get("retail_net"))
    sign = 1.0 if is_buy else -1.0  # 顺向乘子：买点看流入，卖点看流出

    aligned_main = main_net * sign if main_net is not None else None
    if aligned_main is not None and aligned_main > 0:
        score += 5
        signals.append("主力资金方向顺向")

    if ratio is not None:
        aligned_ratio = ratio * sign
        if aligned_ratio >= 0.05:
            score += 4
            signals.append("主力净流入占成交额 >=5%")
        elif aligned_ratio >= 0.02:
            score += 2
            signals.append("主力净流入占成交额 >=2%")
        elif aligned_ratio > 0:
            score += 1
            signals.append("主力净流入占成交额 >0")

    if days is not None:
        aligned_days = days * (1 if is_buy else -1)
        if aligned_days >= 3:
            score += 3
            signals.append("连续顺向 >=3 天")
        elif aligned_days == 2:
            score += 2
            signals.append("连续顺向 2 天")
        elif aligned_days == 1:
            score += 1
            signals.append("连续顺向 1 天")

    if main_net is not None and retail_net is not None:
        aligned_retail = retail_net * sign
        if aligned_main is not None and aligned_main > 0 and aligned_retail < 0:
            score += 3
            signals.append("主力与散户资金背离")

    return min(score, MONEY_AXIS_MAX), signals, _missing_fields(
        money_flow, _MONEY_FIELDS)


def score_sector_axis(
    sector: Mapping, is_buy: bool
) -> Tuple[int, List[str], List[str]]:
    """板块轴 0~10（只加分）。

      所属板块是主线                       +5
      板块缠论方向与本方向同向             +3
      板块强度分位前 10% / 前 30%          +2 / +1
    上限 10。``is_buy`` 仅用于保持签名一致（板块同向已是方向化的布尔值）。
    """
    score = 0
    signals: List[str] = []

    is_mainline = sector.get("is_mainline")
    if is_mainline is True:
        score += 5
        signals.append("所属板块为当前主线")

    trend_aligned = sector.get("trend_aligned")
    if trend_aligned is True:
        score += 3
        signals.append("板块缠论方向同向")

    rank_pct = _as_float(sector.get("rank_pct"))
    if rank_pct is not None:
        if rank_pct <= 0.10:
            score += 2
            signals.append("板块强度前 10%")
        elif rank_pct <= 0.30:
            score += 1
            signals.append("板块强度前 30%")

    return min(score, SECTOR_AXIS_MAX), signals, _missing_fields(
        sector, _SECTOR_FIELDS)


def score_sentiment_axis(
    sentiment: Mapping, is_buy: bool
) -> Tuple[int, List[str], List[str]]:
    """情绪轴 0~5（只加分）。

      情绪周期对方向有利                   +3
      炸板率 <=20% / <=35%                 +2 / +1
    上限 5。
    """
    score = 0
    signals: List[str] = []

    raw_cycle = sentiment.get("cycle")
    cycle = str(raw_cycle).strip().lower() if raw_cycle is not None else None
    favorable = _BUY_FAVORABLE_CYCLES if is_buy else _SELL_FAVORABLE_CYCLES
    if cycle is not None:
        if cycle in favorable:
            score += 3
            signals.append("情绪周期有利")
        elif cycle not in {"分化", "divergence"}:
            signals.append("情绪周期不属于有利档位")

    broken_ratio = _as_float(sentiment.get("broken_ratio"))
    if broken_ratio is not None:
        if broken_ratio <= 0.20:
            score += 2
            signals.append("炸板率 <=20%")
        elif broken_ratio <= 0.35:
            score += 1
            signals.append("炸板率 <=35%")

    return min(score, SENTIMENT_AXIS_MAX), signals, _missing_fields(
        sentiment, _SENTIMENT_FIELDS)


_SCORERS = {
    "money_flow": (score_money_axis, MONEY_AXIS_MAX),
    "sector": (score_sector_axis, SECTOR_AXIS_MAX),
    "sentiment": (score_sentiment_axis, SENTIMENT_AXIS_MAX),
}

_AXIS_FIELDS = {
    "money_flow": _MONEY_FIELDS,
    "sector": _SECTOR_FIELDS,
    "sentiment": _SENTIMENT_FIELDS,
}


def compute_context_score(
    code: Optional[str],
    bsp_date: Any,
    is_buy: bool,
    *,
    money_flow: Optional[Mapping] = None,
    sector: Optional[Mapping] = None,
    sentiment: Optional[Mapping] = None,
) -> Tuple[Optional[int], Dict[str, Any]]:
    """计算买卖点上下文分（0~30）与可落库的 ``context_json``。

    三轴数据均由调用方取好传入，本函数不触网、不开连接、不读库。
    任一轴缺失 → 该轴 0 分并记 ``missing``；三轴全缺失 → 返回
    ``(None, ctx)``（``ctx['score'] is None``），**不写 0**。

    返回 ``(context_score, context_json)``；``context_json`` 结构稳定，
    可直接 ``json.dumps`` 落 JSONB。
    """
    inputs = {"money_flow": money_flow, "sector": sector, "sentiment": sentiment}
    axes: Dict[str, Dict[str, Any]] = {}
    missing: List[str] = []

    for name in _AXIS_NAMES:
        scorer, axis_max = _SCORERS[name]
        data = inputs[name]
        if _is_missing(data):
            missing.append(name)
            axes[name] = {
                "score": 0,
                "max": axis_max,
                "signals": [],
                "missing": _missing_fields(data, _AXIS_FIELDS[name])
                if isinstance(data, Mapping) else list(_AXIS_FIELDS[name]),
            }
            continue
        axis_score, signals, missing_fields = scorer(data, bool(is_buy))
        axes[name] = {
            "score": int(axis_score),
            "max": axis_max,
            "signals": signals,
            "missing": missing_fields,
        }

    # 任一轴缺失 → 顶层分数为 None（计划 Task 5.5 验收：缺轴显式说明，
    # 不能当 0 冒充中性）。只取到部分轴时给「已有轴之和」会让 5.6 的高/低分
    # 组混入「数据不全」的低分样本（第二轮 review 5.5 M1）。
    total = None if missing else sum(axes[name]["score"] for name in _AXIS_NAMES)
    ctx: Dict[str, Any] = {
        "code": None if code is None else str(code),
        "bsp_date": str(bsp_date),
        "is_buy": bool(is_buy),
        "score": total,
        "max": CONTEXT_MAX,
        "axes": axes,
        "missing": missing,
    }
    return total, ctx
