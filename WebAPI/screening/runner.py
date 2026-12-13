# ruff: noqa: BLE001
"""选股运行器：取股票池/日线、预取信号、策略评分、硬过滤与落库。

- 股票池 = ``stock_store.list_pool_codes(enabled, 非 ST, 非指数)`` ∩ DuckDB
  已有 ``K_DAY/QFQ`` 日线的代码，默认按最近一日成交额（缺失回退市值）排序后
  截断 ``SCREENING_MAX_UNIVERSE``；``SCREENING_UNIVERSE_ORDER=code`` 可回退。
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


def _universe_order() -> str:
    """股票池排序口径：``liquidity``（默认）或 ``code``（旧行为，可回退）。"""
    raw = str(os.environ.get("SCREENING_UNIVERSE_ORDER") or "").strip().lower()
    if not raw or raw == "liquidity":
        return "liquidity"
    if raw == "code":
        return "code"
    log.warning(
        "SCREENING_UNIVERSE_ORDER=%s 非法（仅支持 liquidity/code），按 liquidity 处理",
        raw,
    )
    return "liquidity"


def _liquidity_key(
    code: str, bars: dict[str, list[dict]], total_mv: dict[str, float | None]
) -> tuple:
    """成交额降序 → 市值降序 → 代码升序；缺失值一律排最后。"""
    code_bars = bars.get(code) or []
    turnover = _opt_float(code_bars[-1].get("turnover")) if code_bars else None
    mv = _opt_float(total_mv.get(code))
    return (
        0 if turnover is not None else 1,
        -(turnover or 0.0),
        0 if mv is not None else 1,
        -(mv or 0.0),
        code,
    )


def _load_total_mv(codes: list[str]) -> dict[str, float | None]:
    """批量取总市值（亿元）；PG 不可用返回空映射（失败开放）。"""
    meta = _load_stock_meta(codes)
    return {code: (item or {}).get("total_mv") for code, item in meta.items()}


def _universe(
    limit: int, days: int = BARS_DAYS
) -> tuple[list[str], dict[str, list[dict]], int]:
    """返回 ``(codes, bars, skipped)``；skipped 为无日线被跳过的代码数。

    ``SCREENING_UNIVERSE_ORDER=liquidity``（默认）按最近一日成交额降序截断，
    同值按总市值降序、代码升序；``code`` 恢复旧的「按代码顺序截断」。
    默认口径会改变同一策略的入选集合，因此必须保留 env 开关可回退。
    """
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

    if _universe_order() == "code":
        codes = present[:limit]
    else:
        total_mv = _load_total_mv(present)
        codes = sorted(
            present, key=lambda code: _liquidity_key(code, bars, total_mv)
        )[:limit]

    if len(present) > limit:
        log.info(
            "选股股票池截断：%d → %d（SCREENING_MAX_UNIVERSE, order=%s）",
            len(present),
            limit,
            _universe_order(),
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
    spec: Any, params: dict, as_of: str, codes: list[str]
) -> dict[str, list[dict]]:
    """按 ``StrategySpec.requires`` 声明式预取信号。

    ``spec`` 兼容旧的 ``strategy_key`` 字符串调用（从 ``STRATEGIES`` 查表）。
    只预取声明的项，未声明的键不出现（与改造前 5 个策略的输出逐字一致）。
    """
    if isinstance(spec, str):
        spec = STRATEGIES.get(spec)
    requires = set(getattr(spec, "requires", ()) or ())
    code_set = set(codes)
    signals: dict[str, list[dict]] = {}
    if "signals:bsp" in requires:
        # multi_axis 的 min_score 是「总分门槛」，不是 BSP 评级；不能下推成
        # grade_score 过滤（否则结构轴还没算就把低评级买点静默删掉）。
        bsp_params = params
        if getattr(spec, "key", "") == "multi_axis":
            bsp_params = {"days": params.get("bsp_days", 5)}
        signals["bsp"] = _load_bsp_signals(bsp_params, as_of, code_set)
    if "signals:pattern" in requires:
        signals["pattern"] = _load_pattern_signals(code_set)
    if "signals:strategy" in requires:
        signals["strategy"] = _load_strategy_signals(params, code_set)
    return signals


# ------------------------------------------------------------------ 上下文预取


def _opt_int(value) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _prefetch_money_flow(codes: list[str], as_of: str) -> dict[str, dict] | None:
    """个股资金轴（``money_flow_daily`` 当日截面）；无数据返回 None。"""
    from ..signals import kl_reader

    rows = kl_reader.money_flow_snapshot(codes, as_of)
    if not rows:
        return None
    out: dict[str, dict] = {}
    for code, row in rows.items():
        rate = _opt_float(row.get("main_net_inflow_rate"))
        out[str(code)] = {
            "main_net": _opt_float(row.get("main_net_inflow")),
            # 表内是百分数（11.55 = 11.55%），契约要符号小数。
            "main_net_ratio": None if rate is None else rate / 100.0,
            "consecutive_days": _opt_int(row.get("main_streak_days")),
            "retail_net": _opt_float(row.get("retail_net_inflow")),
        }
    return out or None


def _prefetch_sentiment(as_of: str) -> dict | None:
    """市场情绪轴：读 Phase 3.3 落下的 ``prediction_event`` 台账。

    台账未产出（Phase 3.3 未上线/当日无行）时返回 None —— 不是 0 分，
    下游按「缺轴」显式说明。
    """
    from ..predictions import prediction_store

    result = prediction_store.list_events(
        kind="market_sentiment", date_from=as_of, date_to=as_of, page_size=1
    )
    items = result.get("items") or []
    if not items:
        return None
    event = items[0]
    axes = event.get("axes_json") if isinstance(event.get("axes_json"), dict) else {}
    evidence = (
        event.get("evidence_json")
        if isinstance(event.get("evidence_json"), dict)
        else {}
    )
    broken = axes.get("broken_ratio")
    if broken is None:
        broken = axes.get("broken_rate")
    if broken is None:
        broken = evidence.get("broken_rate")
    return {
        "cycle": event.get("verdict") or axes.get("cycle"),
        "broken_ratio": _opt_float(broken),
    }


def _prefetch_sectors(codes: list[str], as_of: str) -> dict[str, dict] | None:
    """个股所属板块轴：sector_map 归属 + ``sector_daily`` 强度 + 主线台账。

    - 归属优先读 Phase 2 ``stock_industry`` 的 sector_map 行（``sector_type``
      非空，含 ``sector_code``）；没有时回退 akshare 旧行业名匹配；
    - ``rank_pct`` 由 ``sector_daily`` 当日净流入（缺失回退涨幅）降序排名得到，
      口径是「当日全部板块内」而不是全市场；
    - ``is_mainline`` 读 Phase 4.1 的 ``sector_mainline`` 台账；未产出时 None；
    - ``trend_aligned`` 需要 Phase 7 板块缠论与个股方向对齐，当前保持 None
      （Phase 4/7 接线点，不猜）。
    """
    from ..signals import kl_reader

    memberships = stock_store.list_sector_memberships(codes, limit=3)
    industries: dict[str, list[str]] = {}
    if not memberships:
        from ..bsp_store import get_industries_for_codes

        industries = get_industries_for_codes(codes, limit=3)
        if not industries:
            return None
    rows = kl_reader.sector_daily(as_of)
    if not rows:
        return None

    by_code: dict[str, dict] = {}
    by_name: dict[str, dict] = {}
    for row in rows:
        sector_code = str(row.get("sector_code") or "")
        if sector_code:
            by_code.setdefault(sector_code, row)
        name = str(row.get("sector_name") or "")
        if name:
            by_name.setdefault(name, row)

    ranked = [
        row
        for row in rows
        if _opt_float(row.get("net_inflow")) is not None
        or _opt_float(row.get("change_pct")) is not None
    ]

    def strength(row: dict) -> float:
        net = _opt_float(row.get("net_inflow"))
        return net if net is not None else (_opt_float(row.get("change_pct")) or 0.0)

    ranked.sort(key=strength, reverse=True)
    rank_of: dict[str, float] = {}
    denominator = len(ranked) - 1
    for index, row in enumerate(ranked):
        sector_code = str(row.get("sector_code") or "")
        if sector_code:
            rank_of[sector_code] = (index / denominator) if denominator > 0 else 0.0

    mainline: dict[str, bool] = {}
    try:
        from ..predictions import prediction_store

        events = prediction_store.list_events(
            kind="sector_mainline", date_from=as_of, date_to=as_of, page_size=500
        ).get("items") or []
        for event in events:
            key = str(event.get("target_key") or "")
            if key:
                mainline[key] = str(event.get("verdict") or "") == "主线"
    except Exception as e:  # noqa: BLE001 - 主线台账不可用只影响板块轴
        log.warning("读取主线台账失败（板块轴按缺失处理）: %s", e)

    out: dict[str, dict] = {}
    for code in codes:
        code_val = str(code)
        row: dict | None = None
        for candidate in memberships.get(code_val) or []:
            row = by_code.get(str(candidate.get("sector_code") or ""))
            if row is not None:
                break
        if row is None:
            for name in industries.get(code_val) or []:
                row = by_name.get(str(name))
                if row is not None:
                    break
        if row is None:
            continue
        sector_code = str(row.get("sector_code") or "")
        sector_name = str(row.get("sector_name") or "")
        is_mainline = mainline.get(sector_code)
        if is_mainline is None and sector_name:
            is_mainline = mainline.get(sector_name)
        out[code_val] = {
            "is_mainline": is_mainline,
            "trend_aligned": None,
            "rank_pct": rank_of.get(sector_code),
        }
    return out or None


def _prefetch_factors(codes: list[str], as_of: str) -> dict[str, dict] | None:
    """因子轴：委托 Task 5.3 的 ``factor_ctx``；模块未就绪时保持 None。"""
    try:
        from . import factor_ctx
    except ImportError:
        log.info("factor_ctx 未就绪（Task 5.3），因子轴保持 None")
        return None
    data = factor_ctx.build_factor_context(codes, as_of)
    if not data:
        return None
    if isinstance(data, dict) and isinstance(data.get("codes"), dict):
        return data["codes"]
    return data


def _prefetch_context(spec: Any, codes: list[str], as_of: str) -> dict[str, Any]:
    """按 ``spec.requires`` 预取四个上下文字段；失败开放为 None。"""
    requires = set(getattr(spec, "requires", ()) or ())
    context: dict[str, Any] = {
        "money_flow": None,
        "sectors": None,
        "sentiment": None,
        "factors": None,
    }
    for name in ("money_flow", "sectors", "sentiment", "factors"):
        if name not in requires:
            continue
        # 运行时查模块属性，便于测试 monkeypatch 单个预取器。
        fetcher = globals().get(f"_prefetch_{name}")
        if fetcher is None:
            continue
        try:
            if name == "sentiment":
                context[name] = fetcher(as_of)
            else:
                context[name] = fetcher(codes, as_of)
        except Exception as e:  # noqa: BLE001 - 预取失败不得中断整次选股
            log.warning("预取 %s 失败（按 None 处理）: %s", name, e)
            context[name] = None
    return context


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
    """批量取行业名（按 rank 取前 3），一次查询；PG 不可用返回空字典。

    只取 akshare 旧行（``sector_type IS NULL``）：Phase 2 起 ``sector_map``
    会写入 sw1/sw2/gn/csrc/region 多类型归属且 ``rank`` 同为 0，不过滤会让
    这些行排到 akshare 行之前，选股结果的前 3 个行业名被整批顶掉。
    """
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
                   AND sector_type IS NULL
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
        signals = _load_signals(spec, params, as_of, codes)
        context = _prefetch_context(spec, codes, as_of)

        ctx = StrategyContext(
            codes=codes, bars=bars, signals=signals, **context
        )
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

        # 多轴策略的候选同时进预测台账（Phase 5 Task 5.4），供 T+N 评估；
        # 台账写入失败不影响选股结果（失败开放）。
        if strategy_key == "multi_axis" and top:
            try:
                from ..predictions import stock_pick as stock_pick_ledger

                # 候选还没 enrich；补上最新收盘价供台账 evidence 使用。
                for item in top:
                    code = str(item.get("code") or "")
                    code_bars = bars.get(code) or []
                    if code_bars and item.get("price") is None:
                        item["price"] = code_bars[-1].get("close")
                persisted = stock_pick_ledger.persist_stock_picks(top, as_of)
                log.info("选股候选落预测台账: %d 条", persisted)
            except Exception as e:  # noqa: BLE001 - 台账失败不拖垮选股
                log.warning("选股候选落预测台账失败（不影响选股结果）: %s", e)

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
