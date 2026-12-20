# -*- coding: utf-8 -*-
"""
Skill 背后的数据支撑工具（均含优雅降级与系统真源读取）：
1. ``get_theme_ebb_context``：题材短线退潮期监测上下文（广度/涨跌停/高标/情绪事件）；
2. ``get_mainline_and_leaders``：当前主线板块与内部潜在龙头/容量中军识别上下文；
3. ``get_market_regime``：大盘三大指数缠论结构 + 市场广度与行情阶段特征汇总。
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from ChanAnalyse.Common.CEnum import AUTYPE, KL_TYPE
from ChanAnalyse.DataAPI.KLineStore import KLineStore

from ...chan_service import _duckdb_path
from ...chan_watch import analyzer as watch_analyzer
from ...data import get_manager
from ...disclaimer import DISCLAIMER
from ...stock_store import _get_pg_conn

log = logging.getLogger("agents.tools.skills_data")
_BEIJING_TZ = timezone(timedelta(hours=8))

_INDEX_META: tuple[tuple[str, str], ...] = (
    ("sh.000001", "上证指数"),
    ("sz.399006", "创业板指"),
    ("sh.000688", "科创50"),
)


def _query_prediction_latest(kind: str) -> Optional[dict[str, Any]]:
    try:
        from ...predictions import prediction_store

        fn = getattr(prediction_store, "latest_event", None) or getattr(
            prediction_store, "get_latest_by_kind", None
        )
        if callable(fn):
            return fn(kind)
    except Exception:  # noqa: BLE001
        pass
    return None


def _safe_float(v: Any) -> Optional[float]:
    try:
        if v is None or isinstance(v, bool):
            return None
        return float(v)
    except (TypeError, ValueError):
        return None


def get_theme_ebb_context(date: Optional[str] = None) -> dict[str, Any]:
    """聚合题材短线情绪与退潮期观察指标（优先实时行情/涨停池 + prediction_event 兜底）。"""
    trade_date = (date or datetime.now(_BEIJING_TZ).strftime("%Y-%m-%d")).strip()
    mgr = get_manager()
    breadth = mgr.get_breadth() or {}
    limit_pool = mgr.get_limit_pool(date=trade_date) or []
    if not limit_pool:
        limit_pool = mgr.get_limit_pool() or []
    sectors = mgr.get_sector_ranking(limit=15) or []

    # 从涨停池提炼连板高度分布与断板/炸板结构（兼容多数据源字段命名）
    max_boards = 0
    board_leaders: list[dict[str, Any]] = []
    board_counts: dict[int, int] = {}
    for row in limit_pool:
        lb = row.get("lb") or row.get("continuous_boards") or row.get("boards") or 1
        try:
            lb_int = int(lb)
        except (TypeError, ValueError):
            lb_int = 1
        board_counts[lb_int] = board_counts.get(lb_int, 0) + 1
        max_boards = max(max_boards, lb_int)
        if lb_int >= 2 or len(board_leaders) < 8:
            board_leaders.append(
                {
                    "code": row.get("code") or row.get("dm"),
                    "name": row.get("name") or row.get("mc"),
                    "boards": lb_int,
                    "pct": _safe_float(row.get("pct") or row.get("zf")),
                    "industry": row.get("industry") or row.get("hy") or "",
                }
            )
    board_leaders.sort(key=lambda x: (-x["boards"], -(x["pct"] or 0.0)))

    ebb_pred = _query_prediction_latest("sector_ebb")
    sent_pred = _query_prediction_latest("market_sentiment")

    up_cnt = breadth.get("up_count") or breadth.get("rise")
    down_cnt = breadth.get("down_count") or breadth.get("fall")
    zt_cnt = breadth.get("zt_count") or breadth.get("limit_up") or len(limit_pool)
    dt_cnt = breadth.get("dt_count") or breadth.get("limit_down")

    # 客观风险提示标签（仅供框架交叉验证）
    caution_flags: list[str] = []
    if max_boards and max_boards <= 3:
        caution_flags.append(f"当前连板最高高度仅 {max_boards} 板，空间压制较明显")
    if dt_cnt is not None and zt_cnt is not None and int(dt_cnt) >= max(5, int(zt_cnt) // 3):
        caution_flags.append(f"跌停家数({dt_cnt})相对涨停家数({zt_cnt})偏多，高位分歧/亏钱效应信号出现")
    if up_cnt is not None and down_cnt is not None and int(down_cnt) > int(up_cnt) * 2:
        caution_flags.append(f"全市场下跌家数({down_cnt})明显高于上涨家数({up_cnt})")

    return {
        "ok": True,
        "trade_date": trade_date,
        "source": "data.manager + prediction_event",
        "market_breadth": {
            "up_count": up_cnt,
            "down_count": down_cnt,
            "limit_up_count": zt_cnt,
            "limit_down_count": dt_cnt,
            "raw": breadth,
        },
        "limit_pool_summary": {
            "total": len(limit_pool),
            "max_boards": max_boards,
            "board_distribution": board_counts,
            "top_height_stocks": board_leaders[:10],
        },
        "top_sectors_snapshot": sectors[:8],
        "prediction_events": {
            "sector_ebb": ebb_pred,
            "market_sentiment": sent_pred,
        },
        "objective_risk_signals": caution_flags,
        "disclaimer": DISCLAIMER,
    }


def _lookup_sector_constituents_pg(sector_names: list[str], limit_per_sector: int = 5) -> dict[str, list[dict[str, str]]]:
    """从 PG stock_industry + stock 查板块代表股，失败返回空。"""
    if not sector_names:
        return {}
    conn = _get_pg_conn()
    if conn is None:
        return {}
    out: dict[str, list[dict[str, str]]] = {}
    try:
        with conn.cursor() as cur:
            for sname in sector_names:
                cur.execute(
                    """
                    SELECT DISTINCT s.code, s.name, COALESCE(si.short_name, si.industry_name)
                    FROM stock_industry si
                    JOIN stock s ON s.code = si.code
                    WHERE (si.short_name ILIKE %s OR si.industry_name ILIKE %s)
                      AND LEFT(UPPER(TRIM(COALESCE(s.name, ''))), 2) <> 'ST'
                      AND LEFT(UPPER(TRIM(COALESCE(s.name, ''))), 3) <> '*ST'
                    ORDER BY s.code
                    LIMIT %s
                    """,
                    (f"%{sname}%", f"%{sname}%", limit_per_sector),
                )
                rows = cur.fetchall()
                if rows:
                    out[sname] = [{"code": r[0], "name": r[1], "sector": r[2]} for r in rows]
    except Exception as exc:  # noqa: BLE001
        log.debug("查询板块成分股失败: %s", exc)
    finally:
        conn.close()
    return out


def get_mainline_and_leaders(limit: int = 8) -> dict[str, Any]:
    """汇总当前主线板块排行、涨停池联动股及板块代表个股。"""
    mgr = get_manager()
    sectors = mgr.get_sector_ranking(limit=max(5, int(limit))) or []
    limit_pool = mgr.get_limit_pool() or []
    mainline_pred = _query_prediction_latest("sector_mainline")

    # 用涨停池归类热点板块重合度，帮助区分主线强度与单日脉冲
    sector_zt_map: dict[str, list[dict[str, Any]]] = {}
    for row in limit_pool:
        hy = str(row.get("industry") or row.get("hy") or row.get("sector") or "").strip()
        if not hy:
            continue
        sector_zt_map.setdefault(hy, []).append(
            {
                "code": row.get("code") or row.get("dm"),
                "name": row.get("name") or row.get("mc"),
                "boards": row.get("lb") or row.get("continuous_boards") or 1,
                "pct": _safe_float(row.get("pct") or row.get("zf")),
            }
        )

    sector_names = [
        str(s.get("name") or s.get("board_name") or s.get("sector") or "").strip()
        for s in sectors[:5]
    ]
    sector_names = [n for n in sector_names if n]
    pg_constituents = _lookup_sector_constituents_pg(sector_names, limit_per_sector=5)

    # 读取 DuckDB 最新扇区快照作为离线兜底
    duck_sectors: list[dict[str, Any]] = []
    db_path = _duckdb_path()
    if os.path.exists(db_path) and not sectors:
        try:
            with KLineStore(db_path, read_only=True) as store:
                rows = store.execute(
                    """
                    SELECT sector_name, pct_chg, net_inflow
                    FROM sector_daily
                    WHERE trade_date = (SELECT MAX(trade_date) FROM sector_daily)
                    ORDER BY pct_chg DESC
                    LIMIT ?
                    """,
                    [int(limit)],
                )
                duck_sectors = [
                    {
                        "name": r[0],
                        "pct": _safe_float(r[1]),
                        "net_inflow": _safe_float(r[2]),
                    }
                    for r in rows
                ]
        except Exception:  # noqa: BLE001
            duck_sectors = []

    top_zt_clusters = sorted(
        (
            {"sector": k, "limit_up_count": len(v), "stocks": v[:5]}
            for k, v in sector_zt_map.items()
        ),
        key=lambda x: -x["limit_up_count"],
    )[:5]

    return {
        "ok": True,
        "source": "data.manager + stock_industry + duckdb",
        "realtime_top_sectors": sectors or duck_sectors,
        "limit_up_sector_clusters": top_zt_clusters,
        "sector_representative_stocks": pg_constituents,
        "prediction_mainline": mainline_pred,
        "disclaimer": DISCLAIMER,
    }


def _summarize_index_chan(code: str, name: str, periods: tuple[str, ...] = ("1d", "30m")) -> dict[str, Any]:
    """概括单只指数在日线 / 30m 的最近价格位置、中枢边界与末笔方向。"""
    db_path = _duckdb_path()
    out: dict[str, Any] = {"code": code, "name": name, "levels": {}}
    for period in periods:
        klus: list[Any] = []
        if period in ("5m", "15m", "30m"):
            klus, _, _ = watch_analyzer.load_intraday_klus(code, period, target_type="index", history_limit=180)
        elif os.path.exists(db_path):
            try:
                with KLineStore(db_path, read_only=True) as store:
                    df = store.query(code, KL_TYPE.K_DAY.name, AUTYPE.NONE.name)
                    if df.empty:
                        df = store.query(code, KL_TYPE.K_DAY.name, AUTYPE.QFQ.name)
                    if not df.empty:
                        klus = [watch_analyzer._row_to_klu(r) for r in df.tail(180).to_dict(orient="records")]
            except Exception as exc:  # noqa: BLE001
                log.debug("读取指数日线失败 code=%s: %s", code, exc)
        if len(klus) < 10:
            continue
        try:
            kl_type = KL_TYPE.K_DAY if period == "1d" else watch_analyzer.PERIOD_MAP[period]
            from ChanAnalyse.Chan import CChan
            from ChanAnalyse.ChanConfig import CChanConfig
            from ChanAnalyse.Common.CEnum import DATA_SRC
            from ...chan_config_store import build_conf

            chan = CChan(
                code=code,
                data_src=DATA_SRC.BAO_STOCK,
                lv_list=[kl_type],
                config=CChanConfig(build_conf({"trigger_step": True, "kl_data_check": False})),
                autype=AUTYPE.NONE,
            )
            chan.conf.trigger_step = False
            chan.trigger_load({kl_type: klus})
            kl_list = chan.kl_datas[kl_type]
            last_close = float(klus[-1].close)
            last_time = str(klus[-1].time)
            zs_list = list(getattr(kl_list, "zs_list", None) or [])
            bi_list = list(getattr(kl_list, "bi_list", None) or [])
            zs_info = None
            position_vs_zs = "无最近中枢"
            if zs_list:
                zs = zs_list[-1]
                zs_info = {"low": round(float(zs.low), 2), "high": round(float(zs.high), 2)}
                if last_close > float(zs.high):
                    position_vs_zs = "在中枢上方"
                elif last_close < float(zs.low):
                    position_vs_zs = "在中枢下方"
                else:
                    position_vs_zs = "在中枢区间内震荡"
            last_bi_dir = None
            if bi_list:
                last_bi_dir = "DOWN" if bi_list[-1].is_down() else "UP"
            div = watch_analyzer._bi_divergence_flag(bi_list, chan, zs_list=zs_list, klus=klus) if len(bi_list) >= 3 else None
            out["levels"][period] = {
                "last_time": last_time,
                "last_close": round(last_close, 2),
                "last_zs": zs_info,
                "position_vs_zs": position_vs_zs,
                "last_bi_dir": last_bi_dir,
                "bi_divergence": div,
            }
        except Exception as exc:  # noqa: BLE001
            log.debug("汇总指数缠论结构失败 code=%s period=%s: %s", code, period, exc)
    return out


def get_market_regime() -> dict[str, Any]:
    """汇总大盘核心指数结构、全市场广度与板块分化状态，供行情阶段判断 SKILL 使用。"""
    mgr = get_manager()
    quotes = mgr.get_index_quotes() or []
    breadth = mgr.get_breadth() or {}
    sectors = mgr.get_sector_ranking(limit=10) or []
    indices = [_summarize_index_chan(code, name) for code, name in _INDEX_META]

    return {
        "ok": True,
        "source": "chan_in_memory + data.manager",
        "index_quotes": quotes[:6],
        "index_chan_structures": indices,
        "market_breadth": breadth,
        "top_sectors": sectors[:8],
        "disclaimer": DISCLAIMER,
    }
