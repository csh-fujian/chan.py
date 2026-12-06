# ruff: noqa: BLE001
"""选股运行记录与结果表的 PG 持久化。

- ``screening_run``：一次运行一行（策略、参数、范围、状态、耗时、条数）；
- ``screening_item``：运行结果明细，``UNIQUE(run_id, code)``；``replace_items``
  在**同一事务**内先删该运行的旧明细再批量插入，重复调用是幂等的。
- 与其它 store 同口径：PG 不可达/写入失败返回空值并记 warning，不抛出。
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any

import psycopg2
from psycopg2.extras import execute_values

from ..config import PG_DSN
from ..tasks import task_store

log = logging.getLogger("screening.store")

_RUN_COLS = (
    "id, strategy_key, params, universe, as_of::text, status, task_run_id, "
    "item_count, error, created_at, finished_at"
)
_ITEM_COLS = (
    "id, run_id, code, name, industries, price, change_pct, score, reasons, "
    "signal_event_id"
)

_pg_down = False


def _get_pg_conn():
    """获取 PG 连接；PG_DSN 未配置或不可达返回 None（降级）。"""
    global _pg_down
    if not PG_DSN:
        return None
    try:
        conn = psycopg2.connect(PG_DSN, connect_timeout=2)
    except psycopg2.OperationalError as e:
        if not _pg_down:
            log.warning("PG 不可达，选股存储降级为只读空模式: %s", e)
            _pg_down = True
        return None
    if _pg_down:
        log.info("PG 连接已恢复")
        _pg_down = False
    return conn


def _ensure_tables() -> None:
    conn = _get_pg_conn()
    if conn is None:
        return
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS screening_run (
                    id            SERIAL PRIMARY KEY,
                    strategy_key  VARCHAR NOT NULL,
                    params        JSONB NOT NULL DEFAULT '{}',
                    universe      VARCHAR NOT NULL DEFAULT 'computed',
                    as_of         DATE NOT NULL,
                    status        VARCHAR NOT NULL DEFAULT 'queued',
                    task_run_id   INT,
                    item_count    INT NOT NULL DEFAULT 0,
                    error         TEXT,
                    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    finished_at   TIMESTAMPTZ
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_screening_run_created "
                "ON screening_run (created_at DESC, id DESC)"
            )
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS screening_item (
                    id              BIGSERIAL PRIMARY KEY,
                    run_id          INT NOT NULL
                                    REFERENCES screening_run(id) ON DELETE CASCADE,
                    code            VARCHAR NOT NULL,
                    name            VARCHAR NOT NULL DEFAULT '',
                    industries      JSONB NOT NULL DEFAULT '[]',
                    price           DOUBLE PRECISION,
                    change_pct      DOUBLE PRECISION,
                    score           DOUBLE PRECISION,
                    reasons         JSONB NOT NULL DEFAULT '[]',
                    signal_event_id INT,
                    UNIQUE (run_id, code)
                )
                """
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_screening_item_score "
                "ON screening_item (run_id, score DESC)"
            )
        conn.commit()
    except Exception as e:
        conn.rollback()
        log.warning("建选股表失败: %s", e)
    finally:
        conn.close()


def ensure_tables() -> None:
    """惰性建表（对外入口；内部各函数也会先调用）。"""
    _ensure_tables()


def is_available() -> bool:
    """PG 当前是否可达：探测一次连接后立即关闭（写接口区分 503 用）。"""
    conn = _get_pg_conn()
    if conn is None:
        return False
    try:
        conn.close()
    except Exception:
        pass
    return True


def _ms(value) -> int | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return int(value.timestamp() * 1000)
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _json(value) -> str:
    return json.dumps(value if value is not None else [], ensure_ascii=False)


def _json_obj(value) -> str:
    return json.dumps(value if value is not None else {}, ensure_ascii=False)


def _decode(value, fallback):
    if value is None:
        return fallback
    if isinstance(value, (list, dict)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return fallback


def _row_to_run(row) -> dict:
    (
        run_id,
        strategy_key,
        params,
        universe,
        as_of,
        status,
        task_run_id,
        item_count,
        error,
        created_at,
        finished_at,
    ) = row
    return {
        "id": int(run_id),
        "strategy_key": strategy_key,
        "params": _decode(params, {}),
        "universe": universe,
        "as_of": as_of or "",
        "status": status,
        "task_run_id": task_run_id,
        "item_count": int(item_count or 0),
        "error": error,
        "created_at": _ms(created_at),
        "finished_at": _ms(finished_at),
    }


def _row_to_item(row) -> dict:
    (
        item_id,
        run_id,
        code,
        name,
        industries,
        price,
        change_pct,
        score,
        reasons,
        signal_event_id,
    ) = row
    return {
        "id": int(item_id),
        "run_id": int(run_id),
        "code": code,
        "name": name or "",
        "industries": _decode(industries, []),
        "price": price,
        "change_pct": change_pct,
        "score": score,
        "reasons": _decode(reasons, []),
        "signal_event_id": signal_event_id,
    }


def create_run(
    strategy_key: str,
    params: dict,
    universe: str,
    as_of,
    task_run_id: int | None = None,
) -> int | None:
    """新建运行（状态 queued）；PG 不可用/失败返回 None。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO screening_run
                    (strategy_key, params, universe, as_of, status, task_run_id)
                VALUES (%s, %s::jsonb, %s, %s, 'queued', %s)
                RETURNING id
                """,
                (
                    str(strategy_key),
                    _json_obj(params),
                    str(universe or "computed"),
                    str(as_of) if as_of else None,
                    task_run_id,
                ),
            )
            run_id = cur.fetchone()[0]
        conn.commit()
        return int(run_id)
    except Exception as e:
        conn.rollback()
        log.warning("创建选股运行失败: %s", e)
        return None
    finally:
        conn.close()


def set_task_run_id(run_id: int, task_run_id: int) -> bool:
    """回写运行关联的任务 id；运行不存在或无 PG 返回 False。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE screening_run SET task_run_id = %s WHERE id = %s",
                (int(task_run_id), int(run_id)),
            )
            changed = cur.rowcount > 0
        conn.commit()
        return changed
    except Exception as e:
        conn.rollback()
        log.warning("回写选股任务 id 失败: %s", e)
        return False
    finally:
        conn.close()


def set_running(run_id: int) -> bool:
    """queued → running（幂等：非 queued 行不改动）。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE screening_run SET status = 'running' "
                "WHERE id = %s AND status = 'queued'",
                (int(run_id),),
            )
            changed = cur.rowcount > 0
        conn.commit()
        return changed
    except Exception as e:
        conn.rollback()
        log.warning("标记选股运行进行中失败: %s", e)
        return False
    finally:
        conn.close()


# 任务终态 → 选股运行状态（任务 skipped 也视为 skipped）。
_TASK_STATUS_MAP = {
    "succeeded": "succeeded",
    "failed": "failed",
    "cancelled": "cancelled",
    "skipped": "skipped",
}


def _apply_terminal_status(
    run_id: int,
    status: str,
    error: str | None,
    item_count: int | None = None,
) -> bool:
    """把仍在 queued/running 的运行推进到终态。

    ``item_count`` 为 ``None`` 时保留原值；传入数字时一并回写（用于任务已
    succeeded 但运行器的 finish 写入丢失、需要从 ``screening_item`` 补齐）。
    """
    conn = _get_pg_conn()
    if conn is None:
        return False
    if item_count is None:
        sql = """
            UPDATE screening_run
               SET status = %s,
                   error = %s,
                   finished_at = COALESCE(finished_at, NOW())
             WHERE id = %s
               AND status IN ('queued', 'running')
        """
        params: tuple = (str(status), error, int(run_id))
    else:
        sql = """
            UPDATE screening_run
               SET status = %s,
                   item_count = %s,
                   error = %s,
                   finished_at = COALESCE(finished_at, NOW())
             WHERE id = %s
               AND status IN ('queued', 'running')
        """
        params = (str(status), int(item_count), error, int(run_id))
    try:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            changed = cur.rowcount > 0
        conn.commit()
        return changed
    except Exception as e:
        conn.rollback()
        log.warning("对齐选股运行状态失败: %s", e)
        return False
    finally:
        conn.close()


def _count_items(run_id: int) -> int | None:
    """运行结果条数；读取失败返回 ``None``（调用方保留原 item_count）。"""
    conn = _get_pg_conn()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM screening_item WHERE run_id = %s",
                (int(run_id),),
            )
            return int(cur.fetchone()[0])
    except Exception as e:
        log.warning("统计选股结果条数失败: %s", e)
        return None
    finally:
        conn.close()


def _reconcile_rows(rows) -> int:
    """按任务终态对齐给定 ``(id, status, task_run_id)`` 行；返回更新行数。"""
    changed = 0
    for run_id, _status, task_run_id in rows:
        try:
            task = task_store.get_run(int(task_run_id))
        except Exception as e:
            log.warning("读取选股任务失败（跳过对齐）: %s", e)
            continue
        if task is None:
            if _apply_terminal_status(run_id, "failed", "task lost"):
                changed += 1
            continue
        mapped = _TASK_STATUS_MAP.get(str(task.get("status") or ""))
        if mapped is None:
            continue
        error = task.get("error") if mapped == "failed" else None
        if mapped == "succeeded":
            # 任务已成功但运行器的 finish 写入可能丢失：从明细补齐条数。
            item_count = _count_items(run_id)
            updated = _apply_terminal_status(
                run_id, mapped, error, item_count=item_count
            )
        else:
            updated = _apply_terminal_status(run_id, mapped, error)
        if updated:
            changed += 1
    return changed


def reconcile_run(run_id: int) -> int:
    """只对齐指定运行（详情读取用，避免每次轮询全表扫描 + N 次任务查询）。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, status, task_run_id
                  FROM screening_run
                 WHERE id = %s
                   AND status IN ('queued', 'running')
                   AND task_run_id IS NOT NULL
                """,
                (int(run_id),),
            )
            rows = cur.fetchall()
    except Exception as e:
        log.warning("读取待对齐选股运行失败: %s", e)
        return 0
    finally:
        conn.close()
    return _reconcile_rows(rows)


def reconcile_stale_runs(limit: int = 200) -> int:
    """把「仍在 queued/running 但任务已终态」的运行对齐到任务状态。

    - 任务状态映射：succeeded→succeeded、failed→failed、
      cancelled→cancelled、skipped→skipped；
    - succeeded 时从 ``screening_item`` 补齐 ``item_count``；
    - 任务记录缺失（PG 竞态/被清理）按 failed，``error='task lost'``；
    - 没有 ``task_run_id`` 的运行不处理（可能刚建、尚未回写）。
    返回实际更新行数；无 PG/读取失败返回 0，不抛出。
    """
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return 0
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, status, task_run_id
                  FROM screening_run
                 WHERE status IN ('queued', 'running')
                   AND task_run_id IS NOT NULL
                 ORDER BY id
                 LIMIT %s
                """,
                (max(1, min(int(limit or 200), 1000)),),
            )
            rows = cur.fetchall()
    except Exception as e:
        log.warning("读取待对齐选股运行失败: %s", e)
        return 0
    finally:
        conn.close()

    changed = _reconcile_rows(rows)
    if changed:
        log.info("选股运行对齐任务状态：%d 条", changed)
    return changed


def finish_run(
    run_id: int, status: str, item_count: int, error: str | None = None
) -> bool:
    """结束运行：写状态/条数/错误与 finished_at；运行不存在返回 False。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return False
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE screening_run
                   SET status = %s,
                       item_count = %s,
                       error = %s,
                       finished_at = NOW()
                 WHERE id = %s
                """,
                (str(status), int(item_count or 0), error, int(run_id)),
            )
            changed = cur.rowcount > 0
        conn.commit()
        return changed
    except Exception as e:
        conn.rollback()
        log.warning("结束选股运行失败: %s", e)
        return False
    finally:
        conn.close()


def get_run(run_id: int) -> dict | None:
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return None
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_RUN_COLS} FROM screening_run WHERE id = %s",
                (int(run_id),),
            )
            row = cur.fetchone()
    except Exception as e:
        log.warning("读取选股运行失败: %s", e)
        return None
    finally:
        conn.close()
    return _row_to_run(row) if row else None


def list_runs(limit: int = 50) -> list[dict]:
    """最近运行（created_at DESC, id DESC）。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return []
    try:
        batch = max(1, min(int(limit or 50), 500))
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT {_RUN_COLS}
                  FROM screening_run
                 ORDER BY created_at DESC, id DESC
                 LIMIT %s
                """,
                (batch,),
            )
            rows = cur.fetchall()
    except Exception as e:
        log.warning("列出选股运行失败: %s", e)
        return []
    finally:
        conn.close()
    return [_row_to_run(row) for row in rows]


def replace_items(run_id: int, items: list[dict]) -> int:
    """整体替换某次运行的结果明细（同事务先删后插，幂等）。

    同一批内同代码只保留最后一条；返回实际写入条数。失败返回 0，
    且删除与插入一起回滚（不会出现「删了旧结果却没写新结果」）。
    """
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return 0

    deduped: dict[str, dict] = {}
    for item in items or []:
        code = str(item.get("code") or "")
        if code:
            deduped[code] = item

    values: list[Any] = []
    for code, item in deduped.items():
        values.append(
            (
                int(run_id),
                code,
                str(item.get("name") or ""),
                _json(item.get("industries")),
                item.get("price"),
                item.get("change_pct"),
                item.get("score"),
                _json(item.get("reasons")),
                item.get("signal_event_id"),
            )
        )

    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM screening_item WHERE run_id = %s", (int(run_id),))
            if values:
                execute_values(
                    cur,
                    """
                    INSERT INTO screening_item
                        (run_id, code, name, industries, price, change_pct,
                         score, reasons, signal_event_id)
                    VALUES %s
                    """,
                    values,
                    template=(
                        "(%s, %s, %s, %s::jsonb, %s, %s, %s, %s::jsonb, %s)"
                    ),
                )
        conn.commit()
        return len(values)
    except Exception as e:
        conn.rollback()
        log.warning("写入选股结果失败: %s", e)
        return 0
    finally:
        conn.close()


def list_items(run_id: int) -> list[dict]:
    """某次运行的结果明细（评分降序，空分最后，同分按代码升序）。"""
    _ensure_tables()
    conn = _get_pg_conn()
    if conn is None:
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT {_ITEM_COLS}
                  FROM screening_item
                 WHERE run_id = %s
                 ORDER BY score DESC NULLS LAST, code
                """,
                (int(run_id),),
            )
            rows = cur.fetchall()
    except Exception as e:
        log.warning("读取选股结果失败: %s", e)
        return []
    finally:
        conn.close()
    return [_row_to_item(row) for row in rows]
