"""每日大盘复盘生成：模板优先、LLM 可选、存储与推送（Phase 3 Task 5）。

流程（``generate``）：

1. 采集数据：指数（名称包含匹配五大指数）、市场广度、涨停池（封单资金前
   10）、板块排行（涨幅前 5 / 后 5）、全局新闻前 10；再追加 Phase 3/4/6
   的状态判定四段（情绪周期位置、板块资金轮动、主线判定、市场风格）；
2. 组装 ``payload``（可注册段，每段独立失败），先渲染纯文本模板
   ``markdown``（不含 HTML）；
3. ``REVIEW_LLM_ENABLED`` 且 ``use_llm is not False`` 时调用 LLM 追加摘要；
   LLM 未配置/失败/预算不足一律保留模板并 ``llm_used=False``；
4. ``upsert_review_with_sentiment`` 在**同一事务**写复盘与广度快照；
5. 推送 ``review.daily``（正文截断 2000 字符），推送失败只降级 ``pushed``。

复盘仅解释数据，不回写结构/信号/形态；数据源门面契约是不抛异常，这里仍逐项
兜底，避免空数据导致整条日终链路失败。
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from datetime import date, datetime

from .. import llm_client
from ..data import get_manager
from ..disclaimer import DISCLAIMER
from ..llm_prompts import build_review_prompt
from ..news import news_store
from ..news.context import format_day
from ..notify import notifier, route_store
from ..predictions import prediction_store
from . import review_store

log = logging.getLogger("review.service")

# REVIEW_LLM_ENABLED=0 全局关闭复盘 LLM 摘要（模板与推送保持不变）。
REVIEW_LLM_ENABLED = os.environ.get("REVIEW_LLM_ENABLED", "1").strip().lower() not in (
    "0",
    "false",
    "off",
    "no",
)
REVIEW_LLM_TIMEOUT_SECONDS = float(
    os.environ.get("REVIEW_LLM_TIMEOUT_SECONDS", "60")
)

# 指数优先按精确名称匹配，缺失时再按关键字包含匹配；缺失的直接省略。
INDEX_NAMES = ("上证指数", "深证成指", "创业板指", "科创50", "沪深300")
INDEX_KEYWORDS = ("上证", "深证成指", "创业板", "科创50", "沪深300")
LIMIT_POOL_SIZE = 10
SECTOR_LIMIT = 20
SECTOR_SIDE_SIZE = 5
NEWS_LIMIT = 10
PUSH_BODY_LIMIT = 2000

#: 新增四段（Phase 6 Task 6.4）读取 ``prediction_event`` 的分页大小与总上限。
#: ``sector_mainline`` / ``sector_flow`` 每交易日是「每板块一行」（实测 sector_flow
#: 单日 1072 行 > 1000），**必须分页取全**，否则汇总会静默丢掉尾部板块。
EVENT_QUERY_LIMIT = 1000
EVENT_QUERY_MAX_ITEMS = 20000
#: 板块资金 / 主线在 payload 里只保留前 N 条（LLM 提示保持紧凑）。
SECTION_TOP_SIZE = 5

#: 状态判定标注（新增段必须显式声明，风格与题材为推断而非确证）。
NATURE_STATE = "状态判定"
NATURE_INFERRED = "状态判定（推断，非确证）"


# ---------------------------------------------------------------- 采集


def _num(value) -> float | None:
    """容错转 float；``None``/非法/NaN/inf 统一返回 ``None``。"""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _text(value) -> str:
    """外部文本归一：折叠所有空白（含换行），避免注入 markdown 结构。"""
    return " ".join(str(value or "").split())


def _ms(value) -> int | None:
    """发布时间归一为毫秒 epoch（datetime/date/ISO 字符串/数字），其它 None。"""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        return int(value.timestamp() * 1000)
    if isinstance(value, date):
        return int(
            datetime(value.year, value.month, value.day).timestamp() * 1000
        )
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            parsed = None
        if parsed is not None:
            return int(parsed.timestamp() * 1000)
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _clean_breadth(value) -> dict:
    """广度指标只保留数值（NaN/inf→None），保证 payload 可 JSON 序列化。"""
    if not isinstance(value, dict):
        return {}
    return {
        str(key): _num(item)
        for key, item in value.items()
    }


def _safe(fn, default, label: str):
    """门面调用兜底：异常只记日志并返回默认值。"""
    try:
        return fn()
    except Exception as e:  # noqa: BLE001 - 复盘不得因单一数据源失败而中断
        log.warning("%s获取失败（按空处理）: %s", label, e)
        return default


def _pick_indices(rows) -> list[dict]:
    """按目标指数顺序取数：先精确名称匹配，再回退关键字包含匹配。

    每个目标只取一个未用过的行；先扫全文精确匹配（如 ``上证指数``），没有
    再按关键字包含（如 ``上证``），避免 ``上证50`` 抢占 ``上证指数`` 的位置。
    """
    valid = [row for row in (rows or []) if isinstance(row, dict)]
    picked: list[dict] = []
    used: set[int] = set()
    for exact, keyword in zip(INDEX_NAMES, INDEX_KEYWORDS):
        hit: int | None = None
        for index, row in enumerate(valid):
            if index not in used and _text(row.get("name")) == exact:
                hit = index
                break
        if hit is None:
            for index, row in enumerate(valid):
                if index in used:
                    continue
                if keyword in _text(row.get("name")):
                    hit = index
                    break
        if hit is None:
            continue
        row = valid[hit]
        used.add(hit)
        picked.append(
            {
                "name": _text(row.get("name")),
                "price": _num(row.get("price")),
                "change_pct": _num(row.get("change_pct")),
            }
        )
    return picked


def _pick_limit_pool(rows) -> list[dict]:
    """涨停池前 10：存在封板资金时按金额倒序，否则保留原始顺序。"""
    valid = [row for row in (rows or []) if isinstance(row, dict)]
    has_seal = any(_num(row.get("seal_amount")) is not None for row in valid)
    if has_seal:
        valid = sorted(
            valid,
            key=lambda row: (
                _num(row.get("seal_amount")) is None,
                -(_num(row.get("seal_amount")) or 0.0),
            ),
        )
    return [
        {
            "code": _text(row.get("code")),
            "name": _text(row.get("name")),
            "price": _num(row.get("price")),
            "change_pct": _num(row.get("change_pct")),
            "seal_amount": _num(row.get("seal_amount")),
            "streak": _num(row.get("streak")),
            "industry": _text(row.get("industry")),
        }
        for row in valid[:LIMIT_POOL_SIZE]
    ]


def _sector_row(row: dict) -> dict:
    return {
        "code": _text(row.get("code")),
        "name": _text(row.get("name")),
        "change_pct": _num(row.get("change_pct")),
        "leader": _text(row.get("leader")),
    }


def _pick_sectors(rows) -> dict:
    """板块涨幅前 5 / 后 5（忽略无涨跌幅的行；不足 10 个时两侧不重复）。"""
    valid = [
        row
        for row in (rows or [])
        if isinstance(row, dict) and _num(row.get("change_pct")) is not None
    ]
    ordered = sorted(
        valid, key=lambda row: _num(row.get("change_pct")) or 0.0, reverse=True
    )
    top = [_sector_row(row) for row in ordered[:SECTOR_SIDE_SIZE]]
    top_codes = {row["code"] for row in top if row["code"]}
    bottom: list[dict] = []
    for row in sorted(valid, key=lambda row: _num(row.get("change_pct")) or 0.0):
        picked = _sector_row(row)
        if picked["code"] and picked["code"] in top_codes:
            continue
        bottom.append(picked)
        if len(bottom) >= SECTOR_SIDE_SIZE:
            break
    return {"top": top, "bottom": bottom}


def _pick_news(rows) -> list[dict]:
    """全局新闻前 10（标题/来源/发布时间/链接）。"""
    picked: list[dict] = []
    for row in (rows or [])[:NEWS_LIMIT]:
        if not isinstance(row, dict):
            continue
        picked.append(
            {
                "title": _text(row.get("title")),
                "source": _text(row.get("source")),
                "published_at": _ms(row.get("published_at")),
                "url": _text(row.get("url")),
            }
        )
    return picked


# ---------------------------------------------------------------- 可注册段


def _int(value) -> int | None:
    """数值化后取整；缺失/非法返回 ``None``（不把缺失写成 0）。"""
    number = _num(value)
    return None if number is None else int(number)


def _label(value) -> str | None:
    """外部标签归一为单行文本；空值返回 ``None``。"""
    text = _text(value)
    return text or None


def _section(day: str, *, inferred: bool, fields: dict) -> dict:
    """新增段统一外壳：标注「状态判定/推断」并附免责声明。"""
    return {
        "trade_date": day,
        "nature": NATURE_INFERRED if inferred else NATURE_STATE,
        "inferred": bool(inferred),
        **fields,
        "disclaimer": DISCLAIMER,
    }


def _day_events(day: str, kind: str) -> list[dict]:
    """读当日 ``prediction_event``（``trade_date=今日`` 且 ``status='active'``）。

    读取失败由调用方 ``_safe_section`` 兜底置空，这里不吞异常以外的语义：
    PG 不可用时 ``prediction_store`` 本身返回空结果，四段自然为 ``None``。

    **分页取全**：``sector_flow`` 单日可达 1072 行，单页 1000 会静默丢尾部
    板块，导致汇总/排名偏小。按 ``total`` 续页，超过安全上限时截断并告警。
    """
    page_size = max(1, EVENT_QUERY_LIMIT)
    max_pages = max(1, EVENT_QUERY_MAX_ITEMS // page_size)
    items: list[dict] = []
    total = 0
    for page in range(1, max_pages + 1):
        result = prediction_store.list_events(
            kind=kind,
            date_from=day,
            date_to=day,
            status="active",
            page=page,
            page_size=page_size,
        ) or {}
        batch = [
            item for item in (result.get("items") or []) if isinstance(item, dict)
        ]
        items.extend(batch)
        total = int(result.get("total") or 0)
        if not batch or len(items) >= total or len(batch) < page_size:
            break
    if total > len(items):
        log.warning(
            "复盘段 %s 台账未取全：已取 %d / 总数 %d（上限 %d）",
            kind,
            len(items),
            total,
            EVENT_QUERY_MAX_ITEMS,
        )
    return items


def _flow_row(event: dict) -> dict:
    """``sector_flow`` 行 → 复盘用的紧凑板块资金条目。"""
    axes = event.get("axes_json") or {}
    return {
        "name": _label(axes.get("sector_name")) or _label(event.get("target_key")),
        "type": _label(axes.get("sector_type")),
        "verdict": _label(event.get("verdict")),
        "net_inflow": _num(axes.get("net_inflow")),
        "change_pct": _num(axes.get("change_pct")),
        "streak_days": _int(axes.get("streak_days")),
    }


def _mainline_row(event: dict) -> dict:
    """``sector_mainline`` 行 → 复盘用的紧凑主线条目（板块名来自证据快照）。"""
    axes = event.get("axes_json") or {}
    raw = axes.get("raw") or {}
    evidence = event.get("evidence_json") or {}
    sector_row = evidence.get("sector_row") or {}
    return {
        "name": _label(sector_row.get("sector_name"))
        or _label(event.get("target_key")),
        "score": _int(event.get("score")),
        "qual": _label(event.get("qual")),
        "net_inflow": _num(raw.get("net_inflow")),
        "change_pct": _num(raw.get("change_pct")),
        "cluster_limit_up": _int(raw.get("cluster_limit_up")),
    }


def _score_map(value) -> dict | None:
    """风格四维得分归一为 ``{维度: float|None}``；非字典返回 ``None``。"""
    if not isinstance(value, dict):
        return None
    return {str(key): _num(item) for key, item in value.items()}


def _bool_map(value) -> dict | None:
    """``inferred_dims`` 归一为 ``{维度: bool}``；非字典返回 ``None``。"""
    if not isinstance(value, dict):
        return None
    return {str(key): bool(item) for key, item in value.items()}


def _sentiment_section(day: str) -> dict | None:
    """情绪周期位置：当日 ``market_sentiment`` 判定（状态判定，非涨跌预测）。"""
    events = _day_events(day, "market_sentiment")
    if not events:
        return None
    event = events[0]
    axes = event.get("axes_json") or {}
    return _section(
        day,
        inferred=False,
        fields={
            "verdict": _label(event.get("verdict")),
            "score": _int(event.get("score")),
            "qual": _label(event.get("qual")),
            "cycle": _label(axes.get("cycle")),
            "broken_rate": _num(axes.get("broken_rate")),
            "limit_up_count": _int(axes.get("limit_up_count")),
            "max_streak": _int(axes.get("max_streak")),
        },
    )


def _sector_flow_section(day: str) -> dict | None:
    """板块资金轮动：当日 ``sector_flow`` 按净流入取前 / 后各 5。"""
    events = _day_events(day, "sector_flow")
    if not events:
        return None
    rows = [_flow_row(event) for event in events]
    inflow = [row for row in rows if (row["net_inflow"] or 0) > 0]
    outflow = [row for row in rows if (row["net_inflow"] or 0) < 0]
    inflow.sort(key=lambda row: row["net_inflow"] or 0.0, reverse=True)
    outflow.sort(key=lambda row: row["net_inflow"] or 0.0)
    # 概念与行业不是同一池子：按 sector_type 分别汇总，避免跨类型相加误导。
    totals: dict[str, float] = {}
    for row in rows:
        if row["net_inflow"] is None:
            continue
        key = row["type"] or "unknown"
        totals[key] = totals.get(key, 0.0) + row["net_inflow"]
    return _section(
        day,
        inferred=False,
        fields={
            "sector_count": len(rows),
            "net_inflow_by_type": totals or None,
            "inflow_top": inflow[:SECTION_TOP_SIZE],
            "outflow_top": outflow[:SECTION_TOP_SIZE],
        },
    )


def _mainline_section(day: str) -> dict | None:
    """主线判定：当日 ``sector_mainline`` 的 verdict 计数与「主线」明细。"""
    events = _day_events(day, "sector_mainline")
    if not events:
        return None
    counts: dict[str, int] = {}
    mainlines: list[dict] = []
    for event in events:
        verdict = _label(event.get("verdict")) or "未知"
        counts[verdict] = counts.get(verdict, 0) + 1
        if verdict == "主线":
            mainlines.append(_mainline_row(event))
    mainlines.sort(
        key=lambda row: (row["score"] is None, -(row["score"] or 0))
    )
    return _section(
        day,
        inferred=False,
        fields={
            "candidate_count": len(events),
            "verdict_counts": counts,
            "mainlines": mainlines[:SECTION_TOP_SIZE],
        },
    )


def _style_section(day: str) -> dict | None:
    """市场风格：当日 ``market_style`` 判定（四维中题材/避险恒为推断）。"""
    events = _day_events(day, "market_style")
    if not events:
        return None
    event = events[0]
    axes = event.get("axes_json") or {}
    return _section(
        day,
        inferred=True,
        fields={
            "verdict": _label(event.get("verdict")),
            "score": _int(event.get("score")),
            "qual": _label(event.get("qual")),
            "scores": _score_map(axes.get("scores")),
            "top_dim": _label(axes.get("top_dim")),
            "lead": _num(axes.get("lead")),
            "inferred_dims": _bool_map(axes.get("inferred_dims")),
            "rule": _label(axes.get("rule")),
        },
    )


def _safe_section(name: str, fn, day: str) -> dict | None:
    """新增段独立兜底：失败只置空该段，不影响复盘整体。"""
    try:
        return fn(day)
    except Exception as e:  # noqa: BLE001 - 单段失败不能阻断复盘
        log.warning("复盘段 %s 生成失败（置空）: %s", name, e)
        return None


# ---------------------------------------------------------------- 段注册表


def _collect_indices(ctx: dict):
    manager = ctx["manager"]
    return _pick_indices(_safe(manager.get_index_quotes, [], "指数行情"))


def _collect_breadth(ctx: dict):
    manager = ctx["manager"]
    return _clean_breadth(_safe(manager.get_breadth, {}, "市场广度"))


def _collect_limit_pool(ctx: dict):
    manager = ctx["manager"]
    day = ctx["day"]
    return _pick_limit_pool(
        _safe(lambda: manager.get_limit_pool(day), [], "涨停池")
    )


def _collect_sectors(ctx: dict):
    manager = ctx["manager"]
    return _pick_sectors(
        _safe(
            lambda: manager.get_sector_ranking(limit=SECTOR_LIMIT),
            [],
            "板块排行",
        )
    )


def _collect_news(ctx: dict):
    return _pick_news(_safe(lambda: news_store.list_news(limit=NEWS_LIMIT), [], "新闻"))


def _collect_sentiment(ctx: dict):
    return _safe_section("sentiment", _sentiment_section, ctx["day"])


def _collect_sector_flow(ctx: dict):
    return _safe_section("sector_flow", _sector_flow_section, ctx["day"])


def _collect_mainline(ctx: dict):
    return _safe_section("mainline", _mainline_section, ctx["day"])


def _collect_style(ctx: dict):
    return _safe_section("style", _style_section, ctx["day"])


#: payload 可注册段（顺序即 payload 键顺序）。既有 7 段键名与内容保持原样，
#: 新增 4 段只追加；每段独立取数，失败只影响本段。
PAYLOAD_SECTIONS: tuple[tuple[str, Callable[[dict], object]], ...] = (
    ("trade_date", lambda ctx: ctx["day"]),
    ("market", lambda ctx: ctx["market"]),
    ("indices", _collect_indices),
    ("breadth", _collect_breadth),
    ("limit_pool", _collect_limit_pool),
    ("sectors", _collect_sectors),
    ("news", _collect_news),
    ("sentiment", _collect_sentiment),
    ("sector_flow", _collect_sector_flow),
    ("mainline", _collect_mainline),
    ("style", _collect_style),
)


def build_payload(day: str, market: str, manager) -> dict:
    """按注册表组装 payload；各段自带兜底，本函数不因单段失败而中断。"""
    ctx = {"day": day, "market": market, "manager": manager}
    return {name: collect(ctx) for name, collect in PAYLOAD_SECTIONS}


# ---------------------------------------------------------------- 渲染


def _fmt(value, digits: int = 2) -> str:
    number = _num(value)
    return "—" if number is None else f"{number:.{digits}f}"


def _fmt_pct(value) -> str:
    number = _num(value)
    if number is None:
        return "—"
    sign = "+" if number > 0 else ""
    return f"{sign}{number:.2f}%"


def _fmt_count(value) -> str:
    """家数/数量：整数值去小数，其余按通用格式。"""
    number = _num(value)
    if number is None:
        return "—"
    if number.is_integer():
        return str(int(number))
    return f"{number:g}"


def _fmt_yi(value) -> str:
    number = _num(value)
    return "—" if number is None else f"{number / 1e8:.2f} 亿"


def _fmt_ratio(value) -> str:
    number = _num(value)
    return "—" if number is None else f"{number * 100:.2f}%"


def _index_lines(indices: list[dict]) -> list[str]:
    if not indices:
        return ["（暂无数据）"]
    return [
        f"- {row['name'] or '未命名指数'} {_fmt(row['price'])}"
        f"（{_fmt_pct(row['change_pct'])}）"
        for row in indices
    ]


def _breadth_lines(breadth: dict) -> list[str]:
    if not breadth:
        return ["（暂无数据）"]
    return [
        "- 上涨 %s / 下跌 %s / 平盘 %s（上涨占比 %s）"
        % (
            _fmt_count(breadth.get("up")),
            _fmt_count(breadth.get("down")),
            _fmt_count(breadth.get("flat")),
            _fmt_ratio(breadth.get("up_ratio")),
        ),
        "- 涨停 %s / 跌停 %s，中位涨幅 %s，成交额 %s"
        % (
            _fmt_count(breadth.get("limit_up")),
            _fmt_count(breadth.get("limit_down")),
            _fmt_pct(breadth.get("median_change_pct")),
            _fmt_yi(breadth.get("total_amount")),
        ),
    ]


def _limit_lines(rows: list[dict]) -> list[str]:
    if not rows:
        return ["（暂无数据）"]
    lines: list[str] = []
    for row in rows:
        label = " ".join(part for part in (row["code"], row["name"]) if part)
        streak = _num(row["streak"])
        streak_text = f" {int(streak)}连板" if streak else ""
        lines.append(
            f"- {label or '—'} {_fmt_pct(row['change_pct'])}"
            f" 封单 {_fmt_yi(row['seal_amount'])}{streak_text}"
        )
    return lines


def _sector_lines(rows: list[dict]) -> list[str]:
    if not rows:
        return ["（暂无数据）"]
    lines: list[str] = []
    for row in rows:
        leader = f"（领涨 {row['leader']}）" if row["leader"] else ""
        lines.append(
            f"- {row['name'] or '—'} {_fmt_pct(row['change_pct'])}{leader}"
        )
    return lines


def _news_lines(news: list[dict]) -> list[str]:
    if not news:
        return ["（暂无数据）"]
    lines: list[str] = []
    for item in news:
        day = format_day(item.get("published_at"))
        source = f"（{item['source']}）" if item.get("source") else ""
        prefix = f"{day} " if day else ""
        lines.append(f"- {prefix}{item['title'] or '—'}{source}")
    return lines


def render_markdown(payload: dict) -> str:
    """把 payload 渲染为纯文本 markdown（不拼接任何 HTML）。"""
    day = payload.get("trade_date") or ""
    lines = [
        f"# {day} 大盘复盘",
        "",
        "## 指数",
        *_index_lines(payload.get("indices") or []),
        "",
        "## 市场广度",
        *_breadth_lines(payload.get("breadth") or {}),
        "",
        "## 涨停池",
        *_limit_lines(payload.get("limit_pool") or []),
        "",
        "## 板块涨幅前 5",
        *_sector_lines((payload.get("sectors") or {}).get("top") or []),
        "",
        "## 板块跌幅前 5",
        *_sector_lines((payload.get("sectors") or {}).get("bottom") or []),
        "",
        "## 新闻",
        *_news_lines(payload.get("news") or []),
    ]
    # 数据源里的名称/标题也按纯文本处理，避免任何尖括号被当成 HTML。
    return _plain_text("\n".join(lines)).rstrip() + "\n"


def _plain_text(value) -> str:
    """LLM 输出按纯文本处理：去控制字符并把尖括号换成全角，避免 HTML。"""
    text = str(value or "").replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(
        ch for ch in text if ch in ("\n", "\t") or ord(ch) >= 32
    )
    return text.replace("<", "＜").replace(">", "＞").strip()


# ---------------------------------------------------------------- LLM / 推送


def _llm_summary(payload: dict) -> str:
    """调用 LLM 生成摘要；提示组装或调用失败都返回空串（保留模板）。"""
    try:
        system, prompt = build_review_prompt(payload)
        text = llm_client.complete(
            system, prompt, timeout=REVIEW_LLM_TIMEOUT_SECONDS, scene="review"
        )
    except Exception as e:  # noqa: BLE001 - LLM 是可选增强，失败降级
        log.warning("复盘 LLM 摘要失败（保留模板）: %s", e)
        return ""
    return _plain_text(text)


def _push(day: str, market: str, markdown: str) -> tuple[bool, int]:
    """推送 ``review.daily``，返回 ``(是否已投递, 本次投递记录数)``。

    同一交易日重复生成复用 ``event_key``：若今天已有成功投递记录则跳过本次
    推送，返回 ``(True, 0)``（事件已完成投递）。失败只记日志；``notify`` 对
    失败/跳过也会返回记录，故成功判定必须看记录里的 ``status``。
    """
    event_key = f"review.daily:{market}:{day}"
    try:
        if route_store.has_ok_delivery(event_key):
            log.info("复盘 %s 今日已成功推送，跳过重复投递", event_key)
            return True, 0
    except Exception as e:  # noqa: BLE001 - 去重失败不影响正常推送
        log.warning("复盘推送去重检查失败（继续推送）: %s", e)

    try:
        records = notifier.notify(
            notifier.Message(
                event_type="review.daily",
                title=f"{day} 大盘复盘",
                body=markdown[:PUSH_BODY_LIMIT],
                context={
                    "trade_date": day,
                    "market": market,
                    # 同日重复生成复用同一事件键：既做投递审计，也用于去重。
                    "event_key": event_key,
                },
            )
        )
    except Exception as e:  # noqa: BLE001 - 推送失败不影响复盘返回
        log.warning("复盘推送失败（忽略）: %s", e)
        return False, 0
    records = list(records or [])
    pushed = any(
        isinstance(record, dict) and record.get("status") == "ok"
        for record in records
    )
    return pushed, len(records)


# ---------------------------------------------------------------- 主流程


def _normalize_date(value) -> str:
    """交易日归一为 ``YYYY-MM-DD``；空值取今天，非法格式抛 ``ValueError``。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        return date.today().isoformat()
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip().replace("/", "-")
    if len(text) == 8 and text.isdigit():
        text = f"{text[:4]}-{text[4:6]}-{text[6:]}"
    try:
        return datetime.strptime(text, "%Y-%m-%d").date().isoformat()
    except ValueError as e:
        raise ValueError(f"日期格式非法: {value}") from e


def generate(trade_date=None, market: str = "cn", use_llm=None) -> dict:
    """生成某交易日复盘（模板优先 + 可选 LLM 摘要），落库并推送。

    返回 ``{trade_date, market, markdown, llm_used, pushed, attempted}``；
    ``pushed`` 表示至少一个通知渠道投递成功（``status == "ok"``），
    ``attempted`` 为投递记录数。推送失败只影响这两个字段，不影响其余结果。
    PG 写入失败会向上抛出（写接口 503）。
    """
    day = _normalize_date(trade_date)
    # 显式指定日期时只允许今天：历史日期只能查看，不能生成（否则会用实时
    # 行情/新闻写入历史 trade_date，污染情绪序列）。
    if trade_date is not None and not (
        isinstance(trade_date, str) and not trade_date.strip()
    ):
        if day != date.today().isoformat():
            raise ValueError("仅支持生成当日复盘")
    market = str(market or "cn").strip() or "cn"
    manager = get_manager()

    payload = build_payload(day, market, manager)
    # 广度快照沿用同一份 payload（键与数值口径不变）。
    breadth = payload["breadth"]
    markdown = render_markdown(payload)

    llm_used = False
    if REVIEW_LLM_ENABLED and use_llm is not False:
        summary = _llm_summary(payload)
        if summary:
            markdown = f"{markdown.rstrip()}\n\n## 大模型解读\n{summary}\n"
            llm_used = True

    review_store.upsert_review_with_sentiment(
        day,
        market,
        payload,
        markdown,
        llm_used,
        breadth,
    )

    pushed, attempted = _push(day, market, markdown)
    return {
        "trade_date": day,
        "market": market,
        "markdown": markdown,
        "llm_used": llm_used,
        "pushed": pushed,
        "attempted": attempted,
    }


__all__ = [
    "INDEX_KEYWORDS",
    "PAYLOAD_SECTIONS",
    "REVIEW_LLM_ENABLED",
    "build_payload",
    "generate",
    "render_markdown",
]
