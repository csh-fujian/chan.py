"""行情类预警规则的技术指标与判定（纯计算，无 IO）。

约定（design §7 / Task 8 brief）：
- 均线 ``ma`` 使用简单移动平均，样本不足 ``n`` 根为 ``nan``；
- ``macd`` 为 EMA(12)-EMA(26)，DEA 为 DIF 的 9 期 EMA（``adjust=False``）；
- ``rsi`` 使用 Wilder 平滑（首值取前 ``period`` 个变动的均值，之后递推）；
- ``evaluate_quote_rule`` 把 ``quote["price"]`` 作为「今日收盘」追加到
  ``history`` 末尾后计算；历史不足返回 ``None``，不触发也不报错。

``history`` 为升序日线（**不含当日**），元素至少含 ``close``；量比规则另需
``volume``。
"""

from __future__ import annotations

import math

import pandas as pd

# 规则类型（design §7）；monitor_pnl 由日终评估处理，不在此判定。
RULE_TYPES = (
    "price_above",
    "price_below",
    "price_cross_below",
    "price_cross_above",
    "pct_change",
    "volume_ratio",
    "ma_cross",
    "macd_cross",
    "rsi_threshold",
    "bsp_new",
    "pattern_new",
    "strategy_new",
    "monitor_pnl",
)

# 实时行情类规则（「前 7 项」+ 穿越类）。
QUOTE_RULES = (
    "price_above",
    "price_below",
    "price_cross_below",
    "price_cross_above",
    "pct_change",
    "volume_ratio",
    "ma_cross",
    "macd_cross",
    "rsi_threshold",
)
# 穿越类：触发依赖上次观察的所在侧，由 alert_engine 结合 alert_rule_state 判定。
CROSS_RULES = ("price_cross_below", "price_cross_above")
# 信号类规则（事件驱动，不走行情判定）。
SIGNAL_RULES = ("bsp_new", "pattern_new", "strategy_new")

# MACD 计算所需最少收盘数（slow + signal 的常见预热长度）。
_MACD_MIN_BARS = 35


def _to_float(value) -> float | None:
    """转 float；None/NaN/非数字返回 None。"""
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(number) or math.isinf(number):
        return None
    return number


def _series(closes) -> pd.Series:
    return pd.Series([float(v) for v in closes], dtype="float64")


def is_cross_rule(rule_type: str) -> bool:
    """是否穿越类价格规则（依赖上次观察状态）。"""
    return str(rule_type or "") in CROSS_RULES


def price_side(price: float, threshold: float, rule_type: str) -> str:
    """当前价相对阈值所在侧（规则语义内的 above / below）。

    - 下破规则：``price <= threshold`` 记 below（恰好等于阈值已算跌破）；
    - 上破规则：``price >= threshold`` 记 above（恰好等于阈值已算突破）。
    因此同一状态字段在不同规则类型下对等号的归属不同，调用方必须带上 rule_type。
    """
    if rule_type == "price_cross_below":
        return "below" if price <= threshold else "above"
    return "above" if price >= threshold else "below"


def evaluate_crossing(
    rule_type: str,
    params: dict,
    quote: dict,
    prev_side: str | None = None,
    prev_price: float | None = None,
) -> tuple[bool, str, str] | None:
    """穿越规则纯计算：返回 ``(是否穿越, 本次所在侧, 人读原因)``。

    首次观察（``prev_side`` 为空）只返回本次所在侧，不判定穿越；
    现价缺失/≤0 或阈值非正返回 ``None``（跳过，不改变状态）。
    """
    if rule_type not in CROSS_RULES:
        return None
    params = params or {}
    quote = quote or {}
    price = _to_float(quote.get("price"))
    threshold = _to_float(params.get("threshold"))
    if price is None or price <= 0 or threshold is None or threshold <= 0:
        return None

    side = price_side(price, threshold, rule_type)
    if not prev_side:
        return False, side, f"首次观察：价格 {price:.2f}，阈值 {threshold:.2f}"

    crossed = (
        rule_type == "price_cross_below"
        and prev_side == "above"
        and side == "below"
    ) or (
        rule_type == "price_cross_above"
        and prev_side == "below"
        and side == "above"
    )
    verb = "下破" if rule_type == "price_cross_below" else "上破"
    prev_text = f"{prev_price:.2f}" if prev_price is not None else "—"
    reason = (
        f"价格 {price:.2f} {verb}阈值 {threshold:.2f}"
        f"（上一观察 {prev_text}）"
    )
    return crossed, side, reason


def ma(closes: list[float], n: int) -> list[float]:
    """简单移动平均；前 ``n-1`` 个为 ``nan``。"""
    n = int(n)
    if n <= 0 or not closes:
        return [float("nan")] * len(closes)
    return _series(closes).rolling(window=n).mean().tolist()


def macd(
    closes: list[float],
    fast: int = 12,
    slow: int = 26,
    signal: int = 9,
) -> tuple[list[float], list[float]]:
    """``(DIF, DEA)``；EMA 使用 ``adjust=False``（递推定义）。"""
    if not closes:
        return [], []
    values = _series(closes)
    dif_series = (
        values.ewm(span=int(fast), adjust=False).mean()
        - values.ewm(span=int(slow), adjust=False).mean()
    )
    dea_series = dif_series.ewm(span=int(signal), adjust=False).mean()
    return dif_series.tolist(), dea_series.tolist()


def rsi(closes: list[float], period: int = 14) -> list[float]:
    """Wilder RSI；前 ``period`` 个为 ``nan``。"""
    period = int(period)
    values = [float(v) for v in closes]
    count = len(values)
    out = [float("nan")] * count
    if period <= 0 or count <= period:
        return out

    deltas = [values[i] - values[i - 1] for i in range(1, count)]
    gains = [max(delta, 0.0) for delta in deltas]
    losses = [max(-delta, 0.0) for delta in deltas]

    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    out[period] = _rsi_from_averages(avg_gain, avg_loss)

    for i in range(period, len(deltas)):
        avg_gain = (avg_gain * (period - 1) + gains[i]) / period
        avg_loss = (avg_loss * (period - 1) + losses[i]) / period
        out[i + 1] = _rsi_from_averages(avg_gain, avg_loss)
    return out


def _rsi_from_averages(avg_gain: float, avg_loss: float) -> float:
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    rs = avg_gain / avg_loss
    return 100.0 - 100.0 / (1.0 + rs)


def _history_closes(history: list[dict]) -> list[float]:
    out: list[float] = []
    for bar in history or []:
        close = _to_float(bar.get("close"))
        if close is not None:
            out.append(close)
    return out


def _history_volumes(history: list[dict], count: int = 5) -> list[float] | None:
    """最近 ``count`` 根日线的成交量；根数不足或任一缺失返回 None。"""
    bars = (history or [])[-count:]
    if len(bars) < count:
        return None
    volumes = [_to_float(bar.get("volume")) for bar in bars]
    if any(volume is None for volume in volumes):
        return None
    return volumes


def evaluate_quote_rule(
    rule_type: str, params: dict, quote: dict, history: list[dict]
) -> tuple[bool, str] | None:
    """判定行情类规则；返回 ``(是否触发, 人读原因)``，数据不足返回 ``None``。"""
    params = params or {}
    quote = quote or {}
    price = _to_float(quote.get("price"))
    # 现价缺失或 ≤0（停牌/未开盘/无成交）不是有效行情，不判定也不触发。
    if price is None or price <= 0:
        return None

    if rule_type == "price_above":
        threshold = _to_float(params.get("threshold"))
        if threshold is None:
            return None
        return price >= threshold, f"价格 {price:.2f} 高于阈值 {threshold:.2f}"

    if rule_type == "price_below":
        threshold = _to_float(params.get("threshold"))
        if threshold is None:
            return None
        return price <= threshold, f"价格 {price:.2f} 低于阈值 {threshold:.2f}"

    if rule_type == "pct_change":
        threshold = _to_float(params.get("threshold"))
        pre_close = _to_float(quote.get("pre_close"))
        if threshold is None or not pre_close:
            return None
        pct = (price / pre_close - 1.0) * 100.0
        # 非负阈值 = 涨幅阈值（≥）；负阈值 = 跌幅阈值（≤，如 -3 表示跌超 3%）。
        if threshold < 0:
            return pct <= threshold, f"涨跌幅 {pct:+.2f}% ≤ 阈值 {threshold:.2f}%"
        return pct >= threshold, f"涨跌幅 {pct:+.2f}% ≥ 阈值 {threshold:.2f}%"

    if rule_type == "volume_ratio":
        threshold = _to_float(params.get("threshold"))
        volume = _to_float(quote.get("volume"))
        volumes = _history_volumes(history)
        if threshold is None or volume is None or volumes is None:
            return None
        avg_volume = sum(volumes) / 5.0
        if avg_volume <= 0:
            return None
        ratio = volume / avg_volume
        return ratio >= threshold, f"量比 {ratio:.2f} ≥ 阈值 {threshold:.2f}"

    if rule_type == "ma_cross":
        fast = int(params.get("fast") or 0)
        slow = int(params.get("slow") or 0)
        if fast <= 0 or slow <= 0 or fast >= slow:
            return None
        closes = _history_closes(history) + [price]
        # 昨、今两日的慢线都要有值：总长度至少 slow + 1。
        if len(closes) < slow + 1:
            return None
        fast_ma = ma(closes, fast)
        slow_ma = ma(closes, slow)
        prev_fast, prev_slow = fast_ma[-2], slow_ma[-2]
        today_fast, today_slow = fast_ma[-1], slow_ma[-1]
        if any(math.isnan(v) for v in (prev_fast, prev_slow,
                                       today_fast, today_slow)):
            return None
        triggered = prev_fast <= prev_slow and today_fast > today_slow
        return (
            triggered,
            f"MA({fast}) {today_fast:.2f} 上穿 MA({slow}) {today_slow:.2f}"
            if triggered
            else f"MA({fast}) 未上穿 MA({slow})",
        )

    if rule_type == "macd_cross":
        closes = _history_closes(history) + [price]
        if len(closes) < _MACD_MIN_BARS:
            return None
        dif, dea = macd(closes)
        prev_dif, prev_dea = dif[-2], dea[-2]
        today_dif, today_dea = dif[-1], dea[-1]
        if any(math.isnan(v) for v in (prev_dif, prev_dea,
                                       today_dif, today_dea)):
            return None
        triggered = prev_dif <= prev_dea and today_dif > today_dea
        return (
            triggered,
            f"MACD DIF {today_dif:.3f} 上穿 DEA {today_dea:.3f}"
            if triggered
            else "MACD DIF 未上穿 DEA",
        )

    if rule_type == "rsi_threshold":
        period = int(params.get("period") or 14)
        threshold = _to_float(params.get("threshold"))
        above = bool(params.get("above", True))
        if threshold is None or period <= 0:
            return None
        closes = _history_closes(history) + [price]
        if len(closes) < period + 1:
            return None
        value = rsi(closes, period)[-1]
        if math.isnan(value):
            return None
        triggered = value >= threshold if above else value <= threshold
        relation = "高于" if above else "低于"
        return triggered, f"RSI({period}) {value:.2f} {relation} {threshold:g}"

    # 信号类规则与 monitor_pnl 不由行情判定。
    return None
