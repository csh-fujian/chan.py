# ruff: noqa: BLE001
"""``prediction_event`` 台账的 PG 持久化（Phase 3 Task 3.1）。

与 ``signals/signal_store.py`` 同一套访问范式（失败开放、惰性建表、
``xmax = 0`` 区分新增/更新），但**独立成表**（``signal_outcome`` 的
``signal_event_id`` 是裸 INTEGER，两表 SERIAL id 会撞空间）：

- ``prediction_event``：日频判定结论。``verdict`` 是随 kind 定义的枚举，
  ``axes_json`` 是可解释分轴，``evidence_json`` 是当时看到的原始输入快照
  （含窗口起止与样本数）——四件套缺一不可（Q5 §0.2）。
- ``prediction_sync_state``：每类预测的首次回填水位。
- ``prediction_outcome``：个股预测的 T+N 评估结果（Phase 3 Task 3.2）。列与
  ``signal_outcome`` 同构，外键列改名 ``prediction_event_id``（两张表各自的
  SERIAL id 会撞空间，不能共用 ``signal_outcome``）。

冲突语义：首次插入即「新判定」；同键再次出现时只有判定内容变化才更新并
推进 ``last_seen_at``（语义为「最近一次变化」）；完全未变的行跳过，
``status``/``first_seen_at``/``backfilled`` 不变；``invalidated`` 的同键
重新出现会复活为 ``active``（不产生新事件）。

``dedup_key`` 构造：``f"{kind}:{target_type}:{target_key}:{trade_date}"``。

PG 不可达时与其它 store 同口径降级：查询返回空值，写入返回空结果且
``persisted=False``，绝不抛异常。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any, NotRequired, TypedDict

import psycopg2
from psycopg2.extras import execute_values

from ..config import PG_DSN
from .kinds import PREDICTION_KINDS

log = logging.getLogger("predictions.store")


class PredictionRow(TypedDict):
    """判定结果行（写入 ``prediction_event`` 前的形态，键与列同名）。"""

    kind: str
    target_type: str
    target_key: str
    trade_date: str
    verdict: str
    dedup_key: str
    market: NotRequired[str]
    score: NotRequired[int | None]
    qual: NotRequired[str | None]
    axes_json: NotRequired[dict]
    evidence_json: NotRequired[dict]


_EVENT_COLS = (
    "id, kind, market, target_type, target_key, trade_date, verdict, score, "
    "qual, axes_json, evidence_json, dedup_key, status, backfilled, "
    "first_seen_at, last_seen_at, closed_at"
)

# 与 ``signal_outcome`` 同构，仅外键列改名（两表 SERIAL id 会撞空间）。
_OUTCOME_COLS = (
    "prediction_event_id, horizon, entry_date, entry_price, eval_date, "
    "return_pct, benchmark_code, benchmark_return_pct, excess_pct, "
    "direction_correct, max_favorable_pct, max_adverse_pct, hit_stop, "
    "hit_target, first_hit, status"
)
_OUTCOME_HORIZONS = (1, 3, 5, 10)

_pg_down = False


def _get_pg_conn():
    """获取 PG 连接；PG_DSN 未配置或不可达返回 None（降级）。"""
    global _pg_down
    if not PG_DSN:
        return None
    try:
        conn = psycopg2.connect(PG_DSN)
    except psycopg2.OperationalError as e:
        if not _pg_down:
            log.warning("PG 不可达，预测台账降级为只读空模式: %s", e)
            _pg_down = True
        return None
    if _pg_down:
        log.info("PG 连接已恢复")
        _pg_down = False
    return conn


def _ms(value) -> int | None:
    """时间戳对外统一毫秒整数（与 ``signal_store._ms`` 口径一致）。"""
    if value is None:
        return None
    if isinstance(value, datetime):
        return int(value.timestamp() * 1000)
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _rollback(conn) -> None:
    """回滚失败也不再抛（失败开放）。"""
    try:
        conn.rollback()
    except Exception:
        pass


def _json(payload) -> str:
    return json.dumps(payload or {}, ensure_ascii=False)


def _row_to_event(row) -> dict:
    (
        event_id, kind, market, target_type, target_key, trade_date, verdict,
        score, qual, axes_json, evidence_json, dedup_key, status, backfilled,
        first_seen_at, last_seen_at, closed_at,
    ) = row
    return {
        "id": event_id,
        "kind": kind,
        "market": market,
        "target_type": target_type,
        "target_key": target_key,
        "trade_date": trade_date,
        "verdict": verdict,
        "score": score,
        "qual": qual,
        "axes_json": axes_json if isinstance(axes_json, dict) else {},
        "evidence_json": evidence_json if isinstance(evidence_json, dict) else {},
        "dedup_key": dedup_key,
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
                CREATE TABLE IF NOT EXISTS prediction_event (
                    id            SERIAL PRIMARY KEY,
                    kind          VARCHAR NOT NULL,
                    market        VARCHAR NOT NULL DEFAULT 'cn',
                    target_type   VARCHAR NOT NULL,
                    target_key    VARCHAR NOT NULL,
                    trade_date    VARCHAR NOT NULL,
                    verdict       VARCHAR NOT NULL,
                    score         SMALLINT,
                    qual          VARCHAR(16),
                    axes_json     JSONB NOT NULL DEFAULT '{}',
                    evidence_json JSONB NOT NULL DEFAULT '{}',
                    dedup_key     VARCHAR NOT NULL UNIQUE,
                    status        VARCHAR NOT NULL DEFAULT 'active',
                    backfilled    BOOLEAN NOT NULL DEFAULT FALSE,
                    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    last_seen_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    closed_at     TIMESTAMPTZ
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_prediction_event_kind_status "
                "ON prediction_event (kind, status, trade_date DESC)"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_prediction_event_target "
                "ON prediction_event "
                "(target_type, target_key, trade_date DESC)"
            )
            # 每类预测的回填水位：存在行 = 该类已完成首次回填。
            # 上游读取失败时调用方不得调用 mark_backfilled / upsert_kind，
            # 否则历史判定会被当成新预测推送。
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS prediction_sync_state (
                    kind          VARCHAR PRIMARY KEY,
                    backfilled_at TIMESTAMPTZ NOT NULL
                )
                """
            )
            # 预测的 T+N 评估（Phase 3 Task 3.2）：与 signal_outcome 同构，
            # 但外键列改名——signal_outcome.signal_event_id 是裸 INTEGER，
            # 两表 SERIAL id 会撞空间，故独立成表。
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS prediction_outcome (
                    id                   SERIAL PRIMARY KEY,
                    prediction_event_id  INTEGER NOT NULL,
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
                    UNIQUE (prediction_event_id, horizon)
                )
                """
            )
        conn.commit()
    except Exception as e:  # 建表失败不拖垮调用方（失败开放）
        _rollback(conn)
        log.warning("建预测台账失败: %s", e)
    finally:
        conn.close()


def ensure_tables() -> None:
    """惰性建表（对外入口；内部各函数也会先调用）。"""
    _ensure_tables()


def is_available() -> bool:
    """PG 当前是否可达：探测一次连接后立即关闭。"""
    conn = _get_pg_conn()
    if conn is None:
        return False
    try:
        conn.close()
    except Exception:
        pass
    return True


def _dedup_rows(rows: list[PredictionRow]) -> list[PredictionRow]:
    """同一批内同键只保留最后一条（ON CONFLICT 不能在一批里二次命中）。"""
    seen: dict[str, PredictionRow] = {}
    for row in rows:
        seen[str(row["dedup_key"])] = row
    return list(seen.values())


def _insert_rows(
    cur, rows: list[PredictionRow], backfilled: bool
) -> dict[str, Any]:
    """在调用方事务内写入一批判定（调用方负责 commit/rollback）。

    - ``verdict``/``score``/``qual``/``axes_json``/``evidence_json`` 都未变
      且未失效的行跳过（不写 WAL、不推进 ``last_seen_at``）；
    - 之前被标 ``invalidated`` 的同键行重新出现时复活为 ``active``；
    - ``updated`` 只统计真正执行了 UPDATE 的行。
    """
    result: dict[str, Any] = {"added": [], "updated": 0}
    if not rows:
        return result

    sql = f"""
        INSERT INTO prediction_event
            (kind, market, target_type, target_key, trade_date, verdict,
             score, qual, axes_json, evidence_json, dedup_key, backfilled)
        VALUES %s
        ON CONFLICT (dedup_key) DO UPDATE SET
            last_seen_at  = NOW(),
            verdict       = EXCLUDED.verdict,
            score         = EXCLUDED.score,
            qual          = EXCLUDED.qual,
            axes_json     = EXCLUDED.axes_json,
            evidence_json = EXCLUDED.evidence_json,
            status        = CASE
                                WHEN prediction_event.status = 'invalidated'
                                THEN 'active'
                                ELSE prediction_event.status
                            END
        WHERE prediction_event.verdict IS DISTINCT FROM EXCLUDED.verdict
           OR prediction_event.score IS DISTINCT FROM EXCLUDED.score
           OR prediction_event.qual IS DISTINCT FROM EXCLUDED.qual
           OR prediction_event.axes_json IS DISTINCT FROM EXCLUDED.axes_json
           OR prediction_event.evidence_json
                  IS DISTINCT FROM EXCLUDED.evidence_json
           OR prediction_event.status = 'invalidated'
        RETURNING {_EVENT_COLS}, (xmax = 0) AS inserted
    """
    template = "(%s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s)"
    values = [
        (
            row["kind"],
            row.get("market") or "cn",
            row["target_type"],
            row["target_key"],
            str(row["trade_date"]),
            row["verdict"],
            row.get("score"),
            row.get("qual"),
            _json(row.get("axes_json")),
            _json(row.get("evidence_json")),
            row["dedup_key"],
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
    rows: list[PredictionRow], backfilled: bool = False
) -> dict[str, Any]:
    """批量写入判定；返回 ``{"added", "updated", "persisted"}``。

    ``persisted=False`` 表示数据库不可用/写入失败（调用方应视为该类失败）；
    空批次不做任何写入，同样返回 ``persisted=False``。
    """
    if not rows:
        return {"added": [], "updated": 0, "persisted": False}

    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return {"added": [], "updated": 0, "persisted": False}

    try:
        with conn.cursor() as cur:
            inserted = _insert_rows(cur, rows, backfilled)
        conn.commit()
    except Exception as e:  # 台账写失败不能拖垮调用方
        _rollback(conn)
        log.warning("写入预测台账失败: %s", e)
        return {"added": [], "updated": 0, "persisted": False}
    finally:
        conn.close()
    return {**inserted, "persisted": True}


def upsert_kind(rows: list[PredictionRow], kind: str) -> dict[str, Any]:
    """按类别写入判定，并在同一事务内维护该类回填水位。

    返回 ``{"added", "updated", "backfilled", "persisted"}``：

    - 无 ``prediction_sync_state`` 行且本批**非空** → 本批全部
      ``backfilled=True``，提交前写入状态行；因此上游读取失败/首次读取为空
      都不会留下状态行（不能把历史泄漏成新预测）；
    - 已有状态行 → 正常 upsert；
    - ``persisted=False`` 表示数据库不可用/写入失败。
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
                "SELECT 1 FROM prediction_sync_state WHERE kind = %s", (kind,)
            )
            backfilled = cur.fetchone() is None
            inserted = _insert_rows(cur, rows, backfilled)
            if backfilled and rows:
                cur.execute(
                    "INSERT INTO prediction_sync_state (kind, backfilled_at) "
                    "VALUES (%s, NOW()) ON CONFLICT (kind) DO NOTHING",
                    (kind,),
                )
        conn.commit()
    except Exception as e:
        _rollback(conn)
        log.warning("按类写入预测台账失败 kind=%s: %s", kind, e)
        return result
    finally:
        conn.close()

    result.update(inserted)
    result["backfilled"] = bool(backfilled and rows)
    result["persisted"] = True
    return result


def active_keys(kind: str) -> set[str]:
    """某类预测当前 ``active`` 的去重键集合。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return set()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT dedup_key FROM prediction_event "
                "WHERE kind = %s AND status = 'active'",
                (kind,),
            )
            return {row[0] for row in cur.fetchall()}
    except Exception as e:
        log.warning("读取预测 active 键失败 kind=%s: %s", kind, e)
        return set()
    finally:
        conn.close()


def invalidate_missing(kind: str, keep: set[str]) -> int:
    """把该类 ``active`` 但本次未出现的判定标记为 ``invalidated``。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE prediction_event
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
    except Exception as e:
        _rollback(conn)
        log.warning("失效预测标记失败 kind=%s: %s", kind, e)
        return 0
    finally:
        conn.close()


def list_events(
    kind: str = "",
    target_type: str = "",
    target_key: str = "",
    verdict: str = "",
    status: str = "",
    date_from: str = "",
    date_to: str = "",
    min_score: int | None = None,
    page: int = 1,
    page_size: int = 20,
) -> dict:
    """分页查询预测台账（``{items, total, page, page_size}``）。"""
    page = max(1, int(page or 1))
    page_size = max(1, int(page_size or 20))
    empty = {"items": [], "total": 0, "page": page, "page_size": page_size}

    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return empty

    conditions: list[str] = []
    params: list[Any] = []
    if kind:
        conditions.append("kind = %s")
        params.append(kind)
    if target_type:
        conditions.append("target_type = %s")
        params.append(target_type)
    if target_key:
        conditions.append("target_key = %s")
        params.append(target_key)
    if verdict:
        conditions.append("verdict = %s")
        params.append(verdict)
    if status:
        conditions.append("status = %s")
        params.append(status)
    if date_from:
        conditions.append("trade_date >= %s")
        params.append(date_from)
    if date_to:
        conditions.append("trade_date <= %s")
        params.append(date_to)
    if min_score is not None:
        conditions.append("score >= %s")
        params.append(min_score)
    where_sql = ("WHERE " + " AND ".join(conditions)) if conditions else ""

    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT count(*) FROM prediction_event {where_sql}", params
            )
            total = cur.fetchone()[0]
            cur.execute(
                f"""
                SELECT {_EVENT_COLS}
                  FROM prediction_event
                  {where_sql}
                 ORDER BY trade_date DESC, id DESC
                 LIMIT %s OFFSET %s
                """,
                params + [page_size, (page - 1) * page_size],
            )
            items = [_row_to_event(row) for row in cur.fetchall()]
    except Exception as e:
        log.warning("查询预测台账失败: %s", e)
        return empty
    finally:
        conn.close()
    return {"items": items, "total": total, "page": page, "page_size": page_size}


def get_event_by_key(dedup_key: str) -> dict | None:
    """按去重键取一行判定；不存在或 PG 不可用返回 ``None``。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_EVENT_COLS} FROM prediction_event "
                "WHERE dedup_key = %s",
                (dedup_key,),
            )
            row = cur.fetchone()
    except Exception as e:
        log.warning("按去重键读取预测失败: %s", e)
        return None
    finally:
        conn.close()
    return _row_to_event(row) if row else None


def mark_backfilled(kind: str) -> bool:
    """记录某类已完成首次回填；PG 不可用或写入失败返回 ``False``。

    **调用方负责保证「上游读取失败不调用本函数」**：读取失败时既不写
    ``prediction_event`` 也不写 ``prediction_sync_state``，否则历史判定会被
    当成新预测推送（``signals/sync.py`` 的教训）。
    """
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO prediction_sync_state (kind, backfilled_at) "
                "VALUES (%s, NOW()) "
                "ON CONFLICT (kind) DO UPDATE SET backfilled_at = NOW()",
                (kind,),
            )
        conn.commit()
        return True
    except Exception as e:
        _rollback(conn)
        log.warning("写入预测回填水位失败 kind=%s: %s", kind, e)
        return False
    finally:
        conn.close()


def is_backfilled(kind: str) -> bool:
    """该类是否已完成首次回填（``prediction_sync_state`` 有行）。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT EXISTS (SELECT 1 FROM prediction_sync_state "
                "WHERE kind = %s)",
                (kind,),
            )
            return bool(cur.fetchone()[0])
    except Exception as e:
        log.warning("读取预测回填水位失败 kind=%s: %s", kind, e)
        return False
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# prediction_outcome（T+N 评估结果，Phase 3 Task 3.2）
# ---------------------------------------------------------------------------


def _row_to_outcome(row) -> dict:
    (
        prediction_event_id, horizon, entry_date, entry_price, eval_date,
        return_pct, benchmark_code, benchmark_return_pct, excess_pct,
        direction_correct, max_favorable_pct, max_adverse_pct, hit_stop,
        hit_target, first_hit, status,
    ) = row
    return {
        "prediction_event_id": prediction_event_id,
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
    """按 ``(prediction_event_id, horizon)`` 幂等写入评估结果。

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
        key = (int(row["prediction_event_id"]), int(row["horizon"]))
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
        INSERT INTO prediction_outcome ({_OUTCOME_COLS})
        VALUES %s
        ON CONFLICT (prediction_event_id, horizon) DO UPDATE SET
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
        _rollback(conn)
        log.warning("写入预测结果失败: %s", e)
        return 0
    finally:
        conn.close()


def list_outcomes(prediction_event_id: int) -> list[dict]:
    """某条预测的全部周期结果（按周期升序）；PG 不可用返回空列表。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_OUTCOME_COLS} FROM prediction_outcome "
                "WHERE prediction_event_id = %s ORDER BY horizon",
                (int(prediction_event_id),),
            )
            return [_row_to_outcome(row) for row in cur.fetchall()]
    except Exception as e:
        log.warning("读取预测结果失败: %s", e)
        return []
    finally:
        conn.close()


def _evaluable_kinds() -> list[str]:
    """可做个股 T+N 评估的 kind（市场级/板块级/标的非个股一律排除）。"""
    return [
        kind
        for kind, meta in PREDICTION_KINDS.items()
        if meta.get("evaluable") and meta.get("target_type") == "stock"
    ]


def events_due_for_eval(
    kind: str = "",
    before_date: str | None = None,
    after_id: int = 0,
    limit: int = 2000,
) -> list[dict]:
    """``active`` 且仍有未写入周期的**可评估个股预测**。

    只取 ``PREDICTION_KINDS`` 中 ``evaluable`` 且 ``target_type == "stock"``
    的 kind：市场级/板块级预测没有个股代码，不能做 T+N 胜率，留在到期集合
    里只会反复占满每一批。

    - ``before_date``：只看 ``trade_date`` 严格早于该日的历史预测；
    - ``after_id``：keyset 分页（``id > after_id``），配合 ``before_date`` 时
      按 ``id ASC`` 返回，保证历史批稳定推进、不重不漏；
    - 未分页（无 ``before_date`` 且 ``after_id = 0``）时按
      ``trade_date DESC, id DESC`` 近期优先；
    - 子查询统计已写周期数 ``< len(_OUTCOME_HORIZONS)`` 才算到期。
    """
    kinds = [kind] if kind else _evaluable_kinds()
    if not kinds:
        return []

    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return []

    conditions = [
        "e.status = 'active'",
        "e.target_type = 'stock'",
        "e.kind = ANY(%s)",
    ]
    params: list[Any] = [kinds]
    if before_date:
        # 与 prediction_event 的日期口径一致：字符串比较，空 trade_date 不报错。
        conditions.append("left(e.trade_date, 10) < %s")
        params.append(before_date)
    paged = bool(before_date) or int(after_id or 0) > 0
    if paged:
        conditions.append("e.id > %s")
        params.append(int(after_id or 0))
    horizons = ", ".join(str(h) for h in _OUTCOME_HORIZONS)
    order_by = "e.id ASC" if paged else "e.trade_date DESC, e.id DESC"
    batch_limit = max(1, int(limit or 2000))
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT {_EVENT_COLS}
                  FROM prediction_event e
                 WHERE {" AND ".join(conditions)}
                   AND (SELECT count(*)
                          FROM prediction_outcome o
                         WHERE o.prediction_event_id = e.id
                           AND o.horizon IN ({horizons})) < {len(_OUTCOME_HORIZONS)}
                 ORDER BY {order_by}
                 LIMIT %s
                """,
                params + [batch_limit],
            )
            return [_row_to_event(row) for row in cur.fetchall()]
    except Exception as e:
        log.warning("查询到期预测失败: %s", e)
        return []
    finally:
        conn.close()
