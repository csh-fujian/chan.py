"""市场风格判定（Phase 6 Task 6.1）。

**状态判定，不是涨跌预测**：输出「炒作情绪 / 题材 / 避险 / 业绩 / 混合 /
不明确」之一，并把四维得分（0~1）与判定门槛一并落进 ``axes_json``。

四维得分与可行性（Q5 §8）：

============  ==========================================  ==========================
维度          判据                                        缺失/推断
============  ==========================================  ==========================
情绪          Phase 3.3 情绪判定的指标强度（分位均值）      ``None``
题材          **概念板块层面**：涨停聚集度 + 板块资金      恒 ``inferred=True``
避险          防御性板块涨幅分位 + 跌停占比                恒 ``inferred=True``
业绩          业绩预告/快报的强度                          数据未落库 → ``None``
============  ==========================================  ==========================

🔴 关键约束：

- 「题材」**只能到概念板块层面**（官网无涨停原因/题材归因接口），「避险」
  没有直接数据源，只能用防御性板块涨跌幅与跌停家数间接推断——两者在
  ``axes_json.inferred_dims`` 里恒为 ``True``，不得当确证。
- 主导风格需同时满足**得分 ≥ 阈值**与**与次高分差 ≥ 差距门槛**，否则判
  「混合」；四维全缺失或全部低于阈值判「不明确」；**只有一个维度可用时也判
  「不明确」**（无法验证差距，不能把单一推断维度当确证）。阈值与差距是模块常量，
  可用 ``STYLE_DOMINANT_THRESHOLD`` / ``STYLE_DOMINANT_GAP`` 覆盖，**不写死
  任何绝对量纲**（不使用「涨停 > 80 家」这类判据）。
- 缺失一律 ``None``，不当 0 参与排序/判定。
- 上游读取失败（当日无板块行）**既不写 ``prediction_event`` 也不写
  ``prediction_sync_state``**——沿用 ``signals/sync.py`` 的教训。
- 输出不含买卖承诺类措辞；免责说明统一引用 ``WebAPI/disclaimer.py``。

``evidence_json`` 存各维的原始输入快照（情绪判定 id、概念板块涨停聚集度、
防御性板块与全市场涨幅、跌停家数……），并带 ``scope="market"``，可事后核对
「当时的结论由哪些数据得出」。
"""

from __future__ import annotations

import logging
import os
import statistics

from .. import stock_store
from ..bsp_grade import _GRADES
from ..disclaimer import DISCLAIMER
from ..signals import kl_reader
from . import mainline, prediction_store
from .kinds import VERDICTS as _KIND_VERDICTS

log = logging.getLogger("predictions.style")

KIND = "market_style"
MARKET = "cn"
SCOPE = "market"


def _env_float(name: str, default: float) -> float:
    """门槛常数允许环境变量覆盖；非法值回退默认（不因环境写错而崩）。"""
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    """整数常数（如归属条数上限）允许环境变量覆盖；非法/非正回退默认。"""
    try:
        value = int(str(os.environ.get(name, default)).strip())
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


#: 主导风格门槛：得分 >= 阈值且与次高分差 >= 差距，才判「明确」。
STYLE_DOMINANT_THRESHOLD = _env_float("STYLE_DOMINANT_THRESHOLD", 0.6)
STYLE_DOMINANT_GAP = _env_float("STYLE_DOMINANT_GAP", 0.15)

#: verdict 枚举（集中登记在 ``kinds.VERDICTS``，这里只解包，避免两套漂移）。
VERDICTS = _KIND_VERDICTS[KIND]
VERDICT_SPECULATION, VERDICT_THEME, VERDICT_HEDGE, VERDICT_EARNINGS = VERDICTS[:4]
VERDICT_MIXED, VERDICT_UNCLEAR = VERDICTS[4:6]

#: 维度键（顺序即并列时的优先级与落库顺序）。
DIM_SENTIMENT = "sentiment"
DIM_THEME = "theme"
DIM_HEDGE = "hedge"
DIM_EARNINGS = "earnings"
DIM_ORDER = (DIM_SENTIMENT, DIM_THEME, DIM_HEDGE, DIM_EARNINGS)

#: 维度 → verdict（主导时输出的风格名）。
DIM_VERDICT = {
    DIM_SENTIMENT: VERDICT_SPECULATION,
    DIM_THEME: VERDICT_THEME,
    DIM_HEDGE: VERDICT_HEDGE,
    DIM_EARNINGS: VERDICT_EARNINGS,
}

#: 恒为「推断」的维度：题材（无题材归因接口）、避险（无直接数据源）。
INFERRED_DIMS = (DIM_THEME, DIM_HEDGE)

#: 题材维度的成分权重（缺一项时按剩余权重归一）。
THEME_WEIGHTS = {"cluster": 60, "capital": 40}
#: 避险维度的成分权重（缺一项时按剩余权重归一）。
HEDGE_WEIGHTS = {"rank": 60, "limit_down": 40}

#: 防御性板块名关键词（银行/公用事业/黄金概念）；逗号分隔可覆盖。
DEFENSIVE_KEYWORDS = tuple(
    word.strip()
    for word in os.environ.get(
        "STYLE_DEFENSIVE_KEYWORDS", "银行,公用事业,黄金"
    ).split(",")
    if word.strip()
)
#: 单只股票从 ``sector_map`` 取多少条归属（与主线判定同一口径）。
MEMBERSHIP_LIMIT = _env_int("STYLE_MEMBERSHIP_LIMIT", 200)

#: 定性档（与 ``bsp_grade._GRADES`` 同一套措辞，只取词不取建议文案）。
_QUAL_WORDS = tuple((lower, grade) for lower, grade, _advice in _GRADES)


# ---------------------------------------------------------------- 基础工具
def _num(value) -> float | None:
    """数值化；缺失/非法/NaN/Inf 一律 ``None``（缺失不能当 0 参与判定）。"""
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _clamp(value: float | None) -> float | None:
    """得分归一到 [0, 1]；``None``/NaN 原样返回 ``None``。"""
    if value is None or value != value:
        return None
    return max(0.0, min(1.0, value))


def _name(value) -> str:
    """板块名归一（去空白、全角空格），用于成分映射与防御性关键词匹配。"""
    return str(value or "").replace("\u3000", " ").strip()


def _quality(score: int | None) -> str | None:
    """证据强度 → 档位词；``None`` 不编档。"""
    if score is None:
        return None
    for lower, word in _QUAL_WORDS:
        if score >= lower:
            return word
    return _QUAL_WORDS[-1][1]


def _weighted(*parts: tuple[float | None, int]) -> float | None:
    """按权重合并成分；缺失成分不参与，权重在可用成分间归一。"""
    usable = [(value, weight) for value, weight in parts if value is not None]
    if not usable:
        return None
    total = sum(weight for _value, weight in usable)
    if total <= 0:
        return None
    return sum(value * weight for value, weight in usable) / total


def _mid_rank(values: list[float], current: float) -> float | None:
    """``current`` 在 ``values`` 中的中位排名分位（并列各算半位）。

    与 Phase 3.3 的 ``<=`` 分位不同：全市场涨幅与防御性板块涨幅**相等**时
    中位排名给 0.5，不会因为「等于全部样本」被算成 1.0（避险虚高）。
    """
    if not values:
        return None
    below = sum(1 for value in values if value < current)
    equal = sum(1 for value in values if value == current)
    return (below + 0.5 * equal) / len(values)


# ---------------------------------------------------------------- 四维得分
def _sentiment_dim(event: dict | None) -> tuple[float | None, dict]:
    """情绪维度：复用 Phase 3.3 判定里的指标分位（强度），不重新造指标。

    只取情绪判定 ``axes_json.percentiles`` 的四个指标，炸板率反向；所有指标
    都缺失（样本不足）→ ``None``。``verdict``/``score`` 原样进证据，便于
    追溯上游。
    """
    evidence: dict = {
        "event_id": (event or {}).get("id"),
        "trade_date": str((event or {}).get("trade_date") or "")[:10],
        "verdict": (event or {}).get("verdict"),
        "score": (event or {}).get("score"),
        "percentiles": {},
        "used_indicators": [],
    }
    if not event:
        evidence["reason"] = "无当日情绪判定"
        return None, evidence

    axes = event.get("axes_json") or {}
    percentiles = axes.get("percentiles") or {}
    parts: list[float] = []
    used: list[str] = []
    for key, invert in (
        ("limit_up_count", False),
        ("max_streak", False),
        ("seal_ratio_mean", False),
        ("broken_rate", True),
    ):
        value = _clamp(_num(percentiles.get(key)))
        evidence["percentiles"][key] = value
        if value is None:
            continue
        parts.append(1.0 - value if invert else value)
        used.append(key)
    evidence["used_indicators"] = used
    if not parts:
        evidence["reason"] = "情绪指标分位缺失（样本不足）"
        return None, evidence
    return sum(parts) / len(parts), evidence


def _theme_dim(
    concept_rows: list[dict],
    pool_rows: list[dict],
    memberships: dict[str, list[dict]] | None,
    market_row: dict | None,
) -> tuple[float | None, dict]:
    """题材维度（**概念板块层面**）：涨停聚集度 + 板块资金集中度。

    - 聚集度 = 涨停家数最多的概念板块 / 全市场涨停家数；
    - 资金 = 净流入最多的概念板块 / 概念板块正向净流入之和。

    成分股映射拿不到时聚集度为 ``None``，只用资金成分（权重归一到资金）。
    板块数据缺失或两项成分都算不出 → ``None``。
    """
    rows = [row for row in (concept_rows or []) if row.get("sector_code")]
    evidence: dict = {
        "scope": SCOPE,
        "concept_sectors": len(rows),
        "total_limit_up": None,
        "cluster_known": False,
        "top_cluster": None,
        "top_capital": None,
        "components": {"cluster": None, "capital": None},
    }
    if not rows:
        evidence["reason"] = "无概念板块数据"
        return None, evidence

    market_limit_up = _num((market_row or {}).get("limit_up_count"))
    limit_up_source = "market_daily"
    if market_limit_up is None:
        market_limit_up = sum(
            1 for row in (pool_rows or []) if row.get("pool") == "limit_up"
        )
        limit_up_source = "limit_pool_daily"
    total_limit_up = int(market_limit_up) if market_limit_up else 0
    evidence["total_limit_up"] = total_limit_up
    evidence["limit_up_source"] = limit_up_source

    agg: dict[tuple[str, str], dict] = {}
    cluster_known = False
    try:
        agg, cluster_known = mainline.pool_aggregates(
            pool_rows or [], rows, memberships or {}
        )
    except Exception:  # noqa: BLE001 - 映射异常按「聚集度缺失」降级
        log.warning("题材维度：板块涨停聚合失败（按缺失处理）")
    evidence["cluster_known"] = bool(cluster_known)

    cluster_score: float | None = None
    if cluster_known and total_limit_up > 0:
        counts = {
            str(code): int(bucket.get("limit_up") or 0)
            for (sector_type, code), bucket in agg.items()
            if sector_type == "concept"
        }
        if counts:
            top_code = max(counts, key=lambda code: (counts[code], code))
            top_count = counts[top_code]
            top_row = next(
                (row for row in rows if str(row.get("sector_code")) == top_code),
                {},
            )
            cluster_score = min(1.0, top_count / total_limit_up)
            evidence["top_cluster"] = {
                "sector_code": top_code,
                "sector_name": _name(top_row.get("sector_name")),
                "limit_up": top_count,
                "share": cluster_score,
            }
    evidence["components"]["cluster"] = cluster_score

    net_rows: list[tuple[str, str, float]] = []
    for row in rows:
        net = _num(row.get("net_inflow"))
        if net is not None:
            net_rows.append(
                (
                    str(row.get("sector_code")),
                    _name(row.get("sector_name")),
                    net,
                )
            )

    capital_score: float | None = None
    if net_rows:
        top_code, top_name, top_net = max(net_rows, key=lambda item: item[2])
        positive_sum = sum(net for _code, _name_, net in net_rows if net > 0)
        if top_net > 0 and positive_sum > 0:
            capital_score = min(1.0, top_net / positive_sum)
        else:
            capital_score = 0.0
        evidence["top_capital"] = {
            "sector_code": top_code,
            "sector_name": top_name,
            "net_inflow": top_net,
            "positive_sum": positive_sum,
            "share": capital_score,
        }
    evidence["components"]["capital"] = capital_score

    score = _weighted(
        (cluster_score, THEME_WEIGHTS["cluster"]),
        (capital_score, THEME_WEIGHTS["capital"]),
    )
    if score is None:
        evidence["reason"] = "涨停聚集度与板块资金均缺失"
    return _clamp(score), evidence


def _hedge_dim(
    sector_rows: list[dict], market_row: dict | None
) -> tuple[float | None, dict]:
    """避险维度（**间接推断**）：防御性板块涨幅分位 + 跌停占比。

    「避险」没有直接数据源，只能看防御性板块（银行/公用事业/黄金等）是否
    跑赢全市场，以及跌停家数占比是否抬升。两个成分都缺失 → ``None``。
    """
    rows = [row for row in (sector_rows or []) if row.get("sector_name")]
    changes_all = [
        value
        for value in (_num(row.get("change_pct")) for row in rows)
        if value is not None
    ]
    evidence: dict = {
        "scope": SCOPE,
        "inferred": True,
        "keywords": list(DEFENSIVE_KEYWORDS),
        "matched": [],
        "all_sector_count": len(changes_all),
        "defensive_mean_change": None,
        "market_median_change": None,
        "defensive_rank_pct": None,
        "limit_up_count": _num((market_row or {}).get("limit_up_count")),
        "limit_down_count": _num((market_row or {}).get("limit_down_count")),
        "limit_down_ratio": None,
        "components": {"rank": None, "limit_down": None},
    }
    if not changes_all:
        evidence["reason"] = "无板块涨幅数据"
        return None, evidence

    seen: set[str] = set()
    defensive: list[dict] = []
    for row in rows:
        name = _name(row.get("sector_name"))
        if not name or name in seen:
            continue
        if not any(keyword in name for keyword in DEFENSIVE_KEYWORDS):
            continue
        change = _num(row.get("change_pct"))
        if change is None:
            continue
        seen.add(name)
        defensive.append(
            {
                "sector_type": row.get("sector_type"),
                "sector_code": row.get("sector_code"),
                "sector_name": name,
                "change_pct": change,
            }
        )
    evidence["matched"] = defensive
    if not defensive:
        evidence["reason"] = "未匹配到防御性板块"
        return None, evidence

    defensive_mean = sum(item["change_pct"] for item in defensive) / len(defensive)
    median_change = float(statistics.median(changes_all))
    rank_pct = _mid_rank(changes_all, defensive_mean)
    evidence["defensive_mean_change"] = defensive_mean
    evidence["market_median_change"] = median_change
    evidence["defensive_rank_pct"] = rank_pct
    evidence["components"]["rank"] = rank_pct

    up = evidence["limit_up_count"]
    down = evidence["limit_down_count"]
    limit_down_ratio: float | None = None
    if up is not None and down is not None and (up + down) > 0:
        limit_down_ratio = down / (up + down)
        evidence["limit_down_ratio"] = limit_down_ratio
    evidence["components"]["limit_down"] = limit_down_ratio

    score = _weighted(
        (rank_pct, HEDGE_WEIGHTS["rank"]),
        (limit_down_ratio, HEDGE_WEIGHTS["limit_down"]),
    )
    return _clamp(score), evidence


def _earnings_dim(earnings: dict | None) -> tuple[float | None, dict]:
    """业绩维度：业绩数据尚未落库 → 恒 ``None``。

    预留 ``earnings`` 入参（形如 ``{"score": 0~1, ...原始输入}``）供后续落库
    后直接接入；当前 ``_load_inputs`` 不提供，故实际判定恒为 ``None``。
    """
    if not isinstance(earnings, dict):
        return None, {"scope": SCOPE, "available": False, "reason": "业绩数据未落库"}
    score = _clamp(_num(earnings.get("score")))
    return score, {"scope": SCOPE, "available": True, "raw": earnings}


def _score_dims(
    *,
    sentiment_event: dict | None,
    sector_rows: list[dict] | None,
    pool_rows: list[dict] | None,
    memberships: dict[str, list[dict]] | None,
    market_row: dict | None,
    earnings: dict | None,
) -> tuple[dict[str, float | None], dict]:
    """四维得分与证据（纯函数；测试可整体替换以隔离取数）。"""
    concept_rows = [
        row
        for row in (sector_rows or [])
        if row.get("sector_type") == "concept"
    ]
    sentiment_score, sentiment_ev = _sentiment_dim(sentiment_event)
    theme_score, theme_ev = _theme_dim(
        concept_rows, pool_rows or [], memberships, market_row
    )
    hedge_score, hedge_ev = _hedge_dim(sector_rows or [], market_row)
    earnings_score, earnings_ev = _earnings_dim(earnings)

    scores = {
        DIM_SENTIMENT: _clamp(sentiment_score),
        DIM_THEME: _clamp(theme_score),
        DIM_HEDGE: _clamp(hedge_score),
        DIM_EARNINGS: _clamp(earnings_score),
    }
    evidence = {
        "scope": SCOPE,
        DIM_SENTIMENT: sentiment_ev,
        DIM_THEME: theme_ev,
        DIM_HEDGE: hedge_ev,
        DIM_EARNINGS: earnings_ev,
    }
    return scores, evidence


# ---------------------------------------------------------------- 判定规则
def _decide(
    scores: dict[str, float | None], threshold: float, gap: float
) -> dict:
    """按「阈值 + 与次高差距」判定主导风格。

    - 全缺失或最高分 < 阈值 → 不明确；
    - 只有单一维度可用 → 不明确（无法验证「与次高分差距」）；
    - 最高分 >= 阈值但与次高差距 < 差距门槛 → 混合；
    - 否则 → 最高分对应的风格。
    """
    available = [
        (dim, value)
        for dim, value in ((dim, scores.get(dim)) for dim in DIM_ORDER)
        if value is not None
    ]
    if not available:
        return {
            "verdict": VERDICT_UNCLEAR,
            "rule": "all_missing",
            "top_dim": None,
            "dominant_dim": None,
            "second_dim": None,
            "lead": None,
        }

    order = {dim: index for index, dim in enumerate(DIM_ORDER)}
    available.sort(key=lambda item: (-item[1], order[item[0]]))
    top_dim, top_score = available[0]
    second_dim, second_score = available[1] if len(available) > 1 else (None, None)
    lead = top_score - second_score if second_score is not None else None

    if top_score < threshold:
        return {
            "verdict": VERDICT_UNCLEAR,
            "rule": "all_below_threshold",
            "top_dim": top_dim,
            "dominant_dim": None,
            "second_dim": second_dim,
            "lead": lead,
        }
    if second_score is not None and (top_score - second_score) < gap:
        return {
            "verdict": VERDICT_MIXED,
            "rule": "gap_too_small",
            "top_dim": top_dim,
            "dominant_dim": None,
            "second_dim": second_dim,
            "lead": lead,
        }
    if second_score is None:
        # 只有单一维度可用：无法验证「与次高分拉开差距」，不能判明确。
        # 否则「当日只有题材（恒为推断）」会被当成确证风格。
        return {
            "verdict": VERDICT_UNCLEAR,
            "rule": "insufficient_dims",
            "top_dim": top_dim,
            "dominant_dim": None,
            "second_dim": None,
            "lead": None,
        }
    return {
        "verdict": DIM_VERDICT[top_dim],
        "rule": "dominant",
        "top_dim": top_dim,
        "dominant_dim": top_dim,
        "second_dim": second_dim,
        "lead": lead,
    }


def compute_style(
    trade_date: str,
    *,
    sentiment_event: dict | None = None,
    sector_rows: list[dict] | None = None,
    pool_rows: list[dict] | None = None,
    memberships: dict[str, list[dict]] | None = None,
    market_row: dict | None = None,
    earnings: dict | None = None,
    threshold: float | None = None,
    gap: float | None = None,
) -> dict | None:
    """纯函数：当日输入 → 一行 ``PredictionRow``（``kind='market_style'``）。

    ``threshold``/``gap`` 显式传入时优先（测试与调用方覆盖），否则用模块常量
    （模块常量本身可由环境变量覆盖）。日期为空返回 ``None``。
    """
    day = str(trade_date or "")[:10]
    if not day:
        return None

    scores, evidence = _score_dims(
        sentiment_event=sentiment_event,
        sector_rows=sector_rows,
        pool_rows=pool_rows,
        memberships=memberships,
        market_row=market_row,
        earnings=earnings,
    )
    scores = {dim: _clamp(scores.get(dim)) for dim in DIM_ORDER}

    used_threshold = (
        float(threshold) if threshold is not None else float(STYLE_DOMINANT_THRESHOLD)
    )
    used_gap = float(gap) if gap is not None else float(STYLE_DOMINANT_GAP)
    decision = _decide(scores, used_threshold, used_gap)

    inferred = {dim: dim in INFERRED_DIMS for dim in DIM_ORDER}
    missing = [dim for dim in DIM_ORDER if scores[dim] is None]
    axes = {
        "scope": SCOPE,
        "scores": scores,
        "threshold": used_threshold,
        "gap": used_gap,
        "inferred_dims": inferred,
        "dim_verdicts": dict(DIM_VERDICT),
        "top_dim": decision["top_dim"],
        "dominant_dim": decision["dominant_dim"],
        "second_dim": decision["second_dim"],
        "lead": decision["lead"],
        "missing_dims": missing,
        "rule": decision["rule"],
        "disclaimer": DISCLAIMER,
    }
    evidence = dict(evidence or {})
    evidence["scope"] = SCOPE
    evidence["trade_date"] = day
    evidence["inferred"] = inferred

    score = None
    if decision["rule"] == "dominant" and decision["top_dim"] is not None:
        score = int(round(scores[decision["top_dim"]] * 100))
    return {
        "kind": KIND,
        "market": MARKET,
        "target_type": "market",
        "target_key": MARKET,
        "trade_date": day,
        "verdict": decision["verdict"],
        "score": score,
        "qual": _quality(score),
        "axes_json": axes,
        "evidence_json": evidence,
        "dedup_key": f"{KIND}:market:{MARKET}:{day}",
    }


# ---------------------------------------------------------------- 取数与落账
def _sentiment_event(day: str) -> dict | None:
    """读当日 Phase 3.3 情绪判定；PG 不可用/无行返回 ``None``（失败开放）。"""
    try:
        return prediction_store.get_event_by_key(
            f"market_sentiment:market:{MARKET}:{day}"
        )
    except Exception as exc:  # noqa: BLE001 - 证据链缺失不能阻断判定
        log.warning("读取情绪判定失败（按缺失处理）：%s", type(exc).__name__)
        return None


def _load_inputs(trade_date: str) -> dict | None:
    """读当日板块/涨停池/市场/情绪/成分映射。

    当日 ``sector_daily`` 为空（读取失败或尚未采集）→ ``None``：调用方不得
    写任何行（含 ``prediction_sync_state``）。其余输入缺失时各维为 ``None``，
    仍可产出「不明确」并落库（数据确实读到了，只是不足以判风格）。
    """
    day = str(trade_date or "")[:10]
    if not day:
        return None
    sector_rows = kl_reader.sector_daily(day)
    if not sector_rows:
        log.warning("市场风格：sector_daily 无当日数据，跳过（不写状态行）: %s", day)
        return None

    pool_rows = kl_reader.limit_pool_daily(day)
    codes = sorted(
        {str(row.get("code")) for row in (pool_rows or []) if row.get("code")}
    )
    memberships: dict[str, list[dict]] = {}
    if codes:
        try:
            memberships = stock_store.list_sector_memberships(
                codes, limit=MEMBERSHIP_LIMIT
            )
        except Exception:  # noqa: BLE001 - 成分映射失败只降级题材聚集度
            log.warning("市场风格：读取板块成分失败（按缺失处理）")
    return {
        "sentiment_event": _sentiment_event(day),
        "sector_rows": sector_rows,
        "pool_rows": pool_rows,
        "memberships": memberships,
        "market_row": kl_reader.market_daily(day),
        # 业绩数据尚未落库：该维度恒 None（计划 Task 6.1 的明确口径）。
        "earnings": None,
    }


def judge_and_persist(trade_date: str) -> dict:
    """读底座表与 Phase 3 情绪判定 → 判定 → 写台账（失败开放）。

    上游当日无板块行时**不写任何行**；写库失败同样失败开放，不抛异常。
    """
    loaded = _load_inputs(trade_date)
    if loaded is None:
        return {
            "persisted": False,
            "verdict": None,
            "reason": "上游 sector_daily 无数据",
        }
    row = compute_style(str(trade_date or "")[:10], **loaded)
    if row is None:
        return {"persisted": False, "verdict": None, "reason": "无法判定"}
    result = prediction_store.upsert_kind([row], KIND)
    return {
        "persisted": bool(result.get("persisted")),
        "verdict": row["verdict"],
        "score": row["score"],
        "added": len(result.get("added") or []),
        "updated": int(result.get("updated") or 0),
        "backfilled": bool(result.get("backfilled")),
    }
