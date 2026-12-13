"""板块分歧与分歧转一致（Phase 4 Task 4.3）。

**必须比较前后两日**（Q5 §7）：只看当日截面会把「分歧转一致」与「一致」混淆。
输出「一致 / 进入分歧 / 分歧转一致 / 分歧转退潮」四种状态。

================  ==================================================
状态              判据
================  ==================================================
一致              今日与昨日都：封成比高 + 炸板率低 + 板块内涨停家数稳定
进入分歧          炸板率上升 + 封成比下降 + 炸板次数增加
分歧转一致        昨日分歧 → 今日封成比回升 + 板块资金重新净流入
                  （竞价竞昨比缺失时降级为前两条，``auction_missing=true``）
分歧转退潮        昨日分歧 → 资金持续流出 + 封成比不回升（转交 4.2）
================  ==================================================

🔴 约束：

- ``compute_divergence(today_rows, yesterday_rows, flow_rows)`` **强制两日输入**：
  ``yesterday_rows`` 为空/``None`` 时返回 ``[]`` 并记 warning（不允许用单日截面
  硬判）。
- **竞价竞昨比** Phase 2 未落库，本任务**不新增采集**：缺失时「分歧转一致」
  降级为「仅凭封成比回升 + 资金转正」，并在 ``axes_json`` 写
  ``auction_missing=true``。
- 「分歧转退潮」只打标记并**转交 4.2**（不重复判定退潮），``evidence_json``
  带 4.2 的关联 ``dedup_key``。
- ``limit_pool_daily`` 没有跌停明细（Task 4.0 只落涨停/炸板池）→「板块内出现
  跌停」子条件不可用，``axes_json.limit_down_available=false`` 显式标注。
- 无明确规则可套的板块**不写状态行**（避免把「无法归类」硬塞进四种状态）。
"""

from __future__ import annotations

import logging
import os
from datetime import date, timedelta

from ..bsp_grade import _GRADES
from ..signals import kl_reader
from .. import stock_store
from . import prediction_store
from .kinds import VERDICTS as _KIND_VERDICTS
from .mainline import MEMBERSHIP_LIMIT, pool_aggregates

log = logging.getLogger("predictions.divergence")

KIND = "sector_divergence"
MARKET = "cn"
SCOPE = "sector"

VERDICT_CONSISTENT, VERDICT_ENTERING, VERDICT_TO_CONSENSUS, VERDICT_TO_EBB = (
    _KIND_VERDICTS[KIND]
)
VERDICTS = _KIND_VERDICTS[KIND]

#: 封成比「高/低」与炸板率「高/低」的判定常数（百分数 / 比例）。
SEAL_HIGH = float(os.environ.get("DIVERGENCE_SEAL_HIGH", "50"))
SEAL_LOW = float(os.environ.get("DIVERGENCE_SEAL_LOW", "35"))
BROKEN_HIGH = float(os.environ.get("DIVERGENCE_BROKEN_HIGH", "0.30"))
BROKEN_LOW = float(os.environ.get("DIVERGENCE_BROKEN_LOW", "0.15"))
#: 板块内涨停家数的「稳定」容差。
LIMIT_COUNT_STABLE_DELTA = int(
    os.environ.get("DIVERGENCE_LIMIT_STABLE_DELTA", "1")
)
#: 竞昨比「高」的门槛（仅在有竞价数据时使用）。
AUCTION_HIGH = float(os.environ.get("DIVERGENCE_AUCTION_HIGH", "1.0"))

_QUAL_WORDS = tuple((lower, grade) for lower, grade, _advice in _GRADES)


# ---------------------------------------------------------------- 基础工具
def _num(value) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _quality(score: int | None) -> str | None:
    if score is None:
        return None
    for lower, word in _QUAL_WORDS:
        if score >= lower:
            return word
    return _QUAL_WORDS[-1][1]


def _summary(bucket: dict | None) -> dict:
    """池聚合 → 判定用的当日/昨日摘要（缺失字段显式 None）。"""
    if not bucket:
        return {
            "limit_up": None,
            "broken": None,
            "seal_ratio_mean": None,
            "broken_rate": None,
            "broken_count": None,
        }
    seals = bucket.get("seals") or []
    limit_up = bucket.get("limit_up")
    broken = bucket.get("broken")
    return {
        "limit_up": limit_up,
        "broken": broken,
        "seal_ratio_mean": (sum(seals) / len(seals)) if seals else None,
        "broken_rate": (
            broken / (limit_up + broken)
            if limit_up is not None and broken is not None and (limit_up + broken) > 0
            else None
        ),
        "broken_count": bucket.get("zbc"),
    }


def _is_divergent(summary: dict) -> bool | None:
    broken = _num(summary.get("broken_rate"))
    seal = _num(summary.get("seal_ratio_mean"))
    if broken is None or seal is None:
        return None
    return broken >= BROKEN_HIGH or seal <= SEAL_LOW


def _is_consistent(summary: dict) -> bool | None:
    broken = _num(summary.get("broken_rate"))
    seal = _num(summary.get("seal_ratio_mean"))
    if broken is None or seal is None:
        return None
    return seal >= SEAL_HIGH and broken <= BROKEN_LOW


# ---------------------------------------------------------------- 纯函数
def _compute(
    trade_date: str,
    today_rows: list[dict],
    yesterday_rows: list[dict],
    flow_rows: list[dict],
    *,
    yesterday_flow_rows: list[dict] | None = None,
    memberships: dict[str, list[dict]] | None = None,
    auction: dict[str, float] | None = None,
) -> list[dict]:
    day = str(trade_date or "")[:10]
    if not yesterday_rows:
        log.warning("分歧判定：缺少昨日数据，拒绝单日截面硬判: %s", day)
        return []
    if not day or not flow_rows:
        return []

    memberships = memberships or {}
    auction = auction or {}
    yesterday_flow_rows = yesterday_flow_rows or flow_rows

    today_agg, _ = pool_aggregates(today_rows, flow_rows, memberships)
    prev_agg, _ = pool_aggregates(
        yesterday_rows, yesterday_flow_rows, memberships
    )
    flow_by_code = {
        str(row.get("sector_code")): row
        for row in flow_rows
        if row.get("sector_code")
    }

    output: list[dict] = []
    #: 未写状态行的板块按原因分类计数（m7：汇总必须覆盖**全部**丢弃路径，
    #: 否则日志会让读的人以为「只丢了 N 个」）。
    dropped: dict[str, int] = {}

    def _drop(reason: str) -> None:
        dropped[reason] = dropped.get(reason, 0) + 1

    for key in sorted(set(today_agg) & set(prev_agg)):
        sector_type, code = key
        today = _summary(today_agg[key])
        prev = _summary(prev_agg[key])
        flow = flow_by_code.get(code) or {}
        net_inflow = _num(flow.get("net_inflow"))

        today_divergent = _is_divergent(today)
        prev_divergent = _is_divergent(prev)
        today_consistent = _is_consistent(today)
        prev_consistent = _is_consistent(prev)
        if None in (today_divergent, prev_divergent, today_consistent, prev_consistent):
            _drop("池摘要缺封成比或炸板率")
            continue
        if net_inflow is None:
            _drop("当日板块行缺净流入")
            continue

        seal_today = _num(today.get("seal_ratio_mean"))
        seal_prev = _num(prev.get("seal_ratio_mean"))
        broken_today = _num(today.get("broken_rate"))
        broken_prev = _num(prev.get("broken_rate"))
        zbc_today = _num(today.get("broken_count"))
        zbc_prev = _num(prev.get("broken_count"))
        if None in (seal_today, seal_prev, broken_today, broken_prev,
                    zbc_today, zbc_prev):
            _drop("封成比/炸板率/炸板次数缺失")
            continue

        auction_value = _num(auction.get(code))
        auction_available = auction_value is not None
        auction_ok = (not auction_available) or auction_value >= AUCTION_HIGH

        broken_up = broken_today > broken_prev
        seal_down = seal_today < seal_prev
        zbc_up = zbc_today > zbc_prev
        seal_rebound = seal_today > seal_prev
        limit_stable = abs(
            int(today.get("limit_up") or 0) - int(prev.get("limit_up") or 0)
        ) <= LIMIT_COUNT_STABLE_DELTA

        signals = {
            "broken_rate_up": broken_up,
            "seal_ratio_down": seal_down,
            "broken_count_up": zbc_up,
            "seal_ratio_rebound": seal_rebound,
            "seal_ratio_not_rebound": not seal_rebound,
            "capital_inflow": net_inflow > 0,
            "capital_outflow": net_inflow < 0,
            "auction_high": auction_value >= AUCTION_HIGH
            if auction_available
            else None,
            "limit_count_stable": limit_stable,
            "limit_down": None,  # 数据未落库，显式标注不可用
        }

        if prev_divergent and seal_rebound and net_inflow > 0 and auction_ok:
            verdict = VERDICT_TO_CONSENSUS
            hits = ["seal_ratio_rebound", "capital_inflow"]
            if auction_available:
                hits.append("auction_high")
            basis = "昨日分歧 + 封成比回升 + 资金转正"
            if not auction_available:
                basis += "（竞价缺失，降级判定）"
        elif prev_divergent and net_inflow < 0 and not seal_rebound:
            verdict = VERDICT_TO_EBB
            hits = ["capital_outflow", "seal_ratio_not_rebound"]
            basis = "昨日分歧 + 资金持续流出 + 封成比未回升 → 转交退潮"
        elif broken_up and seal_down and zbc_up:
            verdict = VERDICT_ENTERING
            hits = ["broken_rate_up", "seal_ratio_down", "broken_count_up"]
            basis = "炸板率升 + 封成比降 + 炸板次数增"
        elif today_consistent and prev_consistent and limit_stable:
            verdict = VERDICT_CONSISTENT
            hits = ["today_consistent", "yesterday_consistent", "limit_count_stable"]
            basis = "两日均封成比高、炸板率低、涨停家数稳定"
        else:
            _drop("无明确规则可套")
            log.info(
                "分歧判定：%s/%s 无明确规则可套（今日一致=%s 昨日分歧=%s），不写状态行",
                sector_type,
                code,
                today_consistent,
                prev_divergent,
            )
            continue

        # m3：状态判定不输出强度分值。四种状态都由规则命中定义，
        # 「命中占比」恒为 100%，继续给 score 只会让「一致」与「进入分歧」
        # 都显示「很强」；原始量级保留在 axes_json.today/yesterday/signals。
        score = None

        handoff = None
        if verdict == VERDICT_TO_EBB:
            handoff = {
                "kind": "sector_ebb",
                "dedup_key": f"sector_ebb:sector:{code}:{day}",
            }

        axes_json = {
            "scope": SCOPE,
            "today": today,
            "yesterday": prev,
            "signals": signals,
            "hits": hits,
            "auction_missing": not auction_available,
            "limit_down_available": False,
            "verdict_basis": basis,
            "handoff": handoff,
        }
        evidence_json = {
            "scope": SCOPE,
            "trade_date": day,
            "sector_row": flow,
            "pool_today": today,
            "pool_yesterday": prev,
            "flow_rows": flow,
            "auction": {
                "value": auction_value,
                "available": auction_available,
            },
            "handoff": handoff,
        }

        output.append(
            {
                "kind": KIND,
                "target_type": "sector",
                "target_key": code,
                "trade_date": day,
                "verdict": verdict,
                "dedup_key": f"{KIND}:sector:{code}:{day}",
                "market": MARKET,
                "score": score,
                "qual": _quality(score),
                "axes_json": axes_json,
                "evidence_json": evidence_json,
            }
        )
    if dropped:
        log.info(
            "分歧判定：%d 个板块未写状态行（%s）",
            sum(dropped.values()),
            "、".join(
                f"{reason} {count}" for reason, count in sorted(dropped.items())
            ),
        )
    return output


def compute_divergence(
    today_rows: list[dict] | None,
    yesterday_rows: list[dict] | None,
    flow_rows: list[dict] | None,
    *,
    trade_date: str | None = None,
    yesterday_flow_rows: list[dict] | None = None,
    memberships: dict[str, list[dict]] | None = None,
    auction: dict[str, float] | None = None,
) -> list[dict]:
    """纯函数：今日/昨日池明细 + 今日板块行 → 分歧状态行。

    ``yesterday_rows`` 为空/``None`` 时返回 ``[]``（强制两日输入）。
    """
    day = str(trade_date or (today_rows or [{}])[0].get("trade_date") or "")[:10]
    return _compute(
        day,
        today_rows or [],
        yesterday_rows or [],
        flow_rows or [],
        yesterday_flow_rows=yesterday_flow_rows,
        memberships=memberships,
        auction=auction,
    )


# ---------------------------------------------------------------- 取数与落账
def _previous_trading_day(day: str) -> str | None:
    """从 ``sector_daily`` 已有日期里找 ``day`` 之前最近的一天。"""
    try:
        start = (date.fromisoformat(day) - timedelta(days=30)).isoformat()
    except ValueError:
        return None
    rows = kl_reader.sector_daily_range(start, day)
    days = sorted(
        {
            str(row.get("trade_date"))[:10]
            for row in rows
            if row.get("trade_date") and str(row.get("trade_date"))[:10] < day
        }
    )
    return days[-1] if days else None


def _load_inputs(trade_date: str) -> dict | None:
    day = str(trade_date or "")[:10]
    if not day:
        return None
    flow_rows = kl_reader.sector_daily(day)
    if not flow_rows:
        log.warning("分歧判定：sector_daily 无当日数据，跳过（不写状态行）: %s", day)
        return None
    prev_day = _previous_trading_day(day)
    if prev_day is None:
        log.warning("分歧判定：找不到前一交易日，跳过（不写状态行）: %s", day)
        return None
    yesterday_flow_rows = kl_reader.sector_daily(prev_day)
    today_rows = kl_reader.limit_pool_daily(day)
    yesterday_rows = kl_reader.limit_pool_daily(prev_day)
    if not yesterday_rows:
        log.warning("分歧判定：昨日涨停池明细为空，拒绝单日截面硬判: %s", prev_day)
        return None
    codes = sorted(
        {
            str(row.get("code"))
            for row in (today_rows + yesterday_rows)
            if row.get("code")
        }
    )
    memberships = (
        stock_store.list_sector_memberships(codes, limit=MEMBERSHIP_LIMIT)
        if codes
        else {}
    )
    return {
        "today_rows": today_rows,
        "yesterday_rows": yesterday_rows,
        "flow_rows": flow_rows,
        "yesterday_flow_rows": yesterday_flow_rows,
        "memberships": memberships,
    }


def judge_and_persist(trade_date: str) -> dict:
    """读两日池明细与板块行 → 判定 → 写台账；缺任一日不写行。"""
    day = str(trade_date or "")[:10]
    loaded = _load_inputs(day)
    if loaded is None:
        return {
            "persisted": 0,
            "skipped": 0,
            "reason": "需要前后两日数据",
        }
    rows = _compute(
        day,
        loaded["today_rows"],
        loaded["yesterday_rows"],
        loaded["flow_rows"],
        yesterday_flow_rows=loaded["yesterday_flow_rows"],
        memberships=loaded["memberships"],
    )
    if not rows:
        return {"persisted": 0, "skipped": 0, "reason": "无可判定板块"}
    result = prediction_store.upsert_kind(rows, KIND)
    return {
        "persisted": len(rows) if result.get("persisted") else 0,
        "skipped": 0,
        "added": len(result.get("added") or []),
        "updated": int(result.get("updated") or 0),
        "backfilled": bool(result.get("backfilled")),
    }
