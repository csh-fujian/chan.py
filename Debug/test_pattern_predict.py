# -*- coding: utf-8 -*-
"""形态预测（XXX-预）冒烟测试（2026-11-29）。

验证三件事：
  1. W 底在突破之前就能产出预测点（pre_idx < confirm_idx），且两族判据证据齐全；
  2. 三态演化：预测点之后站上颈线 → confirmed；跌破保护位 → failed；
  3. 判据是否被正确卡住：不缩量 / 承接不足时不报预测（或分数低于门槛）。

全部用内存构造 K 线，无需联网与 PG。
运行：.venv/bin/python Debug/test_pattern_predict.py
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from WebAPI.pattern_detector import (  # noqa: E402
    attach_prediction, detect_cup_handle, detect_w_bottom, extract_swing_points,
    run_detection,
)
from WebAPI.pattern_meta import DETECT_PARAMS, PREDICT_PARAMS  # noqa: E402

P = {**DETECT_PARAMS}

_pass = 0
_fail = 0


def check(name, cond):
    global _pass, _fail
    if cond:
        _pass += 1
        print(f"  [PASS] {name}")
    else:
        _fail += 1
        print(f"  [FAIL] {name}")


class C:
    """最小 K 线桩（detector 只用 high/low/close/idx/volume 与可选 macd）。"""

    def __init__(self, idx, high, low, close, vol=1000.0, macd=None):
        self.idx = idx
        self.high = high
        self.low = low
        self.close = close
        self.open = close
        self.trade_info = type("T", (), {"metric": {"volume": vol}})()
        if macd is not None:
            self.macd = type("M", (), {"macd": macd, "DIF": macd / 2})()


def mk_candles(prices, vols=None, macds=None):
    out = []
    for i, p in enumerate(prices):
        vol = vols[i] if vols else 1000.0
        m = macds[i] if macds else None
        out.append(C(i, p * 1.01, p * 0.99, p, vol, m))
    return out


class Bi:
    def __init__(self, begin_idx, begin_val, end_idx, end_val, up):
        self._b = (begin_idx, begin_val)
        self._e = (end_idx, end_val)
        self._up = up

    def is_up(self):
        return self._up

    def get_begin_val(self):
        return self._b[1]

    def get_end_val(self):
        return self._e[1]

    def get_begin_klu(self):
        return C(self._b[0], self._b[1] * 1.01, self._b[1] * 0.99, self._b[1])

    def get_end_klu(self):
        return C(self._e[0], self._e[1] * 1.01, self._e[1] * 0.99, self._e[1])


def mk_bis(extremes):
    return [Bi(a[0], a[1], b[0], b[1], up=b[2])
            for a, b in zip(extremes, extremes[1:])]


def w_shape(breakout: bool, shrink: bool = True, resupply: bool = True):
    """构造 W 底 K 线：左底 7 → 颈线 8.5 → 右底 7.1 →（可选）突破 9.5。

    段1 = 0..19 前置下跌（左底之前），段2 = 19..34 第一次反弹，
    段3 = 34..48 右底下跌，段4 = 48..63 右底反弹（预测窗口），
    63 之后可选继续上攻突破颈线。
    """
    # 段4 只涨到颈线下方（8.4 < 8.5）—— 突破留给 tail 段，保证预测点在突破之前
    up = [7.1 + 0.1 * i for i in range(14)]           # 右底 7.1 → 8.4
    tail = [8.7, 9.0, 9.5, 9.8, 9.8, 9.8] if breakout else [8.3, 8.2, 8.1, 8.0, 7.9, 7.8]
    prices = (
        [10 - 3.0 * (i / 19) for i in range(20)]      # 10 → 7（段1）
        + [7.0 + 0.1 * i for i in range(15)]          # 7 → 8.4（段2）
        + [8.5 - 0.1 * i for i in range(14)]          # 8.5 → 7.2（段3）
        + up                                            # 7.1 → 8.6（段4 预测窗口）
        + tail
    )
    n = len(prices)

    def vol(i):
        if i < 20:                 # 段1：左底恐慌巨量
            return 3000.0
        if i < 34:                 # 段2：第一次反弹中等量
            return 1500.0
        if i < 48:                 # 段3：右底下跌
            return 900.0 if shrink else 5000.0
        if i < 64:                 # 段4：右底反弹（承接）
            return 2600.0 if resupply else 400.0
        return 3200.0              # 突破/回落

    vols = [vol(i) for i in range(n)]
    macds = []
    for i in range(n):
        if i < 20:
            macds.append(-2.0)     # 段1 绿柱深
        elif i < 34:
            macds.append(1.0)
        elif i < 48:
            macds.append(-0.5 if shrink else -3.0)   # 段3 绿柱收窄
        elif i < 64:
            macds.append(1.8 if resupply else 0.2)
        else:
            macds.append(2.0)
    candles = mk_candles(prices, vols, macds)
    bis = mk_bis([(0, 10.0, True), (19, 7.0, False), (34, 8.5, True),
                  (48, 7.1, False), (61, 10.0 if breakout else 8.2, True)])
    return candles, extract_swing_points(bis)


def first_hit(points, candles):
    hits = detect_w_bottom(points, candles, P)
    return hits[0] if hits else None


# ---------------------------------------------------------------------------
# 1. 预测点早于确认点，且证据完整
# ---------------------------------------------------------------------------
def test_pre_before_confirm():
    print("== 预测点早于突破 ==")
    candles, points = w_shape(breakout=True)
    h = first_hit(points, candles)
    check("W底命中", h is not None)
    if not h:
        return
    check("有预测点", h.pre_idx is not None)
    if h.pre_idx is None:
        print(f"    pre_veto={h.pre_veto} evidence={h.pre_evidence}")
        return
    check("预测点早于确认点", h.breakout.confirm_idx is not None
          and h.pre_idx < h.breakout.confirm_idx)
    check("预测点晚于结构终点", h.pre_idx > h.struct_end_idx)
    check("预测点在颈线下方", float(candles[h.pre_idx].close) < max(h.ref_line))
    ev = h.pre_evidence
    check("证据含缩量比", "shrink" in ev and ev["shrink"] > 0)
    check("证据含承接比", "vol_up" in ev and ev["vol_up"] > 0)
    check("两族均成立", bool(ev.get("fam1_ok")) and bool(ev.get("fam2_ok")))
    check("预测分数在门槛与上限之间",
          PREDICT_PARAMS["score_min"] <= h.pre_score <= PREDICT_PARAMS["max_score"])
    check("预测档位同源", h.pre_qual in ("强", "中", "弱"))
    check("三态=confirmed", h.pre_outcome == "confirmed")
    check("确认点即预测的兑现点",
          h.pre_outcome_idx is not None and h.pre_outcome_idx >= h.pre_idx)


# ---------------------------------------------------------------------------
# 2. 预测失败：预测后跌破保护位
# ---------------------------------------------------------------------------
def test_pre_failed():
    print("== 预测失败 ==")
    candles, points = w_shape(breakout=False)
    h = first_hit(points, candles)
    check("W底命中（未突破）", h is not None)
    if not h:
        return
    if h.pre_idx is None:
        # 未突破且尾段回落到保护位下方 → 也应记录失败或不出预测
        check("无预测点时给出原因", bool(h.pre_veto))
        return
    check("三态=pending 或 failed", h.pre_outcome in ("pending", "failed"))
    check("失败时有失败下标",
          h.pre_outcome != "failed" or h.pre_outcome_idx is not None)


def test_pre_failed_hard():
    """明确跌破右底 2% 的序列：预测应被判 failed。"""
    print("== 预测失败（明确跌破保护位） ==")
    prices = (
        [10 - 3.0 * (i / 19) for i in range(20)]
        + [7.0 + 0.1 * i for i in range(15)]
        + [8.5 - 0.1 * i for i in range(14)]
        + [7.1 + 0.1 * i for i in range(6)]     # 仅 6 根够 min_up_bars
        + [6.9, 6.7, 6.4, 6.2, 6.0, 5.8, 5.6, 5.4, 5.2, 5.0]   # 破位下杀
    )
    n = len(prices)
    vols = ([3000.0] * 20 + [1500.0] * 14 + [900.0] * 14
            + [2600.0] * 6 + [1200.0] * (n - 54))
    candles = mk_candles(prices, vols)
    bis = mk_bis([(0, 10.0, True), (19, 7.0, False), (34, 8.5, True),
                  (48, 7.1, False), (53, 7.6, True)])
    h = first_hit(extract_swing_points(bis), candles)
    check("W底命中", h is not None)
    if h and h.pre_idx is not None:
        check("预测已失败", h.pre_outcome == "failed")
        check("失败下标在预测之后",
              h.pre_outcome_idx is not None and h.pre_outcome_idx > h.pre_idx)


# ---------------------------------------------------------------------------
# 3. 判据卡住：不缩量 / 承接不足 不应报预测
# ---------------------------------------------------------------------------
def test_pre_blocked():
    print("== 判据卡住 ==")
    candles, points = w_shape(breakout=True, shrink=False, resupply=True)
    h = first_hit(points, candles)
    if h:
        ev = h.pre_evidence
        blocked = h.pre_idx is None or not ev.get("fam1_ok")
        check("右底不缩量 → 不出预测或族1不成立", blocked)
        print(f"    shrink={ev.get('shrink')} pre_idx={h.pre_idx} veto={h.pre_veto}")

    candles2, points2 = w_shape(breakout=True, shrink=True, resupply=False)
    h2 = first_hit(points2, candles2)
    if h2:
        ev2 = h2.pre_evidence
        blocked2 = h2.pre_idx is None or not ev2.get("fam2_ok")
        check("反弹承接不足 → 不出预测或族2不成立", blocked2)
        print(f"    vol_up={ev2.get('vol_up')} pre_idx={h2.pre_idx} veto={h2.pre_veto}")


# ---------------------------------------------------------------------------
# 4. 杯柄量能节奏预测（2026-11-29 用户口径）
# ---------------------------------------------------------------------------
def cup_shape(handle_vol_high: bool = False):
    """教科书式杯柄：上升腿 → U 型杯体（量逐步萎缩）→ 柄部极致缩量 →
    柄底之后一根放量长阳（放量底分型右根，当根即突破）。

    柄部量能若反转为放量（handle_vol_high=True），应判「柄部放量 = 危险信号」
    而不出预测点。
    """
    import math
    prices = [8.4 + 0.05 * i for i in range(45)]
    for i in range(50):
        t = i / 49
        prices.append(10.5 - 2.5 * math.sin(math.pi * t) ** 1.2)
    prices += [10.4 - 0.02 * i for i in range(8)]      # 柄部 8 根
    prices += [10.8 + 0.2 * i for i in range(10)]      # 突破
    prices += [12.5] * 38
    n = len(prices)
    vols = [1500.0] * 45 + [900.0 - 8 * i for i in range(50)]
    vols += ([3000.0] * 8 if handle_vol_high               # 柄部放量（反例）
             else [600, 550, 500, 450, 400, 350, 300, 300])  # 柄部极致缩量
    vols += [3000.0] * 10 + [3000.0] * 38
    vols = (vols + [3000.0] * n)[:n]
    return mk_candles(prices, vols)


def test_cup_handle_predict():
    print("== 杯柄量能节奏预测 ==")
    candles = cup_shape()
    hits = detect_cup_handle(candles, P)
    check("杯柄命中", len(hits) >= 1)
    if not hits:
        return
    h = hits[0]
    kp = {k["role"]: k for k in h.key_points}
    low_i = kp["handle_low"]["idx"]
    check("有预测点", h.pre_idx is not None)
    check("预测点=柄底后放量底分型右根", h.pre_idx == low_i + 1)
    check("证据走量能节奏族", h.pre_evidence.get("family") == "cup_handle_vol_rhythm")
    check("证据含缩量比与放量倍数",
          h.pre_evidence.get("handle_shrink") is not None
          and h.pre_evidence.get("vol_ratio_vs_handle") is not None)
    check("预测点不晚于确认点", h.pre_idx <= (h.breakout.confirm_idx or h.pre_idx))
    if h.pre_idx is not None and h.pre_idx == h.breakout.confirm_idx:
        check("当根突破记为当根确认", h.pre_outcome == "confirmed"
              and h.pre_outcome_idx == h.pre_idx)

    # 反例：柄部放量（图中「柄部放量是危险信号」）→ 不出预测点
    hits2 = detect_cup_handle(cup_shape(handle_vol_high=True), P)
    check("柄部放量不出预测点",
          all(x.pre_idx is None for x in hits2) if hits2 else True)


def test_switch_and_pipeline():
    print("== 开关与全链路 ==")
    candles, points = w_shape(breakout=True)
    h = first_hit(points, candles)
    hit2 = detect_w_bottom(points, candles, P)[0]
    h = h or hit2

    # 逐形态 attach_prediction 是幂等的（重复调用结果一致）
    if h.pre_idx is not None:
        pi = h.pre_idx
        attach_prediction(h, candles, P)
        check("重复调用预测结果稳定", h.pre_idx == pi)


def test_all_buy_types():
    """8 个买向形态都要能在 run_detection 里跑过预测代码不抛异常。"""
    print("== 全形态预测无异常 ==")
    candles, points = w_shape(breakout=True)
    kl_hits = run_detection(mk_bis([(0, 10.0, True), (19, 7.0, False),
                                    (34, 8.5, True), (48, 7.1, False),
                                    (63, 10.0, True)]), _KL(candles))
    check("run_detection 正常返回", isinstance(kl_hits, list))


class _KL:
    """K 线容器桩（run_detection 用 _klus 摊平，桩直接给原始 K 线列表）。"""

    def __init__(self, candles):
        self._c = candles

    def __iter__(self):
        return iter(self._c)

    def __getitem__(self, i):
        return self._c[i]


if __name__ == "__main__":
    test_pre_before_confirm()
    test_pre_failed()
    test_pre_failed_hard()
    test_pre_blocked()
    test_cup_handle_predict()
    test_switch_and_pipeline()
    test_all_buy_types()
    print(f"\n结果: PASS={_pass} FAIL={_fail}")
    sys.exit(1 if _fail else 0)