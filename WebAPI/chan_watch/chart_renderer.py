# -*- coding: utf-8 -*-
"""
缠论高清 K 线 PNG 渲染器（面向对象 Matplotlib，线程安全，永不使用 pyplot）。

视觉对齐前端 ``Front/src/components/chan/palette.ts``（DARK 主题）与 ``KLineChart.vue``：
- 蜡烛图：红涨 ``#F6465D`` / 绿跌 ``#2EBD85``；
- 笔（``#9BA1A8``，实线=已确认 / 虚线=未确认，末端背驰带玫瑰红晕光）；
- 线段（``#3B82F6``，实线/虚线）；
- 笔中枢（灰半透明框 + 中轴虚线）与线段中枢（蓝半透明框 + 中轴虚线）；
- 买卖点标签（``1B/2B/L2B/3B(后)/3B(内)/PZ-B`` 等，含 ``·介`` 后缀与预测分数）；
- 买卖形态标签（仅 ``show_pattern=True``，默认仅 ``30m``/``60m`` 开启，含确认与 ``-预`` 三态）；
- 副图 1：成交量柱；副图 2：MACD（12, 26, 9，先基于全量 K 线算完再切片展示窗口）。
"""

from __future__ import annotations

import bisect
import io
import logging
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from matplotlib import font_manager
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from matplotlib.font_manager import FontProperties
from matplotlib.gridspec import GridSpec
from matplotlib.patches import Rectangle
from matplotlib.ticker import FuncFormatter

from ChanAnalyse.Common.CEnum import KL_TYPE

from ..serializer import serialize_chan

log = logging.getLogger("chan_watch.chart_renderer")

_BEIJING_TZ = timezone(timedelta(hours=8))

# 主题色板（对齐 Front/src/components/chan/palette.ts DARK）
_BG_COLOR = "#0B0F17"
_PANEL_BG = "#0E131D"
_GRID_COLOR = "#1B2333"
_AXIS_EDGE = "#263145"
_TEXT_PRIMARY = "#E5E7EB"
_TEXT_MUTED = "#9CA3AF"

_RISE = "#F6465D"
_FALL = "#2EBD85"
_NEUTRAL = "#9BA1A8"
_BI_COLOR = "#9BA1A8"
_SEG_COLOR = "#3B82F6"
_DIV_GLOW = "#FF526C"
_ZS_BI_FACE = (155 / 255, 161 / 255, 168 / 255, 0.11)
_ZS_BI_EDGE = (155 / 255, 161 / 255, 168 / 255, 0.55)
_ZS_SEG_FACE = (59 / 255, 130 / 255, 246 / 255, 0.10)
_ZS_SEG_EDGE = (59 / 255, 130 / 255, 246 / 255, 0.65)
_BUY_FILL = "#3A1622"
_SELL_FILL = "#123228"
_PAT_BUY_ACCENT = "#F59E0B"
_PAT_SELL_ACCENT = "#06B6D4"
_PAT_BG = "#0D1117"

_BSP_CODE_MAP: dict[str, tuple[str, str]] = {
    "1": ("1B", "1S"),
    "1p": ("PZ-B", "PZ-S"),
    "2": ("2B", "2S"),
    "2s": ("L2B", "L2S"),
    "2p": ("L2B", "L2S"),
    "3": ("3B", "3S"),
    "3a": ("3B(后)", "3S(后)"),
    "3b": ("3B(内)", "3S(内)"),
}

_FONT_CANDIDATES = (
    "Hiragino Sans GB",
    "Heiti SC",
    "PingFang SC",
    "Songti SC",
    "Hiragino Kaku Gothic ProN",
    "Microsoft YaHei",
    "SimHei",
    "Noto Sans CJK SC",
    "Arial Unicode MS",
)
_CACHED_FONT_NAME: Optional[str] = None


def _resolve_cjk_font() -> Optional[str]:
    global _CACHED_FONT_NAME
    if _CACHED_FONT_NAME is not None:
        return _CACHED_FONT_NAME or None
    available = {f.name for f in font_manager.fontManager.ttflist}
    for name in _FONT_CANDIDATES:
        if name in available:
            _CACHED_FONT_NAME = name
            return name
    _CACHED_FONT_NAME = ""
    return None


def _font(size: float, weight: str = "normal") -> FontProperties:
    family = _resolve_cjk_font()
    if family:
        return FontProperties(family=family, size=size, weight=weight)
    return FontProperties(size=size, weight=weight)


def _format_bsp_code_label(bsp: dict[str, Any]) -> str:
    is_buy = bool(bsp.get("is_buy", True))
    idx = 0 if is_buy else 1
    labels: list[str] = []
    for raw in bsp.get("types") or ():
        key = str(raw)
        pair = _BSP_CODE_MAP.get(key)
        if pair is not None:
            labels.append(pair[idx])
        else:
            labels.append(f"{key}{'B' if is_buy else 'S'}")
    base = "/".join(dict.fromkeys(labels)) or ("B" if is_buy else "S")
    if bsp.get("entry"):
        base += "·介"
    if not bsp.get("is_sure"):
        score = (bsp.get("grade") or {}).get("score")
        if score is not None:
            base += f" {score}"
    return base


def _format_volume_hands(x: float) -> str:
    """将「手」数量格式化为紧凑中文标签（手 / 万手 / 亿手）。"""
    abs_x = abs(x)
    if abs_x >= 1e8:
        s = f"{x / 1e8:.2f}".rstrip("0").rstrip(".")
        return f"{s}亿手"
    if abs_x >= 1e4:
        s = f"{x / 1e4:.1f}".rstrip("0").rstrip(".")
        return f"{s}万手"
    return f"{x:.0f}手"


def _compute_macd(closes: list[float]) -> tuple[list[float], list[float], list[float]]:
    """按标准 (12, 26, 9) 口径计算 DIF / DEA / MACD 柱。"""
    if not closes:
        return [], [], []
    ema12 = closes[0]
    ema26 = closes[0]
    dea = 0.0
    dif_list: list[float] = []
    dea_list: list[float] = []
    hist_list: list[float] = []
    k12 = 2.0 / 13.0
    k26 = 2.0 / 27.0
    k9 = 2.0 / 10.0
    for idx, c in enumerate(closes):
        if idx > 0:
            ema12 = c * k12 + ema12 * (1.0 - k12)
            ema26 = c * k26 + ema26 * (1.0 - k26)
        dif = ema12 - ema26
        dea = dif if idx == 0 else dif * k9 + dea * (1.0 - k9)
        hist = 2.0 * (dif - dea)
        dif_list.append(dif)
        dea_list.append(dea)
        hist_list.append(hist)
    return dif_list, dea_list, hist_list


def _ts_to_x(ts_ms: int, vis_ts: list[int]) -> Optional[float]:
    """将毫秒时间戳映射到当前窗口坐标 [0, n-1]，窗口外返回 None。"""
    if not vis_ts:
        return None
    if ts_ms < vis_ts[0] or ts_ms > vis_ts[-1]:
        return None
    pos = bisect.bisect_left(vis_ts, ts_ms)
    if pos < len(vis_ts) and vis_ts[pos] == ts_ms:
        return float(pos)
    if pos == 0:
        return 0.0
    if pos >= len(vis_ts):
        return float(len(vis_ts) - 1)
    t0, t1 = vis_ts[pos - 1], vis_ts[pos]
    if t1 <= t0:
        return float(pos)
    return (pos - 1) + (ts_ms - t0) / (t1 - t0)


def _clip_segment_to_window(
    t_begin: int,
    v_begin: float,
    t_end: int,
    v_end: float,
    vis_ts: list[int],
) -> Optional[tuple[float, float, float, float]]:
    """把跨左/右边界的笔或线段按时间戳线性插值裁剪到可见窗口内。"""
    if not vis_ts or t_end < vis_ts[0] or t_begin > vis_ts[-1]:
        return None
    span_t = t_end - t_begin
    if t_begin >= vis_ts[0]:
        x0 = _ts_to_x(t_begin, vis_ts)
        y0 = v_begin
    else:
        x0 = 0.0
        ratio = (vis_ts[0] - t_begin) / span_t if span_t > 0 else 0.0
        y0 = v_begin + (v_end - v_begin) * ratio

    if t_end <= vis_ts[-1]:
        x1 = _ts_to_x(t_end, vis_ts)
        y1 = v_end
    else:
        x1 = float(len(vis_ts) - 1)
        ratio = (vis_ts[-1] - t_begin) / span_t if span_t > 0 else 1.0
        y1 = v_begin + (v_end - v_begin) * ratio

    if x0 is None or x1 is None:
        return None
    return x0, y0, x1, y1


def _fmt_dt(ts_ms: int, is_daily_or_above: bool) -> str:
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=_BEIJING_TZ)
    return dt.strftime("%Y-%m-%d") if is_daily_or_above else dt.strftime("%m-%d %H:%M")


def _fmt_header_dt(ts_ms: int, is_daily_or_above: bool) -> str:
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=_BEIJING_TZ)
    return dt.strftime("%Y-%m-%d") if is_daily_or_above else dt.strftime("%Y-%m-%d %H:%M")


def _collect_pattern_annotations(
    patterns: list[dict[str, Any]],
    offset: int,
    n_vis: int,
) -> tuple[list[dict[str, Any]], list[tuple[float, float, float, float, str]]]:
    """复刻前端 KLineChart.vue 形态过滤规则，抽取可见窗口内的形态标签与参考线。"""
    badges: list[dict[str, Any]] = []
    ref_lines: list[tuple[float, float, float, float, str]] = []

    for p in patterns or []:
        is_buy = p.get("direction") != "sell"
        accent = _PAT_BUY_ACCENT if is_buy else _PAT_SELL_ACCENT
        p_name = str(p.get("name") or p.get("type") or "")
        pred = p.get("predict") if isinstance(p.get("predict"), dict) else None
        confirmed = bool(p.get("confirmed"))
        invalid = bool(p.get("invalid"))
        score = int(p.get("score") or 0)

        # 确认态标签（与 KLineChart.vue 一致：未确认 pending 不画确认标签；<45 隐藏）
        is_pending_only = pred is not None and pred.get("outcome") == "pending" and not confirmed
        if not is_pending_only and confirmed and not invalid and score >= 45:
            ci = p.get("confirm_idx")
            if isinstance(ci, int):
                lx = ci - offset
                if 0 <= lx < n_vis:
                    weak_tag = "·弱" if 45 <= score < 60 else ""
                    badges.append(
                        {
                            "x": lx,
                            "is_buy": is_buy,
                            "label": f"{p_name}{weak_tag} {score}",
                            "accent": accent,
                            "dashed": False,
                            "score": score,
                        }
                    )
                    sb = p.get("struct_begin_idx")
                    if isinstance(sb, int):
                        sx = max(0, sb - offset)
                        ref_lines.append(
                            (
                                float(sx),
                                float(p.get("ref_line_low") or 0.0),
                                float(lx),
                                float(p.get("ref_line_high") or 0.0),
                                accent,
                            )
                        )

        # 预测态标签（failed 隐藏；支持分档 tiers）
        if pred is not None and pred.get("outcome") != "failed":
            tiers = pred.get("tiers") or []
            items = (
                [t for t in tiers if isinstance(t, dict) and t.get("outcome") != "failed"]
                if tiers
                else [pred]
            )
            for item in items:
                pi = item.get("pre_idx")
                if not isinstance(pi, int):
                    continue
                lx = pi - offset
                if not (0 <= lx < n_vis):
                    continue
                outcome = item.get("outcome")
                tier = item.get("tier")
                tier_s = f"{tier}°" if tier is not None else ""
                mark = "·确" if outcome == "confirmed" else ""
                pre_score = int(item.get("pre_score") or 0)
                badges.append(
                    {
                        "x": lx,
                        "is_buy": is_buy,
                        "label": f"{p_name}-预{tier_s}{mark} {pre_score}",
                        "accent": accent,
                        "dashed": outcome == "pending",
                        "score": pre_score,
                    }
                )

    return badges, ref_lines


def render_serialized_chart_png(
    code: str,
    name: str,
    period: str,
    serialized: dict[str, Any],
    *,
    max_bars: int = 100,
    show_pattern: Optional[bool] = None,
    prev_close: Optional[float] = None,
) -> bytes:
    """将 ``serialize_chan`` 的计算结果渲染为高清缠论 K 线 PNG 字节流。"""
    klines = list(serialized.get("klines") or [])
    if not klines:
        raise ValueError("klines is empty")

    eff_max = max(20, min(int(max_bars), 240))
    n_total = len(klines)
    offset = max(0, n_total - eff_max)
    vis_klines = klines[offset:]
    n_vis = len(vis_klines)
    vis_ts = [int(k["timestamp"]) for k in vis_klines]
    ts_to_idx = {t: i for i, t in enumerate(vis_ts)}

    if show_pattern is None:
        show_pattern = period in ("30m", "60m")
    is_daily_or_above = period in ("1d", "1w", "1M", "D", "W", "M")

    # 全量 K 线算完 MACD 后再切片，防止左边界 EMA 失真
    all_closes = [float(k["close"]) for k in klines]
    dif_all, dea_all, hist_all = _compute_macd(all_closes)
    vis_dif = dif_all[offset:]
    vis_dea = dea_all[offset:]
    vis_hist = hist_all[offset:]

    opens = [float(k["open"]) for k in vis_klines]
    highs = [float(k["high"]) for k in vis_klines]
    lows = [float(k["low"]) for k in vis_klines]
    closes = [float(k["close"]) for k in vis_klines]
    # 库内统一存「股」，图表展示转为「手」（1 手 = 100 股）
    volumes = [float(k.get("volume") or 0.0) / 100.0 for k in vis_klines]

    low_min = min(lows)
    high_max = max(highs)
    price_span = max(high_max - low_min, max(abs(high_max) * 0.01, 1e-4))

    pat_badges: list[dict[str, Any]] = []
    pat_ref_lines: list[tuple[float, float, float, float, str]] = []
    if show_pattern:
        pat_badges, pat_ref_lines = _collect_pattern_annotations(
            serialized.get("pattern") or [], offset, n_vis
        )

    vis_bsps = [b for b in (serialized.get("bsp") or []) if int(b["t"]) in ts_to_idx]
    has_buy_pat = any(b["is_buy"] for b in pat_badges)
    has_sell_pat = any(not b["is_buy"] for b in pat_badges)

    # 创建画布与三联图（主图 + 成交量 + MACD）
    fig = Figure(figsize=(14.0, 8.2), dpi=180, facecolor=_BG_COLOR)
    FigureCanvasAgg(fig)
    gs = GridSpec(
        3,
        1,
        figure=fig,
        height_ratios=[6.0, 1.25, 1.65],
        hspace=0.06,
        left=0.045,
        right=0.935,
        top=0.915,
        bottom=0.075,
    )
    ax_main = fig.add_subplot(gs[0])
    ax_vol = fig.add_subplot(gs[1], sharex=ax_main)
    ax_macd = fig.add_subplot(gs[2], sharex=ax_main)

    for ax in (ax_main, ax_vol, ax_macd):
        ax.set_facecolor(_PANEL_BG)
        ax.grid(True, color=_GRID_COLOR, linewidth=0.6, alpha=0.85)
        ax.tick_params(colors=_TEXT_MUTED, labelsize=8.5, length=3)
        ax.yaxis.tick_right()
        for spine_name, spine in ax.spines.items():
            spine.set_color(_AXIS_EDGE)
            spine.set_linewidth(0.8)

    def _fmt_price(x: float, _pos: Any = None) -> str:
        if abs(x) >= 500 and price_span >= 20:
            return f"{x:.0f}"
        return f"{x:.2f}"

    def _fmt_vol(x: float, _pos: Any = None) -> str:
        return _format_volume_hands(x)

    def _fmt_macd(x: float, _pos: Any = None) -> str:
        s = f"{x:.2f}" if abs(x) < 10 else f"{x:.1f}"
        if "." in s:
            s = s.rstrip("0").rstrip(".")
        return "0" if s in ("-0", "") else s

    ax_main.yaxis.set_major_formatter(FuncFormatter(_fmt_price))
    ax_vol.yaxis.set_major_formatter(FuncFormatter(_fmt_vol))
    ax_vol.yaxis.get_offset_text().set_visible(False)
    ax_macd.yaxis.set_major_formatter(FuncFormatter(_fmt_macd))

    # 1. 中枢（笔中枢灰框 + 线段中枢蓝框）
    def _draw_zs(items: list[dict[str, Any]], face: tuple, edge: tuple, mid_color: str, z: int) -> None:
        for zs in items or []:
            t0 = int(zs["begin_t"])
            t1 = int(zs["end_t"])
            if t1 < vis_ts[0] or t0 > vis_ts[-1]:
                continue
            x0 = _ts_to_x(max(t0, vis_ts[0]), vis_ts)
            x1 = _ts_to_x(min(t1, vis_ts[-1]), vis_ts)
            if x0 is None or x1 is None:
                continue
            if x1 <= x0:
                x1 = x0 + 0.6
            z_low = float(zs["low"])
            z_high = float(zs["high"])
            z_mid = float(zs["mid"])
            rect = Rectangle(
                (x0 - 0.3, z_low),
                (x1 - x0) + 0.6,
                max(z_high - z_low, 1e-6),
                facecolor=face,
                edgecolor=edge,
                linewidth=0.9,
                zorder=z,
            )
            ax_main.add_patch(rect)
            ax_main.plot(
                [x0 - 0.3, x1 + 0.3],
                [z_mid, z_mid],
                color=mid_color,
                linestyle="--",
                linewidth=0.75,
                alpha=0.65,
                zorder=z,
            )

    _draw_zs(serialized.get("zs") or [], _ZS_BI_FACE, _ZS_BI_EDGE, _BI_COLOR, z=1)
    _draw_zs(serialized.get("seg_zs") or [], _ZS_SEG_FACE, _ZS_SEG_EDGE, _SEG_COLOR, z=2)

    # 2. 形态参考虚线（仅 show_pattern=True）
    if show_pattern:
        for sx, y0, ex, y1, accent in pat_ref_lines:
            if y0 > 0 and y1 > 0:
                ax_main.plot(
                    [sx, ex],
                    [y0, y1],
                    color=accent,
                    linestyle="--",
                    linewidth=0.9,
                    alpha=0.45,
                    zorder=2,
                )

    # 3. K 线蜡烛与成交量
    candle_w = 0.60
    for i in range(n_vis):
        o, h, l, c, v = opens[i], highs[i], lows[i], closes[i], volumes[i]
        color = _RISE if c > o else (_FALL if c < o else _NEUTRAL)
        ax_main.plot([i, i], [l, h], color=color, linewidth=1.0, zorder=3)
        body_low = min(o, c)
        body_h = max(abs(c - o), price_span * 0.002)
        ax_main.add_patch(
            Rectangle(
                (i - candle_w / 2.0, body_low),
                candle_w,
                body_h,
                facecolor=color,
                edgecolor=color,
                linewidth=0.5,
                zorder=3,
            )
        )
        ax_vol.bar(i, v, width=0.64, color=color, alpha=0.78, zorder=2)

    # 4. 笔与线段（含虚笔/虚段虚线 + 末笔背驰晕光）
    for bi in serialized.get("bi") or []:
        seg_pts = _clip_segment_to_window(
            int(bi["begin"]["t"]),
            float(bi["begin"]["v"]),
            int(bi["end"]["t"]),
            float(bi["end"]["v"]),
            vis_ts,
        )
        if seg_pts is None:
            continue
        x0, y0, x1, y1 = seg_pts
        ls = "-" if bi.get("is_sure", True) else "--"
        if bi.get("is_divergence") is True:
            ax_main.plot([x0, x1], [y0, y1], color=_DIV_GLOW, linewidth=5.2, alpha=0.22, zorder=4)
            ax_main.plot([x0, x1], [y0, y1], color=_DIV_GLOW, linewidth=2.5, alpha=0.52, zorder=4)
        ax_main.plot([x0, x1], [y0, y1], color=_BI_COLOR, linestyle=ls, linewidth=1.45, zorder=4)

    for seg in serialized.get("seg") or []:
        seg_pts = _clip_segment_to_window(
            int(seg["begin"]["t"]),
            float(seg["begin"]["v"]),
            int(seg["end"]["t"]),
            float(seg["end"]["v"]),
            vis_ts,
        )
        if seg_pts is None:
            continue
        x0, y0, x1, y1 = seg_pts
        ls = "-" if seg.get("is_sure", True) else "--"
        ax_main.plot([x0, x1], [y0, y1], color=_SEG_COLOR, linestyle=ls, linewidth=2.15, zorder=5)

    # 5. Y 轴区间扩边（为买卖点与形态胶囊留足安全带，避免压住蜡烛）
    bottom_pad = 0.23 if has_buy_pat else 0.16
    top_pad = 0.23 if has_sell_pat else 0.16
    y_min = low_min - price_span * bottom_pad
    y_max = high_max + price_span * top_pad
    ax_main.set_ylim(y_min, y_max)
    ax_main.set_xlim(-1.8, n_vis + 1.2)

    # 最新价水平虚线 + 右轴标签（置于右轴刻度列上方，避免压字）
    last_close = closes[-1]
    last_color = _RISE if last_close >= opens[-1] else _FALL
    ax_main.axhline(last_close, color=last_color, linestyle=":", linewidth=0.95, alpha=0.85, zorder=2)
    ax_main.text(
        1.006,
        last_close,
        f"{last_close:.2f}",
        transform=ax_main.get_yaxis_transform(),
        clip_on=False,
        color="#FFFFFF",
        fontproperties=_font(8.0, "bold"),
        va="center",
        ha="left",
        bbox=dict(boxstyle="round,pad=0.22", facecolor=last_color, edgecolor="none"),
        zorder=12,
    )

    # 6. 买卖点标记（带简单防遮挡层级）
    buy_slots: list[tuple[float, int]] = []
    sell_slots: list[tuple[float, int]] = []
    for bsp in sorted(vis_bsps, key=lambda item: int(item["t"])):
        bx = float(ts_to_idx[int(bsp["t"])])
        is_buy = bool(bsp.get("is_buy", True))
        is_sure = bool(bsp.get("is_sure", False))
        label = _format_bsp_code_label(bsp)
        color = _RISE if is_buy else _FALL
        fill = _BUY_FILL if is_buy else _SELL_FILL
        anchor_y = lows[int(bx)] if is_buy else highs[int(bx)]

        slots = buy_slots if is_buy else sell_slots
        level = 0
        used = {lv for sx, lv in slots if abs(sx - bx) <= 5.5}
        while level in used:
            level += 1
        slots.append((bx, level))

        step_y = price_span * (0.058 + 0.052 * min(level, 3))
        label_y = anchor_y - step_y if is_buy else anchor_y + step_y
        label_y = max(y_min + price_span * 0.055, min(y_max - price_span * 0.055, label_y))

        ax_main.plot(
            [bx, bx],
            [anchor_y, label_y],
            color=color,
            linestyle="--",
            linewidth=0.95,
            alpha=0.85,
            zorder=7,
        )
        ax_main.text(
            bx,
            label_y,
            label,
            color=color,
            fontproperties=_font(8.2, "bold"),
            ha="center",
            va="center",
            bbox=dict(
                boxstyle="round,pad=0.26",
                facecolor=fill,
                edgecolor=color,
                linewidth=1.0,
                linestyle="-" if is_sure else "--",
            ),
            zorder=8,
        )

    # 7. 买卖形态安全带胶囊（仅 show_pattern=True）
    if show_pattern and pat_badges:
        pat_buy_slots: list[tuple[float, int]] = []
        pat_sell_slots: list[tuple[float, int]] = []
        for pb in sorted(pat_badges, key=lambda item: (-item["score"], item["x"])):
            px = float(pb["x"])
            is_buy = bool(pb["is_buy"])
            slots = pat_buy_slots if is_buy else pat_sell_slots
            lane = 0
            used = {lv for sx, lv in slots if abs(sx - px) <= 10.0}
            while lane in used:
                lane += 1
            if lane >= 3:
                continue
            slots.append((px, lane))

            anchor_y = lows[int(px)] if is_buy else highs[int(px)]
            if is_buy:
                belt_y = y_min + price_span * (0.038 + 0.048 * lane)
            else:
                belt_y = y_max - price_span * (0.038 + 0.048 * lane)

            ax_main.plot(
                [px, px],
                [anchor_y, belt_y],
                color=pb["accent"],
                linestyle="--",
                linewidth=0.85,
                alpha=0.75,
                zorder=6,
            )
            ax_main.text(
                px,
                belt_y,
                pb["label"],
                color="#F3F4F6",
                fontproperties=_font(7.8, "bold"),
                ha="center",
                va="center",
                bbox=dict(
                    boxstyle="round,pad=0.24",
                    facecolor=_PAT_BG,
                    edgecolor=pb["accent"],
                    linewidth=1.0,
                    linestyle="--" if pb["dashed"] else "-",
                ),
                zorder=9,
            )

    # 8. 副图 MACD
    for i in range(n_vis):
        hv = vis_hist[i]
        h_color = _RISE if hv >= 0 else _FALL
        ax_macd.bar(i, hv, width=0.58, color=h_color, alpha=0.80, zorder=2)
    xs = list(range(n_vis))
    ax_macd.plot(xs, vis_dif, color="#FACC15", linewidth=1.1, label="DIF", zorder=3)
    ax_macd.plot(xs, vis_dea, color="#38BDF8", linewidth=1.1, label="DEA", zorder=3)
    ax_macd.axhline(0.0, color=_AXIS_EDGE, linewidth=0.8, zorder=1)

    # 副图角标与坐标轴清理
    ax_vol.text(
        0.008,
        0.82,
        "VOL",
        transform=ax_vol.transAxes,
        color=_TEXT_MUTED,
        fontproperties=_font(8.0, "bold"),
    )
    ax_macd.text(
        0.008,
        0.82,
        "MACD(12,26,9)  DIF(黄)  DEA(蓝)",
        transform=ax_macd.transAxes,
        color=_TEXT_MUTED,
        fontproperties=_font(8.0),
    )

    ax_main.tick_params(labelbottom=False)
    ax_vol.tick_params(labelbottom=False)
    tick_count = min(9, max(4, n_vis // 12))
    tick_positions = sorted({int(round(i * (n_vis - 1) / max(1, tick_count - 1))) for i in range(tick_count)})
    ax_macd.set_xticks(tick_positions)
    ax_macd.set_xticklabels(
        [_fmt_dt(vis_ts[pos], is_daily_or_above) for pos in tick_positions],
        fontproperties=_font(8.2),
        color=_TEXT_MUTED,
    )
    for ax in (ax_main, ax_vol, ax_macd):
        for lbl in ax.get_yticklabels():
            lbl.set_fontproperties(_font(8.0))

    # 顶部标题与图例
    pct_str = ""
    if prev_close is not None and prev_close > 0:
        pct = (last_close - prev_close) / prev_close * 100.0
        pct_str = f"  {pct:+.2f}%"
    elif n_vis >= 2 and closes[0] > 0:
        pct_win = (last_close - closes[0]) / closes[0] * 100.0
        pct_str = f"  区间{pct_win:+.2f}%"

    last_time_str = _fmt_header_dt(vis_ts[-1], is_daily_or_above)
    header = f"{name} ({code})  [{period}]   收 {last_close:.2f}{pct_str}   截至 {last_time_str}   近{n_vis}根K线"
    fig.text(0.045, 0.962, header, color=_TEXT_PRIMARY, fontproperties=_font(12.5, "bold"))

    legend = "图例: 灰实/虚线=笔(粉晕=背驰)  蓝线=线段  灰/蓝框=笔/段中枢  红/绿标=买卖点(·介=区间套/辅助)"
    if show_pattern:
        legend += "  琥珀/青框=买卖形态"
    fig.text(0.045, 0.933, legend, color=_TEXT_MUTED, fontproperties=_font(8.8))

    # 底部免责声明
    fig.text(
        0.935,
        0.015,
        "证据充分度，不构成投资建议",
        color=_TEXT_MUTED,
        ha="right",
        fontproperties=_font(8.0),
    )

    buf = io.BytesIO()
    fig.savefig(buf, format="png", facecolor=_BG_COLOR)
    buf.seek(0)
    return buf.read()


def render_chan_chart_png(
    code: str,
    name: str,
    period: str,
    chan: Any,
    kl_type: KL_TYPE,
    *,
    sub_chan: Optional[Any] = None,
    sub_kl_type: Optional[KL_TYPE] = None,
    max_bars: int = 100,
    show_pattern: Optional[bool] = None,
    prev_close: Optional[float] = None,
) -> Optional[bytes]:
    """从 ``CChan`` 实例序列化并渲染缠论高清 K 线 PNG；mock 或异常返回 ``None``。"""
    if chan is None or not hasattr(chan, "kl_datas"):
        return None
    kl_datas = getattr(chan, "kl_datas", None)
    if not isinstance(kl_datas, dict) or kl_type not in kl_datas:
        return None
    try:
        serialized = serialize_chan(
            chan,
            kl_type,
            sub_chan=sub_chan,
            sub_kl_type=sub_kl_type,
        )
        if not (serialized.get("klines") or []):
            return None
        return render_serialized_chart_png(
            code=code,
            name=name,
            period=period,
            serialized=serialized,
            max_bars=max_bars,
            show_pattern=show_pattern,
            prev_close=prev_close,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("渲染缠论 K 线 PNG 失败 code=%s period=%s: %s", code, period, exc)
        return None
