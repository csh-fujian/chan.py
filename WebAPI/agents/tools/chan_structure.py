# -*- coding: utf-8 -*-
"""
结构类工具 — 股票搜索与缠论结构上下文。

`build_structure_context` 自 `routers/qa.py` 原样迁入（裁剪常量 CTX_* 与
文本格式不变），qa.py 改为 import；Web 问答与企微 agent 共用同一实现。
上下文由 `SECTIONS` 注册表拼装：新增一段只需注册一个 `ContextSection`。
"""

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Callable, Optional

from ... import stock_store
from ...chan_service import get_serialized_chan

log = logging.getLogger("agents.tools.chan_structure")

# 结构注入裁剪上限（design D8.4）
CTX_KLINES = 20
CTX_BI = 10
CTX_SEG = 3
CTX_ZS = 3
CTX_BSP = 5

# 预算单位：1 token 记作 1 个字符。现有裁剪本来以「根数」计量而非真实 token，
# 字符数是确定性上界且无需引入分词器依赖；每段预算 = 裁剪上限 × 单条字符上界。
_CHARS_PER_ENTRY = 100

# 整体注入预算（字符）。**独立于**各段预算之和：新增一段不会同步放大总预算，
# 低优先级段才会在内容变多时真正被裁掉。默认 6 段实际约 2454 字符，远未触顶。
TOTAL_BUDGET_CHARS = 4400

# 单段 / 全量截断标记；预算不足时截断但保留该段（不允许整段消失）。
_TRUNCATED_SUFFIX = "……（已截断）"

_ERROR_TEXT = "数据暂时取不到，请稍后再试。"


@dataclass(frozen=True)
class ContextSection:
    """一段可注册的上下文内容；`render` 返回 None 表示该段无内容，整段跳过。"""

    name: str
    budget_tokens: int
    priority: int
    render: Callable[[dict], Optional[str]]


def _fmt_ts(ms: int) -> str:
    """毫秒 epoch → 本地时间文本。"""
    return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M")


def _fmt_endpoints(item: dict) -> str:
    """笔/线段端点文本：起点 → 终点。"""
    return (
        f"{_fmt_ts(item['begin']['t'])} {item['begin']['v']} → "
        f"{_fmt_ts(item['end']['t'])} {item['end']['v']}"
    )


def _fmt_sure(item: dict) -> str:
    """未确认结构标注。"""
    return "" if item.get("is_sure") else "（未确认）"


def _fmt_kline(k: dict) -> str:
    """单根 K 线摘要：OHLCV + 成交额/换手率（缺失字段整段省略，不写 None/0）。"""
    line = (
        f"  {_fmt_ts(k['timestamp'])} O={k['open']} H={k['high']} "
        f"L={k['low']} C={k['close']} V={k['volume']}"
    )
    for label, key in (("额", "turnover"), ("换手", "turnover_rate")):
        value = k.get(key)
        if value is not None:
            line += f" {label}={value}"
    return line


def _render_endpoints(ctx: dict, key: str, limit: int, title: str) -> Optional[str]:
    """笔/线段段：最近 limit 条端点文本。"""
    rows = [
        f"  {i}. {item['dir']} {_fmt_endpoints(item)} {_fmt_sure(item)}"
        for i, item in enumerate(ctx.get(key, [])[-limit:], 1)
    ]
    if not rows:
        return None
    return "\n".join([title, *rows])


def _render_zones(ctx: dict, key: str, limit: int, title: str) -> Optional[str]:
    """中枢段（笔中枢/线段中枢）：最近 limit 个。"""
    rows = [
        f"  {i}. [{_fmt_ts(z['begin_t'])} → {_fmt_ts(z['end_t'])}] "
        f"ZG={z['high']} ZD={z['low']} 中枢={z['mid']}"
        for i, z in enumerate(ctx.get(key, [])[-limit:], 1)
    ]
    if not rows:
        return None
    return "\n".join([title, *rows])


def _render_klines(ctx: dict) -> Optional[str]:
    rows = [_fmt_kline(k) for k in ctx.get("klines", [])[-CTX_KLINES:]]
    if not rows:
        return None
    return "\n".join(["一、最近K线（OHLC 摘要）:", *rows])


def _render_bi(ctx: dict) -> Optional[str]:
    return _render_endpoints(ctx, "bi", CTX_BI, "二、笔:")


def _render_seg(ctx: dict) -> Optional[str]:
    return _render_endpoints(ctx, "seg", CTX_SEG, "三、线段:")


def _render_zs(ctx: dict) -> Optional[str]:
    return _render_zones(ctx, "zs", CTX_ZS, "四、笔中枢:")


def _render_seg_zs(ctx: dict) -> Optional[str]:
    return _render_zones(ctx, "seg_zs", CTX_ZS, "五、线段中枢:")


def _render_bsp(ctx: dict) -> Optional[str]:
    rows = []
    for i, bsp in enumerate(ctx.get("bsp", [])[-CTX_BSP:], 1):
        kind = "买" if bsp["is_buy"] else "卖"
        types = "/".join(bsp.get("types") or [])
        rows.append(f"  {i}. {kind} {types} @{_fmt_ts(bsp['t'])} 价格={bsp['v']}")
    if not rows:
        return None
    return "\n".join(["六、买卖点:", *rows])


# 默认 6 段：priority 按现有输出顺序递减，新增段注册到此列表即可。
SECTIONS: list[ContextSection] = [
    ContextSection("klines", CTX_KLINES * _CHARS_PER_ENTRY, 60, _render_klines),
    ContextSection("bi", CTX_BI * _CHARS_PER_ENTRY, 50, _render_bi),
    ContextSection("seg", CTX_SEG * _CHARS_PER_ENTRY, 40, _render_seg),
    ContextSection("zs", CTX_ZS * _CHARS_PER_ENTRY, 30, _render_zs),
    ContextSection("seg_zs", CTX_ZS * _CHARS_PER_ENTRY, 20, _render_seg_zs),
    ContextSection("bsp", CTX_BSP * _CHARS_PER_ENTRY, 10, _render_bsp),
]


# ---------------------------------------------------------------------------
# Phase 3 Task 3.5：可选上下文段（情绪 / 个股资金流）
#
# 🔴 新段**绝不进默认 ``SECTIONS``**：``test_context_sections`` 断言默认 6 段
# 逐字不变。它们只在调用方显式传 ``extra_sections`` 时渲染，priority=5 低于
# 结构段（最低 10），预算紧张时先丢新段。数据由 ``build_structure_context``
# 预取到 ``ctx["_sentiment"]`` / ``ctx["_money_flow"]``，预取失败键缺失 →
# render 返回 None → 整段跳过（沿用「每段独立失败」语义）。
# ---------------------------------------------------------------------------

_STATE_DISCLAIMER = "以上为状态判定，不构成投资建议。"
_NO_MONEY_FLOW_TEXT = "暂无资金流数据。"


def _fmt_yi(value) -> str:
    """元 → 「±X.XX亿」；``None`` 显示「暂无」。"""
    if value is None:
        return "暂无"
    return f"{float(value) / 1e8:+.2f}亿"


def _render_sentiment(ctx: dict) -> Optional[str]:
    """市场情绪段：状态 + 关键指标 + 样本数；样本不足时只说明积累进度。"""
    data = ctx.get("_sentiment")
    if not isinstance(data, dict) or not data:
        return None
    axes = data.get("axes_json") if isinstance(data.get("axes_json"), dict) else {}
    evidence = (
        data.get("evidence_json")
        if isinstance(data.get("evidence_json"), dict)
        else {}
    )
    window = (
        evidence.get("window") if isinstance(evidence.get("window"), dict) else {}
    )
    samples = window.get("samples", axes.get("samples"))
    verdict = str(data.get("verdict") or "")
    lines = ["【市场情绪】市场级环境变量，不是个股买卖信号:"]
    if verdict == "样本不足":
        lines.append(
            f"  情绪数据样本不足（已积累 {int(samples or 0)} 个交易日），暂不判定。"
        )
    else:
        score = data.get("score")
        qual = data.get("qual")
        head = f"  状态：{verdict or '未知'}"
        if score is not None:
            head += f"（证据强度 {score}" + (f"·{qual}" if qual else "") + "）"
        lines.append(head)
        indicators = (
            axes.get("indicators")
            if isinstance(axes.get("indicators"), dict)
            else {}
        )
        parts = []
        for key, label, as_pct in (
            ("limit_up_count", "涨停", False),
            ("limit_down_count", "跌停", False),
            ("max_streak", "连板高度", False),
            ("broken_rate", "炸板率", True),
            ("seal_ratio_mean", "封成比均值", False),
        ):
            value = indicators.get(key, axes.get(key))
            if value is None:
                continue
            text = f"{float(value) * 100:.1f}%" if as_pct else f"{float(value):g}"
            parts.append(f"{label} {text}")
        if parts:
            lines.append("  当日：" + "、".join(parts))
        if samples:
            lines.append(f"  滚动窗口样本：{int(samples)} 个交易日")
    lines.append(f"  {_STATE_DISCLAIMER}")
    return "\n".join(lines)


def _sum_last(rows: list[dict], key: str, days: int) -> float | None:
    """最近 ``days`` 行某字段求和；一个有效值都没有 → None（不当 0）。"""
    values = [
        float(row[key])
        for row in rows[-days:]
        if isinstance(row.get(key), (int, float)) and not isinstance(row.get(key), bool)
    ]
    return sum(values) if values else None


def _streak_from_rows(rows: list[dict]) -> int | None:
    """从资金流序列尾部数连续主力净流入天数；序列为空 → None。"""
    if not rows:
        return None
    count = 0
    for row in reversed(rows):
        value = row.get("main_net_inflow")
        if not isinstance(value, (int, float)) or value <= 0:
            break
        count += 1
    return count


def _render_money_flow(ctx: dict) -> Optional[str]:
    """个股资金流段：近 5/20 日主力与散户净流入、连续净流入天数。"""
    data = ctx.get("_money_flow")
    if not isinstance(data, dict):
        return None
    rows = data.get("rows") or []
    lines = ["【资金流】近 5/20 日主力与散户净流入（日频，约 30 分钟滞后）:"]
    if not rows:
        lines.append(f"  {_NO_MONEY_FLOW_TEXT}")
    else:
        lines.append(
            "  主力净流入：近5日 "
            f"{_fmt_yi(_sum_last(rows, 'main_net_inflow', 5))}、近20日 "
            f"{_fmt_yi(_sum_last(rows, 'main_net_inflow', 20))}"
        )
        lines.append(
            "  散户净流入：近5日 "
            f"{_fmt_yi(_sum_last(rows, 'retail_net_inflow', 5))}、近20日 "
            f"{_fmt_yi(_sum_last(rows, 'retail_net_inflow', 20))}"
        )
        latest = rows[-1]
        streak = latest.get("main_streak_days")
        if not isinstance(streak, (int, float)):
            streak = _streak_from_rows(rows)
        if streak is not None:
            lines.append(f"  连续主力净流入天数：{int(streak)}")
        lines.append(f"  数据截至 {latest.get('trade_date') or '未知'}")
    lines.append(f"  {_STATE_DISCLAIMER}")
    return "\n".join(lines)


OPTIONAL_SECTIONS: list[ContextSection] = [
    ContextSection("sentiment", 600, 5, _render_sentiment),
    ContextSection("money_flow", 600, 5, _render_money_flow),
]


def _prefetch_sentiment() -> dict | None:
    """最近一条市场情绪判定（读 ``prediction_event`` 台账；不可用返回 None）。"""
    from ...predictions import sentiment

    return sentiment.latest_event()


def _prefetch_money_flow(code: str) -> dict | None:
    """该股最近 20 日资金流（读 DuckDB；不可用返回空行列表，不算预取失败）。"""
    from ...signals import kl_reader

    return {"rows": kl_reader.money_flow(code, days=20) or []}


def _truncate(text: str, budget: int) -> str:
    """把单段文本截到 ``budget`` 字符内（超限时保留前段并加省略标记）。"""
    if len(text) <= budget:
        return text
    room = budget - len(_TRUNCATED_SUFFIX)
    if room <= 0:
        return text[:max(budget, 0)]
    return text[:room].rstrip() + _TRUNCATED_SUFFIX


def _collect_sections(
    ctx: dict, sections: list[ContextSection] | None = None
) -> list[str]:
    """
    按 priority 由高到低渲染各段：单段异常只跳过该段并记日志。

    ``sections`` 缺省为模块级 ``SECTIONS``（默认 6 段）；调用方传
    ``SECTIONS + extra_sections`` 时只影响本次渲染，**不改模块级注册表**
    （否则默认逐字回归会红）。

    预算两层：
    - 每段先按自己的 ``budget_tokens`` 截断（超限截断并标记，不整段丢弃）；
    - 累计字符超过 ``TOTAL_BUDGET_CHARS`` 时停止追加后续段。
      首个段无条件保留（超总预算则按总预算截断），保证上下文不会因
      单段过长而整体为空（失败开放语义）。
    """
    ordered = sorted(
        sections if sections is not None else SECTIONS,
        key=lambda section: section.priority,
        reverse=True,
    )
    used = 0
    blocks: list[str] = []
    for section in ordered:
        try:
            text = section.render(ctx)
        except Exception:
            log.exception("上下文段 %s 渲染失败，已跳过", section.name)
            continue
        if not text:
            continue
        text = _truncate(text, section.budget_tokens)
        if not blocks:
            # 首段即使超过总预算也保留（截断到总预算），不能返回空串
            blocks.append(_truncate(text, TOTAL_BUDGET_CHARS))
            used = len(blocks[-1])
            continue
        if used + len(text) > TOTAL_BUDGET_CHARS:
            log.warning(
                "上下文总预算用尽（%d/%d 字符），跳过后续段：%s",
                used,
                TOTAL_BUDGET_CHARS,
                section.name,
            )
            break
        blocks.append(text)
        used += len(text)
    return blocks


def build_structure_context(
    code: str,
    period: Optional[str] = None,
    *,
    extra_sections: Optional[list[ContextSection]] = None,
) -> str:
    """
    取 code/period 的缠论结构，按 SECTIONS 注册表分段拼装；取数失败静默返回空串。
    裁剪上限见 CTX_*；is_sure=false 标注「未确认」。

    ``extra_sections`` 非空时（Phase 3 Task 3.5）才预取情绪/资金流数据并追加
    这些段；默认 ``None`` → 输出与 Phase 0 基准逐字一致。预取失败只丢对应键，
    对应段 render 返回 None 自动跳过，不影响结构段。
    """
    try:
        # agent 链路需要成交额/换手率（LLM 上下文）；/api/klines 走默认关，
        # 不为每根 K 线多带两个 float 键。
        data = get_serialized_chan(code, period or "1d", with_trade_metrics=True)
    except Exception:
        return ""

    sections = SECTIONS
    if extra_sections:
        ctx = dict(data) if isinstance(data, dict) else {}
        names = {section.name for section in extra_sections}
        if "sentiment" in names:
            try:
                ctx["_sentiment"] = _prefetch_sentiment()
            except Exception:
                log.exception("情绪段预取失败，已跳过该段")
        if "money_flow" in names:
            try:
                ctx["_money_flow"] = _prefetch_money_flow(code)
            except Exception:
                log.exception("资金流段预取失败，已跳过该段")
        data = ctx
        sections = [*SECTIONS, *extra_sections]

    blocks = _collect_sections(data, sections)
    if not blocks:
        return ""
    head = (
        f"【缠论结构上下文】标的 {code} 周期 {period or '1d'}"
        "（自动注入的最近片段，仅作分析参考；「未确认」为动态未完成结构）"
    )
    return head + "\n" + "\n".join(blocks)


def search_stock(query: str) -> str:
    """按代码/名称/拼音搜索股票：0 个提示未找到，1 个返回「code name」，多个列候选。"""
    try:
        q = (query or "").strip()
        items = (stock_store.list_stocks(q=q, page_size=5) or {}).get("items") or []
        if not items:
            return f"未找到与「{q}」匹配的股票，请确认代码或名称。"
        if len(items) == 1:
            item = items[0]
            return f"{item.get('code', '')} {item.get('name', '')}".strip()
        lines = [f"找到多个匹配（{len(items)} 个），请明确具体标的："]
        lines.extend(f"- {it.get('code', '')} {it.get('name', '')}" for it in items)
        return "\n".join(lines)
    except Exception:
        log.exception("search_stock 失败: query=%r", query)
        return _ERROR_TEXT


def get_chan_structure(code: str, period: str = "1d") -> str:
    """取单只股票的结构上下文；失败或为空时返回中文错误文案。

    企微 agent 链路带 ``OPTIONAL_SECTIONS``（情绪 + 资金流）：多花两次只读查询，
    但让 LLM 能在结构之外引用市场环境与资金方向。Web QA（``routers/qa.py``）
    不传，避免单股问答体积暴涨。
    """
    try:
        context = build_structure_context(
            code, period, extra_sections=OPTIONAL_SECTIONS
        )
        if not context:
            return f"暂时取不到 {code}（周期 {period or '1d'}）的缠论结构，请稍后再试。"
        return context
    except Exception:
        log.exception("get_chan_structure 失败: code=%r period=%r", code, period)
        return _ERROR_TEXT
