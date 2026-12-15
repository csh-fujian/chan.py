# ruff: noqa: BLE001
"""signal_event 台账的 PG 持久化（design D2 / D13）。

- 首次插入即「新信号」；再次出现时只有 ``payload`` / ``grade_score`` 变化才
  更新并推进 ``last_seen_at``（语义为「最近一次变化」）；完全未变的行跳过，
  ``status``、``first_seen_at``、``backfilled`` 不变。
- 某 ``dedup_key`` 失效后来源重新出现会复活为 ``active``（不产生新事件、不
  发通知）；历史信号不因适配批次抖动而被当成新信号。
- 首次同步按来源类别判定：首次**非空**读取整批 ``backfilled=True``，由调用方
  （``sync.sync_once``）按类水位判定，**不**由行里的 ``first_seen_at`` 推断。

PG 不可达时与其它 store 同口径降级：查询返回空值，写入返回空结果，不抛异常。
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, TypedDict

import psycopg2
from psycopg2.extras import execute_values

from ..config import PG_DSN

log = logging.getLogger("signals.store")


class SignalRow(TypedDict):
    """适配器产出的统一信号行（写入 ``signal_event`` 前的形态）。"""

    kind: str
    market: str
    code: str
    kl_type: str
    type: str
    direction: str
    time_key: str
    dedup_key: str
    grade_score: float | None
    payload: dict
    source_ref: str


_EVENT_COLS = (
    "id, kind, market, code, kl_type, type, direction, time_key, dedup_key, "
    "grade_score, payload, source_ref, status, backfilled, first_seen_at, "
    "last_seen_at, closed_at"
)

# 结果表列（§7）；评估周期固定为 T+1/3/5/10。
_OUTCOME_COLS = (
    "signal_event_id, horizon, entry_date, entry_price, eval_date, return_pct, "
    "benchmark_code, benchmark_return_pct, excess_pct, direction_correct, "
    "max_favorable_pct, max_adverse_pct, hit_stop, hit_target, first_hit, status"
)
_OUTCOME_HORIZONS = (1, 3, 5, 10)

# group_by → 完整 SQL 表达式（含表别名；stats 直接内插，不做列名拼接）。
# 评分区间分桶：空值单独成桶，避免 NULL 被并进 <60。
_GRADE_BUCKET_SQL = (
    "CASE WHEN e.grade_score >= 80 THEN '80+' "
    "WHEN e.grade_score >= 60 THEN '60-79' "
    "WHEN e.grade_score IS NOT NULL THEN '<60' "
    "ELSE '未评分' END"
)

_GROUP_COLS = {
    "type": "e.type",
    "kind": "e.kind",
    "code": "e.code",
    "kl_type": "e.kl_type",
    "direction": "e.direction",
    "source_ref": "e.source_ref",
    "grade": _GRADE_BUCKET_SQL,
}


def _get_pg_conn():
    """获取 PG 连接；PG_DSN 未配置或不可达返回 None（降级）。"""
    global _pg_down
    if not PG_DSN:
        return None
    try:
        conn = psycopg2.connect(PG_DSN)
    except psycopg2.OperationalError as e:
        if not _pg_down:
            log.warning("PG 不可达，信号台账降级为只读空模式: %s", e)
            _pg_down = True
        return None
    if _pg_down:
        log.info("PG 连接已恢复")
        _pg_down = False
    return conn


_pg_down = False


def _ms(value) -> int | None:
    """时间戳对外统一毫秒整数（与现有 ``_ms_epoch`` 口径一致）。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return int(value.timestamp() * 1000)
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _row_to_event(row) -> dict:
    (
        event_id, kind, market, code, kl_type, type_, direction, time_key,
        dedup_key, grade_score, payload, source_ref, status, backfilled,
        first_seen_at, last_seen_at, closed_at,
    ) = row
    return {
        "id": event_id,
        "kind": kind,
        "market": market,
        "code": code,
        "kl_type": kl_type,
        "type": type_,
        "direction": direction,
        "time_key": time_key,
        "dedup_key": dedup_key,
        "grade_score": grade_score,
        "payload": payload if isinstance(payload, dict) else {},
        "source_ref": source_ref,
        "status": status,
        "backfilled": bool(backfilled),
        "first_seen_at": _ms(first_seen_at),
        "last_seen_at": _ms(last_seen_at),
        "closed_at": _ms(closed_at),
    }


def _ensure_tables() -> None:
    conn = _get_pg_conn()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS signal_event (
                    id            SERIAL PRIMARY KEY,
                    kind          VARCHAR NOT NULL,
                    market        VARCHAR NOT NULL DEFAULT 'cn',
                    code          VARCHAR NOT NULL,
                    kl_type       VARCHAR NOT NULL DEFAULT '',
                    type          VARCHAR NOT NULL,
                    direction     VARCHAR NOT NULL DEFAULT 'neutral',
                    time_key      VARCHAR NOT NULL,
                    dedup_key     VARCHAR NOT NULL UNIQUE,
                    grade_score   DOUBLE PRECISION,
                    payload       JSONB NOT NULL DEFAULT '{}',
                    source_ref    VARCHAR NOT NULL DEFAULT '',
                    status        VARCHAR NOT NULL DEFAULT 'active',
                    backfilled    BOOLEAN NOT NULL DEFAULT FALSE,
                    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    last_seen_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    closed_at     TIMESTAMPTZ
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_signal_event_kind_status "
                "ON signal_event (kind, status, first_seen_at DESC)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_signal_event_code_kl "
                "ON signal_event (code, kl_type)"
            )
            # 每类来源的回填水位：存在行 = 该类已完成首次回填（R13）。
            # 不再用全局 signal_event 是否为空判断，避免「首轮某类失败/为空」
            # 导致历史信号在后续轮次被当成新信号。
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS signal_sync_state (
                    kind          VARCHAR PRIMARY KEY,
                    backfilled_at TIMESTAMPTZ NOT NULL
                )
                """
            )
            # T+N 结果（Spec D5 / §7）：每个事件每个周期至多一行。
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS signal_outcome (
                    id                   SERIAL PRIMARY KEY,
                    signal_event_id      INTEGER NOT NULL,
                    horizon              INTEGER NOT NULL,
                    entry_date           VARCHAR NOT NULL,
                    entry_price          DOUBLE PRECISION,
                    eval_date            VARCHAR,
                    return_pct           DOUBLE PRECISION,
                    benchmark_code       VARCHAR NOT NULL DEFAULT 'sh.000001',
                    benchmark_return_pct DOUBLE PRECISION,
                    excess_pct           DOUBLE PRECISION,
                    direction_correct    BOOLEAN,
                    max_favorable_pct    DOUBLE PRECISION,
                    max_adverse_pct      DOUBLE PRECISION,
                    hit_stop             BOOLEAN,
                    hit_target           BOOLEAN,
                    first_hit            VARCHAR,
                    status               VARCHAR NOT NULL DEFAULT 'ok',
                    UNIQUE (signal_event_id, horizon)
                )
                """
            )
        conn.commit()
    finally:
        conn.close()


def ensure_tables() -> None:
    """惰性建表（对外入口；内部各函数也会先调用）。"""
    _ensure_tables()


def is_available() -> bool:
    """PG 当前是否可达：探测一次连接后立即关闭（写接口区分 503/404 用）。"""
    conn = _get_pg_conn()
    if conn is None:
        return False
    try:
        conn.close()
    except Exception:
        pass
    return True


def is_empty() -> bool:
    """台账是否为空（保留给查询/测试；同步回填已改为按类判定）。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return True
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT NOT EXISTS (SELECT 1 FROM signal_event)")
            return bool(cur.fetchone()[0])
    finally:
        conn.close()


def is_kind_backfilled(kind: str) -> bool:
    """该类是否已完成首次回填（``signal_sync_state`` 有行）。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT EXISTS (SELECT 1 FROM signal_sync_state WHERE kind = %s)",
                (kind,),
            )
            return bool(cur.fetchone()[0])
    finally:
        conn.close()


def _dedup_rows(rows: list[SignalRow]) -> list[SignalRow]:
    """同一批内同键只保留最后一条（ON CONFLICT 不能在一批里二次命中）。"""
    seen: dict[str, SignalRow] = {}
    for row in rows:
        seen[str(row["dedup_key"])] = row
    return list(seen.values())


def _insert_rows(cur, rows: list[SignalRow], backfilled: bool) -> dict:
    """在调用方事务内写入一批信号（调用方负责 commit/rollback）。

    冲突处理（I7/I9）：
    - ``payload``/``grade_score`` 未变且未失效的行跳过（不写 WAL、不推进
      ``last_seen_at``）；
    - 之前被标 ``invalidated`` 的同键行在来源重新出现时复活为 ``active``
      （不产生新事件、不发通知）；
    - ``updated`` 只统计真正执行了 UPDATE 的行。
    """
    result: dict[str, Any] = {"added": [], "updated": 0}
    if not rows:
        return result

    sql = f"""
        INSERT INTO signal_event
            (kind, market, code, kl_type, type, direction, time_key,
             dedup_key, grade_score, payload, source_ref, backfilled)
        VALUES %s
        ON CONFLICT (dedup_key) DO UPDATE SET
            last_seen_at = NOW(),
            payload      = EXCLUDED.payload,
            grade_score  = EXCLUDED.grade_score,
            status       = CASE
                               WHEN signal_event.status = 'invalidated'
                               THEN 'active'
                               ELSE signal_event.status
                           END
        WHERE signal_event.payload IS DISTINCT FROM EXCLUDED.payload
           OR signal_event.grade_score IS DISTINCT FROM EXCLUDED.grade_score
           OR signal_event.status = 'invalidated'
        RETURNING {_EVENT_COLS}, (xmax = 0) AS inserted
    """
    template = "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s)"
    values = [
        (
            row["kind"],
            row.get("market") or "cn",
            row["code"],
            row.get("kl_type") or "",
            row["type"],
            row.get("direction") or "neutral",
            str(row["time_key"]),
            row["dedup_key"],
            row.get("grade_score"),
            _json(row.get("payload")),
            row.get("source_ref") or "",
            bool(backfilled),
        )
        for row in _dedup_rows(rows)
    ]
    fetched = execute_values(cur, sql, values, template=template, fetch=True)
    for row in fetched:
        event = _row_to_event(row[:-1])
        if row[-1]:
            result["added"].append(event)
        else:
            result["updated"] += 1
    return result


def upsert_many(
    rows: list[SignalRow], backfilled: bool
) -> dict[str, Any]:
    """批量写入信号；返回 ``{"added": [新增事件], "updated": int}``。

    冲突时只处理有变化或已失效的行：``payload``/``grade_score`` 有变化才更新
    并推进 ``last_seen_at``；``invalidated`` 行在同键重新出现时复活为
    ``active``（不新增事件）。完全未变的行跳过、不写 WAL，
    ``updated`` 只统计实际更新的行。``first_seen_at``/``backfilled`` 保持原值。
    """
    if not rows:
        return {"added": [], "updated": 0}

    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return {"added": [], "updated": 0}

    try:
        with conn.cursor() as cur:
            result = _insert_rows(cur, rows, backfilled)
        conn.commit()
    except Exception as e:  # 台账写失败不能拖垮同步循环
        conn.rollback()
        log.warning("写入信号台账失败: %s", e)
        return {"added": [], "updated": 0}
    finally:
        conn.close()
    return result


def upsert_kind(rows: list[SignalRow], kind: str) -> dict[str, Any]:
    """按来源类别写入信号，并在同一事务内维护该类回填水位（R13）。

    返回 ``{"added", "updated", "backfilled", "persisted"}``：
    - 无 ``signal_sync_state`` 行且本批**非空** → 本批全部 ``backfilled=True``，
      提交前写入状态行；因此适配器读取失败/首次读取为空都不会留下状态行，
      下次读到数据仍按回填处理（不把历史泄漏成新信号）；
    - 已有状态行 → 正常 upsert（新键按真实新信号计入 ``added``）；
    - ``persisted=False`` 表示数据库不可用/写入失败，调用方应视为该类失败。

    首次成功读取为空时不写水位，该类保持「等待首个数据」状态，下一次非空
    读取会静默回填。
    """
    result: dict[str, Any] = {
        "added": [],
        "updated": 0,
        "backfilled": False,
        "persisted": False,
    }
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return result

    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM signal_sync_state WHERE kind = %s", (kind,)
            )
            backfilled = cur.fetchone() is None
            inserted = _insert_rows(cur, rows, backfilled)
            if backfilled and rows:
                cur.execute(
                    "INSERT INTO signal_sync_state (kind, backfilled_at) "
                    "VALUES (%s, NOW()) ON CONFLICT (kind) DO NOTHING",
                    (kind,),
                )
        conn.commit()
    except Exception as e:
        conn.rollback()
        log.warning("按类写入信号台账失败 kind=%s: %s", kind, e)
        return result
    finally:
        conn.close()

    result.update(inserted)
    result["backfilled"] = bool(backfilled and rows)
    result["persisted"] = True
    return result


def active_keys(kind: str) -> set[str]:
    """某类信号当前 ``active`` 的去重键集合。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return set()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT dedup_key FROM signal_event "
                "WHERE kind = %s AND status = 'active'",
                (kind,),
            )
            return {row[0] for row in cur.fetchall()}
    finally:
        conn.close()


def invalidate_missing(kind: str, keep: set[str]) -> int:
    """把该类 ``active`` 但本次未出现的信号标记为 ``invalidated``。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE signal_event
                   SET status = 'invalidated'
                 WHERE kind = %s
                   AND status = 'active'
                   AND NOT (dedup_key = ANY(%s))
                """,
                (kind, list(keep)),
            )
            count = cur.rowcount
        conn.commit()
        return count
    finally:
        conn.close()


def list_events(
    kind: str = "",
    type_: str = "",
    code: str = "",
    kl_type: str = "",
    status: str = "",
    date_from: str = "",
    date_to: str = "",
    min_score: float | None = None,
    page: int = 1,
    page_size: int = 20,
) -> dict:
    """分页查询信号台账（``{items, total, page, page_size}``）。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return {"items": [], "total": 0, "page": page, "page_size": page_size}

    conditions: list[str] = []
    params: list[Any] = []
    if kind:
        conditions.append("kind = %s")
        params.append(kind)
    if type_:
        conditions.append("type = %s")
        params.append(type_)
    if code:
        conditions.append("code = %s")
        params.append(code)
    if kl_type:
        conditions.append("kl_type = %s")
        params.append(kl_type)
    if status:
        conditions.append("status = %s")
        params.append(status)
    if date_from:
        conditions.append("left(time_key, 10) >= %s")
        params.append(date_from)
    if date_to:
        conditions.append("left(time_key, 10) <= %s")
        params.append(date_to)
    if min_score is not None:
        conditions.append("grade_score >= %s")
        params.append(min_score)
    where_sql = ("WHERE " + " AND ".join(conditions)) if conditions else ""

    page = max(1, int(page or 1))
    page_size = max(1, int(page_size or 20))
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT count(*) FROM signal_event {where_sql}", params
            )
            total = cur.fetchone()[0]
            cur.execute(
                f"""
                SELECT {_EVENT_COLS}
                  FROM signal_event
                  {where_sql}
                 ORDER BY first_seen_at DESC, id DESC
                 LIMIT %s OFFSET %s
                """,
                params + [page_size, (page - 1) * page_size],
            )
            items = [_row_to_event(row) for row in cur.fetchall()]
    finally:
        conn.close()
    return {"items": items, "total": total, "page": page, "page_size": page_size}


def get_event(event_id: int) -> dict | None:
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_EVENT_COLS} FROM signal_event WHERE id = %s",
                (event_id,),
            )
            row = cur.fetchone()
    finally:
        conn.close()
    return _row_to_event(row) if row else None


def get_event_by_key(dedup_key: str) -> dict | None:
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_EVENT_COLS} FROM signal_event WHERE dedup_key = %s",
                (dedup_key,),
            )
            row = cur.fetchone()
    finally:
        conn.close()
    return _row_to_event(row) if row else None


def close_event(event_id: int) -> bool:
    """关闭信号；已关闭的再关闭返回 False。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE signal_event
                   SET status = 'closed', closed_at = NOW()
                 WHERE id = %s AND status <> 'closed'
                """,
                (event_id,),
            )
            changed = cur.rowcount > 0
        conn.commit()
        return changed
    finally:
        conn.close()


def _row_to_outcome(row) -> dict:
    (
        signal_event_id, horizon, entry_date, entry_price, eval_date, return_pct,
        benchmark_code, benchmark_return_pct, excess_pct, direction_correct,
        max_favorable_pct, max_adverse_pct, hit_stop, hit_target, first_hit,
        status,
    ) = row
    return {
        "signal_event_id": signal_event_id,
        "horizon": int(horizon),
        "entry_date": entry_date,
        "entry_price": entry_price,
        "eval_date": eval_date,
        "return_pct": return_pct,
        "benchmark_code": benchmark_code,
        "benchmark_return_pct": benchmark_return_pct,
        "excess_pct": excess_pct,
        "direction_correct": direction_correct,
        "max_favorable_pct": max_favorable_pct,
        "max_adverse_pct": max_adverse_pct,
        "hit_stop": hit_stop,
        "hit_target": hit_target,
        "first_hit": first_hit,
        "status": status,
    }


def upsert_outcomes(rows: list[dict]) -> int:
    """按 ``(signal_event_id, horizon)`` 幂等写入评估结果。

    返回实际写入（含更新）的行数；同批内同键只保留最后一条。PG 不可达
    或写入失败返回 0，不抛异常（评估循环不能因此中断）。
    """
    if not rows:
        return 0

    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return 0

    deduped: dict[tuple[int, int], dict] = {}
    for row in rows:
        key = (int(row["signal_event_id"]), int(row["horizon"]))
        deduped[key] = row

    values = [
        (
            event_id,
            horizon,
            str(row["entry_date"]),
            row.get("entry_price"),
            row.get("eval_date"),
            row.get("return_pct"),
            row.get("benchmark_code") or "sh.000001",
            row.get("benchmark_return_pct"),
            row.get("excess_pct"),
            row.get("direction_correct"),
            row.get("max_favorable_pct"),
            row.get("max_adverse_pct"),
            row.get("hit_stop"),
            row.get("hit_target"),
            row.get("first_hit"),
            row.get("status") or "ok",
        )
        for (event_id, horizon), row in deduped.items()
    ]
    sql = f"""
        INSERT INTO signal_outcome ({_OUTCOME_COLS})
        VALUES %s
        ON CONFLICT (signal_event_id, horizon) DO UPDATE SET
            entry_date           = EXCLUDED.entry_date,
            entry_price          = EXCLUDED.entry_price,
            eval_date            = EXCLUDED.eval_date,
            return_pct           = EXCLUDED.return_pct,
            benchmark_code       = EXCLUDED.benchmark_code,
            benchmark_return_pct = EXCLUDED.benchmark_return_pct,
            excess_pct           = EXCLUDED.excess_pct,
            direction_correct    = EXCLUDED.direction_correct,
            max_favorable_pct    = EXCLUDED.max_favorable_pct,
            max_adverse_pct      = EXCLUDED.max_adverse_pct,
            hit_stop             = EXCLUDED.hit_stop,
            hit_target           = EXCLUDED.hit_target,
            first_hit            = EXCLUDED.first_hit,
            status               = EXCLUDED.status
    """
    try:
        with conn.cursor() as cur:
            execute_values(cur, sql, values)
        conn.commit()
        return len(values)
    except Exception as e:
        conn.rollback()
        log.warning("写入信号结果失败: %s", e)
        return 0
    finally:
        conn.close()


def list_outcomes(event_id: int) -> list[dict]:
    """某信号的全部周期结果（按周期升序）。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_OUTCOME_COLS} FROM signal_outcome "
                "WHERE signal_event_id = %s ORDER BY horizon",
                (int(event_id),),
            )
            return [_row_to_outcome(row) for row in cur.fetchall()]
    finally:
        conn.close()


def list_outcomes_many(event_ids: list[int]) -> dict[int, list[dict]]:
    """批量取多个事件的结果：一次查询、一条连接，按事件分组。

    返回 ``{signal_event_id: [outcome, ...]}``；请求中的每个 id 都出现在
    结果键里（无结果为空列表），便于调用方直接取值。无 PG → 空字典。
    """
    ids: list[int] = []
    seen: set[int] = set()
    for value in event_ids or []:
        event_id = int(value)
        if event_id not in seen:
            seen.add(event_id)
            ids.append(event_id)
    if not ids:
        return {}

    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return {}
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_OUTCOME_COLS} FROM signal_outcome "
                "WHERE signal_event_id = ANY(%s) "
                "ORDER BY signal_event_id, horizon",
                (ids,),
            )
            rows = cur.fetchall()
    finally:
        conn.close()

    grouped: dict[int, list[dict]] = {event_id: [] for event_id in ids}
    for row in rows:
        outcome = _row_to_outcome(row)
        grouped.setdefault(outcome["signal_event_id"], []).append(outcome)
    return grouped


def events_due_for_eval(
    kind: str = "",
    before_date: str | None = None,
    after_id: int = 0,
    limit: int = 2000,
) -> list[dict]:
    """``active`` 且仍有未写入周期的事件。

    - ``before_date``：只看 ``time_key`` 日期严格早于该日的历史信号；
    - ``after_id``：keyset 分页（``id > after_id``），配合 ``before_date`` 时
      按 ``id ASC`` 返回，保证历史批可以稳定推进、不重不漏；
    - 未分页（无 ``before_date`` 且 ``after_id = 0``）时按
      ``time_key DESC, id DESC`` 近期优先；
    - ``limit`` 默认 2000（既有批大小上限）。

    说明：``before_date`` 已隐含「历史扫描」语义，即使 ``after_id = 0`` 也按
    ``id ASC`` 排序，避免首批按时间序取到较大的 id 后 keyset 跳过更早的行。
    """
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return []

    conditions = ["e.status = 'active'"]
    params: list[Any] = []
    if kind:
        conditions.append("e.kind = %s")
        params.append(kind)
    if before_date:
        # 与其它查询一致用 left(time_key, 10) 字符串比较：空 time_key 不会
        # 触发 ::date 解析错误（monitor 等来源可能写入空串）。
        conditions.append("left(e.time_key, 10) < %s")
        params.append(before_date)
    paged = bool(before_date) or int(after_id or 0) > 0
    if paged:
        conditions.append("e.id > %s")
        params.append(int(after_id or 0))
    horizons = ", ".join(str(h) for h in _OUTCOME_HORIZONS)
    order_by = "e.id ASC" if paged else "e.time_key DESC, e.id DESC"
    batch_limit = max(1, int(limit or 2000))
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT {_EVENT_COLS}
                  FROM signal_event e
                 WHERE {" AND ".join(conditions)}
                   AND (SELECT count(*)
                          FROM signal_outcome o
                         WHERE o.signal_event_id = e.id
                           AND o.horizon IN ({horizons})) < {len(_OUTCOME_HORIZONS)}
                 ORDER BY {order_by}
                 LIMIT %s
                """,
                params + [batch_limit],
            )
            return [_row_to_event(row) for row in cur.fetchall()]
    finally:
        conn.close()


def stats(
    group_by: str = "type",
    kind: str = "",
    date_from: str = "",
    date_to: str = "",
) -> list[dict]:
    """按指定维度统计已有 T+1 结果的信号（``signal_outcome`` 未建表时返回空）。"""
    group_expr = _GROUP_COLS.get(group_by, _GROUP_COLS["type"])
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('signal_outcome')")
            if cur.fetchone()[0] is None:
                return []

            conditions: list[str] = []
            params: list[Any] = []
            if kind:
                conditions.append("e.kind = %s")
                params.append(kind)
            if date_from:
                conditions.append("left(e.time_key, 10) >= %s")
                params.append(date_from)
            if date_to:
                conditions.append("left(e.time_key, 10) <= %s")
                params.append(date_to)
            where_sql = (
                "WHERE " + " AND ".join(conditions) if conditions else ""
            )
            cur.execute(
                f"""
                SELECT {group_expr} AS key,
                       COUNT(DISTINCT e.id) AS total,
                       COUNT(*) FILTER (WHERE o.return_pct IS NOT NULL)
                           AS with_outcome,
                       AVG(o.return_pct) AS avg_return_pct,
                       AVG(CASE WHEN o.return_pct IS NULL THEN NULL
                                WHEN o.return_pct > 0 THEN 1.0
                                ELSE 0.0 END) AS win_rate,
                       AVG(o.excess_pct) AS avg_excess_pct
                  FROM signal_event e
                  JOIN signal_outcome o
                    ON o.signal_event_id = e.id AND o.horizon = 1
                  {where_sql}
                 GROUP BY {group_expr}
                 ORDER BY total DESC, key
                """,
                params,
            )
            rows = cur.fetchall()
    finally:
        conn.close()

    return [
        {
            "key": row[0],
            "total": int(row[1]),
            "with_outcome": int(row[2]),
            "avg_return_pct": _round(row[3], 4),
            "win_rate": _round(row[4], 4),
            "avg_excess_pct": _round(row[5], 4),
        }
        for row in rows
    ]


def outcome_summary(
    kind: str,
    horizon: int = 5,
    *,
    types: list[str] | None = None,
    is_buy: bool | None = None,
) -> dict | None:
    """某类信号在指定 T+N 周期的历史结果汇总（只读）。

    只统计 ``status='ok'`` 的结果行（一字板不可成交的 ``unfillable`` 不参与）。
    ``type`` 过滤用**原始枚举集合**（如 ``["3a", "3b"]``），标签翻译由调用方
    （agent 工具层）完成；``is_buy`` 非空时追加方向约束。
    PG 不可用或 ``signal_outcome`` 未建表时返回 ``None``（失败开放）。
    """
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT to_regclass('signal_outcome')")
            if cur.fetchone()[0] is None:
                return None

            conditions = ["e.kind = %s", "o.status = 'ok'"]
            params: list[Any] = [int(horizon), str(kind)]
            if types:
                conditions.append("e.type = ANY(%s)")
                params.append(list(types))
            if is_buy is not None:
                conditions.append("e.direction = %s")
                params.append("buy" if is_buy else "sell")
            cur.execute(
                f"""
                SELECT COUNT(*),
                       COUNT(*) FILTER (WHERE o.return_pct IS NOT NULL),
                       AVG(CASE WHEN o.return_pct IS NULL THEN NULL
                                WHEN o.return_pct > 0 THEN 1.0
                                ELSE 0.0 END),
                       AVG(o.return_pct),
                       AVG(o.excess_pct),
                       COUNT(*) FILTER (WHERE o.hit_stop),
                       COUNT(*) FILTER (WHERE o.hit_stop IS NOT NULL),
                       COUNT(*) FILTER (WHERE o.hit_target),
                       COUNT(*) FILTER (WHERE o.hit_target IS NOT NULL)
                  FROM signal_event e
                  JOIN signal_outcome o
                    ON o.signal_event_id = e.id AND o.horizon = %s
                 WHERE {" AND ".join(conditions)}
                """,
                params,
            )
            row = cur.fetchone()
    finally:
        conn.close()

    if not row:
        return None
    return {
        "samples": int(row[0]),
        "with_return": int(row[1]),
        "win_rate": _round(row[2], 4),
        "avg_return_pct": _round(row[3], 4),
        "avg_excess_pct": _round(row[4], 4),
        "stop_hits": int(row[5]),
        "stop_known": int(row[6]),
        "target_hits": int(row[7]),
        "target_known": int(row[8]),
    }


def _round(value, digits: int) -> float | None:
    return round(float(value), digits) if value is not None else None


def _json(payload) -> str:
    import json
    from decimal import Decimal

    def _default(value):
        # PG NUMERIC（如由 WebAPI/init.sql 预建的 bsp_index.price / monitor.entry_price）
        # 读回是 Decimal，标准 json 不认；写入 JSONB 前统一转 float。
        if isinstance(value, Decimal):
            return float(value)
        raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")

    return json.dumps(payload or {}, ensure_ascii=False, default=_default)
