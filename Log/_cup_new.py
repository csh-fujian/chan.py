# ---------------------------------------------------------------------------
# 检测器 8：杯柄（任务 2.8；2026-11-29 按图重写）
#
# 用户核验（sh.000852 D 2025-07-24）判定原实现为误判，三条硬伤：
#   1. 杯体不是 U：实际是「2025-04-09 关税缺口三根跌完 + 之后一路主升」，
#      左壁只有 3 根、整段右壁就是主升浪 —— 旧实现拿「触到杯口 98% 的那根」
#      当柄起点，把突破与主升整个包成了柄部（struct_end 落在 2025-08-21）。
#   2. 柄部只有 3 个交易日，且柄部量能是全段最高（图中「柄部放量是危险信号」）。
#   3. 预测点不靠量能：旧口径在「段4 累计量 > 段2」时给点，与用户要的
#      「柄底极致缩量 → 反弹放量底分型」不是一回事（见 _predict_cup_handle）。
#
# 几何定义（严格按 文档/买卖点走势图/买点/八大起涨形态_04_杯柄形态.jpg）：
#
#        L(左沿) ─────────────────── R(右沿) ── H(柄区高点) ─┐
#          \                        /         \            \  ← 放量突破柄部高点
#           \                      /           \           \   （预测点 = 柄底放量底分型）
#            \____________________/             \_________/
#                  B(杯底, U 型居中)               HL(柄底)
#
#   - 杯底 B 是**局部最低点**（cup_pivot_half 邻域最低），不再用滑窗拟合顶点；
#   - 左沿 L：自 B 向前第一个「前期高点」；杯深 (L-B)/L ∈ [15%, 50%]
#     （图中「一般 15~30%，超过 50% 可靠性大幅下降」）；
#   - 右沿 R：自 B 向后第一个「回到左沿 cup_rim_tol 以内」的局部高点 ——
#     这才是杯口。越过 cup_rim_max_above 说明已直接突破，没有柄，整条丢弃；
#   - U 型三检验（用户「拒绝尖锐 V 型」）：
#       ① 左右壁各自 ≥ cup_min_wall_bars 根（几根暴跌拉起来的是 V）
#       ② 杯底处于杯体 cup_vertex_band（0.30~0.70）相对位置
#       ③ 杯体中值序列抛物线 R² ≥ cup_fit_min_r2
#   - 柄：R 之后的**真实回调**（≥ handle_min_pullback），深度 ≤ 杯深 1/3、
#     仍在杯体上半区、根数 ∈ [5, 25]、柄部均量 ≤ 杯体均量 × handle_shrink_max。
#
# 量能（图「成交量变化（量能是关键）」四格）：
#   ① 杯体下跌段量能逐步萎缩（左壁末 1/3 均量 ≤ 首 1/3）
#   ② 杯底成交量阶段最低
#   ③ 柄部极致缩量（放量是危险信号）
#   ④ 突破柄部高点必须放量（>5 日均量）
# ---------------------------------------------------------------------------

def _cup_is_valley(candles, i: int, half: int) -> bool:
    """i 是否为 [i-half, i+half] 内最低点（并列取最左，避免同一杯底重复报）。"""
    lo = max(0, i - half)
    hi = min(len(candles) - 1, i + half)
    low = float(candles[i].low)
    for j in range(lo, hi + 1):
        if j == i:
            continue
        v = float(candles[j].low)
        if v < low or (v == low and j < i):
            return False
    return True


def _cup_is_peak(candles, i: int, half: int) -> bool:
    """i 是否为 [i-half, i+half] 内最高点（并列取最右）。"""
    lo = max(0, i - half)
    hi = min(len(candles) - 1, i + half)
    high = float(candles[i].high)
    for j in range(lo, hi + 1):
        if j == i:
            continue
        v = float(candles[j].high)
        if v > high or (v == high and j > i):
            return False
    return True


def _cup_left_rim(candles, bottom_idx: int, params: dict) -> Optional[int]:
    """自杯底向前找左杯口：第一个达到杯深下沿的「前期高点」。

    太近的高点会让左壁退化成几根 K 线（V 型），太远的纵深超过 50% 也不是杯体，
    两者都在扫描中自然排除。返回 None = 该杯底没有合格左沿。
    """
    half = params["cup_pivot_half"]
    d_lo = params["cup_depth_band"][0]
    hard_max = params["cup_depth_hard_max"]
    b_low = float(candles[bottom_idx].low)
    lo = max(half, bottom_idx - params["cup_max_bars"])
    for i in range(bottom_idx - half, lo - 1, -1):
        hi = float(candles[i].high)
        if hi <= b_low:
            continue
        depth = (hi - b_low) / hi
        if depth < d_lo * 0.8:
            continue                      # 还在杯底附近，没爬到杯口高度
        if depth > hard_max:
            continue                      # 这一侧太高，不是杯口
        if _cup_is_peak(candles, i, half):
            return i
    return None


def _cup_right_rim(candles, bottom_idx: int, lip_high: float,
                   params: dict) -> Optional[int]:
    """自杯底向后找右杯口：第一个回到左沿 cup_rim_tol 以内的局部高点。

    价格明显越过左沿（cup_rim_max_above）→ 那是主升段不是杯口，返回 None。
    """
    half = params["cup_pivot_half"]
    tol = params["cup_rim_tol"]
    hi_cap = params["cup_rim_max_above"]
    end = min(len(candles) - 1, bottom_idx + params["cup_max_bars"])
    for i in range(bottom_idx + half, end + 1):
        high = float(candles[i].high)
        rel = (high - lip_high) / max(lip_high, 1e-9)
        if rel > hi_cap:
            return None
        if rel < -tol:
            continue
        if _cup_is_peak(candles, i, half):
            return i
    return None


def _cup_u_shape(candles, lip_idx: int, bottom_idx: int, rim_idx: int,
                 params: dict) -> Tuple[bool, dict]:
    """U 型三检验：左右壁长度 / 杯底相对位置 / 抛物线拟合（拒绝尖 V）。"""
    lw = bottom_idx - lip_idx
    rw = rim_idx - bottom_idx
    span = rim_idx - lip_idx
    vert = lw / span if span > 0 else 0.5
    ys = _mid_prices(candles, lip_idx, rim_idx)
    _, fit = _parabola_fit(ys)      # 只要特征；ok 由本函数统一判（尖 V 看 R²）
    r2 = float(fit.get("r2") or 0.0)
    a = float(fit.get("a") or 0.0)
    v_lo, v_hi = params["cup_vertex_band"]
    feat = {"wall_l": lw, "wall_r": rw, "cup_vertex_pos": vert,
            "cup_fit_r2": r2, "cup_fit_a": a}
    ok = (lw >= params["cup_min_wall_bars"]
          and rw >= params["cup_min_wall_bars"]
          and v_lo <= vert <= v_hi
          and r2 >= params["cup_fit_min_r2"]
          and a > 0)
    return ok, feat


def _cup_decline_vol(candles, lip_idx: int, bottom_idx: int,
                     params: dict) -> Tuple[bool, dict]:
    """图①「杯体下跌阶段量逐步萎缩」：左壁末 1/3 均量 ≤ 首 1/3 均量。"""
    seg = list(range(lip_idx, bottom_idx + 1))
    if len(seg) < 6:
        return False, {"cup_decline_vol": 1.0}
    third = max(1, len(seg) // 3)

    def _avg(idxs):
        vs = [_volume(candles[i]) for i in idxs]
        vs = [v for v in vs if v > 0]
        return sum(vs) / len(vs) if vs else 0.0

    a1, a3 = _avg(seg[:third]), _avg(seg[-third:])
    if a1 <= 0:
        return False, {"cup_decline_vol": 1.0}
    ratio = a3 / a1
    return ratio <= params["cup_decline_vol_ratio"], {"cup_decline_vol": ratio}


def _find_handle(candles, rim_idx: int, cup_low: float, cup_high: float,
                 cup_avg_vol: float, params: dict):
    """右杯口之后的柄部：小幅回调 → 柄底（极致缩量）。

    返回 (柄区起点, 柄区高点价, 柄底下标, 柄底价)；None = 没有合格整理。
    硬约束逐条对应图片：
      - 柄部不能再创新高（创新高即已突破，没有柄）；
      - 至少 handle_min_pullback 的回撤（否则就是直接突破，不叫杯柄）；
      - 柄底仍在杯体上半区（handle_min_position_ratio，「不能跌回杯底区域」）；
      - 柄深 ≤ 杯深 1/3（handle_max_depth_ratio）；
      - 根数 ≥ handle_min_bars（用户：3 个交易日太少）；
      - 柄部均量 ≤ 杯体均量 × handle_shrink_max（「柄部放量是危险信号」）。
    """
    n = len(candles)
    floor_px = cup_low + (cup_high - cup_low) * params["handle_min_position_ratio"]
    cup_depth_px = max(cup_high - cup_low, 1e-9)
    hi = min(n - 1, rim_idx + params["handle_max_bars"])
    peak_px = float(candles[rim_idx].high)
    low_px = float(candles[rim_idx].low)
    low_i = rim_idx
    for j in range(rim_idx + 1, hi + 1):
        h = float(candles[j].high)
        low = float(candles[j].low)
        if h > cup_high * (1 + 1e-4):
            return None                    # 柄部创新高 → 直接突破，没有柄
        if h > peak_px:
            peak_px = h
        if low < low_px:
            low_px, low_i = low, j
        bars = j - rim_idx + 1
        if bars < params["handle_min_bars"]:
            continue
        if low_i <= rim_idx:
            continue                       # 还没出现回调
        pullback = (peak_px - low_px) / max(peak_px, 1e-9)
        if pullback < params["handle_min_pullback"]:
            continue                       # 还在横盘/上行，没开始洗盘
        if low_px < floor_px:
            return None                    # 「错误：跌回杯底区域」
        if (peak_px - low_px) / cup_depth_px > params["handle_max_depth_ratio"]:
            return None                    # 回调超过杯深 1/3
        if float(candles[j].close) <= float(candles[low_i].close):
            continue                       # 柄底后还没转涨，整理仍在继续
        vf = _vol_features(candles, rim_idx, j, params)
        if cup_avg_vol > 0 and vf["avg_vol"] > cup_avg_vol * params["handle_shrink_max"]:
            continue                       # 柄部还在放量，继续等缩量
        return rim_idx, peak_px, low_i, low_px
    return None


def detect_cup_handle(candles, params: dict) -> List[PatternHit]:
    """杯柄：U 型杯体（真实右杯口）+ 上半区小幅缩量回调成柄 + 放量突破柄区高点。"""
    hits: List[PatternHit] = []
    n = len(candles)
    half = params["cup_pivot_half"]
    probe_lo = params["min_pattern_bars"]
    probe_hi = n - params["handle_max_bars"] - params["invalid_window"] - 5
    if probe_hi <= probe_lo:
        return hits

    for b_idx in range(probe_lo, probe_hi + 1, max(1, half)):
        if not _cup_is_valley(candles, b_idx, half):
            continue
        lip_idx = _cup_left_rim(candles, b_idx, params)
        if lip_idx is None:
            continue
        lip_high = float(candles[lip_idx].high)
        cup_low = float(candles[b_idx].low)
        depth = (lip_high - cup_low) / max(lip_high, 1e-9)
        d_lo, d_hi = params["cup_depth_band"]
        if not (d_lo <= depth <= params["cup_depth_hard_max"]):
            continue

        rim_idx = _cup_right_rim(candles, b_idx, lip_high, params)
        if rim_idx is None:
            continue
        u_ok, u_feat = _cup_u_shape(candles, lip_idx, b_idx, rim_idx, params)
        if not u_ok:
            continue
        vol_ok, vol_feat = _cup_decline_vol(candles, lip_idx, b_idx, params)
        if not vol_ok:
            continue

        cup_vf = _vol_features(candles, lip_idx, rim_idx, params)
        handle = _find_handle(candles, rim_idx, cup_low, lip_high,
                              cup_vf["avg_vol"], params)
        if handle is None:
            continue
        h_begin, h_high, h_low_i, h_low = handle

        # 确认线 = 「杯柄区域最高点」（图中「收盘价站稳杯柄区域最高点」），
        # 不是左杯口 —— 柄区上沿才是有效突破位。
        b = confirm_breakout(
            candles, lambda i: h_high, h_low_i + 1,
            min(n - 1, h_low_i + params["handle_max_bars"] + params["invalid_window"]),
            params,
        )
        handle_vf = _vol_features(candles, h_begin, h_low_i, params)
        shrink = (handle_vf["avg_vol"] / cup_vf["avg_vol"]) if cup_vf["avg_vol"] > 0 else 1.0
        handle_depth = (h_high - h_low) / max(lip_high - cup_low, 1e-9)

        hit = PatternHit(
            pattern_type="cup_handle",
            struct_begin_idx=lip_idx,
            struct_end_idx=h_low_i,
            ref_line=(h_high, h_high),
            key_points=[
                {"role": "cup_lip_left", "idx": lip_idx, "price": lip_high},
                {"role": "cup_bottom", "idx": b_idx, "price": cup_low},
                {"role": "cup_lip_right", "idx": rim_idx,
                 "price": float(candles[rim_idx].high)},
                {"role": "handle_low", "idx": h_low_i, "price": h_low},
            ],
            breakout=b,
            features={
                **u_feat,
                **vol_feat,
                "cup_depth": depth,
                "handle_shrink": shrink,
                "handle_depth": handle_depth,
                "handle_bars": h_low_i - h_begin + 1,
            },
        )
        _score(
            hit,
            struct_items=[
                ("杯体圆U拟合（非尖V）", 3, _ramp(u_feat["cup_fit_r2"],
                                              params["cup_fit_min_r2"],
                                              params["cup_fit_min_r2"] + 0.25)),
                ("杯深15~30%", 3, 1.0 if d_lo <= depth <= d_hi
                 else _ramp(1 - (depth - d_hi) / max(d_hi, 1e-9), 0.0, 0.5)),
                ("柄部上半区小幅回调", 3, _ramp(
                    params["handle_max_depth_ratio"] - handle_depth,
                    0.0, params["handle_max_depth_ratio"] * 0.7)),
                ("左右杯口大致平齐", 2, _clamp01(
                    1 - abs(float(candles[rim_idx].high) - lip_high)
                    / max(lip_high * params["cup_rim_tol"], 1e-9))),
            ],
            vol_items=[
                ("杯体下跌段量能逐步萎缩", 3,
                 _ramp(1 - vol_feat["cup_decline_vol"], 0.0, 0.5)),
                ("柄部极缩量", 3, _ramp(
                    1 - shrink, 0.0, max(1e-6, 1 - params["handle_shrink_max"]))),
                ("突破柄区高点显著放量", 3,
                 _vr_strength(b.volume_ratio, params["vol_ratio_k"]) if b.confirmed else 0.0),
            ],
            confirm_items=_confirm_items(hit, params),
        )
        if hit.breakout.confirm_idx is not None:
            _apply_divergence_bonus(hit, candles, hit.breakout.confirm_idx)
        attach_prediction(hit, candles, params)
        hits.append(hit)
    return _dedup(hits)


# ---------------------------------------------------------------------------
# 杯柄预测点（-预）：用户口径 = 柄底极致缩量之后「反弹形成的放量底分型」
#
# 与 W 底模版的「两族判据」不同：杯柄预测的唯一触发条件是**量能节奏**——
#   ① 柄部整理相对杯体极致缩量（缩量比 ≤ cup_shrink_pre_max）；
#   ② 柄底之后出现三 K 底分型（中间那根低点是三根最低）；
#   ③ 底分型右根「放量」：量 ≥ cup_pre_vol_k × 柄部均量，且收涨；
#   ④ 价格仍在柄区高点之下（尚未突破，突破就交给确认引擎）。
# 分数由三部分构成：缩量程度、放量倍数、距突破线的距离（越近越有价值）。
# ---------------------------------------------------------------------------

def _predict_cup_handle(hit: PatternHit, candles: Sequence, pp: dict) -> None:
    """写入 hit.pre_*（无预测点时写 pre_veto 原因键）。"""
    n = len(candles)
    kp = {(k.get("role") or ""): k for k in hit.key_points}

    def _i(role):
        v = kp.get(role, {}).get("idx")
        return int(v) if isinstance(v, int) else -1

    lip_r, low_i = _i("cup_lip_right"), _i("handle_low")
    lip_l, bottom_i = _i("cup_lip_left"), _i("cup_bottom")
    if min(lip_r, low_i, lip_l, bottom_i) < 0 or low_i >= n - 1:
        hit.pre_veto = "no_window"
        return
    ref = float(hit.ref_line[0])
    hit.pre_ref_price = ref

    cup_avg = _vol_features(candles, lip_l, lip_r, pp)["avg_vol"]
    # 柄部均量只统计到柄底（含），不含随后的反弹放量，否则缩量比被自己拉高
    handle_avg = _vol_features(candles, lip_r, low_i, pp)["avg_vol"]
    if cup_avg <= 0 or handle_avg <= 0:
        hit.pre_veto = "data"
        return
    shrink = handle_avg / cup_avg                       # ① 越小越缩量
    if shrink > pp["handle_shrink_max"]:
        hit.pre_veto = "no_shrink"
        return

    k = pp["cup_pre_vol_k"]
    stop_price = float(candles[low_i].low) * (1.0 - pp["stop_pct"])
    win_end = min(n, low_i + pp["max_wait_bars"])
    best = None
    for j in range(low_i + 2, win_end):
        if float(candles[j].close) > ref:
            break                                        # ④ 已突破：交给确认引擎
        # ② 三 K 底分型：中间根（j-1）低点低于左右两根
        mid_low = float(candles[j - 1].low)
        if not (mid_low <= float(candles[j - 2].low) and mid_low <= float(candles[j].low)):
            continue
        # ③ 右根放量且收涨
        if float(candles[j].close) <= float(candles[j - 1].close):
            continue
        vr = _volume(candles[j]) / handle_avg
        if vr < k:
            continue
        dist = (ref - float(candles[j].close)) / max(ref, 1e-9)
        shrink_s = _ramp(pp["handle_shrink_max"] - shrink, 0.0, 0.35)
        vol_s = _ramp(vr, k, k * 2.0)
        struct_s = _ramp(0.25 - dist, 0.0, 0.25)
        score = int(round(shrink_s * 45 + vol_s * 40 + struct_s * 15))
        score = min(pp["max_score"], max(0, score))
        ev = {
            "shrink": shrink, "handle_vol": handle_avg, "cup_vol": cup_avg,
            "vol_ratio_vs_handle": vr, "dist_to_ref": dist,
            "family": "cup_handle_reversal", "fx_bar": j - 1,
        }
        if best is None or score > best[0]:
            best = (score, j, ev)
        if score >= pp["score_min"]:
            break

    if best is None:
        hit.pre_veto = hit.pre_veto or "stalled"
        return
    score, pre_idx, ev = best
    if score < pp["score_min"]:
        hit.pre_score, hit.pre_evidence, hit.pre_veto = score, ev, "too_weak"
        return

    hit.pre_idx = pre_idx
    hit.pre_price = float(candles[pre_idx].close)
    hit.pre_score = score
    hit.pre_qual = _qual_of(score)
    hit.pre_evidence = ev
    # 三态：站上柄区高点 → confirmed；跌破柄底 → failed
    outcome, outcome_idx = "pending", None
    for j in range(pre_idx + 1, n):
        if float(candles[j].close) > ref:
            outcome, outcome_idx = "confirmed", j
            break
        if float(candles[j].close) < stop_price:
            outcome, outcome_idx = "failed", j
            break
        if j - pre_idx >= pp["outcome_timeout_bars"]:
            break
    hit.pre_outcome = outcome
    hit.pre_outcome_idx = outcome_idx


