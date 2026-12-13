"""板块资金方向与持续性判定（Phase 3 Task 3.4）。

每个板块一行 ``prediction_event``（``kind='sector_flow'``），只读 Phase 2 已落库的
``sector_daily``（**不逐股发请求**，聚合全部在库内完成）。

``axes_json`` 字段与缺失语义：

============================  ==========================================  ==========================
键                            判据                                        缺失时
============================  ==========================================  ==========================
``direction``                 当日 ``net_inflow`` 正负                    ``None``（0/缺失）
``net_inflow`` / ``rate``     ``sector_daily`` 当日值                    ``None``
``streak_days``               连续净流入天数（从序列回溯，今天起算）      ``None``（历史不足 2 天）
``concentration``             前 N 板块净流入 / 同类型净流入绝对值之和    ``None``（分母为 0）
``main_retail_divergence``    板块内个股「主力净流入+散户净流出」占比      ``None``（拿不到成分股）
==================================  ==========================================  ======================

🔴 关键约束：

- ``sector_daily`` **无历史可回补** → 历史不足时 ``streak_days`` 必须是
  ``None``，不得用 0/1 冒充；若连涨/连跌一直延伸到窗口起点，``streak_capped``
  标为 ``True``（真实天数可能更长，但已知天数照实报）。
- ``main_retail_divergence`` 需要板块成分股映射（东财 ``BK####`` → 个股），当前
  没有可靠映射（``gn_*`` 只有 214 个概念，``.BKZS``-only 概念拿不到成分）→
  **该键为 ``None`` 时板块行仍要写**；等 Phase 4/7 接线后再填。
- 资金流约 30 分钟滞后：只做**日频**判定，不得用于分钟级择时。
- 上游读取失败（当日无板块行）**既不写 ``prediction_event`` 也不写
  ``prediction_sync_state``**（``signals/sync.py`` 的教训）。
"""

from __future__ import annotations

import logging
import os
from datetime import date, timedelta

from ..bsp_grade import _GRADES
from ..signals import kl_reader
from . import prediction_store

log = logging.getLogger("predictions.sector_flow")

KIND = "sector_flow"
MARKET = "cn"
SCOPE = "sector"

#: 连续净流入回溯天数（交易日）；序列不足 2 天时 streak 为 None。
SECTOR_FLOW_STREAK_DAYS = int(os.environ.get("SECTOR_FLOW_STREAK_DAYS", "10"))
#: 集中度：前 N 名净流入板块（按同一 ``sector_type`` 分组）。
SECTOR_FLOW_TOP_N = int(os.environ.get("SECTOR_FLOW_TOP_N", "10"))
#: 证据强度分位的最小样本数（不足则 ``score=None``，不硬给强度）。
SECTOR_FLOW_MIN_SCORE_SAMPLES = int(
    os.environ.get("SECTOR_FLOW_MIN_SCORE_SAMPLES", "10")
)
#: 主力散户背离的最小有效成分股数：1~2 只时「占比」没有板块含义，写 None。
SECTOR_FLOW_MIN_MEMBERS = int(os.environ.get("SECTOR_FLOW_MIN_MEMBERS", "3"))

VERDICT_INFLOW = "流入"
VERDICT_OUTFLOW = "流出"
VERDICT_UNCLEAR = "不明确"

#: 定性档（与 ``bsp_grade._GRADES`` 同一套措辞，只取词不取建议文案）。
_QUAL_WORDS = tuple((lower, grade) for lower, grade, _advice in _GRADES)


# ---------------------------------------------------------------- 纯函数
def _num(value) -> float | None:
    """数值化；缺失/非法/NaN 一律 None。"""
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number:
        return None
    return number


def _quality(score: int | None) -> str | None:
    if score is None:
        return None
    for lower, word in _QUAL_WORDS:
        if score >= lower:
            return word
    return _QUAL_WORDS[-1][1]


def direction_of(row: dict) -> str | None:
    """净流入为正 → 流入；为负 → 流出；0/缺失 → None（不硬给方向）。"""
    value = _num(row.get("net_inflow"))
    if value is None or value == 0:
        return None
    return VERDICT_INFLOW if value > 0 else VERDICT_OUTFLOW


def _series_of(history: list[dict] | None) -> list[dict]:
    """按 ``trade_date`` 升序（缺日期的行丢弃）。"""
    rows = [row for row in (history or []) if row.get("trade_date")]
    return sorted(rows, key=lambda row: str(row.get("trade_date")))


def streak_days(row: dict, history: list[dict]) -> tuple[int | None, bool]:
    """连续净流入天数（今天起往回数）与「是否被历史窗口截断」。

    - 序列（含今天）不足 2 天 → ``(None, False)``：无法判断连续性；
    - 今天净流入缺失 → ``(None, False)``；今天 <= 0 → ``(0, False)``；
    - 一直正到窗口起点 → 计数照实报，``capped=True``（真实天数可能更长）。
    """
    series = _series_of(history)
    today = _num(row.get("net_inflow"))
    if today is None or len(series) < 2:
        return None, False
    if today <= 0:
        return 0, False
    count = 0
    for item in reversed(series):
        value = _num(item.get("net_inflow"))
        if value is None or value <= 0:
            break
        count += 1
    return count, count == len(series)


def concentration(rows: list[dict], top_n: int | None = None) -> float | None:
    """前 N 名净流入合计 / 同组净流入绝对值之和；分母为 0 → None。"""
    limit = max(1, int(top_n or SECTOR_FLOW_TOP_N))
    values = [value for value in (_num(row.get("net_inflow")) for row in rows) if value is not None]
    denominator = sum(abs(value) for value in values)
    if denominator <= 0:
        return None
    positives = sorted((value for value in values if value > 0), reverse=True)[:limit]
    if not positives:
        return None
    return sum(positives) / denominator


def main_retail_divergence(
    members: list[dict] | None, min_members: int | None = None
) -> float | None:
    """板块内个股「主力净流入 且 散户净流出」的占比；样本不足/无成分 → None。

    ``min_members`` 默认 ``SECTOR_FLOW_MIN_MEMBERS``（3）：只有 1~2 只成分股
    时「占比」只是个股状态，不是板块口径，宁可不给。
    """
    threshold = max(1, int(min_members or SECTOR_FLOW_MIN_MEMBERS))
    valid = 0
    diverged = 0
    for row in members or []:
        main = _num(row.get("main_net_inflow"))
        retail = _num(row.get("retail_net_inflow"))
        if main is None or retail is None:
            continue
        valid += 1
        if main > 0 and retail < 0:
            diverged += 1
    if valid < threshold:
        return None
    return diverged / valid


def _score(row: dict, history: list[dict]) -> int | None:
    """证据强度：当日净流入率在本板块历史中的分位（方向化后 ×100）。

    分位样本不足 ``SECTOR_FLOW_MIN_SCORE_SAMPLES`` → None（不硬给强度）。
    """
    current = _num(row.get("net_inflow_rate"))
    values = [
        value
        for value in (
            _num(item.get("net_inflow_rate")) for item in _series_of(history)
        )
        if value is not None
    ]
    if current is None or len(values) < SECTOR_FLOW_MIN_SCORE_SAMPLES:
        return None
    percentile = sum(1 for value in values if value <= current) / len(values)
    if current < 0:
        percentile = 1.0 - percentile
    return int(round(percentile * 100))


def compute_sector_flow(
    trade_date: str,
    row: dict,
    history: list[dict] | None = None,
    *,
    concentration_value: float | None = None,
    rank_today: int | None = None,
    rank_prev: int | None = None,
    members: list[dict] | None = None,
    coverage: dict | None = None,
) -> dict | None:
    """纯函数：一个板块的当日行 + 历史序列 → 一行 ``PredictionRow``。

    ``history`` 含当日行（由调用方把当日行放进序列）；``members`` 是成分股
    资金流行（拿不到就传 ``None``，对应键写 ``None``，板块行照写）。
    """
    day = str(trade_date or "")[:10]
    code = str(row.get("sector_code") or "")
    if not day or not code:
        return None

    direction = direction_of(row)
    streak, capped = streak_days(row, history or [])
    divergence = main_retail_divergence(members)
    score = _score(row, history or [])
    history_series = _series_of(history)

    axes = {
        "scope": SCOPE,
        "sector_type": row.get("sector_type"),
        "sector_name": row.get("sector_name"),
        "change_pct": _num(row.get("change_pct")),
        "direction": direction,
        "net_inflow": _num(row.get("net_inflow")),
        "net_inflow_rate": _num(row.get("net_inflow_rate")),
        "streak_days": streak,
        "streak_capped": capped,
        "concentration": concentration_value,
        # 同值别名：键名直说「同组集中度」，避免下游误读为「该板块自身集中度」。
        "group_concentration": concentration_value,
        # 集中度是**同 sector_type 组内**的指标（概念与行业不是同一池子），
        # 同组每一行的值相同；标明 scope 防止下游误读为「该板块自身集中度」。
        "concentration_scope": "sector_type",
        "main_retail_divergence": divergence,
        "rank_today": rank_today,
        "rank_prev": rank_prev,
        "rank_scope": "sector_type",
        "rank_change": (
            rank_prev - rank_today
            if rank_prev is not None and rank_today is not None
            else None
        ),
    }
    evidence = {
        "scope": SCOPE,
        "trade_date": day,
        "raw": row,
        "history": {
            "days": len(history_series),
            "max_days": SECTOR_FLOW_STREAK_DAYS,
            "start": str(history_series[0].get("trade_date") or "")[:10]
            if history_series
            else "",
            "end": day,
        },
        "concentration_top_n": SECTOR_FLOW_TOP_N,
        "members_available": bool(members),
        "members_count": len(members or []),
        "members_coverage": coverage or {},
    }
    return {
        "kind": KIND,
        "market": MARKET,
        "target_type": "sector",
        "target_key": code,
        "trade_date": day,
        "verdict": direction or VERDICT_UNCLEAR,
        "score": score,
        "qual": _quality(score),
        "axes_json": axes,
        "evidence_json": evidence,
        "dedup_key": f"{KIND}:sector:{code}:{day}",
    }


# ---------------------------------------------------------------- 取数
def _shift(day: str, offset: int) -> str:
    try:
        return (date.fromisoformat(day[:10]) + timedelta(days=offset)).isoformat()
    except (TypeError, ValueError):
        return ""


def _load_history(trade_date: str) -> list[list[dict]]:
    """近 ``SECTOR_FLOW_STREAK_DAYS`` 个有数据的交易日截面（最近的一天在前）。

    一次区间查询后按 ``trade_date`` 分组（review m5）：此前逐日历日调用
    ``kl_reader.sector_daily`` 会为每天新建一个只读连接（最多 21 次空跑）。
    """
    start = _shift(trade_date, -(SECTOR_FLOW_STREAK_DAYS * 2 + 1))
    if not start:
        return []
    rows = kl_reader.sector_daily_range(start, trade_date)
    grouped: dict[str, list[dict]] = {}
    for row in rows:
        day = str(row.get("trade_date") or "")[:10]
        if not day or day >= trade_date:
            continue
        grouped.setdefault(day, []).append(row)
    ordered = sorted(grouped, reverse=True)[:SECTOR_FLOW_STREAK_DAYS]
    return [grouped[day] for day in ordered]


def _by_code(rows: list[dict]) -> dict[str, dict]:
    return {
        str(row.get("sector_code")): row
        for row in rows or []
        if row.get("sector_code")
    }


def _rank_map(rows: list[dict]) -> dict[str, int]:
    """按 ``net_inflow`` 降序的 1-based 排名（缺失净流入不参与）。"""
    scored = [
        (str(row.get("sector_code")), _num(row.get("net_inflow")))
        for row in rows or []
        if row.get("sector_code")
    ]
    ranked = sorted(
        ((code, value) for code, value in scored if value is not None),
        key=lambda item: item[1],
        reverse=True,
    )
    return {code: index for index, (code, _value) in enumerate(ranked, 1)}


#: 东财板块类型 → PG ``stock_industry.sector_type``（``sector_map`` 的编码）。
_SECTOR_TYPE_TO_INDUSTRY = {"concept": "gn", "csrc_industry": "csrc"}


def _load_members(
    rows: list[dict], trade_date: str
) -> tuple[dict[str, list[dict]], dict]:
    """板块成分股资金流（按**名字**对齐东财板块与 PG 归属）。

    ``sector_daily`` 是东财 ``BK####``，``stock_industry`` 是 ``gn_*``/
    ``hangye_*``，两套编码互不相通，只能按名字精确匹配；``gn``/``csrc`` 未同步
    的库回退到历史 akshare 行（``sector_type IS NULL``）。**拿不到成分股的板块
    仍然写行**（``main_retail_divergence=None``），覆盖率写进 evidence，不假装
    全覆盖。

    返回 ``(成员映射, 覆盖度)``；PG/DuckDB 任一不可用都按空映射处理。
    """
    from .. import stock_store

    names_by_type: dict[str, set[str]] = {}
    for row in rows:
        industry_type = _SECTOR_TYPE_TO_INDUSTRY.get(str(row.get("sector_type")))
        name = str(row.get("sector_name") or "").strip()
        if industry_type and name:
            names_by_type.setdefault(industry_type, set()).add(name)

    codes_by_key: dict[tuple[str, str], list[str]] = {}
    for industry_type, names in names_by_type.items():
        mapping = stock_store.get_codes_by_industry_names(sorted(names), industry_type)
        for name, codes in (mapping or {}).items():
            codes_by_key[(industry_type, name)] = codes

    all_codes = sorted({code for codes in codes_by_key.values() for code in codes})
    flows = kl_reader.money_flow_snapshot(all_codes, trade_date) if all_codes else {}

    members: dict[str, list[dict]] = {}
    for row in rows:
        industry_type = _SECTOR_TYPE_TO_INDUSTRY.get(str(row.get("sector_type")))
        name = str(row.get("sector_name") or "").strip()
        codes = codes_by_key.get((industry_type, name)) if industry_type else None
        flow_rows = [flows[code] for code in (codes or []) if code in flows]
        if flow_rows:
            members[str(row.get("sector_code"))] = flow_rows

    coverage = {
        "boards": len(rows),
        "covered": len(members),
        "codes": len(all_codes),
        "flow_rows": len(flows),
    }
    return members, coverage


# ---------------------------------------------------------------- 读 → 判定 → 落账
def judge_and_persist(trade_date: str) -> dict:
    """读 ``sector_daily`` → 判定 → 写台账（失败开放，不抛异常）。

    - 当日无板块行（读取失败/尚未采集）→ 返回零计数且**不写任何行**；
    - 每条板块行都会写（即使 ``main_retail_divergence`` 为 None）。
    """
    day = str(trade_date or "")[:10]
    if not day:
        return {"persisted": 0, "skipped": 0, "reason": "无日期"}
    today_rows = kl_reader.sector_daily(day)
    if not today_rows:
        log.warning("板块资金判定：sector_daily 无当日数据，跳过（不写状态行）: %s", day)
        return {"persisted": 0, "skipped": 0, "reason": "上游 sector_daily 无数据"}

    history_days = _load_history(day)
    prev_rows = history_days[0] if history_days else []
    prev_by_code = _by_code(prev_rows)
    members_map, coverage = _load_members(today_rows, day)
    # 每个板块的历史序列（升序）；只建一次映射，避免逐板块重复 O(n) 扫描。
    history_by_code: dict[str, list[dict]] = {}
    for day_rows in reversed(history_days):
        for code, item in _by_code(day_rows).items():
            history_by_code.setdefault(code, []).append(item)

    # 集中度与排名按 sector_type 分组（概念与行业不是同一池子）。
    groups: dict[str, list[dict]] = {}
    for row in today_rows:
        groups.setdefault(str(row.get("sector_type") or ""), []).append(row)
    concentration_by_type = {
        key: concentration(rows) for key, rows in groups.items()
    }
    prev_groups: dict[str, list[dict]] = {}
    for row in prev_rows:
        prev_groups.setdefault(str(row.get("sector_type") or ""), []).append(row)
    # 排名与集中度同口径：都在**同 sector_type 组内**排（review m4）。
    rank_today: dict[str, int] = {}
    rank_prev: dict[str, int] = {}
    for key, rows in groups.items():
        rank_today.update(_rank_map(rows))
        rank_prev.update(_rank_map(prev_groups.get(key, [])))

    predictions: list[dict] = []
    for row in today_rows:
        code = str(row.get("sector_code") or "")
        history = [*history_by_code.get(code, []), row]
        prediction = compute_sector_flow(
            day,
            row,
            history,
            concentration_value=concentration_by_type.get(
                str(row.get("sector_type") or "")
            ),
            rank_today=rank_today.get(code),
            rank_prev=rank_prev.get(code) if code in prev_by_code else None,
            members=members_map.get(code),
            coverage=coverage,
        )
        if prediction is not None:
            predictions.append(prediction)

    if not predictions:
        return {"persisted": 0, "skipped": len(today_rows), "reason": "无可判定行"}

    result = prediction_store.upsert_kind(predictions, KIND)
    if not result.get("persisted"):
        return {"persisted": 0, "skipped": len(predictions), "unchanged": 0}
    added = len(result.get("added") or [])
    updated = int(result.get("updated") or 0)
    return {
        # ``persisted`` 只算真正写入的行；同日重跑内容未变时
        # ``added=updated=0``，用 ``unchanged`` 区分「跑成功但无需改」。
        "persisted": added + updated,
        "skipped": 0,
        "unchanged": max(0, len(predictions) - added - updated),
        "backfilled": bool(result.get("backfilled")),
    }
