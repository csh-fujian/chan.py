# -*- coding: utf-8 -*-
"""
序列化模块 — 把 CChan 的计算结果序列化为 JSON，供前端消费。

遵循 design.md D2 定义的契约：
- 时间戳统一为毫秒 (CTime.ts * 1000)
- 笔/线段端点使用极值K线 (get_begin_klu/get_end_klu) + 极值价 (get_begin_val/get_end_val)
- 中枢使用 begin/end/low/high/mid
- 买卖点使用 klu 锚定K线 + is_buy + type
"""

import math
from typing import Any, Dict, List, Optional

from ChanAnalyse.Chan import CChan
from ChanAnalyse.Common.CEnum import BI_DIR, DATA_FIELD, KL_TYPE, MACD_ALGO
from ChanAnalyse.ZS.ZS import cfg_algos

from .chan_config_store import VOLUME_MACD_ALGOS


def _bival_to_str(bival: BI_DIR) -> str:
    """将 BI_DIR 枚举转换为前端字符串 "UP" 或 "DOWN"."""
    return "UP" if bival == BI_DIR.UP else "DOWN"


# ----------------------------------------------------------------------
# 最近元素背驰判定（chan-recent-divergence-mark design D2/D3/D4）
# ----------------------------------------------------------------------

# ChanAnalyse/Math/Metric.py 在区间无同向柱时返回 1e-7 哨兵值；小于此阈值视为无有效力度
_MIN_MACD_METRIC = 1e-5


def _safe_macd_metric(ele: Any, algo: Any, is_reverse: bool = False) -> Optional[float]:
    """安全提取要素力度指标（桩件不支持或抛错时返回 None）。"""
    try:
        val = ele.cal_macd_metric(algo, is_reverse=is_reverse)
    except Exception:
        return None
    if val is None:
        return None
    try:
        fval = float(val)
    except (TypeError, ValueError):
        return None
    if math.isnan(fval) or math.isinf(fval):
        return None
    return fval


def _resolve_divergence_pair(
    items: List[Any],
    zs_list: Optional[List[Any]] = None,
) -> tuple[Any, Any, str, Any]:
    """确定背驰比较笔对。

    优先使用中枢离开段 vs 进入段（``zs.bi_out is cur`` 且 ``zs.bi_in`` 同向）；
    否则退回相邻同向前一笔 ``items[-3]``（三笔盘整背驰）。
    返回 ``(cur, prev, mode, zs_ref)``。
    """
    if len(items) < 3:
        return None, None, "", None
    cur = items[-1]
    is_down = bool(cur.is_down())
    if zs_list:
        zs = zs_list[-1]
        bi_out = getattr(zs, "bi_out", None)
        bi_in = getattr(zs, "bi_in", None)
        if bi_out is cur and bi_in is not None and bool(bi_in.is_down()) == is_down:
            return cur, bi_in, "zs", zs
    prev = items[-3]
    if bool(prev.is_down()) != is_down:
        return None, None, "", None
    return cur, prev, "3bi", None


def _check_price_structure(
    cur: Any,
    prev: Any,
    mode: str,
    zs_ref: Any = None,
) -> tuple[bool, str]:
    """校验价格创新低/新高与结构连续性。

    若要素缺少 ``get_end_val``（纯力度单测桩件），直接放行 ``(True, "ok")``。
    """
    if not (hasattr(cur, "get_end_val") and hasattr(prev, "get_end_val")):
        return True, "ok"
    try:
        cur_end = float(cur.get_end_val())
        prev_end = float(prev.get_end_val())
    except (TypeError, ValueError):
        return True, "ok"
    is_down = bool(cur.is_down())
    if is_down:
        if not (cur_end < prev_end):
            return False, "no_new_extremum"
    else:
        if not (cur_end > prev_end):
            return False, "no_new_extremum"

    if mode == "zs" and zs_ref is not None:
        try:
            if is_down:
                if not (cur_end < float(zs_ref.low)):
                    return False, "structure_broken"
            else:
                if not (cur_end > float(zs_ref.high)):
                    return False, "structure_broken"
        except (TypeError, ValueError, AttributeError):
            pass
    elif mode == "3bi" and hasattr(cur, "get_begin_val") and hasattr(prev, "get_begin_val"):
        try:
            cur_beg = float(cur.get_begin_val())
            prev_beg = float(prev.get_begin_val())
        except (TypeError, ValueError):
            return True, "ok"
        if is_down:
            if not (cur_beg < prev_beg):
                return False, "structure_broken"
        else:
            if not (cur_beg > prev_beg):
                return False, "structure_broken"
    return True, "ok"


def _last_divergence(cur, prev, algo, rate, is_seg: bool) -> Optional[bool]:
    """按单一力度算法比较「最近元素 vs 对比同向元素」。

    返回 None 表示该算法上不可比（任一侧力度缺失或前值无效）。
    - 段级量能类算法回退 ``MACD_ALGO.PEAK``（与 ``SEG_FALLBACK_MACD_ALGO`` 同口径）。
    - ``MACD_ALGO.AREA``（正向半面积在 MACD 滞后拐点时会误算残留反向柱）自动重映射为
      ``MACD_ALGO.FULL_AREA``（同向柱总面积）。
    - ``MACD_ALGO.DIFF_PEAK`` 使用有符号极值比较并校验零轴侧别。
    """
    eff_algo = algo
    if is_seg:
        algo_name = getattr(eff_algo, "name", str(eff_algo)).lower()
        if algo_name in VOLUME_MACD_ALGOS:
            eff_algo = MACD_ALGO.PEAK
    if eff_algo == MACD_ALGO.AREA:
        eff_algo = MACD_ALGO.FULL_AREA

    if eff_algo == MACD_ALGO.DIFF_PEAK:
        cur_m = _safe_macd_metric(cur, MACD_ALGO.DIFF_PEAK, is_reverse=False)
        prev_m = _safe_macd_metric(prev, MACD_ALGO.DIFF_PEAK, is_reverse=False)
        if cur_m is None or prev_m is None:
            return None
        if cur.is_down():
            return bool(prev_m < 0 and cur_m > prev_m)
        return bool(prev_m > 0 and cur_m < prev_m)

    cur_m = _safe_macd_metric(cur, eff_algo, is_reverse=False)
    prev_m = _safe_macd_metric(prev, eff_algo, is_reverse=False)
    if eff_algo in (MACD_ALGO.FULL_AREA, MACD_ALGO.PEAK):
        if cur_m is None or prev_m is None or prev_m <= _MIN_MACD_METRIC or cur_m < 0:
            return None
        return cur_m <= rate * prev_m

    if cur_m is None or prev_m is None or prev_m <= 0:
        return None
    # 力度本身为非正（如 SLOPE/AMP 在跌段为负、DIF 在零轴下为负）时
    # 「商 <= 阈值」的单调语义不再成立，判不可比
    if cur_m <= 0:
        return None
    return cur_m <= rate * prev_m


def cal_last_divergence(lst, seg_conf, zs_list=None) -> Optional[bool]:
    """列表末尾元素相对对比同向元素的背驰判定。

    参数:
        lst: `CBiList` / `CSegListComm`（或其 lst）
        seg_conf: 笔级或段级 `CPointConfig`
        zs_list: 可选的中枢列表；若末尾元素是最新中枢的离开段且进入段同向，
            优先对比 ``zs.bi_in`` vs ``zs.bi_out``，否则退回相邻同向前一元素。

    返回: True（背驰）/ False（不背驰）/ None（不适用或未计算）。

    - ``divergence_rate = inf``（完全不看力度）→ None（优先于价格结构校验）
    - 存在 ``get_end_val`` 时校验严格创新低（底）/创新高（顶）与结构连续性
    - 对 ``seg_conf.macd_algos`` 每一项执行 AND（``AREA`` 重映射为 ``FULL_AREA``）
    """
    if lst is None:
        return None
    items = list(lst)
    if len(items) < 3:
        return None
    if seg_conf is None:
        return None
    rate = getattr(seg_conf, "divergence_rate", None)
    if rate is None:
        return None
    try:
        if math.isinf(float(rate)):
            return None
    except (TypeError, ValueError):
        return None
    cur, prev, mode, zs_ref = _resolve_divergence_pair(items, zs_list)
    if cur is None or prev is None:
        return None
    ok, _ = _check_price_structure(cur, prev, mode, zs_ref)
    if not ok:
        return False
    algos = cfg_algos(seg_conf)
    if not algos:
        return None
    is_seg = seg_conf is not None and getattr(cur, "start_bi", None) is not None
    diverged: Optional[bool] = None
    for algo in algos:
        d = _last_divergence(cur, prev, algo, rate, is_seg)
        if d is None:
            return None
        if diverged is None:
            diverged = d
        elif not d:
            diverged = False
    return diverged


def analyze_bi_divergence(
    bi_list,
    zs_list=None,
    klus=None,
    *,
    area_rate: float = 0.85,
    peak_rate: float = 0.90,
    require_momentum_turn: bool = True,
) -> Dict[str, Any]:
    """缠论笔级多维背驰诊断（结构 + FULL_AREA + PEAK + DIFF_PEAK + 虚笔动能拐头）。

    返回结构化 dict，供预警引擎与诊断逻辑消费。
    """
    items = list(bi_list) if bi_list is not None else []
    cur, prev, mode, zs_ref = _resolve_divergence_pair(items, zs_list)
    base: Dict[str, Any] = {
        "diverged": None,
        "reason": "insufficient_bi",
        "mode": mode,
        "cur_bi": cur,
        "prev_bi": prev,
        "zs": zs_ref,
        "is_down": bool(cur.is_down()) if cur is not None else None,
        "is_sure": bool(getattr(cur, "is_sure", False)) if cur is not None else None,
        "cur_area": None,
        "prev_area": None,
        "cur_peak": None,
        "prev_peak": None,
        "cur_dif": None,
        "prev_dif": None,
    }
    if cur is None or prev is None:
        return base

    ok, reason = _check_price_structure(cur, prev, mode, zs_ref)
    if not ok:
        base["diverged"] = False
        base["reason"] = reason
        return base

    cur_area = _safe_macd_metric(cur, MACD_ALGO.FULL_AREA, is_reverse=False)
    prev_area = _safe_macd_metric(prev, MACD_ALGO.FULL_AREA, is_reverse=False)
    cur_peak = _safe_macd_metric(cur, MACD_ALGO.PEAK, is_reverse=False)
    prev_peak = _safe_macd_metric(prev, MACD_ALGO.PEAK, is_reverse=False)
    cur_dif = _safe_macd_metric(cur, MACD_ALGO.DIFF_PEAK, is_reverse=False)
    prev_dif = _safe_macd_metric(prev, MACD_ALGO.DIFF_PEAK, is_reverse=False)
    base.update({
        "cur_area": cur_area,
        "prev_area": prev_area,
        "cur_peak": cur_peak,
        "prev_peak": prev_peak,
        "cur_dif": cur_dif,
        "prev_dif": prev_dif,
    })

    if (
        prev_area is None
        or cur_area is None
        or prev_area <= _MIN_MACD_METRIC
        or cur_area < 0
        or prev_peak is None
        or cur_peak is None
        or prev_peak <= _MIN_MACD_METRIC
        or cur_peak < 0
    ):
        base["diverged"] = None
        base["reason"] = "incomparable"
        return base

    if not (cur_area <= area_rate * prev_area):
        base["diverged"] = False
        base["reason"] = "area_not_diverged"
        return base

    if not (cur_peak <= peak_rate * prev_peak):
        base["diverged"] = False
        base["reason"] = "peak_not_diverged"
        return base

    is_down = bool(cur.is_down())
    if cur_dif is not None and prev_dif is not None:
        dif_ok = (prev_dif < 0 and cur_dif > prev_dif) if is_down else (prev_dif > 0 and cur_dif < prev_dif)
        if not dif_ok:
            base["diverged"] = False
            base["reason"] = "dif_not_diverged"
            return base

    if require_momentum_turn and getattr(cur, "is_sure", True) is False and klus and len(klus) >= 2:
        try:
            m_prev = float(klus[-2].macd.macd)
            m_curr = float(klus[-1].macd.macd)
            turn_ok = (m_curr > m_prev) if is_down else (m_curr < m_prev)
            if not turn_ok:
                base["diverged"] = False
                base["reason"] = "momentum_expanding"
                return base
        except (AttributeError, TypeError, ValueError):
            pass

    base["diverged"] = True
    base["reason"] = "ok"
    return base


def _serialize_klines(kl_list, with_trade_metrics: bool = False) -> List[Dict[str, Any]]:
    """序列化所有原始 K 线为列表.

    ``with_trade_metrics=True`` 时额外输出 ``turnover``（成交额）与
    ``turnover_rate``（换手率），仅在数据源提供时写入；缺失（``None``）时
    整键省略，不写 ``0``——与「缺失即 None」的约定一致，避免下游（LLM
    上下文）把伪零当成真实成交。默认关闭：``/api/klines`` 全量响应（及
    其缓存）不为每根 K 线多带两个 float 键，只有 agent 结构上下文需要。
    """
    result: List[Dict[str, Any]] = []
    for klu in kl_list.klu_iter():
        volume = klu.trade_info.metric.get(DATA_FIELD.FIELD_VOLUME) or 0
        item = {
            "timestamp": int(klu.time.ts * 1000),
            "open": klu.open,
            "high": klu.high,
            "low": klu.low,
            "close": klu.close,
            "volume": int(volume),
        }
        if with_trade_metrics:
            for field in (DATA_FIELD.FIELD_TURNOVER, DATA_FIELD.FIELD_TURNRATE):
                value = klu.trade_info.metric.get(field)
                if value is not None:
                    item[field] = value
        result.append(item)
    return result


def _serialize_bi(bi_list, b_conf=None, zs_list=None) -> List[Dict[str, Any]]:
    """序列化笔列表.

    末尾元素携带 `is_divergence`（chan-recent-divergence-mark）：
    最近一笔（含虚笔）相对对比同向笔（中枢离开段优先 vs 进入段，否则相邻前一同向笔）的背驰判定
    （None = 不适用/不计算）。非末尾元素不写该键。
    """
    result: List[Dict[str, Any]] = []
    for bi in bi_list:
        begin_klu = bi.get_begin_klu()
        end_klu = bi.get_end_klu()
        item = {
            "begin": {
                "t": int(begin_klu.time.ts * 1000),
                "v": bi.get_begin_val(),
            },
            "end": {
                "t": int(end_klu.time.ts * 1000),
                "v": bi.get_end_val(),
            },
            "dir": _bival_to_str(bi.dir),
            "is_sure": bi.is_sure,
        }
        result.append(item)
    if result and b_conf is not None:
        result[-1]["is_divergence"] = cal_last_divergence(bi_list, b_conf, zs_list=zs_list)
    return result


def _serialize_seg(seg_list, seg_b_conf=None, zs_list=None) -> List[Dict[str, Any]]:
    """序列化线段列表（与笔同结构）.

    末尾元素携带 `is_divergence`（chan-recent-divergence-mark）：
    最近一段（含虚段）相对对比同向段的背驰判定（None = 不适用/不计算）。
    非末尾元素不写该键。段级量能类算法回退 `peak`（design D4）。
    """
    result: List[Dict[str, Any]] = []
    for seg in seg_list:
        begin_klu = seg.get_begin_klu()
        end_klu = seg.get_end_klu()
        item = {
            "begin": {
                "t": int(begin_klu.time.ts * 1000),
                "v": seg.get_begin_val(),
            },
            "end": {
                "t": int(end_klu.time.ts * 1000),
                "v": seg.get_end_val(),
            },
            "dir": "UP" if seg.is_up() else "DOWN",
            "is_sure": seg.is_sure,
        }
        result.append(item)
    if result and seg_b_conf is not None:
        result[-1]["is_divergence"] = cal_last_divergence(seg_list, seg_b_conf, zs_list=zs_list)
    return result


def _serialize_zs(zs_list) -> List[Dict[str, Any]]:
    """序列化中枢列表."""
    result: List[Dict[str, Any]] = []
    for zs in zs_list:
        result.append({
            "begin_t": int(zs.begin.time.ts * 1000),
            "end_t": int(zs.end.time.ts * 1000),
            "low": zs.low,
            "high": zs.high,
            "mid": zs.mid,
        })
    return result


def _serialize_bsp(bs_point_lst, kl_list=None, sub_bsps=None, kl_type=None,
                   sub_kl_type=None, sub_bs_point_lst=None, sub_kl=None,
                   code: Optional[str] = None) -> List[Dict[str, Any]]:
    """序列化买卖点列表.

    is_sure：确认状态（bsp-sure-annotation D5），口径与 bsp_index 落库一致
    （水位线推导，复用 WebAPI/bsp_sure.py 公共工具函数），与 bi/seg 的 is_sure
    契约对齐。

    ladder：三轴阶梯（chan-bsp-ladder-change D1/D3）——本链路（/api/klines，
    单股请求）按需计算佐证轴：sub_bs_point_lst 为子级别买卖点容器
    （None = 无子级别/不计算），sub_kl 为子级别 CKLine_List（L2-1 分型档）。
    kl_list / kl_type / sub_kl_type 保留为旧签名兼容参数。

    entry：介入点候选（chan-entry-point-candidate 4.4）——**多级别链路读内核
    feature**（`_annotate_entry_point` 已在 cal()/refresh 收尾写入），与落库
    链路（`_extract_bsp_rows` 调共享核心）口径同源（design D6 双链路约定）。
    feature 缺失（开关全关 / 无子级）时 entry=False、method/level 为 None。
    """
    from .bsp_grade import apply_limit_veto, build_prev_close_map, grade_from_feature, is_bsp_at_limit
    from .bsp_ladder import cal_ladder
    from .bsp_sure import bsp_is_sure

    bi_list = kl_list.bi_list if kl_list is not None else None
    prev_close_map = build_prev_close_map(kl_list, kl_type)
    # T2 五轴（chan-standard-bsp2-change D1/D3）：确认轴/时间轴需要
    # 本级别笔列表与配置。零改动覆盖：cal_ladder 类型分派后 T2 自动
    # 走五轴，参数从既有签名成员透传。
    bsp_cfg = None
    try:
        bsp_cfg = bs_point_lst.config
    except Exception:
        bsp_cfg = None
    result: List[Dict[str, Any]] = []
    for bsp in bs_point_lst.getSortedBspList():
        feats = dict(bsp.features.items()) if getattr(bsp, "features", None) else {}
        is_sure = bsp_is_sure(bsp, bs_point_lst)
        ladder = cal_ladder(
            bsp, bs_point_lst,
            bi_list=bi_list, sub_bsps=sub_bsps,
            kl_type=kl_type, sub_kl_type=sub_kl_type,
            sub_bs_point_lst=sub_bs_point_lst,
            sub_kl=sub_kl,
            bi_list_ref=bi_list,
            cfg=_cfg_for(bsp, bsp_cfg),
        )
        # 用户可读结论（chan-bsp-grading）：把 `L2` 这类内部编号翻译成
        # 强度分 / 强弱 / 操作建议 / 卡在哪一步。前端 tooltip 与列表直接用，
        # 不在前端重复推导口径 —— 与 ladder 同源，改一处两边同步。
        grade = grade_from_feature(feats, ladder, bool(bsp.is_buy), is_sure)
        entry_hit = bool(feats.get("entry_hit", False))
        entry_method = feats.get("entry_method")
        entry_level = feats.get("entry_level")
        at_limit = is_bsp_at_limit(
            str(code or ""),
            bsp.klu,
            prev_close_map.get(getattr(bsp.klu, "idx", -1)),
            is_buy=bool(bsp.is_buy),
        )
        grade, entry_hit, entry_method, entry_level = apply_limit_veto(
            grade,
            entry_hit,
            entry_method,
            entry_level,
            is_buy=bool(bsp.is_buy),
            is_sure=is_sure,
            at_limit=at_limit,
        )
        result.append({
            "t": int(bsp.klu.time.ts * 1000),
            "v": bsp.klu.low if bsp.is_buy else bsp.klu.high,
            "is_buy": bsp.is_buy,
            "types": [t.value for t in bsp.type],
            "is_sure": is_sure,
            "ladder": ladder,
            # 介入点候选（chan-entry-point-candidate D6）：读内核 feature 并经涨跌停封板否决。
            "entry": entry_hit,
            "entry_method": entry_method,
            "entry_level": entry_level,
            # chan-bsp-grading：score 0~100 / grade 强弱 / advice 操作建议 /
            # blocked_by 卡在哪一步 / disclaimer 免责声明
            "grade": grade,
        })
    return result


def _cfg_for(bsp, bsp_cfg):
    """按买卖侧取 CPointConfig（与落库链路 `_extract_bsp_rows` 同一口径）。"""
    if bsp_cfg is None:
        return None
    try:
        return bsp_cfg.GetBSConfig(bool(bsp.is_buy))
    except Exception:
        return None


def serialize_chan(chan: CChan, kl_type: KL_TYPE, sub_chan: CChan = None, sub_kl_type: KL_TYPE = None,
                   with_trade_metrics: bool = False) -> Dict[str, Any]:
    """
    将 CChan 指定级别的计算结果序列化为 JSON 字典。

    参数:
        chan: 已完成计算的 CChan 实例
        kl_type: 要导出的 K 线级别
        sub_chan: 子级别 CChan 实例（bsp-ladder-change D3：/api/klines 链路
            按需计算佐证轴；None = 不评估佐证轴）
        sub_kl_type: 子级别 K 线级别（与 sub_chan 配对）
        with_trade_metrics: K 线是否附带 turnover/turnover_rate。默认 False
            （``/api/klines`` 全量响应与缓存不为每根 K 线多带两个 float 键）；
            只有 agent 结构上下文链路显式传 True。

    返回:
        包含 klines/bi/seg/zs/seg_zs/bsp 的字典，符合 design.md D2 契约。
    """
    kl_list = chan[kl_type]

    # 背驰判定配置（chan-recent-divergence-mark design D2）：
    # 笔级取 bs_point_lst.config 的买侧；段级取 seg_bs_point_lst.config，
    # 容器/属性缺失时回退笔级配置。
    b_conf = None
    seg_b_conf = None
    try:
        b_conf = kl_list.bs_point_lst.config.b_conf
    except Exception:
        b_conf = None
    try:
        seg_b_conf = kl_list.seg_bs_point_lst.config.b_conf
    except Exception:
        seg_b_conf = b_conf

    sub_bsps = None
    sub_bs_point_lst = None
    sub_kl = None
    if sub_chan is not None and sub_kl_type is not None:
        try:
            sub_kl = sub_chan[sub_kl_type]
            sub_bs_point_lst = sub_kl.bs_point_lst
            sub_bsps = list(sub_bs_point_lst.getSortedBspList())
        except Exception:
            sub_bsps = None  # 子级别计算失败 → 不做佐证轴
            sub_bs_point_lst = None
            sub_kl = None

    # 介入点候选（chan-entry-point-candidate D6）：本链路主级别是**单级别**
    # CChan（`_compute_chan`，子级别由 `compute_sub_chan` 旁路独立计算），
    # `cal()` 收尾时 `sub_bs_point_lst` 尚未挂载，内核 `_annotate_entry_point`
    # 因此从不写 feature。此处补挂只读引用并补跑注解（与 `CChan._refresh_qjt`
    # 的收尾同构），使序列化链路与落库链路的判定输入同口径。
    # 注解失败降级为无介入标记（entry 恒 False），不阻断序列化。
    if sub_bs_point_lst is not None:
        try:
            kl_list.bs_point_lst.attach_sub_bspoint_and_annotate(sub_bs_point_lst)
        except Exception:
            pass

    return {
        "klines": _serialize_klines(kl_list, with_trade_metrics=with_trade_metrics),
        "bi": _serialize_bi(kl_list.bi_list, b_conf=b_conf, zs_list=kl_list.zs_list),
        "seg": _serialize_seg(kl_list.seg_list, seg_b_conf=seg_b_conf, zs_list=kl_list.segzs_list),
        "zs": _serialize_zs(kl_list.zs_list),
        "seg_zs": _serialize_zs(kl_list.segzs_list),
        "bsp": _serialize_bsp(
            kl_list.bs_point_lst, kl_list=kl_list, sub_bsps=sub_bsps,
            kl_type=kl_type, sub_kl_type=sub_kl_type,
            sub_bs_point_lst=sub_bs_point_lst, sub_kl=sub_kl,
            code=getattr(chan, "code", None),
        ),
        "pattern": _serialize_pattern(kl_list),
    }

# ---------------------------------------------------------------------------
# 形态信号序列化（chan-pattern-buy-signal 任务 4.2）
# ---------------------------------------------------------------------------

# 「新信号」时效：确认时间在最近 M 根 K 线内的信号显示醒目提示（design D5）。
# 检测窗口不受此限制——M 只控制提示时效。
PATTERN_NEW_BARS = 5

# Kline 页面形态检测窗口：仅取最近 N 根 K 线计算（降低长历史/分钟级实时计算耗时）。
# 最长形态（杯柄）前置背景 60 + 杯体 120 + 柄 25 + 确认/失效 45 = 250 根为硬下限；
# 取 500 根可保证最近 ~250 根（日线约 1 年）内所有大跨度形态 100% 完整无截断。
PATTERN_RECENT_BARS = 500


def _serialize_pattern(kl_list, *, recent_bars: Optional[int] = PATTERN_RECENT_BARS) -> list:
    """对当前 chan 的 (bi_list, K线) 现算形态检测 → pattern[]（降级路径：
    无 PG/无落库也能展示）。失败返回空数组，不阻断 klines 响应。"""
    try:
        from .pattern_detector import run_detection, _klus
        from .pattern_meta import PATTERN_META

        candles = _klus(kl_list)
        n = len(candles)
        if n == 0:
            return []
        hits = run_detection(kl_list.bi_list, kl_list, recent_bars=recent_bars)
        new_boundary = n - PATTERN_NEW_BARS  # confirm_idx >= 此值 → is_new
        # 展示分数下限与预测 failed 隐藏（2026-12-01 买点验证报告结论）：
        # 与 pattern_detector.run_pattern_detection 的落库过滤同口径 ——
        # 已确认但 <45 分的信号不上图（胜率低于随机基线的负信息）；预测
        # 三态已收敛为 failed 的不上图（预判被市场否证，标识已失去意义；
        # 引擎 failed 判定极准：验证 45 个 failed 信号后续 0 个大涨）。
        from .pattern_detector import _MIN_DISPLAY_SCORE

        out = []
        for h in hits:
            # 未确认的候选不上图（spec：确认信号才提示）—— 例外（2026-11-29
            # 用户确认）：有预测点的候选放行。pending 三态只存在于形态尚未
            # 确认的候选上，不放行则「预测中」标识永远上不了图。已失效
            # （invalidated）的候选即使有预测点也不放行（结构已破坏，预测
            # 早已失去意义）。
            has_predict = h.pre_idx is not None and not h.breakout.invalidated
            if (not h.breakout.confirmed or h.breakout.confirm_idx is None) and not has_predict:
                continue
            # 已确认的低分信号不上图（与落库口径一致）
            if h.breakout.confirmed and (h.score or 0) < _MIN_DISPLAY_SCORE:
                continue
            # 预测已失败：上图无意义（failed 灰色标识只增加图面噪声）
            if h.pre_outcome == "failed":
                continue
            meta = PATTERN_META.get(h.pattern_type, {})
            ci = h.breakout.confirm_idx
            # pending 行：未确认但放行上图 —— confirm_idx 用预测 K 线兜底，
            # 前端 buildPredictOverlay 以 confirm_idx 定位参考线锚点
            # （tsByIdx[confirm_idx]），None 会让预测标识整个被跳过。
            if ci is None and has_predict:
                ci = h.pre_idx
            out.append({
                "type": h.pattern_type,
                "direction": h.direction,
                "name": meta.get("name", h.pattern_type),
                # confirmed=false = 未确认的 pending 预测行（confirm_idx 已兜底为
                # 预测 K 线下标）—— 前端据此跳过确认标签，只画预测标签
                "confirmed": bool(h.breakout.confirmed and h.breakout.confirm_idx is not None),
                "confirm_idx": ci,
                "confirm_time": candles[ci].time.toDateStr("-") if ci < n else "",
                "price": float(candles[ci].close) if ci < n else 0.0,
                "ref_line_high": float(max(h.ref_line)),
                "ref_line_low": float(min(h.ref_line)),
                "key_points": h.key_points,
                "struct_begin_idx": h.struct_begin_idx,
                "struct_end_idx": h.struct_end_idx,
                "score": h.score,
                "qual": h.qual,
                "invalid": bool(h.breakout.invalidated),
                "veto": h.veto,
                "volume_ratio": h.breakout.volume_ratio,
                # MACD 背离附加分证据（无背离的信号无此键，前端判空）
                "divergence": h.features.get("divergence"),
                "is_new": ci >= new_boundary and not h.breakout.invalidated,
                "cautions": meta.get("cautions", []),
                # 预测三态（XXX-预，2026-11-29）：无预测点时整个对象为 null，
                # 前端按「无预测」渲染，不猜候选点
                "predict": _predict_payload(h, candles, n),
            })
        return out
    except Exception:
        import logging

        logging.getLogger("serializer").exception("形态序列化失败（返回空）")
        return []


def _predict_payload(h, candles, n: int):
    """PatternHit 的预测三态 → 前端 payload（无预测点返回 None）。"""
    if h.pre_idx is None:
        return None
    pi = h.pre_idx

    def _t(idx):
        if idx is None or idx < 0 or idx >= n:
            return None
        return candles[idx].time.toDateStr("-")

    return {
        "pre_idx": pi,
        "pre_time": _t(pi),
        "pre_price": h.pre_price,
        # 预测的目标位（竖向虚线的终点）：结构类=颈线下沿、蜡烛类=形态日最低价。
        # 前端不能用 ref_line_high/low 反推——蜡烛类的 ref_line 是前阳实体上下沿。
        "pre_ref_price": h.pre_ref_price if h.pre_ref_price is not None
        else float(min(h.ref_line)),
        "pre_score": h.pre_score,
        "pre_qual": h.pre_qual,
        "outcome": h.pre_outcome,          # pending / confirmed / failed
        "outcome_idx": h.pre_outcome_idx,
        "outcome_time": _t(h.pre_outcome_idx),
        "evidence": h.pre_evidence,
        # 圆弧底分档预测（2026-11-29）：每档一个预测点（含自己的分数与三态）。
        # 主预测点 pre_* = 首个成立档；tiers 缺省 = 单预测点形态（旧行为）。
        "tiers": _predict_tiers(h, candles, n),
    }


def _predict_tiers(h, candles, n: int) -> list:
    """分档预测点 → 前端 payload（空列表 = 非分档形态）。"""
    out = []
    for t in getattr(h, "pre_tiers", None) or []:
        ti = t.get("pre_idx")
        if ti is None or ti < 0 or ti >= n:
            continue
        oi = t.get("pre_outcome_idx")
        oi = oi if (oi is not None and 0 <= oi < n) else None
        out.append({
            "tier": t.get("tier"),
            "pre_idx": ti,
            "pre_time": candles[ti].time.toDateStr("-"),
            "pre_price": t.get("pre_price"),
            "pre_score": t.get("pre_score"),
            "pre_qual": t.get("pre_qual"),
            "outcome": t.get("pre_outcome"),
            "outcome_idx": oi,
            "outcome_time": (candles[oi].time.toDateStr("-") if oi is not None else None),
            "evidence": t.get("pre_evidence") or {},
        })
    return out
