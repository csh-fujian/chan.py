"""市场情绪周期判定（Phase 3 Task 3.3）。

**状态判定，不是涨跌预测**：输出「升温 / 高潮 / 退潮 / 冰点 / 不明确 /
样本不足」六种状态之一，附证据强度（``score``）与可解释分轴（``axes_json``）。
情绪是**市场级**环境变量，不得当个股买卖信号（Q5 §3）。

判定方法（**不写死任何绝对阈值**）：

- 窗口 = 近 ``SENTIMENT_WINDOW_DAYS``（默认 60）个交易日，最小样本
  ``SENTIMENT_MIN_SAMPLES``（默认 20）；不足时 ``verdict="样本不足"``、
  ``score=None``，并在 ``axes_json`` 里照实记录已积累的样本数与当日指标。
- 每个指标算「当日值在窗口内的分位 p∈[0,1]」（``<=`` 计数口径，缺失指标
  跳过，不影响其他指标）。
- 规则只用分位与环比表达（阈值常数集中在模块顶部，可用环境变量覆盖）：
  - 高潮：连板高度分位 ≥ 0.9 且 封成比分位 ≥ 0.7；
  - 退潮：炸板率分位 ≥ 0.7 且 连板高度分位 ≤ 0.5；或 涨停分位 ≤ 0.3 且
    涨停家数环比为负；
  - 冰点：涨停分位 ≤ 0.2 且 连板高度分位 ≤ 0.3；
  - 升温：连板高度分位较昨日上升 且 炸板率分位 ≤ 0.5 且 涨停家数环比为正；
  - 都不满足 → 不明确。
- 多条同时命中时按「高潮 > 退潮 > 冰点 > 升温」取一条，但**全部命中项都写入
  ``axes_json.hits``**（不隐藏冲突）。

``evidence_json`` 存当时看到的原始输入快照：当日 ``market_daily`` 原始行 +
窗口起止日期 + 样本数 + 参与计算的指标清单/缺失清单，可事后还原。

读取失败（当天无行或序列为空）**既不写 ``prediction_event`` 也不写
``prediction_sync_state``**——沿用 ``signals/sync.py`` 的教训。
"""

from __future__ import annotations

import logging
import os
from datetime import date, timedelta

from ..bsp_grade import _GRADES
from ..signals import kl_reader
from . import prediction_store

log = logging.getLogger("predictions.sentiment")

KIND = "market_sentiment"
MARKET = "cn"
SCOPE = "market"

def _env_float(name: str, default: float) -> float:
    """分位常数允许环境变量覆盖；非法值回退默认（不因环境写错而崩）。"""
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    """整数门槛允许环境变量覆盖；非法值回退默认、下限 1（r2 复审）。

    裸 ``int(os.environ.get(...))`` 在环境变量写错（如 ``abc``）时会在 **import
    阶段**抛 ``ValueError``，整个 WebAPI 起不来；与 ``_env_float`` 的口径统一为
    「非法回退默认」。下限 1 是因为 ``window[-0:]`` 等价于取整段序列，0/负值会让
    窗口静默变成错误口径。
    """
    try:
        value = int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default
    return max(1, value)


#: 滚动窗口（交易日）与最小样本门槛；样本不足时判「样本不足」而非硬给结论。
SENTIMENT_WINDOW_DAYS = _env_int("SENTIMENT_WINDOW_DAYS", 60)
SENTIMENT_MIN_SAMPLES = _env_int("SENTIMENT_MIN_SAMPLES", 20)
#: 单个指标的**有效值**门槛：窗口行数够但某列只有 1~2 个非空值时，``<=`` 计数
#: 口径下分位恒为 1.0（review M2）。默认取 ``max(5, 窗口门槛 // 4)``。
SENTIMENT_MIN_INDICATOR_SAMPLES = _env_int(
    "SENTIMENT_MIN_INDICATOR_SAMPLES", max(5, SENTIMENT_MIN_SAMPLES // 4)
)


# 规则里的分位常数（不是绝对阈值）：只与「窗口内分位」比较。
CLIMAX_STREAK_PCT = _env_float("SENTIMENT_CLIMAX_STREAK_PCT", 0.9)
CLIMAX_SEAL_PCT = _env_float("SENTIMENT_CLIMAX_SEAL_PCT", 0.7)
EBB_BROKEN_PCT = _env_float("SENTIMENT_EBB_BROKEN_PCT", 0.7)
EBB_STREAK_PCT = _env_float("SENTIMENT_EBB_STREAK_PCT", 0.5)
EBB_LIMIT_PCT = _env_float("SENTIMENT_EBB_LIMIT_PCT", 0.3)
ICE_LIMIT_PCT = _env_float("SENTIMENT_ICE_LIMIT_PCT", 0.2)
ICE_STREAK_PCT = _env_float("SENTIMENT_ICE_STREAK_PCT", 0.3)
WARM_BROKEN_PCT = _env_float("SENTIMENT_WARM_BROKEN_PCT", 0.5)

VERDICT_CLIMAX = "高潮"
VERDICT_EBB = "退潮"
VERDICT_ICE = "冰点"
VERDICT_WARM = "升温"
VERDICT_UNCLEAR = "不明确"
VERDICT_INSUFFICIENT = "样本不足"

#: 参与判定的指标（列名, 中文标签）；顺序即 evidence_json 的记录顺序。
INDICATORS = (
    ("limit_up_count", "涨停家数"),
    ("limit_down_count", "跌停家数"),
    ("max_streak", "连板高度"),
    ("broken_rate", "炸板率"),
    ("seal_ratio_mean", "封成比均值"),
    ("turnover_total", "成交额"),
)

#: 定性档（与 ``bsp_grade._GRADES`` 同一套措辞，只取词不取建议文案）。
_QUAL_WORDS = tuple((lower, grade) for lower, grade, _advice in _GRADES)


# ---------------------------------------------------------------- 取数
def _window_start(trade_date: str) -> str:
    """窗口读取起点：交易日转日历日留一倍冗余（含周末/节假日）。"""
    try:
        current = date.fromisoformat(str(trade_date)[:10])
    except (TypeError, ValueError):
        return ""
    return (current - timedelta(days=SENTIMENT_WINDOW_DAYS * 2)).isoformat()


def _load_inputs(trade_date: str) -> tuple[dict, list[dict]] | None:
    """读当日行 + 窗口序列；任一为空（失败开放）返回 ``None``（不写库）。"""
    day = str(trade_date or "")[:10]
    if not day:
        return None
    today = kl_reader.market_daily(day)
    if not today:
        log.warning("情绪判定：market_daily 无当日数据，跳过（不写状态行）: %s", day)
        return None
    start = _window_start(day)
    series = kl_reader.market_daily_series(start, day) if start else []
    if not series:
        log.warning("情绪判定：market_daily 序列为空，跳过（不写状态行）: %s", day)
        return None
    return today, series


# ---------------------------------------------------------------- 纯函数
def _num(value) -> float | None:
    """数值化；缺失/非法/NaN 一律 None（缺失不能当 0 参与分位）。"""
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:  # NaN
        return None
    return number


def _percentile(values: list[float], current: float | None) -> float | None:
    """``current`` 在 ``values`` 中的分位（``<=`` 计数）；无样本/无当前值 → None。"""
    if current is None or not values:
        return None
    return sum(1 for value in values if value <= current) / len(values)


def _quality(score: int | None) -> str | None:
    """证据强度 → 档位词；``None`` 不编档。"""
    if score is None:
        return None
    for lower, word in _QUAL_WORDS:
        if score >= lower:
            return word
    return _QUAL_WORDS[-1][1]


def _mean_score(terms: list[float | None]) -> int | None:
    """命中规则的各指标「吻合度」均值 × 100；没有可用项 → None。"""
    usable = [term for term in terms if term is not None]
    if not usable:
        return None
    return int(round(sum(usable) / len(usable) * 100))


def _ge(value: float | None, bound: float) -> bool:
    return value is not None and value >= bound


def _le(value: float | None, bound: float) -> bool:
    return value is not None and value <= bound


def _inv(value: float | None) -> float | None:
    """期望方向为「低」时的吻合度（分位越低越吻合）。"""
    return None if value is None else 1.0 - value


def _delta_percentile(
    history: list[dict], column: str, delta: float | None
) -> float | None:
    """今日环比在「历史逐日环比」中的分位（score 的幅度项）。

    用真实幅度的分位替代常数 1.0（review m2）：环比跌得越深，分位越低；
    历史环比样本不足（``SENTIMENT_MIN_INDICATOR_SAMPLES``）→ ``None``，
    该指标不参与 score，也不影响规则是否命中。

    🔴 ``history`` 必须**不含今日行**（调用方传 ``window[:-1]``）：今日环比自身
    不能进样本。含自身会把分位系统性抬高 ``(n-k)/(n(n+1))``（k = 历史环比里
    ``<=`` 今日环比的个数，n = 历史环比个数）——今日环比处于窗口底部时偏置最大
    （约 ``1/(n+1)``），会让退潮的 ``_inv`` 幅度项偏弱（r2 复审）。
    """
    if delta is None:
        return None
    values = [_num(row.get(column)) for row in history]
    deltas = [
        current - previous
        for previous, current in zip(values, values[1:])
        if previous is not None and current is not None
    ]
    if len(deltas) < SENTIMENT_MIN_INDICATOR_SAMPLES:
        return None
    return sum(1 for value in deltas if value <= delta) / len(deltas)


def compute_sentiment(
    trade_date: str, today_row: dict, series: list[dict]
) -> dict | None:
    """纯函数：当日行 + 窗口序列 → 一行 ``PredictionRow``。

    当日行为空返回 ``None``；样本不足时仍返回一行（``verdict="样本不足"``、
    ``score=None``），让台账照实记录「已积累多少样本」。
    """
    day = str(trade_date or "")[:10]
    if not day or not today_row:
        return None

    # 窗口：序列里 <= 当日 的行 + 当日行（去重），按日期升序取最后 N 个交易日。
    by_date: dict[str, dict] = {}
    for row in series or []:
        key = str(row.get("trade_date") or "")[:10]
        if key and key <= day:
            by_date[key] = row
    by_date[day] = today_row
    window = [by_date[key] for key in sorted(by_date)][-SENTIMENT_WINDOW_DAYS:]
    samples = len(window)

    current: dict[str, float | None] = {
        column: _num(today_row.get(column)) for column, _label in INDICATORS
    }
    indicator_samples: dict[str, int] = {}
    indicator_values: dict[str, list[float]] = {}
    percentiles: dict[str, float | None] = {}
    for column, _label in INDICATORS:
        values = [
            value
            for value in (_num(row.get(column)) for row in window)
            if value is not None
        ]
        indicator_samples[column] = len(values)
        indicator_values[column] = values
        percentiles[column] = (
            _percentile(values, current[column])
            # 窗口行数够 + **该指标有效值够**（review M2）：只有 1 个非空值时
            # 分位恒 1.0，是噪声不是信号，显式 None。
            if samples >= SENTIMENT_MIN_SAMPLES
            and len(values) >= SENTIMENT_MIN_INDICATOR_SAMPLES
            else None
        )

    # 环比：上一交易日的涨停家数（窗口倒数第二行）。
    prev = window[-2] if len(window) >= 2 else None
    prev_limit_up = _num(prev.get("limit_up_count")) if prev else None
    delta_limit_up = (
        current["limit_up_count"] - prev_limit_up
        if current["limit_up_count"] is not None and prev_limit_up is not None
        else None
    )
    # 连板高度分位「今日 > 昨日」：**同一窗口**里比较今日值与昨日值的分位
    # （review M1）。此前昨日分位用 N-1 行、今日用 N 行，分母不一致，导致
    # 持平也被判上升：``(c+1)/N > c/(N-1)`` 除 c 为窗口最大值外恒成立。
    prev_streak = _num(prev.get("max_streak")) if prev else None
    streak_values = indicator_values["max_streak"]
    streak_pct_prev = (
        _percentile(streak_values, prev_streak)
        if samples >= SENTIMENT_MIN_SAMPLES
        and len(streak_values) >= SENTIMENT_MIN_INDICATOR_SAMPLES
        else None
    )
    # 历史环比样本**不含今日行**（r2 复审）：今日环比自身不进样本，避免分位被
    # 系统性抬高；样本不足时返回 None，不影响规则命中。
    limit_up_delta_pct = _delta_percentile(
        window[:-1], "limit_up_count", delta_limit_up
    )

    p_limit_up = percentiles["limit_up_count"]
    p_streak = percentiles["max_streak"]
    p_broken = percentiles["broken_rate"]
    p_seal = percentiles["seal_ratio_mean"]

    axes: dict = {
        "scope": SCOPE,
        "indicators": current,
        "percentiles": percentiles,
        "indicator_samples": indicator_samples,
        "deltas": {
            "limit_up_count": delta_limit_up,
            "limit_up_count_pct": limit_up_delta_pct,
            "prev_trade_date": str(prev.get("trade_date") or "")[:10] if prev else "",
            "streak_pct_prev": streak_pct_prev,
        },
        "samples": samples,
        "window_days": SENTIMENT_WINDOW_DAYS,
    }
    evidence = {
        "scope": SCOPE,
        "trade_date": day,
        "raw": today_row,
        "window": {
            "start": str(window[0].get("trade_date") or "")[:10] if window else "",
            "end": day,
            "samples": samples,
            "max_days": SENTIMENT_WINDOW_DAYS,
            "min_samples": SENTIMENT_MIN_SAMPLES,
            "min_indicator_samples": SENTIMENT_MIN_INDICATOR_SAMPLES,
        },
        # 窗口内各日的参与列一并存下：market_daily 日后被回补/修正时，
        # 仍能离线复现当时算出的分位（review m9）。
        "window_rows": [
            {
                "trade_date": str(row.get("trade_date") or "")[:10],
                **{column: _num(row.get(column)) for column, _l in INDICATORS},
            }
            for row in window
        ],
        "indicators_used": [column for column, _l in INDICATORS],
        "indicators_missing": [
            column for column, _l in INDICATORS if current[column] is None
        ],
    }

    if samples < SENTIMENT_MIN_SAMPLES:
        axes["hits"] = []
        axes["rule"] = None
        return _row(day, VERDICT_INSUFFICIENT, None, axes, evidence)

    # 命中判定：先收集全部命中（不隐藏冲突），再按优先级取一条。
    # 同一 verdict 的两条子规则用独立 ``if``（review m1）：计划要求 hits
    # 列出全部命中项，``elif`` 会在两者同时成立时只留第一条。
    hits: list[dict] = []
    if _ge(p_streak, CLIMAX_STREAK_PCT) and _ge(p_seal, CLIMAX_SEAL_PCT):
        hits.append(
            {
                "verdict": VERDICT_CLIMAX,
                "rule": "climax",
                "score": _mean_score([p_streak, p_seal]),
            }
        )
    if _ge(p_broken, EBB_BROKEN_PCT) and _le(p_streak, EBB_STREAK_PCT):
        hits.append(
            {
                "verdict": VERDICT_EBB,
                "rule": "ebb_broken_streak",
                "score": _mean_score([p_broken, _inv(p_streak)]),
            }
        )
    if _le(p_limit_up, EBB_LIMIT_PCT) and delta_limit_up is not None and delta_limit_up < 0:
        hits.append(
            {
                "verdict": VERDICT_EBB,
                "rule": "ebb_limit_up_drop",
                "score": _mean_score([_inv(p_limit_up), _inv(limit_up_delta_pct)]),
            }
        )
    if _le(p_limit_up, ICE_LIMIT_PCT) and _le(p_streak, ICE_STREAK_PCT):
        hits.append(
            {
                "verdict": VERDICT_ICE,
                "rule": "ice_point",
                "score": _mean_score([_inv(p_limit_up), _inv(p_streak)]),
            }
        )
    if (
        p_streak is not None
        and streak_pct_prev is not None
        and p_streak > streak_pct_prev
        and _le(p_broken, WARM_BROKEN_PCT)
        and delta_limit_up is not None
        and delta_limit_up > 0
    ):
        hits.append(
            {
                "verdict": VERDICT_WARM,
                "rule": "warming",
                "score": _mean_score([_inv(p_broken), limit_up_delta_pct]),
            }
        )

    axes["hits"] = hits
    if not hits:
        axes["rule"] = None
        return _row(day, VERDICT_UNCLEAR, None, axes, evidence)

    chosen = hits[0]
    axes["rule"] = chosen["rule"]
    return _row(day, chosen["verdict"], chosen.get("score"), axes, evidence)


def _row(
    trade_date: str,
    verdict: str,
    score: int | None,
    axes: dict,
    evidence: dict,
) -> dict:
    """组装 ``prediction_event`` 行（dedup_key 与 ``kinds`` 注释同构）。

    ``axes_json`` 除嵌套明细外，还**平铺** ``cycle`` / ``broken_rate`` /
    ``limit_up_count`` / ``max_streak`` / ``seal_ratio_mean``：选股侧
    （Phase 5.1 ``screening.runner._prefetch_sentiment``）按扁平键消费，
    缺值时不写键（下游按「缺轴」显式处理，不用 0 冒充）。
    """
    axes["cycle"] = verdict
    indicators = axes.get("indicators") or {}
    for key in ("broken_rate", "limit_up_count", "max_streak", "seal_ratio_mean"):
        value = indicators.get(key)
        if value is not None:
            axes.setdefault(key, value)
    return {
        "kind": KIND,
        "market": MARKET,
        "target_type": "market",
        "target_key": MARKET,
        "trade_date": trade_date,
        "verdict": verdict,
        "score": score,
        "qual": _quality(score),
        "axes_json": axes,
        "evidence_json": evidence,
        "dedup_key": f"{KIND}:market:{MARKET}:{trade_date}",
    }


# ---------------------------------------------------------------- 读 → 判定 → 落账
def latest_event() -> dict | None:
    """最近一条市场情绪判定（台账按 ``trade_date DESC, id DESC`` 取第一条）。

    PG 不可用或无记录返回 ``None``——上下文段/工具按「暂无情绪数据」处理，
    不猜状态。
    """
    try:
        result = prediction_store.list_events(kind=KIND, page_size=1)
    except Exception as e:  # 读台账失败不能影响问答主流程（失败开放）
        log.warning("读取最新情绪判定失败: %s", e)
        return None
    items = result.get("items") or []
    return items[0] if items else None


def judge_and_persist(trade_date: str) -> dict:
    """读 Phase 2 底座表 → 判定 → 写台账。

    读取失败返回 ``{"persisted": False, "reason": ...}`` 且**不写任何行**
    （含 ``prediction_sync_state``）；写库失败同样失败开放，不抛异常。
    """
    loaded = _load_inputs(trade_date)
    if loaded is None:
        return {
            "persisted": False,
            "verdict": None,
            "reason": "上游 market_daily 无数据",
        }
    today, series = loaded
    row = compute_sentiment(str(trade_date)[:10], today, series)
    if row is None:
        return {
            "persisted": False,
            "verdict": None,
            "reason": "无法判定",
        }
    result = prediction_store.upsert_kind([row], KIND)
    return {
        "persisted": bool(result.get("persisted")),
        "verdict": row["verdict"],
        "score": row["score"],
        "added": len(result.get("added") or []),
        "updated": int(result.get("updated") or 0),
        "backfilled": bool(result.get("backfilled")),
    }
