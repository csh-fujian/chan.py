"""主线退潮判定（Phase 4 Task 4.2）。

只对**已判定为主线**的板块生效（退潮依赖主线识别的准确性，Q5 §6），输出
「退潮预警 / 上涨中继 / 无退潮信号」。四信号任一成立即预警，愈多愈强：

====================  ============================================  ========
信号                  判据                                          可缺失
====================  ============================================  ========
``capital_outflow``   连续净流入转净流出，或连续流入天数归零          ❌
``gain_decay``        涨幅排名连续下滑，或连续 N 日下跌               ❌
``divergence_widening`` 板块内炸板率上升 + 封成比下降                 ✅
``structure_break``   板块缠论出现卖点 / 跌破中枢（Phase 7.6）       ✅
====================  ============================================  ========

🔴 约束：

- ``evidence_json`` **必须带上游主线的 ``prediction_event`` id 与 dedup_key**，
  便于回溯「当时为什么认为它是主线」。
- 结构轴缺席时只凭资金+涨幅判退潮的置信度必须显式降低：``score`` 封顶
  ``EBB_STRUCTURE_MISSING_CAP``（默认 70），并在 ``axes_json`` 写
  ``structure_missing=true`` / ``score_capped=true``。
- 序列不足（如 ``sector_daily`` 只积累 1 天）→ 相关信号 ``None``，**不判退潮**，
  并在 ``axes_json`` 写明 ``sample_days``。

读取失败（当日无主线或有主线但无板块序列）不写任何状态行。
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

log = logging.getLogger("predictions.ebb")

KIND = "sector_ebb"
MARKET = "cn"
SCOPE = "sector"

VERDICT_EBB, VERDICT_RELAY, VERDICT_NONE = _KIND_VERDICTS[KIND]
VERDICTS = _KIND_VERDICTS[KIND]

#: 回溯窗口（自然日，读 sector_daily 序列；交易日由数据自身决定）。
EBB_WINDOW_DAYS = int(os.environ.get("EBB_WINDOW_DAYS", "20"))
#: 涨幅排名「连续下滑」需要的最少连续恶化次数（交易日）。
EBB_RANK_DECAY_DAYS = int(os.environ.get("EBB_RANK_DECAY_DAYS", "2"))
#: 连续下跌判定天数（含当日）。
EBB_DECLINE_DAYS = int(os.environ.get("EBB_DECLINE_DAYS", "2"))
#: 结构轴缺席时的置信度封顶。
EBB_STRUCTURE_MISSING_CAP = int(
    os.environ.get("EBB_STRUCTURE_MISSING_CAP", "70")
)

SIGNALS = (
    "capital_outflow",
    "gain_decay",
    "divergence_widening",
    "structure_break",
)

#: 定性档（与 ``bsp_grade._GRADES`` 同一套措辞，只取词不取建议文案）。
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


def _mean(values: list[float]) -> float | None:
    return sum(values) / len(values) if values else None


# ---------------------------------------------------------------- 四信号
def capital_outflow(series: list[dict]) -> bool | None:
    """连续净流入转净流出，或连续流入天数归零；历史不足返回 None。"""
    if len(series) < 2:
        return None
    today = _num(series[-1].get("net_inflow"))
    prev = _num(series[-2].get("net_inflow"))
    if today is None or prev is None:
        return None
    if today < 0 and prev > 0:
        return True
    streak = 0
    for row in reversed(series[:-1]):
        value = _num(row.get("net_inflow"))
        if value is not None and value > 0:
            streak += 1
        else:
            break
    return today <= 0 and streak >= 2


def gain_decay(
    series: list[dict],
    ranks: dict[tuple[str, str], int],
    code: str,
    days: list[str],
) -> bool | None:
    """涨幅排名连续下滑，或连续 N 日下跌；历史不足返回 None。"""
    if len(series) < EBB_DECLINE_DAYS:
        return None
    changes = [
        _num(row.get("change_pct"))
        for row in series[-EBB_DECLINE_DAYS:]
    ]
    if any(value is None for value in changes):
        return None
    if all(value < 0 for value in changes):
        return True

    lookback = EBB_RANK_DECAY_DAYS + 1
    if len(days) < lookback:
        return False
    rank_series = [ranks.get((day, code)) for day in days[-lookback:]]
    if any(rank is None for rank in rank_series):
        return False
    return all(
        rank_series[index + 1] > rank_series[index]
        for index in range(EBB_RANK_DECAY_DAYS)
    )


def _divergence_of(bucket: dict | None) -> tuple[float | None, float | None]:
    """从一个板块的池聚合里取 (封成比均值, 炸板率)。"""
    if not bucket:
        return None, None
    seals = bucket.get("seals") or []
    seal_mean = _mean(seals)
    limit_up = bucket.get("limit_up")
    broken = bucket.get("broken")
    broken_rate = (
        broken / (limit_up + broken)
        if limit_up is not None and broken is not None and (limit_up + broken) > 0
        else None
    )
    return seal_mean, broken_rate


def divergence_widening(
    today_bucket: dict | None, prev_bucket: dict | None
) -> bool | None:
    """炸板率上升且封成比下降；任一日缺池数据返回 None。"""
    seal_today, broken_today = _divergence_of(today_bucket)
    seal_prev, broken_prev = _divergence_of(prev_bucket)
    if None in (seal_today, seal_prev, broken_today, broken_prev):
        return None
    return broken_today > broken_prev and seal_today < seal_prev


def structure_break(structure_row: dict | None) -> bool | None:
    """出现卖点或跌破中枢 → True；结构存在且健康 → False；缺失 → None。"""
    if not structure_row:
        return None
    has_bsp = bool(structure_row.get("has_bsp"))
    bsp_is_buy = structure_row.get("bsp_is_buy")
    price = _num(structure_row.get("price"))
    zs_low = _num(structure_row.get("last_zs_low"))

    if has_bsp and bsp_is_buy is False:
        return True
    if price is not None and zs_low is not None and price < zs_low:
        return True
    if has_bsp or (price is not None and zs_low is not None):
        return False
    return None


# ---------------------------------------------------------------- 纯函数
def _ranks_of(rows_by_day: dict[str, list[dict]]) -> dict[tuple[str, str], int]:
    """每个交易日、每类板块按涨幅降序的排名（1 = 最强）。"""
    ranks: dict[tuple[str, str], int] = {}
    for day, rows in rows_by_day.items():
        for sector_type in ("concept", "csrc_industry"):
            group = [
                row
                for row in rows
                if row.get("sector_type") == sector_type
                and _num(row.get("change_pct")) is not None
            ]
            group.sort(key=lambda row: _num(row.get("change_pct")), reverse=True)
            for index, row in enumerate(group, 1):
                ranks[(day, str(row.get("sector_code")))] = index
    return ranks


def _compute(
    trade_date: str,
    mainline_events: list[dict],
    rows_by_day: dict[str, list[dict]],
    pool_by_day: dict[str, list[dict]],
    *,
    memberships: dict[str, list[dict]] | None = None,
    structure_rows: dict[str, dict] | None = None,
) -> list[dict]:
    day = str(trade_date or "")[:10]
    days = sorted(day_key for day_key in rows_by_day if day_key <= day)
    if not day or not days or not mainline_events:
        return []
    ranks = _ranks_of(rows_by_day)
    memberships = memberships or {}
    structure_rows = structure_rows or {}

    prev_day = days[-2] if len(days) >= 2 else None
    today_rows = rows_by_day.get(day) or []
    today_agg, _today_known = pool_aggregates(
        pool_by_day.get(day) or [], today_rows, memberships
    )
    prev_rows = rows_by_day.get(prev_day) or [] if prev_day else []
    prev_agg, _prev_known = pool_aggregates(
        pool_by_day.get(prev_day) or [], prev_rows, memberships
    )

    output: list[dict] = []
    for event in mainline_events:
        code = str(event.get("target_key") or "")
        if not code:
            continue
        series = [
            row
            for row in (row for day_rows in rows_by_day.values() for row in day_rows)
            if str(row.get("sector_code")) == code
        ]
        series.sort(key=lambda row: str(row.get("trade_date")))
        series = [row for row in series if str(row.get("trade_date")) <= day]
        if not series or str(series[-1].get("trade_date"))[:10] != day:
            continue
        sector_type = str(series[-1].get("sector_type") or "")
        key = (sector_type, code)

        signals = {
            "capital_outflow": capital_outflow(series),
            "gain_decay": gain_decay(series, ranks, code, days),
            "divergence_widening": divergence_widening(
                today_agg.get(key), prev_agg.get(key)
            ),
            "structure_break": structure_break(structure_rows.get(code)),
        }
        available = [name for name in SIGNALS if signals[name] is not None]
        hits = [name for name in available if signals[name]]
        structure_missing = signals["structure_break"] is None

        today_net = _num(series[-1].get("net_inflow"))
        today_change = _num(series[-1].get("change_pct"))
        healthy = (
            today_net is not None and today_net > 0
            and today_change is not None and today_change > 0
        )

        if hits:
            verdict = VERDICT_EBB
        elif healthy:
            verdict = VERDICT_RELAY
        else:
            verdict = VERDICT_NONE

        if available:
            if hits:
                score = int(round(len(hits) / len(available) * 100))
                if structure_missing:
                    score = min(score, EBB_STRUCTURE_MISSING_CAP)
            else:
                score = int(round((len(available) - len(hits)) / len(available) * 100))
        else:
            score = None

        axes_json = {
            "scope": SCOPE,
            "signals": signals,
            "available_signals": available,
            "hits": hits,
            "structure_missing": structure_missing,
            "score_capped": bool(hits) and structure_missing,
            "sample_days": len(series),
            "same_direction_today": healthy,
            "verdict_basis": (
                "命中信号" if hits else ("资金涨幅仍同向" if healthy else "无命中且不同向")
            ),
        }
        evidence_json = {
            "scope": SCOPE,
            "trade_date": day,
            "upstream_mainline": {
                "id": event.get("id"),
                "dedup_key": event.get("dedup_key"),
                "verdict": event.get("verdict"),
            },
            "sector_row": series[-1],
            "series": series[-min(len(series), EBB_WINDOW_DAYS):],
            "pool_today": {
                "limit_up": (today_agg.get(key) or {}).get("limit_up"),
                "broken": (today_agg.get(key) or {}).get("broken"),
                "seal_ratio_mean": _divergence_of(today_agg.get(key))[0],
                "broken_rate": _divergence_of(today_agg.get(key))[1],
            },
            "pool_prev": {
                "limit_up": (prev_agg.get(key) or {}).get("limit_up"),
                "broken": (prev_agg.get(key) or {}).get("broken"),
                "seal_ratio_mean": _divergence_of(prev_agg.get(key))[0],
                "broken_rate": _divergence_of(prev_agg.get(key))[1],
            },
            "structure": structure_rows.get(code),
            "sample_days": len(series),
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
    return output


def compute_ebb(
    trade_date: str,
    mainline_events: list[dict] | None = None,
    *,
    rows_by_day: dict[str, list[dict]] | None = None,
    pool_by_day: dict[str, list[dict]] | None = None,
    memberships: dict[str, list[dict]] | None = None,
    structure_rows: dict[str, dict] | None = None,
) -> list[dict]:
    """退潮判定；不传数据时从台账与 ``kl_reader`` 读取。"""
    day = str(trade_date or "")[:10]
    if mainline_events is None or rows_by_day is None:
        loaded = _load_inputs(day)
        if loaded is None:
            return []
        mainline_events = loaded["mainline_events"]
        rows_by_day = loaded["rows_by_day"]
        pool_by_day = loaded["pool_by_day"]
        memberships = loaded["memberships"]
    return _compute(
        day,
        mainline_events,
        rows_by_day,
        pool_by_day or {},
        memberships=memberships,
        structure_rows=structure_rows,
    )


# ---------------------------------------------------------------- 取数与落账
def _load_inputs(trade_date: str) -> dict | None:
    day = str(trade_date or "")[:10]
    if not day:
        return None
    try:
        mainlined = prediction_store.list_events(
            kind="sector_mainline",
            verdict="主线",
            date_from=day,
            date_to=day,
            page_size=500,
        )
    except Exception as exc:  # noqa: BLE001 - 台账读取失败按无主线处理
        log.warning("退潮判定：读取主线台账失败（按无主线处理）：%s", type(exc).__name__)
        return None
    events = [
        item
        for item in mainlined.get("items") or []
        if item.get("status", "active") == "active"
    ]
    if not events:
        log.info("退潮判定：当日无主线板块，跳过（不写状态行）: %s", day)
        return None

    try:
        start = (date.fromisoformat(day) - timedelta(days=EBB_WINDOW_DAYS)).isoformat()
    except ValueError:
        start = day
    rows = kl_reader.sector_daily_between(start, day)
    rows_by_day: dict[str, list[dict]] = {}
    for row in rows:
        key = str(row.get("trade_date") or "")[:10]
        if key:
            rows_by_day.setdefault(key, []).append(row)
    if not rows_by_day:
        log.warning("退潮判定：sector_daily 序列为空，跳过（不写状态行）: %s", day)
        return None

    pool_rows = kl_reader.limit_pool_daily_series(start, day)
    pool_by_day: dict[str, list[dict]] = {}
    for row in pool_rows:
        key = str(row.get("trade_date") or "")[:10]
        if key:
            pool_by_day.setdefault(key, []).append(row)
    codes = sorted(
        {
            str(row.get("code"))
            for row in pool_rows
            if row.get("code")
        }
    )
    memberships = (
        stock_store.list_sector_memberships(codes, limit=MEMBERSHIP_LIMIT)
        if codes
        else {}
    )
    return {
        "mainline_events": events,
        "rows_by_day": rows_by_day,
        "pool_by_day": pool_by_day,
        "memberships": memberships,
    }


def judge_and_persist(trade_date: str) -> dict:
    """读主线台账与底座序列 → 判定 → 写台账；无主线/无序列不写行。"""
    day = str(trade_date or "")[:10]
    loaded = _load_inputs(day)
    if loaded is None:
        return {"persisted": 0, "skipped": 0, "reason": "无主线板块或上游无数据"}
    rows = _compute(
        day,
        loaded["mainline_events"],
        loaded["rows_by_day"],
        loaded["pool_by_day"],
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
