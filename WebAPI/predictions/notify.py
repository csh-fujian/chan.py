"""把 Phase 4 状态判定转成通知（Phase 4 Task 4.5）。

只发**当日新判定**（``status='active'``、``trade_date=当日``、非 backfilled），
走既有 ``notifier.notify``（永不抛出、单渠道失败隔离），不在本模块直接调用渠道。

🔴 约束：

- 去重：``event_key = f"{event_type}:{sector_code}:{trade_date}"``，发前查
  ``route_store.has_ok_delivery(event_key, today_only=False)``。
  **必须查全部历史而不是只看今天**（m1）：``event_key`` 已含 ``trade_date``，
  「同一事件是否已成功投递过」与投递发生在哪一天无关；``today_only=True`` 会让
  跨零点重跑（如 00:30 补跑前一交易日）把同一事件**再推一遍**。依赖
  ``notify_delivery`` 上的 ``idx_notify_delivery_event_key`` 索引，否则每个事件
  一次全表扫描。
- **退潮优先**：同一板块同日既有主线又有**退潮预警**时，只发退潮（避免两条互相
  矛盾的推送）。「上涨中继 / 无退潮信号」不是退潮信号，**不得**压掉主线推送。
- **只推送需要人看的状态**（``NOTIFY_VERDICTS``）：4.1 的预筛保留约八成板块
  （实测 2026-12-11 保留 861/1072），若把「非主线 / 潜伏 / 拉高出货 / 一致 /
  上涨中继 / 无退潮信号」也群发，日终会刷出数百条通知——与「sector_flow 每日
  上千行不群发」的同一条理由。这些状态仍**照常落台账**，只是不自动推送。
- 文案红线：只写「状态判定 + 证据强度」，不写「推荐买入」「满仓」「必涨」；
  每条附 ``DISCLAIMER``，退潮/分歧类明确「这是状态判定，不构成投资建议」。
- Phase 3 的 ``prediction.market_sentiment`` / ``prediction.sector_flow`` 只登记
  路由（Task 4.5 的接口契约），**不在本模块自动群发**：sector_flow 每日上千行，
  自动推送会变成刷屏。需要时由路由/人工触发。
"""

from __future__ import annotations

import logging

from ..disclaimer import DISCLAIMER
from ..notify import notifier, route_store
from . import prediction_store
from .kinds import PREDICTION_KINDS
from .kinds import VERDICTS as _KIND_VERDICTS

log = logging.getLogger("predictions.notify")

#: 自动推送的 kind（Phase 4 的三个板块级判定 + Phase 3 的市场情绪）。
#: **``sector_flow`` 不在自动列表**：每日上千行，群发会刷屏；需要时用
#: :func:`notify_kind` 手动推送（可只推前 N 个板块）。
#: 退潮优先于主线。
NOTIFY_KINDS = (
    "market_sentiment",
    "sector_ebb",
    "sector_mainline",
    "sector_divergence",
)

KIND_EVENT = {
    "market_sentiment": "prediction.market_sentiment",
    "sector_flow": "prediction.sector_flow",
    "sector_mainline": "prediction.sector_mainline",
    "sector_ebb": "prediction.sector_ebb",
    "sector_divergence": "prediction.sector_divergence",
}

#: 各 kind 允许自动推送的 verdict（从 ``kinds.VERDICTS`` 解包，避免与注册表漂移）。
#: 其余 verdict 只写台账、不群发。
_MAINLINE, _LATENT, _DISTRIBUTION, _MAINLINE_NONE = _KIND_VERDICTS["sector_mainline"]
_EBB, _RELAY, _EBB_NONE = _KIND_VERDICTS["sector_ebb"]
_CONSISTENT, _ENTERING, _TO_CONSENSUS, _TO_EBB = _KIND_VERDICTS["sector_divergence"]

NOTIFY_VERDICTS: dict[str, frozenset[str]] = {
    # 情绪只推四个可操作状态；「不明确 / 样本不足」只写台账，不打扰人。
    "market_sentiment": frozenset({"升温", "高潮", "退潮", "冰点"}),
    "sector_mainline": frozenset({_MAINLINE}),
    "sector_ebb": frozenset({_EBB}),
    "sector_divergence": frozenset({_ENTERING, _TO_CONSENSUS, _TO_EBB}),
}

#: 手动推送（``notify_kind``）允许的 verdict；不参与自动群发。
MANUAL_VERDICTS: dict[str, frozenset[str]] = {
    "sector_flow": frozenset({"流入", "流出"}),
}

#: 文案前缀，避免把「状态判定」写成买卖建议。
_KIND_TAG = {
    "market_sentiment": "情绪",
    "sector_mainline": "主线",
    "sector_ebb": "退潮",
    "sector_divergence": "分歧",
}


def _events(trade_date: str, kinds: tuple[str, ...] = NOTIFY_KINDS) -> list[dict]:
    """读当日指定类别的 active 事件（失败开放，逐 kind 隔离）。"""
    events: list[dict] = []
    for kind in kinds:
        try:
            page = prediction_store.list_events(
                kind=kind,
                status="active",
                date_from=trade_date,
                date_to=trade_date,
                page_size=1000,
            )
        except Exception as exc:  # noqa: BLE001 - 某一类读取失败不影响其他类
            log.warning("读取 %s 判定失败（跳过该类）: %s", kind, type(exc).__name__)
            continue
        for item in page.get("items") or []:
            if item.get("backfilled"):
                continue
            if str(item.get("trade_date") or "")[:10] != trade_date:
                continue
            events.append(item)
    return events


def _target_label(item: dict) -> str:
    """通知标题里的标的：市场级 → 「全市场」，板块级 → 板块名，其余 → 代码。"""
    if str(item.get("target_type") or "") == "market":
        return "全市场"
    evidence = item.get("evidence_json") or {}
    row = evidence.get("sector_row") or {}
    return str(row.get("sector_name") or item.get("target_key") or "")


def _evidence_line(kind: str, axes: dict) -> str:
    if kind == "market_sentiment":
        indicators = axes.get("indicators") or {}
        parts = []
        for label, key in (
            ("涨停", "limit_up_count"),
            ("跌停", "limit_down_count"),
            ("连板高度", "max_streak"),
            ("炸板率", "broken_rate"),
            ("封成比", "seal_ratio_mean"),
        ):
            value = indicators.get(key)
            if value is None:
                continue
            if key == "broken_rate":
                parts.append(f"{label} {float(value) * 100:.1f}%")
            else:
                parts.append(f"{label} {float(value):g}")
        samples = axes.get("samples")
        line = "；".join(parts) or "证据不足"
        if samples:
            line += f"（窗口 {int(samples)} 个交易日）"
        return line
    if kind == "sector_mainline":
        raw = axes.get("raw") or {}
        parts = []
        if raw.get("net_inflow") is not None:
            parts.append(f"净流入 {raw['net_inflow']}")
        if raw.get("change_pct") is not None:
            parts.append(f"当日涨幅 {raw['change_pct']}%")
        if raw.get("cluster_limit_up") is not None:
            parts.append(f"板块内涨停 {raw['cluster_limit_up']} 家")
        if axes.get("structure_missing"):
            parts.append("结构轴缺失（权重已按剩余轴归一）")
        return "；".join(parts) or "证据不足"
    if kind == "sector_ebb":
        hits = axes.get("hits") or []
        line = "命中信号：" + ("、".join(hits) if hits else "无")
        if axes.get("structure_missing"):
            line += "；结构轴缺失（置信度已封顶）"
        return line
    basis = str(axes.get("verdict_basis") or "无明确依据")
    if axes.get("auction_missing"):
        basis += "；竞价数据缺失（已降级）"
    return basis


def _body(item: dict) -> str:
    kind = str(item.get("kind") or "")
    axes = item.get("axes_json") or {}
    score = item.get("score")
    qual = item.get("qual")
    strength = ""
    if score is not None:
        strength = f"（{qual or '证据强度'}，{score}/100）"
    lines = [
        f"状态：{item.get('verdict')}{strength}",
        _evidence_line(kind, axes),
        "这是状态判定，不构成投资建议。",
        f"{DISCLAIMER}。",
    ]
    return "\n".join(line for line in lines if line)


def _title(item: dict) -> str:
    kind = str(item.get("kind") or "")
    tag = _KIND_TAG.get(kind, "判定")
    label = PREDICTION_KINDS.get(kind, {}).get("label") or kind
    return f"[{tag}] {_target_label(item)} · {label}"


def notify_predictions(trade_date: str) -> dict:
    """发当日新判定通知（自动范围见 ``NOTIFY_KINDS``）。

    返回 ``{"sent": int, "skipped": int}``（永不抛出）。
    """
    day = str(trade_date or "")[:10]
    if not day:
        return {"sent": 0, "skipped": 0}
    return _deliver(_events(day), day)


def notify_kind(trade_date: str, kind: str, limit: int | None = None) -> dict:
    """**手动**推送某一类当日判定（给 ``sector_flow`` 这类不自动群发的 kind 用）。

    ``limit`` 只对板块级 kind 生效：按 ``|net_inflow|`` 降序取前 N 条
    （``market_sentiment`` 每天只有一行，忽略 limit）。仍走同一去重与免责文案，
    不发「不明确 / 样本不足」等不可操作状态。
    """
    day = str(trade_date or "")[:10]
    if not day:
        return {"sent": 0, "skipped": 0}
    events = _events(day, kinds=(kind,))
    # 先按可推送 verdict 过滤，再取前 N：``limit`` 的语义应是「最多发 N 条」，
    # 不能先截断再丢掉一半。
    allowed = NOTIFY_VERDICTS.get(kind) or MANUAL_VERDICTS.get(kind) or frozenset()
    events = [item for item in events if item.get("verdict") in allowed]
    if limit and kind != "market_sentiment":
        try:
            top = max(1, int(limit))
        except (TypeError, ValueError):
            top = 1

        def _abs_inflow(item: dict) -> float:
            value = (item.get("axes_json") or {}).get("net_inflow")
            return abs(float(value)) if isinstance(value, (int, float)) else -1.0

        events = sorted(events, key=_abs_inflow, reverse=True)[:top]
    return _deliver(events, day)


def _deliver(events: list[dict], day: str) -> dict:
    """投递一批事件（共用去重/退潮优先/免责文案）；``notify_predictions`` 与
    ``notify_kind`` 都走这里。"""
    if not events:
        return {"sent": 0, "skipped": 0}

    # 只把「退潮预警」当作退潮信号：上涨中继 / 无退潮信号不是退潮，
    # 不能压掉同板块的主线推送（否则每个主线板块都有一条 ebb 行，主线永不推送）。
    ebb_codes = {
        str(item.get("target_key"))
        for item in events
        if item.get("kind") == "sector_ebb"
        and item.get("verdict") in NOTIFY_VERDICTS["sector_ebb"]
    }

    sent = 0
    skipped = 0
    for item in events:
        kind = str(item.get("kind") or "")
        code = str(item.get("target_key") or "")
        event_type = KIND_EVENT.get(kind)
        if event_type is None or not code:
            skipped += 1
            continue
        # 只推送需要人看的状态；其余只写台账（避免日终刷屏）。
        allowed = NOTIFY_VERDICTS.get(kind) or MANUAL_VERDICTS.get(kind) or frozenset()
        if item.get("verdict") not in allowed:
            skipped += 1
            continue
        # 退潮优先：同板块同日只发退潮，避免两条互相矛盾。
        if kind == "sector_mainline" and code in ebb_codes:
            skipped += 1
            continue
        event_key = f"{event_type}:{code}:{day}"
        try:
            # today_only=False：event_key 已含 trade_date，查全部历史才是
            # 「同一事件是否已投递过」；只看今天会让跨零点重跑重复推送（m1）。
            if route_store.has_ok_delivery(event_key, today_only=False):
                log.info("通知 %s 已成功投递过，跳过", event_key)
                skipped += 1
                continue
        except Exception as exc:  # noqa: BLE001 - 去重失败继续推送
            log.warning("通知去重检查失败（继续推送）: %s", type(exc).__name__)

        message = notifier.Message(
            event_type=event_type,
            title=_title(item),
            body=_body(item)[:2000],
            ref_type="prediction_event",
            ref_id=item.get("id"),
            context={
                "event_key": event_key,
                "trade_date": day,
                "kind": kind,
                "target_key": code,
                "format": "markdown",
            },
        )
        try:
            records = notifier.notify(message) or []
        except Exception as exc:  # noqa: BLE001 - notify 约定不抛，双保险
            log.warning("通知投递异常（忽略）: %s", type(exc).__name__)
            records = []
        if any(
            isinstance(record, dict) and record.get("status") == "ok"
            for record in records
        ):
            sent += 1
        else:
            skipped += 1
    return {"sent": sent, "skipped": skipped}
