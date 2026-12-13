"""主线板块识别（Phase 4 Task 4.1）。

每个候选板块一行 ``prediction_event``（``kind='sector_mainline'``），输出
「主线 / 潜伏 / 拉高出货 / 非主线」四种状态。**这是状态判定，不是涨跌预测**；
每条结论都带 ``DISCLAIMER`` 口径的档位词（``qual``）与可解释分轴。

五轴（权重合计 100，见 ``WEIGHTS``）：

============  ====  ==========================================  ==========================
轴            权重  判据                                        数据来源
============  ====  ==========================================  ==========================
capital       30    板块净流入额在候选板块中的分位              ``sector_daily``
gain          25    当日涨幅 + 3/5/10 日涨幅的分位均值           ``sector_daily``
cluster       20    板块内涨停家数 / 全市场涨停家数的分位        ``limit_pool_daily`` + ``sector_map``/行业
structure     15    板块缠论结构分（0~1，Phase 7 产物）           Phase 7 Task 7.6（可选）
sentiment     10    板块内封成比（正向）/ 炸板率（反向）的分位   ``limit_pool_daily``
============  ====  ==========================================  ==========================

🔴 硬门槛（不可用加权分绕过，Q5 §5）：

- 资金净流入 > 0 **且** 涨幅 > 0 才是「主线」；
- 资金进 + 涨幅不涨 → 「潜伏」；涨幅涨 + 资金出 → 「拉高出货」；
- 两者都不满足 → 「非主线」；后三种**必须落库并写明原因**，不能丢弃。

🔴 缺轴处理：``cluster`` / ``structure`` / ``sentiment`` 任一为 ``None`` 时
**既不当 0 分也不当满分**——按剩余权重归一到 100，并在 ``axes_json`` 写
``effective_weights`` 与 ``*_missing``。``capital`` / ``gain`` 不可缺失：
任一缺失的板块直接跳过（记 warning），不写状态行。

🔴 候选池预筛（防止「主线是 GNetc」）：``|net_inflow|`` 分位进入前 80%，
或板块内涨停家数 ≥ 1。被筛掉的板块**不写台账**，规则与被筛数量写日志。

🔴 行业层级别名折叠：``sector_daily`` 里 ``综合Ⅱ`` / ``综合Ⅲ`` / ``综合`` 这类
二/三级码的 ``net_inflow`` / ``net_inflow_rate`` / ``change_pct`` **逐字相同**
（实测 38 组、77 行）。不折叠会让同一板块在分位里算多次、并因 ``hy`` 兜底只命中
其中一个码而**分数不一致**。见 ``_alias_groups``。

读取失败（当日无板块行）既不写 ``prediction_event`` 也不写
``prediction_sync_state``——沿用 ``signals/sync.py`` 的教训。板块级聚合全部
在已落库数据上完成，**不逐股发请求**。
"""

from __future__ import annotations

import logging
import os
import re

from .. import stock_store
from ..bsp_grade import _GRADES
from ..signals import kl_reader
from . import prediction_store, sector_structure
from .kinds import VERDICTS as _KIND_VERDICTS

log = logging.getLogger("predictions.mainline")

KIND = "sector_mainline"
MARKET = "cn"
SCOPE = "sector"

#: 五轴权重（合计 100）；缺轴时按剩余权重归一，不改这里的常数。
WEIGHTS: dict[str, int] = {
    "capital": 30,
    "gain": 25,
    "cluster": 20,
    "structure": 15,
    "sentiment": 10,
}

VERDICT_MAINLINE, VERDICT_LATENT, VERDICT_DISTRIBUTION, VERDICT_NONE = (
    _KIND_VERDICTS[KIND]
)
VERDICTS = _KIND_VERDICTS[KIND]

#: 判定用的板块类型（与 Phase 2 ``sector_daily`` 一致，不引入第三套口径）。
SECTOR_TYPES = ("concept", "csrc_industry")

#: ``sector_daily.sector_type`` ↔ ``sector_map.sector_type`` 的兼容关系。
#: sector_map 的 ``gn_*``/``csrc_*`` 码与 ``sector_daily`` 的 ``BK####`` 不是
#: 同一码空间，因此按**板块名**对齐，不跨码 join（板块码契约见计划）。
_MEMBERSHIP_TYPES = {
    "concept": ("gn",),
    "csrc_industry": ("csrc",),
}

#: 定性档（与 ``bsp_grade._GRADES`` 同一套措辞，只取词不取建议文案）。
_QUAL_WORDS = tuple((lower, grade) for lower, grade, _advice in _GRADES)

#: 东财行业层级后缀。``综合Ⅱ`` / ``综合Ⅲ`` / ``综合`` 是同一板块的二/三级码，
#: 实测 ``net_inflow`` / ``net_inflow_rate`` / ``change_pct`` **逐字相同**。
_ALIAS_SUFFIX_RE = re.compile(r"[ⅠⅡⅢⅣⅤⅥ]+$")


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


#: 预筛：``|net_inflow|`` 分位下限（0.2 = 进入前 80%）或板块内涨停家数下限。
FILTER_MIN_ABS_PCT = _env_float("MAINLINE_FILTER_MIN_ABS_PCT", 0.2)
FILTER_MIN_CLUSTER = int(os.environ.get("MAINLINE_FILTER_MIN_CLUSTER", "1"))
#: 预筛：靠「净流入分位」进来的板块还要求反推成交额 ≥ 该值（元，默认 20 亿）。
#: ``sector_daily`` 没有成交额列，用 ``net_inflow / (net_inflow_rate/100)`` 反推
#: （实测 1060/1072 可算，中位数 105 亿）。**有涨停的板块不受此门槛约束**
#: （计划 4.1 的预筛是「规模够 或 有涨停」的或关系）。
FILTER_MIN_TURNOVER = _env_float("MAINLINE_FILTER_MIN_TURNOVER", 2.0e9)
#: 单只股票从 sector_map 取多少条归属（概念板块可能很多）。
MEMBERSHIP_LIMIT = int(os.environ.get("MAINLINE_MEMBERSHIP_LIMIT", "200"))


# ---------------------------------------------------------------- 基础工具
def _num(value) -> float | None:
    """数值化；缺失/非法/NaN/Inf 一律 ``None``（缺失不能当 0 参与分位）。"""
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _name(value) -> str:
    """板块名归一（去空白、全角空格），用于 sector_map ↔ sector_daily 对齐。"""
    return str(value or "").replace("\u3000", " ").strip()


def _turnover_of(row: dict) -> float | None:
    """由 ``net_inflow`` 与 ``net_inflow_rate`` 反推板块成交额（元）。

    ``net_inflow_rate``（``jlrl``）是净流入率（%），故 ``成交额 ≈ 净额 / (率/100)``。
    实测 2026-12-11：1060/1072 可算，量级合理（电子 4207 亿、银行 443 亿）。

    ``rate`` 缺失或为 0 时**无法反推**（实测 12 个，多为净流入率四舍五入到 0，
    如 ``装修建材`` 净额 2.7 万、率 0.0——它的成交额其实很大）→ 返回 ``None``，
    调用方**不得**因此把它筛掉。
    """
    net = _num(row.get("net_inflow"))
    rate = _num(row.get("net_inflow_rate"))
    if net is None or rate is None or rate == 0:
        return None
    return abs(net) / abs(rate / 100.0)


def _percentile(values: list[float], current: float | None) -> float | None:
    """``current`` 在 ``values`` 中的分位（``<=`` 计数口径）；无样本返回 None。"""
    if current is None or not values:
        return None
    return sum(1 for value in values if value <= current) / len(values)


def _quality(score: int | None) -> str | None:
    if score is None:
        return None
    for lower, word in _QUAL_WORDS:
        if score >= lower:
            return word
    return _QUAL_WORDS[-1][1]


def _alias_groups(
    sector_rows: list[dict],
) -> dict[tuple[str, str], tuple[str, str]]:
    """把「同名（去行业层级后缀）且资金/涨幅完全相同」的板块折叠到一个代表码。

    实测 2026-12-11：``sector_daily`` 有 38 组、77 行（多出 39 行）这样的重复，
    例如 ``综合Ⅱ`` / ``综合Ⅲ`` / ``综合``、``电机Ⅱ`` / ``电机Ⅲ``——三列数值逐字
    相同。不折叠的后果：

    - 同一板块在预筛分位与各轴分位里被当成多个独立样本；
    - ``hy`` 兜底按**板块名**精确匹配，只会命中其中一个码，其余码拿不到
      cluster 轴 → 权重重归一 → **同一板块不同码分数不同**（实测 ``综合Ⅱ`` 71
      分、``综合`` 73 分）。

    折叠键同时要求「名称去后缀后相同」**与**「三列数值相同」，因此不会误并
    那些只是数值碰巧相同（如同为 0）的伪概念。

    代表码取**码最小**的一个（确定性、与数据源无关）；被折叠码的池聚合会通过
    ``alias_of`` 归并到代表码，不丢涨停/炸板信息。
    """
    groups: dict[tuple, list[tuple[str, str]]] = {}
    for row in sector_rows:
        sector_type = row.get("sector_type")
        code = str(row.get("sector_code") or "")
        name = _name(row.get("sector_name"))
        net = _num(row.get("net_inflow"))
        rate = _num(row.get("net_inflow_rate"))
        change = _num(row.get("change_pct"))
        if sector_type not in SECTOR_TYPES or not code or not name:
            continue
        if net is None or rate is None or change is None:
            continue
        key = (sector_type, _ALIAS_SUFFIX_RE.sub("", name), net, rate, change)
        groups.setdefault(key, []).append((sector_type, code))

    alias_of: dict[tuple[str, str], tuple[str, str]] = {}
    for members in groups.values():
        if len(members) < 2:
            continue
        keeper = min(members, key=lambda item: item[1])
        for member in members:
            if member != keeper:
                alias_of[member] = keeper
    return alias_of


# ---------------------------------------------------------------- 聚合
def pool_aggregates(
    pool_rows: list[dict],
    sector_rows: list[dict],
    memberships: dict[str, list[dict]],
    alias_of: dict[tuple[str, str], tuple[str, str]] | None = None,
) -> tuple[dict[tuple[str, str], dict], bool]:
    """把逐股涨停/炸板明细聚合到板块。

    返回 ``(agg, cluster_known)``：

    - ``agg[(sector_type, sector_code)] = {limit_up, broken, seals}``；
    - ``cluster_known``：是否有**任何**个股成功对上板块。为 ``False`` 时
      （无池数据 / 无成分映射）调用方必须把 cluster 轴当 ``None``，不能当 0。

    对齐方式：``sector_map`` 的 ``gn`` ↔ ``concept``、``csrc`` ↔
    ``csrc_industry``，按板块名匹配；另有股池 ``industry``（``hy``）与
    ``csrc_industry`` 名称的兜底（不依赖 PG）。

    ``alias_of`` 把行业层级别名（``综合Ⅱ`` → ``综合``）归并到代表码；``_keys_of``
    返回的是 **set**，所以一只股同时命中代表码与别名时只计一次，不会重复计数。
    """
    alias_of = alias_of or {}
    name_index: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for row in sector_rows:
        sector_type = row.get("sector_type")
        name = _name(row.get("sector_name"))
        if sector_type in SECTOR_TYPES and name:
            name_index.setdefault((sector_type, name), []).append(
                (sector_type, str(row.get("sector_code") or ""))
            )

    agg: dict[tuple[str, str], dict] = {}
    matched = False

    def _keys_of(code: str, industry: str) -> set[tuple[str, str]]:
        keys: set[tuple[str, str]] = set()
        for item in memberships.get(code, []) or []:
            sector_type = str(item.get("sector_type") or "")
            name = _name(item.get("sector_name"))
            for daily_type in SECTOR_TYPES:
                if sector_type in _MEMBERSHIP_TYPES[daily_type] and name:
                    keys.update(name_index.get((daily_type, name), []))
        if industry:
            keys.update(name_index.get(("csrc_industry", industry), []))
        return {alias_of.get(key, key) for key in keys}

    for row in pool_rows:
        code = str(row.get("code") or "")
        if not code:
            continue
        keys = _keys_of(code, _name(row.get("industry")))
        if not keys:
            continue
        matched = True
        is_limit_up = row.get("pool") == "limit_up"
        seal = _num(row.get("seal_ratio"))
        zbc = _num(row.get("broken_count"))
        for key in keys:
            bucket = agg.setdefault(
                key, {"limit_up": 0, "broken": 0, "seals": [], "zbc": 0}
            )
            if zbc is not None:
                bucket["zbc"] += int(zbc)
            if is_limit_up:
                bucket["limit_up"] += 1
                if seal is not None:
                    bucket["seals"].append(seal)
            elif row.get("pool") == "broken":
                bucket["broken"] += 1

    return agg, matched


def _phase3_context(trade_date: str) -> dict:
    """读当日 Phase 3.3/3.4 判定（失败开放，缺失返回空字典）。

    只进 ``evidence_json`` 做证据链，**不参与五轴计算**——轴线本身来自
    Phase 2 底座表，避免主线判定在 PG 读失败时整体失效。
    """
    if not prediction_store.is_available():
        return {}
    try:
        sentiment = prediction_store.list_events(
            kind="market_sentiment",
            date_from=trade_date,
            date_to=trade_date,
            page_size=1,
        )
        flow = prediction_store.list_events(
            kind="sector_flow",
            date_from=trade_date,
            date_to=trade_date,
            page_size=500,
        )
    except Exception as exc:  # noqa: BLE001 - 证据链缺失不能阻断判定
        log.warning("读取 Phase 3 判定失败（按缺失处理）：%s", type(exc).__name__)
        return {}

    sentiment_items = sentiment.get("items") or []
    flow_by_sector = {
        str(item.get("target_key")): {
            "verdict": item.get("verdict"),
            "score": item.get("score"),
        }
        for item in flow.get("items") or []
        if item.get("target_key")
    }
    return {
        "sentiment": (
            {
                "verdict": sentiment_items[0].get("verdict"),
                "score": sentiment_items[0].get("score"),
            }
            if sentiment_items
            else None
        ),
        "sector_flow": flow_by_sector,
    }


# ---------------------------------------------------------------- 纯函数
def _compute(
    trade_date: str,
    sector_rows: list[dict],
    pool_rows: list[dict] | None,
    *,
    memberships: dict[str, list[dict]] | None = None,
    structure_scores: dict[str, float] | None = None,
    market_row: dict | None = None,
    context: dict | None = None,
) -> tuple[list[dict], dict]:
    """核心计算，返回 ``(rows, stats)``；``compute_mainline`` 只取 rows。"""
    day = str(trade_date or "")[:10]
    rows_in = [
        row
        for row in (sector_rows or [])
        if row.get("sector_type") in SECTOR_TYPES and row.get("sector_code")
    ]
    stats = {
        "filtered": 0,
        "kept": 0,
        "filtered_sectors": [],
        "deduped": 0,
        "deduped_sectors": [],
    }
    if not day or not rows_in:
        return [], stats

    pool_rows = pool_rows or []
    market_limit_up = _num((market_row or {}).get("limit_up_count"))
    if market_limit_up is None:
        market_limit_up = float(
            sum(1 for row in pool_rows if row.get("pool") == "limit_up")
        ) or None
    if market_limit_up is not None:
        market_limit_up = int(market_limit_up)

    # 行业层级别名折叠（综合Ⅱ/综合Ⅲ/综合 …）；别名不参与候选与分位。
    alias_of = _alias_groups(rows_in)
    if alias_of:
        log.info(
            "主线判定：折叠 %d 个行业层级别名（如 综合Ⅱ/综合Ⅲ → 代表码）",
            len(alias_of),
        )

    agg, cluster_known = pool_aggregates(
        pool_rows, rows_in, memberships or {}, alias_of=alias_of
    )

    # 预筛用的 |net_inflow| 分位要在**全部板块**上算（不是只在已筛出的板块上）；
    # 别名已折叠，不重复进分布。
    abs_values = [
        abs(value)
        for value in (
            _num(row.get("net_inflow"))
            for row in rows_in
            if (row["sector_type"], str(row["sector_code"])) not in alias_of
        )
        if value is not None
    ]

    candidates: list[dict] = []
    for row in rows_in:
        sector_type = row["sector_type"]
        code = str(row["sector_code"])
        key = (sector_type, code)
        if key in alias_of:
            stats["deduped"] += 1
            stats["deduped_sectors"].append((sector_type, code, alias_of[key][1]))
            continue
        net = _num(row.get("net_inflow"))
        change = _num(row.get("change_pct"))

        if net is None or change is None:
            stats["filtered"] += 1
            stats["filtered_sectors"].append(
                (sector_type, code, "资金/涨幅缺失")
            )
            continue

        bucket = agg.get(key) if cluster_known else None
        cluster_n = (
            bucket["limit_up"] if bucket is not None else None
        )
        abs_pct = _percentile(abs_values, abs(net))
        by_abs = abs_pct is not None and abs_pct >= FILTER_MIN_ABS_PCT
        by_cluster = cluster_n is not None and cluster_n >= FILTER_MIN_CLUSTER
        turnover = _turnover_of(row)
        turnover_ok = turnover is None or turnover >= FILTER_MIN_TURNOVER
        # 计划 4.1 的预筛是「规模够 或 有涨停」：有涨停直接候选；只靠净流入分位
        # 进来的还要求成交额达标（规模够不只是净额大）。
        if not (by_cluster or (by_abs and turnover_ok)):
            stats["filtered"] += 1
            stats["filtered_sectors"].append(
                (
                    sector_type,
                    code,
                    "成交额低于门槛（净流入分位达标但规模不足）"
                    if by_abs and not turnover_ok
                    else "净流入绝对值分位过低且无涨停",
                )
            )
            continue
        keep_by = "+".join(
            part
            for part, hit in (
                ("abs_pct", by_abs and turnover_ok),
                ("turnover", by_abs and turnover_ok and turnover is not None),
                ("cluster", by_cluster),
            )
            if hit
        )

        seals = bucket["seals"] if bucket else []
        broken = bucket["broken"] if bucket else None
        cluster_ratio = (
            (cluster_n / market_limit_up)
            if cluster_n is not None and market_limit_up
            else None
        )
        candidates.append(
            {
                "row": row,
                "sector_type": sector_type,
                "code": code,
                "net": net,
                "change": change,
                "ac3": _num(row.get("ac3")),
                "ac5": _num(row.get("ac5")),
                "ac10": _num(row.get("ac10")),
                "cluster_n": cluster_n,
                "cluster_ratio": cluster_ratio,
                "abs_pct": abs_pct,
                "turnover": turnover,
                "keep_by": keep_by,
                "seal_mean": (sum(seals) / len(seals)) if seals else None,
                "broken": broken,
                "broken_rate": (
                    broken / (cluster_n + broken)
                    if broken is not None
                    and cluster_n is not None
                    and (cluster_n + broken) > 0
                    else None
                ),
            }
        )

    if stats["filtered"]:
        log.info(
            "主线预筛：保留 %d / 筛除 %d 个板块（规则 |net_inflow| 分位 >= %.2f "
            "或板块内涨停 >= %d）",
            len(candidates),
            stats["filtered"],
            FILTER_MIN_ABS_PCT,
            FILTER_MIN_CLUSTER,
        )

    # 各轴在候选板块内算分位。
    capital_values = [item["net"] for item in candidates]
    cluster_values = [
        item["cluster_ratio"]
        for item in candidates
        if item["cluster_ratio"] is not None
    ]
    seal_values = [
        item["seal_mean"] for item in candidates if item["seal_mean"] is not None
    ]
    broken_values = [
        item["broken_rate"]
        for item in candidates
        if item["broken_rate"] is not None
    ]
    gain_columns = ("change", "ac3", "ac5", "ac10")
    gain_values = {
        column: [
            item[column]
            for item in candidates
            if item[column] is not None
        ]
        for column in gain_columns
    }

    rows: list[dict] = []
    for item in candidates:
        capital = _percentile(capital_values, item["net"])
        gain_parts = [
            _percentile(gain_values[column], item[column])
            for column in gain_columns
        ]
        gain_parts = [part for part in gain_parts if part is not None]
        gain = sum(gain_parts) / len(gain_parts) if gain_parts else None
        cluster = _percentile(cluster_values, item["cluster_ratio"])
        seal_p = _percentile(seal_values, item["seal_mean"])
        broken_p = _percentile(broken_values, item["broken_rate"])
        sentiment_parts = []
        if seal_p is not None:
            sentiment_parts.append(seal_p)
        if broken_p is not None:
            sentiment_parts.append(1.0 - broken_p)  # 炸板率越低越好
        sentiment = (
            sum(sentiment_parts) / len(sentiment_parts)
            if sentiment_parts
            else None
        )
        structure = None
        if structure_scores and item["code"] in structure_scores:
            structure = _num(structure_scores[item["code"]])
            if structure is not None:
                structure = max(0.0, min(1.0, structure))

        axes = {
            "capital": capital,
            "gain": gain,
            "cluster": cluster,
            "structure": structure,
            "sentiment": sentiment,
        }
        effective = {
            key: weight
            for key, weight in WEIGHTS.items()
            if axes.get(key) is not None
        }
        total_weight = sum(effective.values())
        score = (
            int(
                round(
                    100
                    * sum(axes[key] * weight for key, weight in effective.items())
                    / total_weight
                )
            )
            if total_weight
            else None
        )
        effective_weights = {
            key: round(weight / total_weight * 100, 2)
            for key, weight in effective.items()
        }

        inflow = item["net"] > 0
        gain_up = item["change"] > 0
        if inflow and gain_up:
            verdict = VERDICT_MAINLINE
        elif inflow and not gain_up:
            verdict = VERDICT_LATENT
        elif not inflow and gain_up:
            verdict = VERDICT_DISTRIBUTION
        else:
            verdict = VERDICT_NONE

        hits: list[str] = []
        if inflow:
            hits.append("capital_inflow")
        else:
            hits.append("capital_outflow")
        if gain_up:
            hits.append("gain_positive")
        else:
            hits.append("gain_negative")
        if inflow and gain_up:
            hits.append("same_direction")

        axes_json = {
            "scope": SCOPE,
            "axes": axes,
            "weights": dict(WEIGHTS),
            "effective_weights": effective_weights,
            "structure_missing": axes["structure"] is None,
            "cluster_missing": axes["cluster"] is None,
            "sentiment_missing": axes["sentiment"] is None,
            # 轴覆盖度显式暴露：正常应是 5；概念侧成分缺失时常见 2（资金+涨幅），
            # 消费方应据此降档解读，而不是把「两轴打分」当成与五轴等价。
            "axes_available_count": len(effective),
            "axes_total": len(WEIGHTS),
            "same_direction": inflow and gain_up,
            "hits": hits,
            # 预筛规则与本行的通过依据（被筛掉的板块不写台账，规则与数量在日志/
            # 任务返回里；这里让每条落库行都能自证「凭什么留下来」）。
            "prefilter": {
                "min_abs_pct": FILTER_MIN_ABS_PCT,
                "min_cluster": FILTER_MIN_CLUSTER,
                "min_turnover": FILTER_MIN_TURNOVER,
                "abs_pct": item["abs_pct"],
                "turnover": item["turnover"],
                "turnover_missing": item["turnover"] is None,
                "kept_by": item["keep_by"],
            },
            "raw": {
                "net_inflow": item["net"],
                "change_pct": item["change"],
                "ac3": item["ac3"],
                "ac5": item["ac5"],
                "ac10": item["ac10"],
                "turnover": item["turnover"],
                "cluster_limit_up": item["cluster_n"],
                "cluster_ratio": item["cluster_ratio"],
                "seal_ratio_mean": item["seal_mean"],
                "broken": item["broken"],
                "broken_rate": item["broken_rate"],
            },
        }
        evidence_json = {
            "scope": SCOPE,
            "trade_date": day,
            "sector_row": item["row"],
            "pool_aggregate": {
                "limit_up": item["cluster_n"],
                "broken": item["broken"],
                "seal_ratio_mean": item["seal_mean"],
                "broken_rate": item["broken_rate"],
            },
            "market_limit_up_count": market_limit_up,
            "percentile_window": {
                "start": day,
                "end": day,
                "sector_count": len(candidates),
                "cluster_known": cluster_known,
            },
            "phase3": context or {},
        }

        rows.append(
            {
                "kind": KIND,
                "target_type": "sector",
                "target_key": item["code"],
                "trade_date": day,
                "verdict": verdict,
                "dedup_key": f"{KIND}:sector:{item['code']}:{day}",
                "market": MARKET,
                "score": score,
                "qual": _quality(score),
                "axes_json": axes_json,
                "evidence_json": evidence_json,
            }
        )

    stats["kept"] = len(rows)
    return rows, stats


def compute_mainline(
    trade_date: str,
    sector_rows: list[dict] | None = None,
    pool_rows: list[dict] | None = None,
    *,
    memberships: dict[str, list[dict]] | None = None,
    structure_scores: dict[str, float] | None = None,
    market_row: dict | None = None,
    context: dict | None = None,
) -> list[dict]:
    """主线板块识别。

    不传 ``sector_rows`` 时从 ``kl_reader`` 读当日数据（``judge_and_persist``
    的路径）；传了则视为纯函数调用（测试/验证脚本）。返回
    ``list[PredictionRow]``，空列表表示无候选或上游无数据。
    """
    if sector_rows is None:
        loaded = _load_inputs(trade_date)
        if loaded is None:
            return []
        sector_rows = loaded["sector_rows"]
        pool_rows = loaded["pool_rows"]
        memberships = loaded["memberships"]
        market_row = loaded["market_row"]
        context = loaded["context"]
        if structure_scores is None:
            structure_scores = loaded.get("structure_scores")
    rows, _stats = _compute(
        trade_date,
        sector_rows,
        pool_rows,
        memberships=memberships,
        structure_scores=structure_scores,
        market_row=market_row,
        context=context,
    )
    return rows


# ---------------------------------------------------------------- 取数与落账
def _load_inputs(trade_date: str) -> dict | None:
    """读当日板块/涨停池/市场/成分映射；板块行缺失返回 ``None``（不写库）。"""
    day = str(trade_date or "")[:10]
    if not day:
        return None
    sector_rows = kl_reader.sector_daily(day)
    if not sector_rows:
        log.warning("主线判定：sector_daily 无当日数据，跳过（不写状态行）: %s", day)
        return None
    pool_rows = kl_reader.limit_pool_daily(day)
    market_row = kl_reader.market_daily(day)
    codes = sorted(
        {
            str(row.get("code"))
            for row in pool_rows
            if row.get("code")
        }
    )
    memberships = (
        stock_store.list_sector_memberships(codes, limit=MEMBERSHIP_LIMIT)
        if codes
        else {}
    )
    sector_codes = [str(row.get("sector_code")) for row in sector_rows if row.get("sector_code")]
    return {
        "sector_rows": sector_rows,
        "pool_rows": pool_rows,
        "memberships": memberships,
        "market_row": market_row,
        "context": _phase3_context(day),
        # Phase 7.6 的结构轴（只读消费；表缺失时为空字典 → 4.1 按缺轴归一）。
        "structure_scores": sector_structure.structure_scores(day, sector_codes),
    }


def judge_and_persist(trade_date: str) -> dict:
    """读底座表 → 判定 → 写台账；读取失败不写任何行（含 sync_state）。"""
    day = str(trade_date or "")[:10]
    loaded = _load_inputs(day)
    if loaded is None:
        return {
            "persisted": 0,
            "skipped": 0,
            "reason": "上游 sector_daily 无数据",
        }
    rows, stats = _compute(
        day,
        loaded["sector_rows"],
        loaded["pool_rows"],
        memberships=loaded["memberships"],
        structure_scores=loaded.get("structure_scores"),
        market_row=loaded["market_row"],
        context=loaded["context"],
    )
    if not rows:
        return {
            "persisted": 0,
            "skipped": stats["filtered"],
            "reason": "无候选板块",
            "filtered": stats["filtered_sectors"],
            "deduped": stats["deduped"],
            "deduped_sectors": stats["deduped_sectors"],
        }
    result = prediction_store.upsert_kind(rows, KIND)
    return {
        "persisted": len(rows) if result.get("persisted") else 0,
        "skipped": stats["filtered"],
        "filtered": stats["filtered_sectors"],
        "deduped": stats["deduped"],
        "deduped_sectors": stats["deduped_sectors"],
        "added": len(result.get("added") or []),
        "updated": int(result.get("updated") or 0),
        "backfilled": bool(result.get("backfilled")),
    }
