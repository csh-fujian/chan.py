# ruff: noqa: BLE001
"""DuckDB 只读读取的统一入口（信号评估 / 选股 / 推送水位 / 新表快照）。

只读打开 ``kline``、Phase 2 的四张日频表与 Phase 6 的 ``institution_seat_daily``；
DuckDB 文件缺失、被独占或表结构异常时统一返回空（``[]`` / ``{}`` / ``None``），
**不抛出**——信号同步、收益评估与推送不能因行情库暂不可用而中断。

连接统一复用 ``KLineStore`` / ``DuckStore``（只读短连接 + 锁冲突自旋重试）：
灌数进程持有 DuckDB 文件锁的窗口内，裸 ``duckdb.connect`` 会直接抛错；
``KLineStore`` 会按 ``LOCK_RETRY_ATTEMPTS × LOCK_RETRY_INTERVAL`` 等到释放。

**本模块是 WebAPI 内唯一允许读 DuckDB 的地方**：应用代码里不得再出现裸
``duckdb.connect``（``tests/WebAPI/test_duckdb_no_bare_connect.py`` 用 grep 钉住）。
"""

from __future__ import annotations

import logging
from datetime import date, datetime

log = logging.getLogger("signals.kl_reader")

#: ``days`` 是交易日；转成日历日回看窗口时留一倍冗余（含周末/节假日）。
_CALENDAR_BUFFER = 2


# ---------------------------------------------------------------- 连接
def _connect():
    """打开只读连接（doctor 探测「库文件可打开」用）；文件缺失抛 FileNotFoundError。

    复用 ``KLineStore._connect`` 的锁冲突自旋，不自行实现重试。
    调用方负责 ``close()``。
    """
    from ..config import DUCKDB_PATH

    from ChanAnalyse.DataAPI.KLineStore import KLineStore, path_available

    if not DUCKDB_PATH or not path_available(DUCKDB_PATH):
        raise FileNotFoundError(DUCKDB_PATH)

    return KLineStore._connect(DUCKDB_PATH, read_only=True)


def _store():
    """只读 ``KLineStore``；DuckDB 路径为空或文件缺失时返回 None。

    文件缺失时不构造 store —— ``KLineStore(read_only=True)`` 对不存在的文件
    会回退为读写连接（自动建库），这不是只读读取路径想要的行为。
    """
    from ..config import DUCKDB_PATH

    from ChanAnalyse.DataAPI.KLineStore import KLineStore, path_available

    if not DUCKDB_PATH or not path_available(DUCKDB_PATH):
        return None

    return KLineStore(DUCKDB_PATH, read_only=True)


def _duck_store():
    """只读 ``DuckStore``（Phase 2 的日频表）；路径缺失时返回 None。"""
    from ..config import DUCKDB_PATH

    from ChanAnalyse.DataAPI.KLineStore import path_available

    if not DUCKDB_PATH or not path_available(DUCKDB_PATH):
        return None

    from ChanAnalyse.DataAPI.DuckStore import DuckStore

    return DuckStore(DUCKDB_PATH, read_only=True)


# ---------------------------------------------------------------- kline
def daily_bars(
    code: str, autype: str = "QFQ", start: str = "", end: str = ""
) -> list[dict]:
    """取某 code 的日线（升序），元素
    ``{date, open, high, low, close, volume}``。

    ``date`` 统一为 ``YYYY-MM-DD``（``kline.time_key`` 截断到日期）；
    ``start``/``end`` 为闭区间日期过滤（空表示不限）。任何异常返回 ``[]``。
    """
    if not code:
        return []
    store = _store()
    if store is None:
        return []
    try:
        sql = (
            "SELECT time_key, open, high, low, close, volume FROM kline "
            "WHERE code = ? AND kl_type = 'K_DAY' AND autype = ?"
        )
        params: list = [code, autype]
        if start:
            sql += " AND CAST(time_key AS VARCHAR) >= ?"
            params.append(start)
        if end:
            sql += " AND left(CAST(time_key AS VARCHAR), 10) <= ?"
            params.append(end)
        sql += " ORDER BY time_key"
        with store:
            rows = store.execute(sql, params)
    except Exception as e:
        log.warning("读取日线失败（按空处理）: %s %s", code, type(e).__name__)
        return []

    bars = []
    for time_key, open_, high, low, close, volume in rows:
        if close is None:
            continue
        bars.append(
            {
                "date": str(time_key)[:10],
                "open": _float(open_),
                "high": _float(high),
                "low": _float(low),
                "close": _float(close),
                "volume": _float(volume),
            }
        )
    return bars


def load_bars(codes: list[str], days: int = 60) -> dict[str, list[dict]]:
    """批量取日线（升序），返回 ``{code: [bar, ...]}``。

    ``time_key`` 兼容 VARCHAR（生产库）与 TIMESTAMP（部分测试库）：先
    ``TRY_CAST`` 再比较锚点。bar 键：``date/open/high/low/close/volume/
    turnover/turnover_rate``。请求但无数据的代码不出现在结果中；任何异常
    返回 ``{}``。

    窗口锚点是**全库** ``max(time_key)``（不是每只股票自己的最新日），
    这样停牌股也落在同一时间窗内；``days`` 是交易日，取日历日
    ``days × 2`` 后按代码截取最近 ``days`` 根。
    """
    requested = _clean_codes(codes)
    if not requested:
        return {}
    try:
        lookback_days = max(1, int(days or 60))
    except (TypeError, ValueError):
        lookback_days = 60

    placeholders = ", ".join("?" for _ in requested)
    sql = f"""
        SELECT code, time_key, open, high, low, close, volume, turnover,
               turnover_rate
          FROM kline
         WHERE code IN ({placeholders})
           AND kl_type = 'K_DAY'
           AND autype = 'QFQ'
           AND TRY_CAST(time_key AS TIMESTAMP) >= (
                 SELECT max(TRY_CAST(time_key AS TIMESTAMP))
                   FROM kline
                  WHERE kl_type = 'K_DAY' AND autype = 'QFQ'
               ) - INTERVAL '1 day' * ?
         ORDER BY code, TRY_CAST(time_key AS TIMESTAMP)
    """
    params = [*requested, lookback_days * _CALENDAR_BUFFER]

    try:
        store = _store()
        if store is None:
            return {}
        with store:
            rows = store.execute(sql, params)
    except Exception as e:
        log.warning("读取批量日线失败（按空处理）: %s: %s", type(e).__name__, e)
        return {}

    grouped: dict[str, list[dict]] = {}
    for row in rows:
        code, time_key, open_, high, low, close, volume, turnover, rate = row
        if close is None:
            continue
        grouped.setdefault(str(code), []).append(
            {
                "date": str(time_key)[:10],
                # 缺失/非法保留 None：不把缺失的高/成交量/成交额伪装成 0.0，
                # 避免突破与流动性判断被静默污染（与 factors 原口径一致）。
                "open": _num_or_none(open_),
                "high": _num_or_none(high),
                "low": _num_or_none(low),
                "close": _num_or_none(close),
                "volume": _num_or_none(volume),
                "turnover": _num_or_none(turnover),
                "turnover_rate": _num_or_none(rate),
            }
        )
    for code in grouped:
        grouped[code] = grouped[code][-lookback_days:]
    return grouped


def latest_close(codes: list[str]) -> dict[str, float]:
    """每只股票最新一根日线收盘价；无数据/不可用返回 ``{}``（缺的 code 不出现）。"""
    bars = load_bars(codes, days=5)
    out: dict[str, float] = {}
    for code, items in bars.items():
        if items:
            out[code] = items[-1]["close"]
    return out


def latest_daily_bar_date() -> str | None:
    """最新一根日线的日期（``YYYY-MM-DD``）；无数据/不可用返回 None。"""
    return watermark()


def watermark(code: str | None = None) -> str | None:
    """``K_DAY/QFQ`` 最新 ``time_key`` 的日期（``YYYY-MM-DD``）。

    ``code`` 为空取全库水位（灌数跳过判定用）；给了 code 取该股水位。
    """
    store = _store()
    if store is None:
        return None
    sql = "SELECT max(time_key) FROM kline WHERE kl_type = 'K_DAY' AND autype = 'QFQ'"
    params: list = []
    if code:
        sql += " AND code = ?"
        params.append(code)
    try:
        with store:
            rows = store.execute(sql, params)
    except Exception as e:
        log.warning("读取日线水位失败（按空处理）: %s", type(e).__name__)
        return None
    if not rows or rows[0][0] is None:
        return None
    return str(rows[0][0])[:10]


def list_daily_codes() -> list[str]:
    """库内已有 ``K_DAY/QFQ`` 的代码（去重升序）；不可用返回 ``[]``。

    排除板块行（``bk.*``）：板块 K 线同表存放，不能当作个股灌数标的。
    """
    store = _store()
    if store is None:
        return []
    try:
        from ChanAnalyse.DataAPI.sector_code import exclude_sectors_sql

        with store:
            rows = store.execute(
                "SELECT DISTINCT code FROM kline "
                "WHERE kl_type = 'K_DAY' AND autype = 'QFQ' "
                f"AND {exclude_sectors_sql()} ORDER BY code"
            )
    except Exception as e:
        log.warning("读取灌数标的失败（按空处理）: %s", type(e).__name__)
        return []
    return [str(row[0]) for row in rows if row and row[0]]


def last_bar_timestamp(code: str, kl_type: str = "K_DAY") -> int | None:
    """该股最新 K 线时间（毫秒 epoch）；无数据/不可用返回 None。

    ``autype`` 由 ``CEnum.autype_for`` 按级别决定（分钟级 NONE、日线及以上
    QFQ），与计算侧口径一致。
    """
    if not code:
        return None
    store = _store()
    if store is None:
        return None
    try:
        from ChanAnalyse.Common.CEnum import KL_TYPE, autype_for

        klt = KL_TYPE[kl_type]
        autype = autype_for(klt).name
        with store:
            rows = store.execute(
                "SELECT max(time_key) FROM kline "
                "WHERE code = ? AND kl_type = ? AND autype = ?",
                [code, kl_type, autype],
            )
        row = rows[0] if rows else None
    except Exception as e:
        log.warning("读取最新 K 线时间失败(%s): %s", code, e)
        return None
    if not row or row[0] is None:
        return None
    value = row[0]
    if hasattr(value, "timestamp"):
        return int(value.timestamp() * 1000)
    try:
        dt = datetime.strptime(str(value)[:19], "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    return int(dt.timestamp() * 1000)


def max_bar_date(kl_type: str = "K_DAY", autype: str | None = None) -> date | None:
    """全库某级别最新 ``time_key`` 的日期（推送水位用）；不可用返回 None。"""
    store = _store()
    if store is None:
        return None
    if autype is None:
        from ChanAnalyse.Common.CEnum import KL_TYPE, autype_for

        autype = autype_for(KL_TYPE[kl_type]).name
    try:
        with store:
            rows = store.execute(
                "SELECT max(time_key) FROM kline WHERE kl_type = ? AND autype = ?",
                [kl_type, autype],
            )
    except Exception as e:
        log.warning("读取 DuckDB 日线水位失败: %s", e)
        return None
    if not rows or rows[0][0] is None:
        return None
    value = rows[0][0]
    if hasattr(value, "date"):
        try:
            return value.date()
        except TypeError:
            pass
    try:
        return datetime.strptime(str(value)[:19], "%Y-%m-%d %H:%M:%S").date()
    except ValueError:
        return None


# ---------------------------------------------------------------- 日频新表
def market_daily(trade_date: str) -> dict | None:
    """某交易日的市场快照（``market_daily`` 一行）；无数据/不可用返回 None。"""
    rows = _query_table("market_daily", {"trade_date": str(trade_date)[:10]})
    return rows[0] if rows else None


def market_daily_series(start: str, end: str) -> list[dict]:
    """市场快照序列（含首尾），按 ``trade_date`` 升序。

    Phase 3.3 的滚动分位窗口要用序列版。
    """
    return _query_series("market_daily", "trade_date", start, end)


def sector_daily(trade_date: str, sector_type: str | None = None) -> list[dict]:
    """某日板块快照；``sector_type`` 可过滤（``concept`` / ``csrc_industry``）。"""
    where = {"trade_date": str(trade_date)[:10]}
    if sector_type:
        where["sector_type"] = sector_type
    return _query_table("sector_daily", where, order_by="sector_code")


def sector_daily_series(sector_code: str, start: str, end: str) -> list[dict]:
    """某板块的快照序列，按 ``trade_date`` 升序（Phase 3.4 连流入天数用）。"""
    return _query_series("sector_daily", "trade_date", start, end, {"sector_code": sector_code})


def sector_daily_range(
    start: str, end: str, sector_type: str | None = None
) -> list[dict]:
    """区间内**全部板块**的快照（升序，一次查询）。

    Phase 3.4 的连续流入天数与排行工具需要「多日截面」：逐日调用
    ``sector_daily`` 会一天新建一个只读连接（21 天 = 21 次），本函数把整段
    区间合成 1 次查询，调用方按 ``trade_date`` 自行分组。

    次级按 ``sector_code`` 排序（r2 复审）：同日多行次序稳定，调用方在
    ``net_inflow`` 并列时算出的排名才可复现。
    """
    where = {"sector_type": sector_type} if sector_type else None
    return _query_series(
        "sector_daily",
        "trade_date",
        start,
        end,
        where,
        order_by="trade_date, sector_code",
    )


def sector_daily_latest_date() -> str | None:
    """``sector_daily`` 最新一个交易日的日期（``YYYY-MM-DD``）；无数据返回 None。

    排行工具用它定位「最近一次落库」的板块截面：不设日历回看窗口，长假
    （>20 天停市）也不会误报「暂无数据」。
    """
    rows = _query_table("sector_daily", {}, order_by="trade_date DESC", limit=1)
    if not rows:
        return None
    value = str(rows[0].get("trade_date") or "")[:10]
    return value or None


def limit_pool_daily(trade_date: str, pool: str | None = None) -> list[dict]:
    """某交易日的涨停/炸板个股明细（Phase 4 Task 4.0 落库）。

    ``pool`` 可过滤 ``limit_up`` / ``broken``；无数据/库不可用返回 ``[]``。
    """
    where = {"trade_date": str(trade_date)[:10]}
    if pool:
        where["pool"] = pool
    return _query_table("limit_pool_daily", where, order_by="code")


def limit_pool_daily_series(start: str, end: str) -> list[dict]:
    """涨停/炸板明细区间序列（升序；Phase 4.3 的比较前后两日用）。"""
    return _query_series("limit_pool_daily", "trade_date", start, end)


def money_flow(code: str, days: int = 60) -> list[dict]:
    """个股资金流日序列（升序，最多 ``days`` 行）。"""
    try:
        limit = max(1, int(days))
    except (TypeError, ValueError):
        limit = 60
    rows = _query_table(
        "money_flow_daily", {"code": code}, order_by="trade_date DESC", limit=limit
    )
    return list(reversed(rows))


def money_flow_snapshot(
    codes: list[str], trade_date: str
) -> dict[str, dict]:
    """某日一批股票的资金流截面：``{code: row}``；失败/无数据返回 ``{}``。

    选股侧资金轴一次查询就够（``main_streak_days`` 已由采集脚本按序列算好），
    不逐票回看历史，避免 500 次 DuckDB 连接。
    """
    code_set = set(_clean_codes(codes))
    if not code_set:
        return {}
    rows = _query_table(
        "money_flow_daily", {"trade_date": str(trade_date)[:10]}
    )
    return {
        str(row["code"]): row
        for row in rows
        if str(row.get("code") or "") in code_set
    }


def money_flow_range(code: str, start: str, end: str) -> list[dict]:
    """个股资金流区间序列（升序，含首尾；买卖点上下文按历史日期回看用）。

    与 ``money_flow``（取最近 N 行）不同，本函数不会把「未来」的行算进
    历史买卖点；一次查询拿到整段，调用方自行按 ``trade_date`` 截取。
    """
    value = str(code or "").strip()
    if not value:
        return []
    return _query_series(
        "money_flow_daily", "trade_date", start, end, {"code": value}
    )


def factor_ids(trade_date: str) -> list[str]:
    """某日 ``factor_daily`` 实际存在的因子 id（升序）；无数据返回 ``[]``。"""
    rows = _query_table(
        "factor_daily", {"trade_date": str(trade_date)[:10]}
    )
    return sorted(
        {str(row["factor_id"]) for row in rows if row.get("factor_id")}
    )


def factor_latest_date() -> str | None:
    """``factor_daily`` 的最新交易日；无数据返回 ``None``（共线脚本用）。"""
    rows = _query_table(
        "factor_daily", {}, order_by="trade_date DESC", limit=1
    )
    if not rows:
        return None
    return str(rows[0].get("trade_date") or "")[:10] or None


def factor_catalog(trade_date: str) -> dict[str, dict]:
    """某日因子的元数据：``{factor_id: {"category", "tier"}}``。

    选股因子轴按 ``category`` 取「动量/技术信号/情绪」子集，不硬编码因子名；
    无数据/库不可用返回 ``{}``（调用方跳过类别过滤）。
    """
    rows = _query_table(
        "factor_daily", {"trade_date": str(trade_date)[:10]}
    )
    out: dict[str, dict] = {}
    for row in rows:
        factor_id = str(row.get("factor_id") or "")
        if factor_id:
            out[factor_id] = {
                "category": row.get("category"),
                "tier": row.get("tier"),
            }
    return out


def factor_snapshot(
    codes: list[str], factor_ids: list[str], trade_date: str
) -> dict[str, dict[str, float | None]]:
    """某日一批股票的一批因子值：``{code: {factor_id: value}}``。"""
    code_set = set(_clean_codes(codes))
    factor_set = set(str(f) for f in (factor_ids or []) if f)
    if not code_set or not factor_set:
        return {}
    rows = _query_table(
        "factor_daily", {"trade_date": str(trade_date)[:10]}
    )
    out: dict[str, dict[str, float | None]] = {}
    for row in rows:
        if row.get("code") not in code_set or row.get("factor_id") not in factor_set:
            continue
        out.setdefault(row["code"], {})[row["factor_id"]] = row.get("value")
    return out


def institution_seats(start: str, end: str) -> list[dict]:
    """龙虎榜机构席位明细序列（含首尾），按 ``trade_date`` 升序。

    Phase 6 Task 6.2 的机构行为代理用；单位万元，主键含 ``seat_type``。
    表缺失/库不可用时返回空（失败开放）。
    """
    return _query_series("institution_seat_daily", "trade_date", start, end)


# ---------------------------------------------------------------- 内部
def _rows_of(df) -> list[dict]:
    """DataFrame → ``list[dict]``，NaN 归一为 None（不让 NaN 漏给序列化层）。"""
    if df is None or len(df) == 0:
        return []
    records = df.to_dict("records")
    for record in records:
        for key, value in list(record.items()):
            if isinstance(value, float) and value != value:  # NaN
                record[key] = None
    return records


def _query_table(
    table: str,
    where: dict,
    *,
    order_by: str | None = None,
    limit: int | None = None,
) -> list[dict]:
    try:
        # 连接构造也在 try 内：失败开放要覆盖「拿不到 store」而不只是「查询失败」。
        store = _duck_store()
        if store is None:
            return []
        with store:
            df = store.query(table, where=where or None, order_by=order_by)
    except Exception as e:
        log.warning("读取 %s 失败（按空处理）: %s", table, type(e).__name__)
        return []
    rows = _rows_of(df)
    return rows[:limit] if limit else rows


def _query_series(
    table: str,
    date_column: str,
    start: str,
    end: str,
    where: dict | None = None,
    order_by: str | None = None,
) -> list[dict]:
    """按日期列取闭区间序列（升序）；失败开放返回 ``[]``。

    ``order_by`` 缺省按日期列升序；需要同日多行次序稳定时传
    「日期列, 次级列」（``DuckStore._order_clause`` 支持逗号分隔多列）。
    """
    try:
        # 连接构造也在 try 内（r2 复审）：构造异常同样按空处理，不抛给调用方。
        store = _duck_store()
        if store is None:
            return []
        with store:
            df = store.query_between(
                table,
                date_column,
                str(start)[:10],
                str(end)[:10],
                where=where or None,
                order_by=order_by,
            )
    except Exception as e:
        log.warning("读取 %s 序列失败（按空处理）: %s", table, type(e).__name__)
        return []
    return _rows_of(df)


def _clean_codes(codes) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for code in codes or []:
        value = str(code or "").strip()
        if value and value not in seen:
            seen.add(value)
            out.append(value)
    return out


def _float(value) -> float:
    """``daily_bars`` 的数值口径：缺失按 0.0（既有行为，勿改）。"""
    return float(value) if value is not None else 0.0


def _num_or_none(value) -> float | None:
    """``load_bars`` 的数值口径：缺失/非法/NaN/Inf 一律 None。"""
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number
