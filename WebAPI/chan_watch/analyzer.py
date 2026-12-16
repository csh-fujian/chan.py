# -*- coding: utf-8 -*-
"""
缠论盘中走势分析引擎（内存级计算，永不写入 DuckDB）。

数据合成链：
1. 从本地 DuckDB 只读加载最近 ``history_limit`` 根已收盘分钟 K 线作为笔/线段/中枢上下文；
2. 拉取麦蕊当日分钟增量（``CMairuiToday`` / ``CMairui`` 兜底），过滤未收盘 bar 后按 ``time_key`` 合并；
3. 获取昨收价 ``prev_close``（优先实时行情快照，回退 DuckDB 最近完整日线收盘价）；
4. 调用 ``CChan.trigger_load`` 仅在内存中完成分型、笔、线段、中枢、买卖点计算；
5. 检测 4 类异动信号（涨跌幅、买卖点、进入/离开最近中枢、同向笔背驰）。
"""

from __future__ import annotations

import logging
import math
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any, Optional

from ChanAnalyse.Chan import CChan
from ChanAnalyse.ChanConfig import CChanConfig
from ChanAnalyse.Common.CEnum import AUTYPE, DATA_FIELD, DATA_SRC, KL_TYPE, MACD_ALGO
from ChanAnalyse.DataAPI.KLineStore import KLineStore, str_to_ctime
from ChanAnalyse.KLine.KLine_Unit import CKLine_Unit

from ..bsp_sure import bsp_is_sure
from ..chan_config_store import build_conf
from ..chan_service import PERIOD_MAP, _duckdb_path
from ..serializer import cal_last_divergence

log = logging.getLogger("chan_watch.analyzer")

_BEIJING_TZ = timezone(timedelta(hours=8))

_BSP_LABELS: dict[str, str] = {
    "1": "一买",
    "1s": "一卖",
    "1p": "盘整一买",
    "1ps": "盘整一卖",
    "2": "二买",
    "2s": "二卖",
    "2p": "类二买",
    "2ps": "类二卖",
    "3": "三买",
    "3s": "三卖",
    "3a": "中枢上三买",
    "3as": "中枢下三卖",
    "3b": "中枢上回踩三买",
    "3bs": "中枢下反抽三卖",
}


def _now_bj() -> datetime:
    return datetime.now(_BEIJING_TZ)


def _format_bsp_types(bsp) -> str:
    raw = []
    for t in getattr(bsp, "type", None) or ():
        val = getattr(t, "value", str(t))
        is_buy = getattr(bsp, "is_buy", True)
        key = val if is_buy or val.endswith("s") else f"{val}s"
        raw.append(_BSP_LABELS.get(key, _BSP_LABELS.get(val, f"{'买' if is_buy else '卖'}{val}")))
    return "/".join(dict.fromkeys(raw)) or ("买点" if getattr(bsp, "is_buy", True) else "卖点")


def _row_to_klu(row: dict[str, Any]) -> CKLine_Unit:
    d: dict[Any, Any] = {
        DATA_FIELD.FIELD_TIME: str_to_ctime(str(row["time_key"])),
        DATA_FIELD.FIELD_OPEN: float(row["open"]),
        DATA_FIELD.FIELD_HIGH: float(row["high"]),
        DATA_FIELD.FIELD_LOW: float(row["low"]),
        DATA_FIELD.FIELD_CLOSE: float(row["close"]),
    }
    for key, field in (
        ("volume", DATA_FIELD.FIELD_VOLUME),
        ("turnover", DATA_FIELD.FIELD_TURNOVER),
        ("turnover_rate", DATA_FIELD.FIELD_TURNRATE),
    ):
        val = row.get(key)
        if val is not None and not (isinstance(val, float) and math.isnan(val)):
            d[field] = float(val)
    return CKLine_Unit(d)


def _klu_to_dict(klu: CKLine_Unit) -> dict[str, Any]:
    return {
        "time_key": str(klu.time),
        "open": float(klu.open),
        "high": float(klu.high),
        "low": float(klu.low),
        "close": float(klu.close),
        "volume": klu.trade_info.metric.get("volume"),
        "turnover": klu.trade_info.metric.get("turnover"),
        "turnover_rate": klu.trade_info.metric.get("turnover_rate"),
    }


def _filter_closed_bar_rows(rows: list[dict[str, Any]], now_bj: datetime) -> list[dict[str, Any]]:
    cutoff = now_bj.strftime("%Y-%m-%d %H:%M:%S")
    # 剔除当日 09:30 / 13:00 尚未走完的开盘点或未来时间戳
    kept: list[dict[str, Any]] = []
    today_prefix = now_bj.strftime("%Y-%m-%d")
    for row in rows:
        tk = str(row.get("time_key") or "")
        if not tk or tk > cutoff:
            continue
        if tk.startswith(today_prefix) and (tk.endswith("09:30:00") or tk.endswith("13:00:00")):
            continue
        kept.append(row)
    return kept


def _fetch_live_quote_prev_close(code: str, target_type: str) -> Optional[float]:
    try:
        from ..data import get_manager

        mgr = get_manager()
        if target_type == "index":
            for q in mgr.get_index_quotes() or []:
                if q.get("code") == code and q.get("prev_close"):
                    return float(q["prev_close"])
            return None
        quotes = mgr.get_quotes([code]) or {}
        q = quotes.get(code)
        if q and q.get("prev_close"):
            return float(q["prev_close"])
    except Exception as exc:  # noqa: BLE001
        log.debug("获取实时昨收失败 code=%s: %s", code, exc)
    return None


def _fetch_today_intraday_rows(code: str, kl_type: KL_TYPE, now_bj: datetime) -> list[dict[str, Any]]:
    today = now_bj.strftime("%Y-%m-%d")
    if not os.environ.get("MAIRUI_LICENCE"):
        return []
    # 统一使用 CMairui（指数自动分流到 /hsindex/history/，个股走 /hsstock/history/）；
    # 不走 /hsstock/today，避免指数代码返回同号个股价格。
    try:
        from ChanAnalyse.DataAPI.MairuiAPI import CMairui

        klus = list(
            CMairui(
                code=code,
                k_type=kl_type,
                begin_date=today,
                end_date=today,
                autype=AUTYPE.NONE,
            ).get_kl_data()
        )
        rows = [_klu_to_dict(k) for k in klus]
        return _filter_closed_bar_rows(rows, now_bj)
    except Exception as exc:  # noqa: BLE001
        log.debug("CMairui 当日取数失败 code=%s: %s", code, exc)
    return []


def load_intraday_klus(
    code: str,
    period: str,
    target_type: str = "stock",
    history_limit: int = 240,
    now: Optional[datetime] = None,
    *,
    fetch_live: bool = True,
) -> tuple[list[CKLine_Unit], Optional[float], str]:
    """加载历史只读分钟线 + 当日最新分钟线，返回 ``(klus, prev_close, trade_date)``。"""
    kl_type = PERIOD_MAP.get(period)
    if kl_type is None:
        raise ValueError(f"不支持的监测周期: {period}")
    now_bj = now or _now_bj()
    today_str = now_bj.strftime("%Y-%m-%d")

    merged: dict[str, dict[str, Any]] = {}
    prev_close: Optional[float] = None
    db_path = _duckdb_path()
    if os.path.exists(db_path):
        try:
            with KLineStore(db_path, read_only=True) as store:
                df = store.query(code, kl_type.name, AUTYPE.NONE.name)
                if df.empty:
                    df = store.query(code, kl_type.name, AUTYPE.QFQ.name)
                if not df.empty:
                    tail_df = df.tail(history_limit)
                    for row in tail_df.to_dict(orient="records"):
                        tk = str(row["time_key"])
                        merged[tk] = row
                # 读取最近早于今日的日线收盘作为昨收基准
                day_df = store.query(code, KL_TYPE.K_DAY.name, AUTYPE.QFQ.name)
                if day_df.empty:
                    day_df = store.query(code, KL_TYPE.K_DAY.name, AUTYPE.NONE.name)
                if not day_df.empty:
                    before_today = day_df[day_df["time_key"] < today_str]
                    ref = before_today if not before_today.empty else day_df
                    prev_close = float(ref.iloc[-1]["close"])
        except Exception as exc:  # noqa: BLE001
            log.warning("只读加载 DuckDB K线失败 code=%s period=%s: %s", code, period, exc)

    if fetch_live:
        live_rows = _fetch_today_intraday_rows(code, kl_type, now_bj)
        for row in live_rows:
            merged[str(row["time_key"])] = row

    live_pc = _fetch_live_quote_prev_close(code, target_type)
    if live_pc is not None and live_pc > 0:
        prev_close = live_pc

    ordered_keys = sorted(merged.keys())[-history_limit:]
    klus = [_row_to_klu(merged[k]) for k in ordered_keys]
    trade_date = ordered_keys[-1][:10] if ordered_keys else today_str
    return klus, prev_close, trade_date


def run_chan_in_memory(
    code: str,
    period: str,
    klus: list[CKLine_Unit],
) -> Optional[CChan]:
    """用传入的 K 线列表在内存中执行 CChan 计算（不读取任何外部数据库）。"""
    kl_type = PERIOD_MAP.get(period)
    if kl_type is None or len(klus) < 5:
        return None
    # __init__ 时置 trigger_step=True 跳过 self.load()，随后切回 False 让 trigger_load 走全量完结
    conf = CChanConfig(build_conf({"trigger_step": True, "kl_data_check": False}))
    chan = CChan(
        code=code,
        data_src=DATA_SRC.BAO_STOCK,
        lv_list=[kl_type],
        config=conf,
        autype=AUTYPE.NONE,
    )
    chan.conf.trigger_step = False
    chan.trigger_load({kl_type: klus})
    return chan


def _bi_divergence_flag(bi_list: list[Any], chan: Optional[Any]) -> Optional[bool]:
    if len(bi_list) < 3:
        return None
    b_conf = getattr(getattr(getattr(chan, "conf", None), "bs_point_conf", None), "b_conf", None)
    if b_conf is not None:
        res = cal_last_divergence(bi_list, b_conf)
        if res is not None:
            return res
    # 当全局配置为 legacy (divergence_rate=inf) 时，用严格量比 0.9 + MACD_ALGO.AREA 兜底监测背驰
    fallback_conf = SimpleNamespace(divergence_rate=0.9, macd_algo=MACD_ALGO.AREA)
    return cal_last_divergence(bi_list, fallback_conf)


def _format_bi_metric(bi: Any) -> Optional[float]:
    try:
        return float(bi.cal_macd_metric(MACD_ALGO.AREA, is_reverse=False))
    except Exception:  # noqa: BLE001
        return None


def evaluate_events(
    code: str,
    name: str,
    target_type: str,
    period: str,
    klus: list[CKLine_Unit],
    chan: Any,
    prev_close: Optional[float] = None,
    pct_threshold: Optional[float] = None,
) -> list[dict[str, Any]]:
    """对单标的单周期的最新缠论状态与 K 线异动进行规则判定，返回事件列表。"""
    if not klus or chan is None:
        return []
    kl_type = PERIOD_MAP.get(period)
    if kl_type is None or kl_type not in chan.kl_datas:
        return []

    kl_list = chan.kl_datas[kl_type]
    last_klu = klus[-1]
    bar_time = str(last_klu.time)
    trade_date = bar_time[:10]
    last_close = float(last_klu.close)
    threshold = float(pct_threshold) if pct_threshold is not None else (
        1.0 if target_type == "index" else 3.0
    )

    events: list[dict[str, Any]] = []

    # 1. 涨跌幅异动（相对昨收的日累计台阶，以及单根 K 线突发大幅波动）
    if prev_close is not None and prev_close > 0:
        day_pct = (last_close - prev_close) / prev_close * 100.0
        bucket = int(abs(day_pct) // threshold)
        if bucket >= 1:
            sign = "up" if day_pct >= 0 else "down"
            direction = "上涨" if day_pct >= 0 else "下跌"
            dir_flag = "bull" if day_pct >= 0 else "bear"
            cat_label = f"{'涨幅' if day_pct >= 0 else '跌幅'}异动(≥{threshold:.1f}%)"
            detail = (
                f"最新价 {last_close:.2f}，较昨收 {prev_close:.2f} "
                f"{direction} {abs(day_pct):.2f}%（{bar_time}）"
            )
            events.append(
                {
                    "event_type": "pct_move",
                    "event_key": f"pct:{code}:{period}:{trade_date}:day:{sign}:{bucket}",
                    "bar_time": bar_time,
                    "period": period,
                    "direction": dir_flag,
                    "category_label": cat_label,
                    "detail": detail,
                    "title": f"{name}({code}) 日内{direction}触发 {threshold:.1f}% 阈值",
                    "summary": (
                        f"最新价 {last_close:.2f}，较昨收 {prev_close:.2f} "
                        f"{direction} {abs(day_pct):.2f}%（{period} 周期观察，{bar_time}）"
                    ),
                }
            )
    if len(klus) >= 2:
        prev_bar_close = float(klus[-2].close)
        if prev_bar_close > 0:
            bar_pct = (last_close - prev_bar_close) / prev_bar_close * 100.0
            if abs(bar_pct) >= threshold:
                direction = "急涨" if bar_pct >= 0 else "急跌"
                dir_flag = "bull" if bar_pct >= 0 else "bear"
                cat_label = f"单K{direction}(≥{threshold:.1f}%)"
                detail = (
                    f"单根 K 线{direction} {abs(bar_pct):.2f}%"
                    f"（{prev_bar_close:.2f} -> {last_close:.2f}，{bar_time}）"
                )
                events.append(
                    {
                        "event_type": "pct_move",
                        "event_key": f"pct:{code}:{period}:{bar_time}:bar",
                        "bar_time": bar_time,
                        "period": period,
                        "direction": dir_flag,
                        "category_label": cat_label,
                        "detail": detail,
                        "title": f"{name}({code}) [{period}] 单K{direction}",
                        "summary": f"[{period}] {detail}",
                    }
                )

    # 2. 缠论买卖点（含预测/未确认与已确认，检查最近 2 根 K 线）
    bs_point_lst = getattr(kl_list, "bs_point_lst", None)
    if bs_point_lst is not None:
        latest_idx = getattr(last_klu, "idx", len(klus) - 1)
        for bsp in bs_point_lst.getSortedBspList():
            klu_ref = getattr(bsp, "klu", None) or bsp.bi.get_end_klu()
            bsp_idx = getattr(klu_ref, "idx", -1)
            if bsp_idx < latest_idx - 1:
                continue
            sure = bool(bsp_is_sure(bsp, bs_point_lst))
            is_buy = bool(getattr(bsp, "is_buy", True))
            status_tag = "已确认" if sure else "预测/未确认"
            label = _format_bsp_types(bsp)
            bsp_time = str(klu_ref.time)
            bsp_val = float(klu_ref.low if is_buy else klu_ref.high)
            dir_flag = "bull" if is_buy else "bear"
            cat_label = f"{'缠论买点' if is_buy else '缠论卖点'}·{label}({status_tag})"
            detail = (
                f"{bsp_time} 触发「{status_tag}」{label}信号，"
                f"信号位 {bsp_val:.2f}（最新收盘 {last_close:.2f}）"
            )
            events.append(
                {
                    "event_type": "bsp_signal",
                    "event_key": f"bsp:{code}:{period}:{label}:{bsp_time}:{int(sure)}",
                    "bar_time": bsp_time,
                    "period": period,
                    "direction": dir_flag,
                    "category_label": cat_label,
                    "detail": detail,
                    "title": f"{name}({code}) [{period}] 出现{status_tag}缠论{label}",
                    "summary": f"[{period}] {detail}",
                }
            )

    # 3. 离开或进入最近一个中枢区间
    zs_list = list(getattr(kl_list, "zs_list", None) or [])
    if zs_list and len(klus) >= 2:
        zs = zs_list[-1]
        zs_low = float(zs.low)
        zs_high = float(zs.high)
        if zs_low <= zs_high:
            prev_c = float(klus[-2].close)
            prev_in = zs_low <= prev_c <= zs_high
            curr_in = zs_low <= last_close <= zs_high
            if prev_in and not curr_in:
                is_up = last_close > zs_high
                move_dir = "向上突破离开" if is_up else "向下跌破离开"
                dir_flag = "bull" if is_up else "bear"
                cat_label = f"{move_dir}中枢"
                detail = (
                    f"{bar_time} 收盘 {last_close:.2f} "
                    f"{move_dir}最近中枢区间 [{zs_low:.2f}, {zs_high:.2f}]"
                    f"（前一棒 {prev_c:.2f} 位于中枢内）"
                )
                events.append(
                    {
                        "event_type": "zs_transition",
                        "event_key": (
                            f"zs:{code}:{period}:leave:{bar_time}:"
                            f"{zs_low:.2f}:{zs_high:.2f}"
                        ),
                        "bar_time": bar_time,
                        "period": period,
                        "direction": dir_flag,
                        "category_label": cat_label,
                        "detail": detail,
                        "title": f"{name}({code}) [{period}] {move_dir}最近中枢",
                        "summary": f"[{period}] {detail}",
                    }
                )
            elif not prev_in and curr_in:
                from_side = "自上方回落进入" if prev_c > zs_high else "自下方回抽进入"
                cat_label = f"{'回落' if prev_c > zs_high else '回抽'}进入中枢"
                detail = (
                    f"{bar_time} 收盘 {last_close:.2f} "
                    f"{from_side}最近中枢区间 [{zs_low:.2f}, {zs_high:.2f}]"
                    f"（前一棒 {prev_c:.2f}）"
                )
                events.append(
                    {
                        "event_type": "zs_transition",
                        "event_key": (
                            f"zs:{code}:{period}:enter:{bar_time}:"
                            f"{zs_low:.2f}:{zs_high:.2f}"
                        ),
                        "bar_time": bar_time,
                        "period": period,
                        "direction": "neutral",
                        "category_label": cat_label,
                        "detail": detail,
                        "title": f"{name}({code}) [{period}] {from_side}最近中枢",
                        "summary": f"[{period}] {detail}",
                    }
                )

    # 4. 与最近一个同向笔出现背驰
    bi_list = list(getattr(kl_list, "bi_list", None) or [])
    if len(bi_list) >= 3:
        cur_bi = bi_list[-1]
        prev_same_bi = bi_list[-3]
        latest_idx = getattr(last_klu, "idx", len(klus) - 1)
        cur_end_klu = cur_bi.get_end_klu()
        cur_end_idx = getattr(cur_end_klu, "idx", -1)
        if cur_end_idx >= latest_idx - 2:
            diverged = _bi_divergence_flag(bi_list, chan)
            if diverged is True:
                is_down_bi = bool(cur_bi.is_down())
                dir_cn = "向下笔(底背驰观察)" if is_down_bi else "向上笔(顶背驰观察)"
                dir_flag = "bull" if is_down_bi else "bear"
                cat_label = "底背驰" if is_down_bi else "顶背驰"
                cur_begin_t = str(cur_bi.get_begin_klu().time)
                cur_end_t = str(cur_end_klu.time)
                cur_m = _format_bi_metric(cur_bi)
                prev_m = _format_bi_metric(prev_same_bi)
                metric_note = (
                    f"，MACD面积对比 {cur_m:.3f} vs 前同向笔 {prev_m:.3f}"
                    if cur_m is not None and prev_m is not None
                    else ""
                )
                detail = (
                    f"当前{dir_cn}（{cur_begin_t} -> {cur_end_t}，"
                    f"末值 {cur_bi.get_end_val():.2f}）较前一同向笔"
                    f"（末值 {prev_same_bi.get_end_val():.2f}）出现力度背驰"
                    f"{metric_note}"
                )
                events.append(
                    {
                        "event_type": "bi_divergence",
                        "event_key": f"div:{code}:{period}:{'down' if is_down_bi else 'up'}:{cur_begin_t}:{cur_end_t}",
                        "bar_time": cur_end_t,
                        "period": period,
                        "direction": dir_flag,
                        "category_label": cat_label,
                        "detail": detail,
                        "title": f"{name}({code}) [{period}] 同向笔出现背驰",
                        "summary": f"[{period}] {detail}",
                    }
                )

    return events
