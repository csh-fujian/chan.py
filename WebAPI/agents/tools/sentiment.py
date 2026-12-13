# -*- coding: utf-8 -*-
"""情绪 / 资金 / 板块排行工具 — 让 LLM 引用市场环境与资金方向。

三个工具都是**只读**、失败开放（返回中文提示而非抛异常）、结果 ≤ 8000 字符，
且无条件附免责。口径说明：

- ``get_market_sentiment``：读 Phase 3.3 落下的 ``prediction_event``
  （``kind='market_sentiment'``）——**状态判定**，不是涨跌预测；
- ``get_money_flow``：读 DuckDB ``money_flow_daily``（个股日频资金流，约 30
  分钟滞后，不得当分钟级择时依据）；
- ``get_sector_ranking``：读 DuckDB ``sector_daily`` 最新一个交易日的板块截面
  （与 ``WebAPI/data/manager.py`` 的 provider 实时排行**同名不同物**，这里是
  已落库的日频快照，不触网）。
"""

from __future__ import annotations

import logging
import re
from datetime import date, timedelta

from ...disclaimer import DISCLAIMER as _DISCLAIMER
from ...predictions import prediction_store
from ...signals import kl_reader

log = logging.getLogger("agents.tools.sentiment")

#: 返回给 LLM 的文本硬上限（与 runner 的工具结果截断上限一致）
_MAX_CHARS = 8000
_NO_SENTIMENT_TEXT = "暂无情绪判定数据（可能尚未生成或不是交易日）。"
_NO_MONEY_FLOW_TEXT = "暂无资金流数据（该股可能停牌或尚未采集）。"
_NO_SECTOR_TEXT = "暂无板块资金数据（可能尚未采集或数据库不可用）。"
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SECTOR_KINDS = {
    "change": "涨跌幅",
    "net_inflow": "净流入",
    "net_inflow_rate": "净流入率",
}
_SECTOR_TYPE_LABELS = {"concept": "概念", "csrc_industry": "行业"}


def _fit(body: str) -> str:
    """拼上免责声明并保证总长 ≤ ``_MAX_CHARS``（超长时截断正文、保留声明）。"""
    text = f"{body}\n{_DISCLAIMER}" if body else _DISCLAIMER
    if len(text) <= _MAX_CHARS:
        return text
    room = _MAX_CHARS - len(_DISCLAIMER) - 2  # 换行 + 省略号
    cut = body[: max(0, room)].rstrip()
    if not cut:
        return _DISCLAIMER
    return f"{cut}…\n{_DISCLAIMER}"


def _num(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _yi(value) -> str:
    number = _num(value)
    return "暂无" if number is None else f"{number / 1e8:+.2f}亿"


def _pct(value) -> str:
    """百分比文本（值本身已是百分数，如 -4.74 → ``-4.74%``）。"""
    number = _num(value)
    return "暂无" if number is None else f"{number:+.2f}%"


def _plain_pct(value) -> str:
    """比率转百分比文本（0.208 → ``20.8%``，不带正负号）。"""
    number = _num(value)
    return "暂无" if number is None else f"{number * 100:.1f}%"


def _num_text(value) -> str:
    number = _num(value)
    return "暂无" if number is None else f"{number:g}"


def _int_text(value) -> str:
    number = _num(value)
    return "暂无" if number is None else f"{int(number)}"


# ---------------------------------------------------------------- 情绪
def _sentiment_event(date_text: str) -> dict | None:
    if date_text:
        result = prediction_store.list_events(
            kind="market_sentiment",
            date_from=date_text,
            date_to=date_text,
            page_size=1,
        )
    else:
        result = prediction_store.list_events(kind="market_sentiment", page_size=1)
    items = result.get("items") or []
    return items[0] if items else None


def _format_sentiment(event: dict) -> str:
    axes = event.get("axes_json") if isinstance(event.get("axes_json"), dict) else {}
    evidence = (
        event.get("evidence_json")
        if isinstance(event.get("evidence_json"), dict)
        else {}
    )
    window = (
        evidence.get("window") if isinstance(evidence.get("window"), dict) else {}
    )
    indicators = axes.get("indicators") if isinstance(axes.get("indicators"), dict) else {}
    samples = window.get("samples", axes.get("samples"))
    verdict = event.get("verdict") or axes.get("cycle") or "未知"
    score = event.get("score")
    qual = event.get("qual")
    lines = [
        f"【市场情绪判定】交易日={event.get('trade_date') or '未知'}",
        "说明：市场级状态判定，不是涨跌预测，也不是个股买卖信号。",
    ]
    if verdict == "样本不足":
        lines.append(
            f"状态：样本不足（已积累 {_int_text(samples)} 个交易日），暂不判定。"
        )
    else:
        strength = ""
        if score is not None:
            strength = f"（证据强度 {score}" + (f"·{qual}" if qual else "") + "）"
        lines.append(f"状态：{verdict}{strength}")
        lines.append(
            "当日指标：涨停 {up}、跌停 {down}、连板高度 {streak}、"
            "炸板率 {broken}、封成比均值 {seal}".format(
                up=_int_text(indicators.get("limit_up_count")),
                down=_int_text(indicators.get("limit_down_count")),
                streak=_int_text(indicators.get("max_streak")),
                broken=_plain_pct(indicators.get("broken_rate")),
                seal=_num_text(indicators.get("seal_ratio_mean")),
            )
        )
        if samples:
            lines.append(f"滚动窗口样本：{_int_text(samples)} 个交易日")
    return "\n".join(lines)


def get_market_sentiment(date: str = "") -> str:
    """查询某交易日（默认最新）的市场情绪状态判定。

    参数只含业务字段；``user_role`` 由 runner 按签名注入，LLM 无法伪造。
    """
    value = str(date or "").strip()
    if value and not _DATE_RE.match(value):
        return _fit(f"日期格式应为 YYYY-MM-DD，收到 {date!r}。")
    try:
        event = _sentiment_event(value)
    except Exception:
        log.exception("get_market_sentiment 查询失败: date=%r", value)
        return _fit(_NO_SENTIMENT_TEXT)
    if not event:
        return _fit(_NO_SENTIMENT_TEXT)
    return _fit(_format_sentiment(event))


# ---------------------------------------------------------------- 个股资金流
def get_money_flow(code: str = "", days: int = 5) -> str:
    """查询个股近 N 个交易日的主力/散户资金流（``days`` 夹到 1~60）。

    参数只含业务字段；``user_role`` 由 runner 按签名注入，LLM 无法伪造。
    """
    try:
        from ChanAnalyse.DataAPI.mairui_fields import normalize_stock_code

        normalized = normalize_stock_code(code)
    except Exception:
        # import/归一失败都按「暂无数据」处理：工具契约是永不抛异常。
        log.exception("get_money_flow 代码归一失败: code=%r", code)
        return _fit(_NO_MONEY_FLOW_TEXT)
    if normalized is None:
        return _fit(f"无法识别股票代码 {code!r}，请提供 6 位代码或 sh./sz. 前缀代码。")
    try:
        window = int(days)
    except (TypeError, ValueError):
        window = 5
    window = max(1, min(60, window))

    try:
        rows = kl_reader.money_flow(normalized, days=max(window, 20))
    except Exception:
        log.exception("get_money_flow 读取失败: code=%r", normalized)
        return _fit(_NO_MONEY_FLOW_TEXT)
    if not rows:
        return _fit(_NO_MONEY_FLOW_TEXT)

    shown = rows[-window:]
    lines = [
        f"【个股资金流】{normalized} 近 {len(shown)} 个交易日",
        "说明：日频数据（约 30 分钟滞后），不用于分钟级择时。",
        "日期 | 主力净流入 | 散户净流入 | 净流入率",
    ]
    for row in shown:
        lines.append(
            "{day} | {main} | {retail} | {rate}".format(
                day=row.get("trade_date") or "未知",
                main=_yi(row.get("main_net_inflow")),
                retail=_yi(row.get("retail_net_inflow")),
                rate=_pct(row.get("net_inflow_rate")),
            )
        )
    main_values = [
        value
        for value in (_num(row.get("main_net_inflow")) for row in shown)
        if value is not None
    ]
    retail_values = [
        value
        for value in (_num(row.get("retail_net_inflow")) for row in shown)
        if value is not None
    ]
    lines.append(
        "近 {n} 日合计：主力 {main} / 散户 {retail}".format(
            n=len(shown),
            main=_yi(sum(main_values) if main_values else None),
            retail=_yi(sum(retail_values) if retail_values else None),
        )
    )
    streak = rows[-1].get("main_streak_days")
    if isinstance(streak, (int, float)) and not isinstance(streak, bool):
        lines.append(f"连续主力净流入天数：{int(streak)}")
    return _fit("\n".join(lines))


# ---------------------------------------------------------------- 板块排行
def _latest_sector_rows() -> tuple[str, list[dict]]:
    """最近一个有数据的交易日板块截面（区间查询一次，回看 20 个日历日）。

    回看 20 天而非 10 天：长假（如春节休市 11 天）后首个交易日、当日快照
    尚未落库时，距上一交易日可能超过 10 天（review m7）。
    """
    end = date.today().isoformat()
    start = (date.today() - timedelta(days=20)).isoformat()
    rows = kl_reader.sector_daily_range(start, end)
    if not rows:
        return "", []
    latest = max(str(row.get("trade_date") or "")[:10] for row in rows)
    day_rows = [
        row
        for row in rows
        if str(row.get("trade_date") or "")[:10] == latest
    ]
    return latest, day_rows


def get_sector_ranking(kind: str = "change", limit: int = 10) -> str:
    """按涨跌幅 / 净流入 / 净流入率查看板块排行（已落库日频快照，不触网）。

    注意：与 ``WebAPI/data/manager.py`` 的 provider 实时排行同名不同物。
    参数只含业务字段；``user_role`` 由 runner 按签名注入，LLM 无法伪造。
    """
    key = str(kind or "change").strip().lower()
    if key not in _SECTOR_KINDS:
        return _fit(
            "不支持的排行方式 {value!r}，可选：change（涨跌幅）/ net_inflow（净流入）"
            " / net_inflow_rate（净流入率）。".format(value=kind)
        )
    try:
        top = int(limit)
    except (TypeError, ValueError):
        top = 10
    top = max(1, min(50, top))

    try:
        day, rows = _latest_sector_rows()
    except Exception:
        log.exception("get_sector_ranking 读取失败")
        return _fit(_NO_SECTOR_TEXT)
    if not rows:
        return _fit(_NO_SECTOR_TEXT)

    field = "change_pct" if key == "change" else key
    scored = [
        (row, _num(row.get(field)))
        for row in rows
        if row.get("sector_code") and _num(row.get(field)) is not None
    ]
    if not scored:
        return _fit(_NO_SECTOR_TEXT)
    scored.sort(key=lambda item: item[1], reverse=True)
    lines = [
        f"【板块排行】交易日={day} 口径={_SECTOR_KINDS[key]} 前 {top}",
        "说明：已落库的日频板块快照，不是实时行情。",
        "排名 | 板块 | 代码 | 类型 | 数值",
    ]
    for index, (row, value) in enumerate(scored[:top], 1):
        label = _SECTOR_TYPE_LABELS.get(str(row.get("sector_type")), str(row.get("sector_type") or ""))
        text = _pct(value) if field != "net_inflow" else _yi(value)
        lines.append(
            f"{index} | {row.get('sector_name') or row.get('sector_code')} | "
            f"{row.get('sector_code')} | {label} | {text}"
        )
    return _fit("\n".join(lines))
