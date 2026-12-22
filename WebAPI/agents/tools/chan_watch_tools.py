# -*- coding: utf-8 -*-
"""缠论盘中走势监测 Agent 工具：绑定、解绑、查询监测清单，以及按需重画缠论 K 线图。"""

from __future__ import annotations

import logging
from typing import Optional

from ...chan_service import (
    PERIOD_MAP,
    _compute_chan,
    _resolve_data_src,
    compute_sub_chan,
    resolve_sub_level,
)
from ...chan_watch import analyzer, chart_renderer, service as watch_service
from ...notify.channels import wecom_bot as wecom_bot_channel

log = logging.getLogger("agents.tools.chan_watch_tools")

_CHART_PERIOD_ALIASES: dict[str, str] = {
    "5m": "5m",
    "5分": "5m",
    "5分钟": "5m",
    "15m": "15m",
    "15分": "15m",
    "15分钟": "15m",
    "30m": "30m",
    "30分": "30m",
    "30分钟": "30m",
    "60m": "60m",
    "60分": "60m",
    "60分钟": "60m",
    "1h": "60m",
    "1小时": "60m",
    "1d": "1d",
    "d": "1d",
    "day": "1d",
    "日": "1d",
    "日线": "1d",
    "1w": "1w",
    "w": "1w",
    "week": "1w",
    "周": "1w",
    "周线": "1w",
    "1m": "1M",
    "m": "1M",
    "month": "1M",
    "月": "1M",
    "月线": "1M",
}


def _normalize_chart_period(raw: Optional[str]) -> str:
    text = str(raw or "1d").strip()
    if text == "1M":
        return "1M"
    return _CHART_PERIOD_ALIASES.get(text.lower(), text if text in PERIOD_MAP else "1d")


def bind_chan_monitor(
    target: str,
    periods: Optional[list[str]] = None,
    user_id: Optional[int] = None,
) -> dict:
    """绑定个股或指数的盘中缠论监测（支持逗号/空白分隔批量绑定），user_id 由 runner 服务端注入。"""
    uid = int(user_id) if user_id is not None else 1
    if len(watch_service.split_targets(target)) > 1:
        return watch_service.bind_targets(uid, target, periods=periods)
    return watch_service.bind_target(uid, target, periods=periods)


def unbind_chan_monitor(
    target: str,
    user_id: Optional[int] = None,
) -> dict:
    """解绑个股或指数的盘中缠论监测（支持逗号/空白分隔批量解绑），user_id 由 runner 服务端注入。"""
    uid = int(user_id) if user_id is not None else 1
    if len(watch_service.split_targets(target)) > 1:
        return watch_service.unbind_targets(uid, target)
    return watch_service.unbind_target(uid, target)


def list_chan_monitors(user_id: Optional[int] = None) -> dict:
    """查看当前用户的盘中缠论监测列表（含默认三大指数与已绑定个股）。"""
    uid = int(user_id) if user_id is not None else 1
    return watch_service.list_targets(uid)


def send_chan_kline_chart(
    target: str,
    period: str = "1d",
    bars: int = 100,
    show_pattern: Optional[bool] = None,
    user_id: Optional[int] = None,
) -> dict:
    """为指定标的重新渲染高清缠论 K 线 PNG（含笔/线段/中枢/买卖点/「介」/可选买卖形态），并推送到当前用户企微。"""
    resolved = watch_service.resolve_target(target)
    if not resolved:
        return {"ok": False, "error": f"未找到匹配的股票或指数: {target}"}

    code = resolved["code"]
    name = resolved["name"]
    target_type = resolved.get("target_type") or "stock"
    norm_period = _normalize_chart_period(period)
    kl_type = PERIOD_MAP.get(norm_period)
    if kl_type is None:
        return {"ok": False, "error": f"不支持的周期: {period}"}

    try:
        eff_bars = max(20, min(int(bars), 200))
    except (TypeError, ValueError):
        eff_bars = 100

    eff_show_pattern = (norm_period in ("30m", "60m")) if show_pattern is None else bool(show_pattern)

    prev_close: Optional[float] = None
    sub_chan = None
    sub_kl_type = resolve_sub_level(kl_type)

    if norm_period in ("5m", "15m", "30m", "60m"):
        hist_lim = max(eff_bars + 180, analyzer._DEFAULT_HISTORY_LIMITS.get(norm_period, 240))
        klus, prev_close, _ = analyzer.load_intraday_klus(
            code,
            norm_period,
            target_type=target_type,
            history_limit=hist_lim,
            fetch_live=False,
        )
        chan = analyzer.run_chan_in_memory(code, norm_period, klus) if klus else None
        if chan is None:
            return {"ok": False, "code": code, "name": name, "period": norm_period, "error": "K 线数据不足"}
        if sub_kl_type is not None:
            from ...chan_service import PERIOD_CANONICAL

            sub_period = PERIOD_CANONICAL.get(sub_kl_type)
            if sub_period:
                sub_lim = max(eff_bars * 4, analyzer._DEFAULT_HISTORY_LIMITS.get(sub_period, 600))
                sub_klus, _, _ = analyzer.load_intraday_klus(
                    code,
                    sub_period,
                    target_type=target_type,
                    history_limit=sub_lim,
                    fetch_live=False,
                )
                sub_chan = analyzer.run_chan_in_memory(code, sub_period, sub_klus) if sub_klus else None
        latest_close = float(klus[-1].close)
        latest_time = str(klus[-1].time)
    else:
        data_src = _resolve_data_src(norm_period)
        chan = _compute_chan(code, kl_type, data_src)
        sub_chan = compute_sub_chan(code, kl_type)
        kl_list = chan[kl_type]
        all_klus = list(kl_list.klu_iter())
        if not all_klus:
            return {"ok": False, "code": code, "name": name, "period": norm_period, "error": "K 线数据不足"}
        latest_close = float(all_klus[-1].close)
        latest_time = str(all_klus[-1].time)
        if len(all_klus) >= 2:
            prev_close = float(all_klus[-2].close)

    png_bytes = chart_renderer.render_chan_chart_png(
        code=code,
        name=name,
        period=norm_period,
        chan=chan,
        kl_type=kl_type,
        sub_chan=sub_chan,
        sub_kl_type=sub_kl_type,
        max_bars=eff_bars,
        show_pattern=eff_show_pattern,
        prev_close=prev_close,
    )
    if not png_bytes:
        return {"ok": False, "code": code, "name": name, "period": norm_period, "error": "K 线图渲染失败"}

    uid = int(user_id) if user_id is not None else 1
    sent_to_wecom = False
    send_error: Optional[str] = None
    try:
        bot = wecom_bot_channel._get_bot()
        chat_id = wecom_bot_channel._find_chat_id(uid) if bot is not None else ""
        if bot is not None and chat_id and hasattr(bot, "send_image"):
            bot.send_image(chat_id, png_bytes, filename=f"{code}_{norm_period}_{eff_bars}.png")
            sent_to_wecom = True
        else:
            send_error = "wecom bot offline or user unbound"
    except Exception as exc:  # noqa: BLE001
        log.warning("send_chan_kline_chart 推企微失败 code=%s: %s", code, exc)
        send_error = str(exc)

    res = {
        "ok": True,
        "code": code,
        "name": name,
        "period": norm_period,
        "bars": eff_bars,
        "show_pattern": eff_show_pattern,
        "latest_close": latest_close,
        "latest_time": latest_time,
        "image_bytes_len": len(png_bytes),
        "sent_to_wecom": sent_to_wecom,
    }
    if send_error:
        res["note"] = send_error
    return res
