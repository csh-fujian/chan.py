"""板块缠论结构轴的只读消费（Phase 4 Task 4.4）。

**本模块不实现任何缠论计算**，也不 import ``CChan`` / ``DuckDBAPI``：结构由
Phase 7 Task 7.6 的 ``Data/compute_sector_structure.py`` 产出入 PG 表
``sector_structure``，这里只按契约读取：

============================  ====================================
列                            语义
============================  ====================================
``sector_code``               与 ``sector_daily.sector_code`` 同码（``BK####``）
``kl_type``                   ``K_DAY`` / ``K_60M`` 等
``trade_date``                结构快照所属交易日
``has_bsp`` / ``bsp_types``   最近买卖点
``bsp_is_buy``                买点 True / 卖点 False
``bsp_date`` / ``bsp_is_sure`` 买卖点新鲜度与确认度（Phase 7 复审补列）
``last_zs_high/low`` / ``price`` 最近中枢上下沿与现价
``structure_json``            笔/段/中枢摘要（证据链用）
============================  ====================================

缺表 / 无该板块 / PG 不可用 → 返回 ``None``（失败开放）；调用方按「结构轴
缺失」处理（4.1 归一权重、4.2 置信度封顶），**不得用个股 K 线合成板块指数**。
"""

from __future__ import annotations

import logging
from datetime import date

from .. import sector_structure_store as store

log = logging.getLogger("predictions.sector_structure")

#: 读取顺序：优先日线结构，缺失再看 60 分钟（与 Phase 7 的落库口径一致）。
DEFAULT_KL_TYPES = ("K_DAY", "K_60M")
#: 买卖点新鲜度：超过 N 个自然日视为「旧点」，买点分值降档。
BSP_FRESH_DAYS = 10
#: 结构轴分值（0~1）：买点/中枢位置映射，供 4.1 直接当一轴使用。
SCORE_BUY_SURE = 1.0
SCORE_BUY_UNSURE = 0.7
SCORE_ABOVE_ZS = 0.7
SCORE_IN_ZS = 0.5
SCORE_STALE_BUY = 0.4
SCORE_BREAK = 0.1


def _num(value) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _date(value) -> date | None:
    if value is None:
        return None
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _fresh(row: dict, trade_date: date | None) -> bool:
    """买卖点是否新鲜；``bsp_date`` 缺失时按新鲜处理（老数据兼容）。"""
    bsp_date = _date(row.get("bsp_date"))
    if bsp_date is None or trade_date is None:
        return True
    return (trade_date - bsp_date).days <= BSP_FRESH_DAYS


def load_sector_structure(
    sector_code: str,
    trade_date,
    kl_types: tuple[str, ...] = DEFAULT_KL_TYPES,
) -> dict | None:
    """读某板块某交易日的结构快照；缺表/无行/PG 不可用返回 ``None``。"""
    code = str(sector_code or "").strip()
    day = _date(trade_date)
    if not code or day is None:
        return None
    for kl_type in kl_types:
        try:
            row = store.get_sector_structure(code, kl_type, day)
        except Exception as exc:  # noqa: BLE001 - 只读消费失败开放
            log.warning(
                "读取 sector_structure 失败（按缺失处理）: %s", type(exc).__name__
            )
            return None
        if row:
            row = dict(row)
            row["kl_type"] = row.get("kl_type") or kl_type
            return row
    return None


def load_structure_rows(
    trade_date, sector_codes: list[str]
) -> dict[str, dict]:
    """批量读结构行（``code -> row``）；任何缺失都跳过，不抛异常。

    **一次** ``store.list_structures`` 取全部板块，再按 ``DEFAULT_KL_TYPES``
    优先级（``K_DAY`` → ``K_60M``）每个板块挑一条——与 ``load_sector_structure``
    的回退顺序一致。

    为什么不用逐码循环：``get_sector_structure`` 每次调用都会先跑一次
    ``_ensure_tables()``（独立连接 + ``CREATE TABLE``/``ALTER``/``CREATE INDEX``
    + commit）再开一个连接查询，按 ``DEFAULT_KL_TYPES`` 还会试两次。实测 50 个
    板块 37.75 秒，1072 个板块外推约 809 秒、4288 次连接。
    """
    codes = [str(code) for code in (sector_codes or []) if code]
    day = _date(trade_date)
    if not codes or day is None:
        return {}
    try:
        rows = store.list_structures(codes, day, day)
    except Exception as exc:  # noqa: BLE001 - 只读消费失败开放
        log.warning(
            "批量读取 sector_structure 失败（按缺失处理）: %s", type(exc).__name__
        )
        return {}

    order = {kl_type: index for index, kl_type in enumerate(DEFAULT_KL_TYPES)}
    best: dict[str, tuple[int, dict]] = {}
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        code = str(row.get("sector_code") or "")
        if not code:
            continue
        rank = order.get(str(row.get("kl_type") or ""), len(order))
        current = best.get(code)
        if current is None or rank < current[0]:
            best[code] = (rank, dict(row))
    return {code: item for code, (_rank, item) in best.items()}


def structure_score(row: dict | None, trade_date=None) -> float | None:
    """结构行 → 0~1 分（4.1 的结构轴）；无法判断返回 ``None``。"""
    if not row:
        return None
    day = _date(trade_date or row.get("trade_date"))
    price = _num(row.get("price"))
    zs_low = _num(row.get("last_zs_low"))
    zs_high = _num(row.get("last_zs_high"))
    has_bsp = bool(row.get("has_bsp"))
    is_buy = row.get("bsp_is_buy")

    if price is not None and zs_low is not None and price < zs_low:
        return SCORE_BREAK
    if has_bsp and is_buy is False:
        return SCORE_BREAK
    if has_bsp and is_buy is True:
        if not _fresh(row, day):
            return SCORE_STALE_BUY
        if row.get("bsp_is_sure") is False:
            return SCORE_BUY_UNSURE
        return SCORE_BUY_SURE
    if price is not None and zs_high is not None and price > zs_high:
        return SCORE_ABOVE_ZS
    if price is not None and zs_low is not None:
        return SCORE_IN_ZS
    return None


def structure_scores(
    trade_date, sector_codes: list[str]
) -> dict[str, float]:
    """批量结构分（供 4.1 的 ``structure_scores`` 参数）；缺失的板块不出现。"""
    out: dict[str, float] = {}
    for code, row in load_structure_rows(trade_date, sector_codes).items():
        score = structure_score(row, trade_date)
        if score is not None:
            out[code] = score
    return out


def is_break(row: dict | None) -> bool | None:
    """结构破坏：卖点或跌破中枢 → True；结构健康 → False；缺失 → None。

    4.2 的「结构破坏」信号直接取此函数，避免两处各写一套判据。
    """
    if not row:
        return None
    price = _num(row.get("price"))
    zs_low = _num(row.get("last_zs_low"))
    if price is not None and zs_low is not None and price < zs_low:
        return True
    if bool(row.get("has_bsp")) and row.get("bsp_is_buy") is False:
        return True
    if bool(row.get("has_bsp")) or (price is not None and zs_low is not None):
        return False
    return None

