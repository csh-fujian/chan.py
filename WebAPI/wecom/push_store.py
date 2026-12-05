# -*- coding: utf-8 -*-
"""
企微定时推送 DAO — push_task / push_log / push_signal_snapshot（design §9.4、§10.4）。

连接约定与 wecom 其他 store 一致：强依赖 PG，PG_DSN 未配置或不可达直接 503，
不做内存回退；惰性建表 + 原生 SQL（psycopg2）。

核心职责：
    - 推送任务 CRUD（种子任务 market_open 09:26 / market_close 17:00）
    - 推送日志落库（同一任务同一天 status='ok' 只保留一行）
    - 「较昨日新增」信号快照差分：引擎表无法回答"今天新出了什么"，因此推送层
      每天保存一份稳定键集合，次日与之相减。

信号键口径（design §10.4）：
    - 买卖点：``code|kl_type|bsp_date|types``（types 为多类型时的逗号拼接）
    - 形态：  ``code|kl_type|pattern_type|pre_time|outcome``
      但本基线 pattern_signal / query_patterns **没有** pre_time 与 outcome
      字段，因此回退为 ``code|kl_type|pattern_type|pattern_date``。回退键不含
      outcome，无法判断翻转，``diff_signals`` 对这类键恒返回空翻转列表；等
      后续 predict/outcome 字段落地后自动切回完整键格式。
"""

from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Any, Optional

from fastapi import HTTPException

from ..config import PG_DSN

log = logging.getLogger("wecom.push_store")

_TASK_COLS = (
    "id, key, name, time, trading_day_only, target, params, enabled, "
    "last_run_at, last_status"
)
_LOG_COLS = "id, task_id, task_date, content, status, detail, created_at"

# 种子任务（与 update-win.sql 一致；params 只放渲染器可调项）
_SEED_TASKS = (
    ("market_open", "开盘速览", "09:26"),
    ("market_close", "收盘速览", "17:00"),
)

_DDL = (
    """
    CREATE TABLE IF NOT EXISTS push_task (
        id          SERIAL PRIMARY KEY,
        key         VARCHAR NOT NULL UNIQUE,
        name        VARCHAR NOT NULL,
        time        VARCHAR NOT NULL,
        trading_day_only BOOLEAN NOT NULL DEFAULT TRUE,
        target      VARCHAR NOT NULL DEFAULT 'group_webhook',
        params      JSONB NOT NULL DEFAULT '{}',
        enabled     BOOLEAN NOT NULL DEFAULT TRUE,
        last_run_at TIMESTAMPTZ,
        last_status VARCHAR
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS push_log (
        id          SERIAL PRIMARY KEY,
        task_id     INTEGER NOT NULL REFERENCES push_task(id),
        task_date   DATE NOT NULL,
        content     TEXT,
        status      VARCHAR NOT NULL,
        detail      TEXT,
        created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS uq_push_log_task_ok
        ON push_log (task_id, task_date) WHERE status = 'ok'
    """,
    """
    CREATE TABLE IF NOT EXISTS push_signal_snapshot (
        task_date  DATE NOT NULL,
        kind       VARCHAR NOT NULL,
        sig_key    VARCHAR NOT NULL,
        PRIMARY KEY (task_date, kind, sig_key)
    )
    """,
)

_SEED_SQL = """
INSERT INTO push_task (key, name, time, trading_day_only, target, params, enabled)
VALUES (%s, %s, %s, TRUE, 'group_webhook', '{}'::jsonb, TRUE)
ON CONFLICT (key) DO NOTHING
"""


def _get_pg_conn():
    """获取 PG 连接；PG_DSN 未配置或不可达抛 503（无内存回退）。"""
    if not PG_DSN:
        raise HTTPException(status_code=503, detail="数据库暂时不可用，请稍后重试")
    import psycopg2

    try:
        return psycopg2.connect(PG_DSN)
    except psycopg2.OperationalError as e:
        log.warning("PG 不可达: %s", e)
        raise HTTPException(
            status_code=503, detail="数据库暂时不可用，请稍后重试"
        ) from e


def _ensure_tables() -> None:
    """惰性建表 + 补齐种子任务（与 update-win.sql 幂等 DDL 一致）。"""
    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            for sql in _DDL:
                cur.execute(sql)
            for key, name, hhmm in _SEED_TASKS:
                cur.execute(_SEED_SQL, (key, name, hhmm))
        conn.commit()
    finally:
        conn.close()


# ---- 行转换 ----

def _ms_epoch(dt) -> Optional[int]:
    """TIMESTAMPTZ → 毫秒 epoch。"""
    if dt is None:
        return None
    return int(dt.timestamp() * 1000)


def _row_to_task(row: tuple) -> dict[str, Any]:
    (
        task_id,
        key,
        name,
        hhmm,
        trading_day_only,
        target,
        params,
        enabled,
        last_run_at,
        last_status,
    ) = row
    return {
        "id": task_id,
        "key": key,
        "name": name,
        "time": hhmm,
        "trading_day_only": trading_day_only,
        "target": target,
        "params": params or {},
        "enabled": enabled,
        "last_run_at": _ms_epoch(last_run_at),
        "last_status": last_status,
    }


def _row_to_log(row: tuple) -> dict[str, Any]:
    (
        log_id,
        task_id,
        task_date,
        content,
        status,
        detail,
        created_at,
    ) = row
    return {
        "id": log_id,
        "task_id": task_id,
        "task_date": task_date.isoformat() if hasattr(task_date, "isoformat") else str(task_date),
        "content": content,
        "status": status,
        "detail": detail,
        "created_at": _ms_epoch(created_at),
    }


def _json_or_none(value):
    if value is None:
        return None
    from psycopg2.extras import Json

    return Json(value)


# ---- 任务 ----

def list_tasks() -> list[dict[str, Any]]:
    """全部推送任务，按时间点、id 排序。"""
    _ensure_tables()
    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_TASK_COLS} FROM push_task ORDER BY time, id"
            )
            rows = cur.fetchall()
        return [_row_to_task(r) for r in rows]
    finally:
        conn.close()


def get_task(task_id: int) -> Optional[dict[str, Any]]:
    """按 id 取任务；不存在返回 None。"""
    _ensure_tables()
    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_TASK_COLS} FROM push_task WHERE id = %s", (task_id,)
            )
            row = cur.fetchone()
        return _row_to_task(row) if row else None
    finally:
        conn.close()


def get_task_by_key(key: str) -> Optional[dict[str, Any]]:
    """按唯一键 key 取任务；不存在返回 None（POST 查重用）。"""
    _ensure_tables()
    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"SELECT {_TASK_COLS} FROM push_task WHERE key = %s", (key,)
            )
            row = cur.fetchone()
        return _row_to_task(row) if row else None
    finally:
        conn.close()


def upsert_task(
    key: str,
    name: str,
    time: str,
    trading_day_only: bool = True,
    target: str = "group_webhook",
    params: Optional[dict] = None,
    enabled: bool = True,
    task_id: Optional[int] = None,
) -> dict[str, Any]:
    """新建或更新任务并返回。

    默认按唯一键 ``key`` upsert；传入 ``task_id`` 时改为按 id 更新（管理接口
    PUT /push-tasks/{id} 用），id 不存在则抛 ValueError。
    """
    _ensure_tables()
    params = params or {}
    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            if task_id is not None:
                cur.execute(
                    f"""UPDATE push_task
                        SET key=%s, name=%s, time=%s, trading_day_only=%s,
                            target=%s, params=%s, enabled=%s
                        WHERE id=%s
                        RETURNING {_TASK_COLS}""",
                    (
                        key,
                        name,
                        time,
                        trading_day_only,
                        target,
                        _json_or_none(params),
                        enabled,
                        task_id,
                    ),
                )
                row = cur.fetchone()
                if row is None:
                    conn.rollback()
                    raise ValueError("push_task not found: %s" % task_id)
            else:
                cur.execute(
                    f"""INSERT INTO push_task
                            (key, name, time, trading_day_only, target, params, enabled)
                        VALUES (%s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (key) DO UPDATE SET
                            name = EXCLUDED.name,
                            time = EXCLUDED.time,
                            trading_day_only = EXCLUDED.trading_day_only,
                            target = EXCLUDED.target,
                            params = EXCLUDED.params,
                            enabled = EXCLUDED.enabled
                        RETURNING {_TASK_COLS}""",
                    (
                        key,
                        name,
                        time,
                        trading_day_only,
                        target,
                        _json_or_none(params),
                        enabled,
                    ),
                )
                row = cur.fetchone()
        conn.commit()
        return _row_to_task(row)
    finally:
        conn.close()


def delete_task(task_id: int) -> bool:
    """删除任务及其日志；返回是否删到行。"""
    _ensure_tables()
    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM push_log WHERE task_id = %s", (task_id,))
            cur.execute("DELETE FROM push_task WHERE id = %s", (task_id,))
            deleted = cur.rowcount > 0
        conn.commit()
        return deleted
    finally:
        conn.close()


def set_task_enabled(task_id: int, enabled: bool) -> bool:
    """启停任务；返回是否命中。"""
    _ensure_tables()
    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE push_task SET enabled = %s WHERE id = %s",
                (bool(enabled), task_id),
            )
            hit = cur.rowcount > 0
        conn.commit()
        return hit
    finally:
        conn.close()


def mark_task_run(task_id: int, status: str) -> bool:
    """记录任务最近一次发送尝试：``last_run_at=now()``、``last_status=status``。

    status 取 ``ok`` / ``skipped`` / ``error``（与 push_log 一致）；后台状态页
    直接读这两列。返回是否命中任务行。
    """
    _ensure_tables()
    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """UPDATE push_task
                   SET last_run_at = NOW(), last_status = %s
                   WHERE id = %s""",
                (status, task_id),
            )
            hit = cur.rowcount > 0
        conn.commit()
        return hit
    finally:
        conn.close()


# ---- 日志 ----

def already_ok_today(task_id: int, task_date: Optional[date] = None) -> bool:
    """该任务在当天是否已有 status='ok' 的推送（成功只发一次）。"""
    _ensure_tables()
    day = task_date or date.today()
    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT 1 FROM push_log
                   WHERE task_id = %s AND task_date = %s AND status = 'ok'
                   LIMIT 1""",
                (task_id, day),
            )
            return cur.fetchone() is not None
    finally:
        conn.close()


def append_log(
    task_id: int,
    task_date: date,
    content: Optional[str],
    status: str,
    detail: Optional[str] = None,
) -> dict[str, Any]:
    """落一条推送日志。

    同一 (task_id, task_date) 已有 ok 行时，再次写 ok 不报错也不新增：
    依赖部分唯一索引 uq_push_log_task_ok + ``ON CONFLICT DO NOTHING``，
    随后回读既有行返回（发送成功只留一条记录）。skipped/error 可重复记录。
    """
    _ensure_tables()
    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""INSERT INTO push_log (task_id, task_date, content, status, detail)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (task_id, task_date) WHERE status = 'ok'
                    DO NOTHING
                    RETURNING {_LOG_COLS}""",
                (task_id, task_date, content, status, detail),
            )
            row = cur.fetchone()
            if row is None:
                # 仅 ok 冲突会走到这里；回读既有成功行
                cur.execute(
                    f"""SELECT {_LOG_COLS} FROM push_log
                        WHERE task_id = %s AND task_date = %s AND status = 'ok'
                        LIMIT 1""",
                    (task_id, task_date),
                )
                row = cur.fetchone()
                if row is None:
                    raise RuntimeError("push_log insert/conflict readback failed")
        conn.commit()
        return _row_to_log(row)
    finally:
        conn.close()


def list_logs(task_id: int, limit: int = 10) -> list[dict[str, Any]]:
    """某任务最近的推送日志（created_at 倒序，管理页日志抽屉用）。"""
    _ensure_tables()
    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""SELECT {_LOG_COLS} FROM push_log
                    WHERE task_id = %s
                    ORDER BY created_at DESC, id DESC
                    LIMIT %s""",
                (task_id, int(limit)),
            )
            rows = cur.fetchall()
        return [_row_to_log(r) for r in rows]
    finally:
        conn.close()


# ---- 信号快照与差分 ----

def _as_text(value: Any) -> str:
    """字段值转稳定文本（日期用 isoformat）。"""
    if value is None:
        return ""
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def _bsp_key(item: dict) -> Optional[str]:
    """买卖点稳定键：code|kl_type|bsp_date|types。"""
    code = item.get("code")
    if not code:
        return None
    types = item.get("bsp_type")
    if isinstance(types, (list, tuple, set)):
        types = ",".join(sorted(str(t) for t in types))
    return "|".join(
        (
            _as_text(code),
            _as_text(item.get("kl_type")),
            _as_text(item.get("bsp_date")),
            _as_text(types),
        )
    )


def _pattern_key(item: dict) -> Optional[str]:
    """形态稳定键。

    优先完整格式 ``code|kl_type|type|pre_time|outcome``；本基线无 pre_time /
    outcome（详见模块 docstring），回退到 ``code|kl_type|type|pattern_date``。
    """
    code = item.get("code")
    if not code:
        return None
    detail = item.get("detail") if isinstance(item.get("detail"), dict) else {}
    pre_time = (
        item.get("pre_time")
        or item.get("pre_time_key")
        or item.get("confirm_time_key")
    )
    outcome = (
        item.get("outcome")
        or item.get("predict")
        or detail.get("outcome")
        or detail.get("predict")
    )
    if pre_time is not None and outcome is not None:
        return "|".join(
            (
                _as_text(code),
                _as_text(item.get("kl_type")),
                _as_text(item.get("pattern_type")),
                _as_text(pre_time),
                _as_text(outcome),
            )
        )
    pattern_date = (
        item.get("pattern_date")
        or item.get("date")
        or item.get("bsp_date")
    )
    return "|".join(
        (
            _as_text(code),
            _as_text(item.get("kl_type")),
            _as_text(item.get("pattern_type")),
            _as_text(pattern_date),
        )
    )


def _fetch_all(query, page_size: int = 500, **kwargs) -> list[dict]:
    """按 page 翻页取全量 items（查询失败由调用方处理/上抛）。"""
    items: list[dict] = []
    page = 1
    while True:
        res = query(page=page, page_size=page_size, **kwargs) or {}
        batch = res.get("items") or []
        items.extend(batch)
        total = res.get("total")
        if not batch or total is None or len(items) >= int(total):
            break
        page += 1
    return items


def _pg_available() -> bool:
    """探测 PG 是否可用。

    bsp_store / pattern_store 在 PG 不可达时会**静默降级为空列表**（不抛异常），
    单看 ``items=[]`` 无法区分「真的没有信号」与「数据源失败」。快照差分必须
    区分二者，否则一次瞬时故障会写空基线、次日把所有信号误报为新增。
    """
    from ..config import PG_DSN

    if not PG_DSN:
        return False
    import psycopg2

    try:
        conn = psycopg2.connect(PG_DSN)
        conn.close()
        return True
    except Exception as e:
        log.warning("快照采集前 PG 探测失败: %s", e)
        return False


def collect_signal_keys(
    days: int = 10,
    today: Optional[date] = None,
    with_status: bool = False,
):
    """取近 days 天的买卖点/形态稳定键集合。

    默认返回 ``{"bsp": set, "pattern": set}``；``with_status=True`` 时返回
    ``(keys, failed_kinds)``，失败类集合用于驱动层**跳过该类的快照写入与差分**。

    买卖点来自 ``bsp_store.query_bsp``（全部类型、不筛确认状态）；形态来自
    ``pattern_store.query_patterns``。日期范围按日历日近似"近 N 个交易日"，
    用于快照差分已足够。任一数据源失败时保留另一类键（不互相阻塞）。

    失败判定：PG 探测失败 → 两类都算失败（两个 store 都会静默降级为空）；
    查询抛异常 → 该类失败。PG 正常但结果为空是合法空集，不算失败。
    """
    day = today or date.today()
    out: dict[str, set[str]] = {"bsp": set(), "pattern": set()}
    failed: set[str] = set()

    if not _pg_available():
        failed.update(("bsp", "pattern"))
        return (out, failed) if with_status else out

    date_from = (day - timedelta(days=days)).isoformat()
    date_to = day.isoformat()

    from ..bsp_store import query_bsp
    from ..pattern_store import query_patterns

    try:
        rows = _fetch_all(
            query_bsp,
            date_from=date_from,
            date_to=date_to,
        )
        out["bsp"] = {k for k in (_bsp_key(r) for r in rows) if k}
    except Exception as e:  # 单源失败不阻塞另一类
        log.warning("collect bsp signal keys failed: %s", e)
        failed.add("bsp")

    try:
        rows = _fetch_all(
            query_patterns,
            date_from=date_from,
            date_to=date_to,
        )
        out["pattern"] = {k for k in (_pattern_key(r) for r in rows) if k}
    except Exception as e:
        log.warning("collect pattern signal keys failed: %s", e)
        failed.add("pattern")

    return (out, failed) if with_status else out


def _split_pattern_key(sig_key: str) -> tuple[Optional[str], Optional[str]]:
    """拆完整形态键为 (base, outcome)；回退键（4 段）返回 (None, None)。"""
    parts = sig_key.split("|")
    if len(parts) >= 5:
        return "|".join(parts[:-1]), parts[-1]
    return None, None


def _load_snapshot(
    cur, task_date: date, kinds: set[str]
) -> tuple[dict[str, Optional[date]], dict[str, set[str]]]:
    """按 kind 各取 task_date 之前最近一份快照。

    不能对全部选中类取同一个 MAX(task_date)：某类某日采集失败时当日不写该类
    快照（见 collect_signal_keys / diff_signals 的失败剔除），共用 MAX 会把这
    个「缺类日」当成该类基线，次日把该类全部信号误报为「较昨日新增」。

    返回 ``({kind: 基线日期或 None}, {kind: 键集合})``；某类从未写过快照时日期
    为 None、集合为空。
    """
    baseline: dict[str, Optional[date]] = {}
    keys: dict[str, set[str]] = {kind: set() for kind in kinds}
    for kind in sorted(kinds):
        cur.execute(
            """SELECT MAX(task_date) FROM push_signal_snapshot
               WHERE task_date < %s AND kind = %s""",
            (task_date, kind),
        )
        prev = cur.fetchone()[0]
        baseline[kind] = prev
        if prev is None:
            continue
        cur.execute(
            """SELECT sig_key FROM push_signal_snapshot
               WHERE task_date = %s AND kind = %s""",
            (prev, kind),
        )
        keys[kind] = {row[0] for row in cur.fetchall()}
    return baseline, keys


def diff_signals(
    today_keys: dict[str, set[str]],
    today_date: Optional[date] = None,
    kinds: Optional[set[str]] = None,
) -> dict[str, Any]:
    """与上一份快照差分并写入今日快照（可限定 kind）。

    返回 ``{"new_bsp": [键...], "flipped_patterns": [{...}], "has_baseline": bool}``：
      - new_bsp：今日有、上一份快照没有的买卖点键
      - flipped_patterns：同一形态基键（去掉 outcome）在两份快照中 outcome
        不同；回退键（无 outcome）永不记为翻转
      - has_baseline：所有选中类是否都有各自最近一份基线（首日/某类首次 False）

    ``kinds`` 默认 ``{"bsp", "pattern"}``；只处理并写入选中的类。采集失败的数据源
    必须从 kinds 中剔除，否则空集会覆盖当日真实快照、污染次日差分。

    今日快照按 kind 先删后写，重跑同一天不会残留旧键；未选中的类保持原样。
    """
    _ensure_tables()
    day = today_date or date.today()
    selected = set(kinds) if kinds is not None else {"bsp", "pattern"}
    selected &= {"bsp", "pattern"}
    today_bsp = set(today_keys.get("bsp") or ()) if "bsp" in selected else set()
    today_pattern = (
        set(today_keys.get("pattern") or ()) if "pattern" in selected else set()
    )

    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            prev_days, prev = _load_snapshot(cur, day, selected)
            # 每类各自与自己的最近有效基线比较；全部选中类都有基线才算有基线
            # （首日/某类首次出现时仍标注「首次运行，无对比基线」）。
            has_baseline = bool(selected) and all(
                prev_days.get(kind) is not None for kind in selected
            )

            # 今日快照：按选中的 kind 先删后写（未选中的类不动）
            for kind in sorted(selected):
                cur.execute(
                    """DELETE FROM push_signal_snapshot
                       WHERE task_date = %s AND kind = %s""",
                    (day, kind),
                )
            rows = [("bsp", k) for k in sorted(today_bsp)]
            rows += [("pattern", k) for k in sorted(today_pattern)]
            if rows:
                from psycopg2.extras import execute_values

                execute_values(
                    cur,
                    """INSERT INTO push_signal_snapshot (task_date, kind, sig_key)
                       VALUES %s ON CONFLICT DO NOTHING""",
                    [(day, kind, key) for kind, key in rows],
                )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    new_bsp = sorted(today_bsp - prev.get("bsp", set())) if has_baseline else []

    prev_pattern_outcome: dict[str, str] = {}
    for key in prev.get("pattern", set()):
        base, outcome = _split_pattern_key(key)
        if base is not None:
            prev_pattern_outcome[base] = outcome

    flipped: list[dict[str, Any]] = []
    if has_baseline and "pattern" in selected:
        for key in sorted(today_pattern):
            base, outcome = _split_pattern_key(key)
            if base is None or base not in prev_pattern_outcome:
                continue
            old = prev_pattern_outcome[base]
            if old != outcome:
                parts = base.split("|")
                flipped.append(
                    {
                        "code": parts[0] if len(parts) > 0 else "",
                        "kl_type": parts[1] if len(parts) > 1 else "",
                        "pattern_type": parts[2] if len(parts) > 2 else "",
                        "from": old,
                        "to": outcome,
                        "key": base,
                    }
                )

    return {
        "new_bsp": new_bsp,
        "flipped_patterns": flipped,
        "has_baseline": has_baseline,
    }
