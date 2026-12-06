# ruff: noqa: BLE001
"""选股运行器：取股票池/日线、预取信号、策略评分、硬过滤与落库。

- 股票池 = ``stock_store.list_pool_codes(enabled, 非 ST, 非指数)`` ∩ DuckDB
  已有 ``K_DAY/QFQ`` 日线的代码，按代码顺序截断 ``SCREENING_MAX_UNIVERSE``。
- 策略只读（``strategies.STRATEGIES``）；本模块只写 ``screening_run`` /
  ``screening_item``，不触碰任何引擎产出表。
- 无日线的代码计入 ``skipped`` 并记日志，不中断整批。
- 策略信号：``bsp`` 走 ``signal_store.list_events``，``pattern`` 走
  ``pattern_store.query_patterns``；``strategy`` 取 ``strategy_signal`` 每个
  ``(task_id, code)`` 的最新一行（Task 3 明确该查询归属运行器）。
- 异常：记录 ``failed`` 终态后原样上抛（任务管理器据此落 failed）。
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from datetime import date, timedelta
from typing import Any

from .. import pattern_store, stock_store
from ..signals import signal_store
from . import factors, screener_store
from .strategies import STRATEGIES, StrategyContext, apply_hard_filters

log = logging.getLogger("screening.runner")

# 日线回看根数：默认 60；ma_trend/volume_breakout 按策略参数按需加深
# （slow/lookback 的 schema 上限分别为 250/120），但不超过上限。
BARS_DAYS = 60
MAX_BARS_DAYS = 260
# 信号分页：每页 500、最多 20 页（1 万条），避免异常数据拖垮一次运行。
SIGNAL_PAGE_SIZE = 500
MAX_SIGNAL_PAGES = 20
# 单次 strategy_signal 查询上限（按代码收窄后仍做兜底）。
STRATEGY_SIGNAL_LIMIT = 5000


def _env_int(name: str, default: int, minimum: int = 1) -> int:
    raw = os.environ.get(name)
    try:
        value = int(raw) if raw not in (None, "") else int(default)
    except (TypeError, ValueError):
        return max(minimum, int(default))
    return max(minimum, value)


def _max_universe() -> int:
    return _env_int("SCREENING_MAX_UNIVERSE", 500)


def _top_n() -> int:
    return _env_int("SCREENING_TOP_N", 50)


def _bars_days(strategy_key: str, params: dict) -> int:
    """按策略参数决定回看根数（schema 上限内），避免长周期策略空转。"""
    if strategy_key == "ma_trend":
        # 三条均线都要算得出来：max(fast, mid, slow) + 慢线 5 日对比余量。
        need = max(
            _as_int(params.get("slow"), 20),
            _as_int(params.get("mid"), 10),
            _as_int(params.get("fast"), 5),
        ) + 10
    elif strategy_key == "volume_breakout":
        need = _as_int(params.get("lookback"), 20) + 10
    else:
        need = BARS_DAYS
    return max(BARS_DAYS, min(MAX_BARS_DAYS, need))


def _opt_float(value) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _opt_bound(value) -> float | None:
    """硬过滤门槛：``None``/非数字/``<=0`` 都视为未设置（0 不是有效门槛）。"""
    number = _opt_float(value)
    return number if number is not None and number > 0 else None


def _as_int(value, default: int) -> int:
    if isinstance(value, bool):
        return default
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _paged(fetch: Callable[..., dict], **kwargs) -> list[dict]:
    """把 ``{items,total,page,page_size}`` 分页接口拼成完整列表（有上限）。"""
    items: list[dict] = []
    page = 1
    while page <= MAX_SIGNAL_PAGES:
        result = fetch(page=page, page_size=SIGNAL_PAGE_SIZE, **kwargs) or {}
        batch = result.get("items") or []
        items.extend(batch)
        total = result.get("total")
        if not batch or len(batch) < SIGNAL_PAGE_SIZE:
            break
        if isinstance(total, int) and len(items) >= total:
            break
        page += 1
    return items


# ------------------------------------------------------------------ 取数


def _universe(
    limit: int, days: int = BARS_DAYS
) -> tuple[list[str], dict[str, list[dict]], int]:
    """返回 ``(codes, bars, skipped)``；skipped 为无日线被跳过的代码数。"""
    pool = stock_store.list_pool_codes(
        enabled=True, exclude_st=True, exclude_index=True
    )
    if not pool:
        return [], {}, 0

    bars = factors.load_bars(pool, days=days) or {}
    present = [code for code in pool if code in bars]
    skipped = len(pool) - len(present)
    if skipped:
        log.info("选股跳过 %d 只无日线代码（股票池 %d）", skipped, len(pool))

    codes = present[:limit]
    if len(present) > limit:
        log.info(
            "选股股票池截断：%d → %d（SCREENING_MAX_UNIVERSE）",
            len(present),
            limit,
        )
    return codes, {code: bars[code] for code in codes}, skipped


def _st_codes(codes: list[str]) -> set[str] | None:
    """ST 硬过滤（``stock_store.exclude_st_codes`` 的差集）。

    股票池已按 ``exclude_st=True`` 取数，这里再做一次显式过滤，保持
    「硬过滤在运行器」的契约；PG 暂不可用时返回 None（不额外剔除），
    不因名单读取失败中断整批。
    """
    if not codes:
        return None
    try:
        kept = set(stock_store.exclude_st_codes(codes))
    except Exception as e:
        log.warning("读取 ST 名单失败（沿用股票池过滤）: %s", e)
        return None
    excluded = set(codes) - kept
    return excluded or None


def _load_bsp_signals(params: dict, as_of: str, code_set: set[str]) -> list[dict]:
    # 新鲜度夹取 1..60：避免超大 days 让 timedelta 溢出（schema 上限同为 60）。
    days = max(1, min(60, _as_int(params.get("days"), 5)))
    try:
        anchor = date.fromisoformat(str(as_of)[:10])
    except (TypeError, ValueError):
        anchor = date.today()
    date_from = (anchor - timedelta(days=days)).isoformat()
    kwargs: dict[str, Any] = {
        "kind": "bsp",
        "status": "active",
        "date_from": date_from,
    }
    min_score = _opt_float(params.get("min_score"))
    # 与策略过滤等价的下推（仅 >0 时）：NULL 评级在策略里按 0 处理，
    # SQL 的 grade_score >= x 会排除 NULL，故 0 不下推。
    if min_score is not None and min_score > 0:
        kwargs["min_score"] = min_score
    rows = _paged(signal_store.list_events, **kwargs)
    return [row for row in rows if str(row.get("code") or "") in code_set]


def _load_pattern_signals(code_set: set[str]) -> list[dict]:
    rows = _paged(pattern_store.query_patterns, predict="pending", invalid=False)
    return [row for row in rows if str(row.get("code") or "") in code_set]


def _load_strategy_signals(
    params: dict, code_set: set[str]
) -> list[dict]:
    """``strategy_signal`` 每个 ``(task_id, code)`` 的最新一行。

    Task 3 已明确该查询归属运行器（策略只读、不碰 store），这里直接走
    ``screener_store`` 的 PG 连接工厂，避免为一次只读查询改动共享 store。
    """
    if not code_set:
        return []
    conn = screener_store._get_pg_conn()
    if conn is None:
        return []

    states = params.get("states")
    state_list = (
        [str(value) for value in states]
        if isinstance(states, list) and states
        else []
    )
    sql = """
        SELECT DISTINCT ON (task_id, code)
               id, code, signal_date, state, is_buy, payload
          FROM strategy_signal
         WHERE code = ANY(%s)
    """
    params_sql: list[Any] = [sorted(code_set)]
    if state_list:
        sql += " AND state = ANY(%s)"
        params_sql.append(state_list)
    sql += (
        " ORDER BY task_id, code, signal_date DESC, id DESC"
        " LIMIT %s"
    )
    params_sql.append(STRATEGY_SIGNAL_LIMIT)

    try:
        with conn.cursor() as cur:
            cur.execute(sql, params_sql)
            raw_rows = cur.fetchall()
    except Exception as e:
        log.warning("读取策略信号失败（按空处理）: %s", e)
        return []
    finally:
        conn.close()

    rows: list[dict] = []
    for row in raw_rows:
        payload = row[5]
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except (TypeError, ValueError):
                payload = {}
        rows.append(
            {
                "id": row[0],
                "code": row[1],
                "signal_date": str(row[2])[:10] if row[2] is not None else "",
                "state": row[3],
                "is_buy": bool(row[4]),
                "payload": payload if isinstance(payload, dict) else {},
            }
        )
    return rows


def _load_signals(
    strategy_key: str, params: dict, as_of: str, codes: list[str]
) -> dict[str, list[dict]]:
    code_set = set(codes)
    if strategy_key == "bsp_fresh":
        return {"bsp": _load_bsp_signals(params, as_of, code_set)}
    if strategy_key == "pattern_pending":
        return {"pattern": _load_pattern_signals(code_set)}
    if strategy_key == "strategy_active":
        return {"strategy": _load_strategy_signals(params, code_set)}
    return {}


# ------------------------------------------------------------------ 元数据


def _load_stock_meta(codes: list[str]) -> dict[str, dict]:
    """批量取名称/快照价/总市值（亿元），一次查询；PG 不可用返回空字典。"""
    unique = sorted({str(code) for code in codes if code})
    if not unique:
        return {}
    conn = screener_store._get_pg_conn()
    if conn is None:
        return {}
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT code, name, price, total_mv FROM stock WHERE code = ANY(%s)",
                (unique,),
            )
            rows = cur.fetchall()
    except Exception as e:
        log.warning("读取股票元数据失败（按空处理）: %s", e)
        return {}
    finally:
        conn.close()
    return {
        row[0]: {"name": row[1] or "", "price": row[2], "total_mv": row[3]}
        for row in rows
    }


def _load_industries(codes: list[str]) -> dict[str, list[str]]:
    """批量取行业名（按 rank 取前 3），一次查询；PG 不可用返回空字典。"""
    unique = sorted({str(code) for code in codes if code})
    if not unique:
        return {}
    conn = screener_store._get_pg_conn()
    if conn is None:
        return {}
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT code, industry_name
                  FROM stock_industry
                 WHERE code = ANY(%s)
                 ORDER BY code, rank
                """,
                (unique,),
            )
            rows = cur.fetchall()
    except Exception as e:
        log.warning("读取股票行业失败（按空处理）: %s", e)
        return {}
    finally:
        conn.close()

    grouped: dict[str, list[str]] = {}
    for code, name in rows:
        bucket = grouped.setdefault(code, [])
        if name and len(bucket) < 3:
            bucket.append(name)
    return grouped


def _change_pct(bars: list[dict]) -> float | None:
    if len(bars) < 2:
        return None
    prev = _opt_float(bars[-2].get("close"))
    last = _opt_float(bars[-1].get("close"))
    if prev is None or last is None or prev <= 0:
        return None
    return round((last / prev - 1) * 100, 2)


def _enrich(
    candidates: list[dict],
    bars: dict[str, list[dict]],
    meta: dict[str, dict],
    industries: dict[str, list[str]],
) -> list[dict]:
    items: list[dict] = []
    for candidate in candidates:
        code = str(candidate.get("code") or "")
        code_bars = bars.get(code) or []
        last = _opt_float(code_bars[-1].get("close")) if code_bars else None
        stock_meta = meta.get(code) or {}
        items.append(
            {
                "code": code,
                "name": str(stock_meta.get("name") or ""),
                "industries": list(industries.get(code) or []),
                "price": last,
                "change_pct": _change_pct(code_bars),
                "score": candidate.get("score"),
                "reasons": list(candidate.get("reasons") or []),
                "signal_event_id": candidate.get("signal_event_id"),
            }
        )
    return items


# ------------------------------------------------------------------ 入口


def run_run(run_id: int) -> dict:
    """执行一次选股运行；失败时落 ``failed`` 后上抛。

    返回 ``{run_id, status, item_count, skipped, universe}``（供日志/任务
    管理器参考，写入以 ``screening_run`` 行为准）。
    """
    screener_store.set_running(run_id)
    run = screener_store.get_run(run_id)
    if not run:
        raise ValueError(f"选股运行不存在: {run_id}")

    try:
        strategy_key = str(run.get("strategy_key") or "")
        spec = STRATEGIES.get(strategy_key)
        if spec is None:
            raise ValueError(f"未知选股策略: {strategy_key}")

        params = run.get("params")
        if not isinstance(params, dict):
            params = {}
        as_of = str(run.get("as_of") or "") or date.today().isoformat()

        codes, bars, skipped = _universe(
            _max_universe(), _bars_days(strategy_key, params)
        )
        signals = _load_signals(strategy_key, params, as_of, codes)

        ctx = StrategyContext(codes=codes, bars=bars, signals=signals)
        candidates = spec.evaluate(ctx, params) or []

        filters = {
            "min_price": _opt_bound(params.get("min_price")),
            "max_price": _opt_bound(params.get("max_price")),
            "min_mv": _opt_bound(params.get("min_mv")),
            "min_amount": _opt_bound(params.get("min_amount")),
        }
        meta: dict[str, dict] = {}
        filter_stocks: dict[str, dict] = {}
        if filters["min_mv"] is not None:
            meta = _load_stock_meta(
                [str(item.get("code") or "") for item in candidates]
            )
            # 只给过滤层总市值：价格按最新收盘（bars）比较，避免混用快照价。
            filter_stocks = {
                code: {"total_mv": stock_meta.get("total_mv")}
                for code, stock_meta in meta.items()
            }
        filtered = apply_hard_filters(
            candidates,
            bars=bars,
            stocks=filter_stocks,
            st_codes=_st_codes(codes),
            **filters,
        )

        filtered.sort(
            key=lambda item: (-(item.get("score") or 0.0), item.get("code") or "")
        )
        top = filtered[: _top_n()]
        top_codes = [str(item.get("code") or "") for item in top]

        if filters["min_mv"] is None:
            meta = _load_stock_meta(top_codes)
        industries = _load_industries(top_codes)
        items = _enrich(top, bars, meta, industries)

        written = screener_store.replace_items(run_id, items)
        if written != len(items):
            raise RuntimeError(
                f"选股结果写入失败: 期望 {len(items)} 条，实际 {written} 条"
            )
        screener_store.finish_run(run_id, "succeeded", len(items))
    except Exception as e:
        log.exception("选股运行失败: run_id=%s", run_id)
        screener_store.finish_run(run_id, "failed", 0, str(e))
        raise

    return {
        "run_id": run_id,
        "status": "succeeded",
        "item_count": len(items),
        "skipped": skipped,
        "universe": len(codes),
    }


__all__ = ["run_run"]
