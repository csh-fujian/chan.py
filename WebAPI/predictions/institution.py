# -*- coding: utf-8 -*-
"""机构行为代理（Phase 6 Task 6.2）。

**定位**：这是一个**弱可行**的状态判定——龙虎榜只能看到「机构席位」这一层，
看不到机构身份；因此本模块**只输出可验证的客观数字**（机构席位买入额、
卖出额、净买入额、倍数、基线天数、席位行数），**不做任何主体归因**。

数据源与口径（以 ``_raw/实测记录-龙虎榜.md`` 为准）：

- 只用 ``/hilh/xwmx/``（机构席位成交明细），金额单位**万元**；
- ``/hilh/jgxw/``（机构席位追踪）的 ``be/se/ende`` 实测不可信（``be`` 恒 0、
  ``ende != be - se``、与 ``xwmx`` 对不上账），**不采用**；
- 接口没有历史回补通道，只能每日累积；初始阶段大量 ``样本不足`` 是预期行为。

判定规则（阈值模块常量 + env 覆盖，不写死绝对金额）：

- 基线 = 该股在 ``[trade_date - 窗口, trade_date)`` 内**有数据**的最近
  ``INSTITUTION_BASELINE_DAYS`` 个交易日净买入额（日期集合取全表最近 N 个
  有数据日，再与该股取交集——低频上榜股因此可能长期样本不足）；
- 基线交易日数 < ``INSTITUTION_MIN_BASELINE_DAYS`` → ``样本不足``；
- 基线均值 > 0 且当日净买入 > 0 且 ``当日 / 基线均值 >= INSTITUTION_SURGE_MULTIPLE``
  → ``机构席位净买入突增``；其余 → ``无异常``；
- 基线均值 <= 0 时**不判突增**（没有正向基线就不能说「突增」），``multiple=None``；
- 基线为极小正值时倍数会很大：这是相对该股自身历史的放大，倍数只用于解释，
  判定同时要求当日净买入 > 0（计划要求不写死绝对金额，故不设绝对门槛）。

只有 ``突增`` 写入 ``prediction_event``（``无异常``/``样本不足`` 只进任务统计），
因此 ``institution_proxy`` 的 ``evaluable=True`` 不会把无意义事件当成买入预测
去评估。

红线：模块源码、prompt 与输出里都不出现 ``disclaimer.FORBIDDEN_WORDS`` 中的
任何词；``tests/WebAPI/predictions/test_institution.py`` 用护栏扫描钉住。
"""

from __future__ import annotations

import logging
import os
from datetime import date, timedelta
from statistics import fmean

from ..signals import kl_reader
from . import prediction_store
from .kinds import PREDICTION_KINDS

log = logging.getLogger("predictions.institution")

KIND = "institution_proxy"
VERDICT_SURGE = "机构席位净买入突增"
VERDICT_NORMAL = "无异常"
VERDICT_INSUFFICIENT = "样本不足"
SOURCE = "mairui_xwmx"


def _env_int(name: str, default: int) -> int:
    """读正整数 env；非法/缺失回退默认值（阈值不写死在调用点）。"""
    try:
        value = int(str(os.environ.get(name, "")).strip())
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


def _env_float(name: str, default: float) -> float:
    """读正浮点 env；非法/缺失回退默认值。"""
    try:
        value = float(str(os.environ.get(name, "")).strip())
    except (TypeError, ValueError):
        return default
    return value if value > 0 else default


#: 基线最多取最近 N 个有数据的交易日（env ``INSTITUTION_BASELINE_DAYS``）。
BASELINE_DAYS = _env_int("INSTITUTION_BASELINE_DAYS", 5)
#: 基线最少需要多少个交易日，否则判「样本不足」（env ``INSTITUTION_MIN_BASELINE_DAYS``）。
MIN_BASELINE_DAYS = _env_int("INSTITUTION_MIN_BASELINE_DAYS", 3)
#: 突增倍数门槛（env ``INSTITUTION_SURGE_MULTIPLE``）。
SURGE_MULTIPLE = _env_float("INSTITUTION_SURGE_MULTIPLE", 2.0)
#: 基线窗口的自然日冗余（每交易日按 3 个自然日估算，覆盖周末/节假日）。
_CALENDAR_DAYS_PER_TRADE_DAY = 3


def _shift_days(day: str, days: int) -> str:
    return (date.fromisoformat(str(day)[:10]) + timedelta(days=days)).isoformat()


def _round(value: float | None, digits: int = 2) -> float | None:
    return None if value is None else round(float(value), digits)


def _aggregate(rows: list[dict]) -> dict[str, dict[str, dict]]:
    """把明细行聚合成 ``by_date[date][code] = {net, buy, sell, seats}``。

    同一笔成交会以多个 ``type`` 标签重复出现（采集端已按「金额相同」折叠，
    见 ``_raw/实测记录-龙虎榜.md`` §2.5）。这里再做一层防御性去重：同股同日
    **金额完全相同**的行只算一次，避免历史数据/外部写入造成双计；金额不同
    的多行才相加（真实的多笔席位成交）。缺 ``buy``/``sell`` 的行跳过，不把
    缺失伪装成 0。
    """
    by_date: dict[str, dict[str, dict]] = {}
    seen: dict[str, dict[str, set]] = {}
    for row in rows:
        trade_date = str(row.get("trade_date") or "")[:10]
        code = str(row.get("code") or "")
        net = row.get("net_amount")
        buy = row.get("buy_amount")
        sell = row.get("sell_amount")
        if not trade_date or not code or net is None or buy is None or sell is None:
            continue
        view = (float(buy), float(sell))
        stock_seen = seen.setdefault(trade_date, {}).setdefault(code, set())
        if view in stock_seen:
            continue
        stock_seen.add(view)
        bucket = by_date.setdefault(trade_date, {}).setdefault(
            code, {"net": 0.0, "buy": 0.0, "sell": 0.0, "seats": 0}
        )
        bucket["net"] += float(net)
        bucket["buy"] += float(buy)
        bucket["sell"] += float(sell)
        bucket["seats"] += 1
    return by_date


def _today_raw(rows: list[dict], day: str) -> dict[str, list[dict]]:
    """当日每条明细的原始快照（证据可追溯）。"""
    raw: dict[str, list[dict]] = {}
    for row in rows:
        if str(row.get("trade_date") or "")[:10] != day:
            continue
        code = str(row.get("code") or "")
        if not code:
            continue
        raw.setdefault(code, []).append(
            {
                "seat_type": row.get("seat_type"),
                "buy_amount": row.get("buy_amount"),
                "sell_amount": row.get("sell_amount"),
                "net_amount": row.get("net_amount"),
            }
        )
    for items in raw.values():
        items.sort(key=lambda item: (item["seat_type"] is None, item["seat_type"]))
    return raw


def compute_institution_proxy(
    trade_date: str, *, seats: list[dict] | None = None
) -> list[dict]:
    """算出某日的机构行为代理判定（每只有机构席位数据的股票一行）。

    ``seats`` 可注入（测试用）；缺省经 ``kl_reader.institution_seats`` 读取
    ``institution_seat_daily``。无数据/库不可用时返回 ``[]``（失败开放）。
    """
    day = str(trade_date)[:10]
    if seats is None:
        window = (max(BASELINE_DAYS, MIN_BASELINE_DAYS) + 1)
        start = _shift_days(day, -window * _CALENDAR_DAYS_PER_TRADE_DAY)
        seats = kl_reader.institution_seats(start, day)
    if not seats:
        log.debug("机构席位明细为空（%s），不产出判定", day)
        return []

    by_date = _aggregate(seats)
    today = by_date.get(day) or {}
    if not today:
        log.debug("机构席位明细无 %s 当日数据，不产出判定", day)
        return []

    baseline_dates = [d for d in sorted(by_date) if d < day][-BASELINE_DAYS:]
    raw_today = _today_raw(seats, day)
    rows: list[dict] = []

    for code in sorted(today):
        current = today[code]
        baseline: list[float] = []
        used_dates: list[str] = []
        for baseline_date in baseline_dates:
            record = by_date[baseline_date].get(code)
            if record is not None:
                baseline.append(record["net"])
                used_dates.append(baseline_date)

        baseline_mean: float | None = None
        multiple: float | None = None
        if len(baseline) < MIN_BASELINE_DAYS:
            verdict = VERDICT_INSUFFICIENT
        else:
            baseline_mean = fmean(baseline)
            if baseline_mean > 0 and current["net"] > 0:
                multiple = current["net"] / baseline_mean
            verdict = (
                VERDICT_SURGE
                if multiple is not None and multiple >= SURGE_MULTIPLE
                else VERDICT_NORMAL
            )

        axes = {
            "net_amount": _round(current["net"]),
            "buy_amount": _round(current["buy"]),
            "sell_amount": _round(current["sell"]),
            "seat_rows": current["seats"],
            "baseline_days": len(baseline),
            "baseline_net_mean": _round(baseline_mean),
            "multiple": _round(multiple),
            "threshold_multiple": SURGE_MULTIPLE,
            "unit": "万元",
            "source": SOURCE,
            # 弱判定：数字是观测值，「突增」是阈值推断，不是主体归因。
            "proxy": True,
        }
        evidence = {
            "trade_date": day,
            "baseline_dates": used_dates,
            "baseline_nets": [_round(value) for value in baseline],
            "today_rows": raw_today.get(code, []),
            "params": {
                "baseline_days": BASELINE_DAYS,
                "min_baseline_days": MIN_BASELINE_DAYS,
                "surge_multiple": SURGE_MULTIPLE,
            },
        }
        rows.append(
            {
                "kind": KIND,
                "target_type": "stock",
                "target_key": code,
                "trade_date": day,
                "verdict": verdict,
                "dedup_key": f"{KIND}:stock:{code}:{day}",
                "axes_json": axes,
                "evidence_json": evidence,
            }
        )
    return rows


def judge(trade_date: str) -> dict:
    """日终步骤：算当日判定并**只把「突增」写入** ``prediction_event``。

    返回紧凑统计供 ``task_run`` 记录；``persisted=False`` 表示 PG 不可用，
    不抛异常（与其它预测步骤同口径）。注意用 :func:`upsert_many` 而非
    ``upsert_kind``：后者会把首批标为 ``backfilled``，而本判定不是历史回填。
    当日无突增时返回带 ``skipped`` 的统计（任务记为 skipped，不是失败）。
    """
    trade_date = str(trade_date)[:10]
    rows = compute_institution_proxy(trade_date)
    if not rows:
        return {"skipped": "无机构席位数据"}

    verdicts: dict[str, int] = {}
    for row in rows:
        verdicts[row["verdict"]] = verdicts.get(row["verdict"], 0) + 1

    # 只落「突增」：无异常/样本不足写进台账会产生大量无意义事件，且
    # ``evaluable=True`` 后会被 T+N 评估当成买入预测（口径污染）。
    surges = [row for row in rows if row["verdict"] == VERDICT_SURGE]
    if not surges:
        return {
            "rows": len(rows),
            "verdicts": verdicts,
            "skipped": "当日无机构席位净买入突增",
        }

    stored = prediction_store.upsert_many(surges)
    return {
        "rows": len(rows),
        "surges": len(surges),
        "verdicts": verdicts,
        "added": len(stored.get("added") or []),
        "updated": stored.get("updated") or 0,
        "persisted": bool(stored.get("persisted")),
    }


# 注册表一致性在导入时自检：kind 必须已在 PREDICTION_KINDS 登记，否则
# 台账写入能成功但评估/前端无法识别类别。
if KIND not in PREDICTION_KINDS:  # pragma: no cover - 防御性断言
    raise RuntimeError(f"{KIND} 未在 PREDICTION_KINDS 注册")
