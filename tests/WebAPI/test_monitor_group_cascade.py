# -*- coding: utf-8 -*-
"""监控分组删除级联删除关联监控记录测试。"""

from __future__ import annotations

import os

import psycopg2
import pytest

from WebAPI import monitor_store


@pytest.mark.skipif(not os.environ.get("PG_DSN"), reason="PG_DSN not configured")
def test_monitor_group_fk_migrated_to_cascade_and_deletes_children():
    monitor_store._ensure_tables()
    conn = psycopg2.connect(os.environ["PG_DSN"])
    g1 = g2 = None
    m1_mon = m1_done = m2_mon = m_ung = None
    try:
        # 1) 验证外键约束已迁移为 ON DELETE CASCADE ('c')
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT c.confdeltype
                FROM pg_constraint c
                JOIN pg_attribute a
                  ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey)
                WHERE c.conrelid = 'monitor'::regclass
                  AND c.confrelid = 'monitor_group'::regclass
                  AND c.contype = 'f'
                  AND a.attname = 'group_id'
                """
            )
            deltypes = [r[0] for r in cur.fetchall()]
            assert deltypes == ["c"], f"Expected CASCADE ('c'), got {deltypes}"

        # 2) 创建两组测试分组与记录（含 monitoring、completed、归因、另一组、未分组）
        g1 = monitor_store.create_group("__test_cascade_g1__")
        g2 = monitor_store.create_group("__test_cascade_g2__")
        assert g1 is not None and g2 is not None

        m1_mon = monitor_store.create_monitor(
            code="sz.000001", kl_type="D", entry_price=10.0,
            monitor_start_time="2026-12-18 15:00:00", group_id=g1["id"],
        )
        m1_done = monitor_store.create_monitor(
            code="sz.000002", kl_type="D", entry_price=12.0,
            monitor_start_time="2026-12-17 15:00:00", group_id=g1["id"],
        )
        m2_mon = monitor_store.create_monitor(
            code="sh.600000", kl_type="D", entry_price=8.0,
            monitor_start_time="2026-12-18 15:00:00", group_id=g2["id"],
        )
        m_ung = monitor_store.create_monitor(
            code="sh.600036", kl_type="D", entry_price=35.0,
            monitor_start_time="2026-12-18 15:00:00", group_id=None,
        )
        assert all(x is not None for x in (m1_mon, m1_done, m2_mon, m_ung))

        with conn.cursor() as cur:
            cur.execute("UPDATE monitor SET status='completed' WHERE id=%s", (m1_done["id"],))
            cur.execute(
                """
                INSERT INTO monitor_attribution (monitor_id, reason_type, evidence)
                VALUES (%s, 'chan', 'cascade test')
                """,
                (m1_mon["id"],),
            )
        conn.commit()

        # 3) 删除 g1 → 级联删除 g1 下全部监控与归因；保留 g2 与未分组
        assert monitor_store.delete_group(g1["id"]) is True
        g1 = None

        with conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM monitor WHERE id IN (%s, %s, %s, %s)",
                (m1_mon["id"], m1_done["id"], m2_mon["id"], m_ung["id"]),
            )
            remaining = {r[0] for r in cur.fetchall()}
            assert remaining == {m2_mon["id"], m_ung["id"]}

            cur.execute(
                "SELECT COUNT(*) FROM monitor_attribution WHERE monitor_id = %s",
                (m1_mon["id"],),
            )
            assert cur.fetchone()[0] == 0
        # 释放 read 事务锁，避免阻塞下一行 _ensure_tables() 的 ALTER TABLE
        conn.commit()

        # 4) 删除不存在的分组返回 False
        assert monitor_store.delete_group(999999) is False
    finally:
        with conn.cursor() as cur:
            ids = [m["id"] for m in (m1_mon, m1_done, m2_mon, m_ung) if m is not None]
            if ids:
                cur.execute("DELETE FROM monitor WHERE id = ANY(%s)", (ids,))
            for g in (g1, g2):
                if g is not None:
                    cur.execute("DELETE FROM monitor_group WHERE id = %s", (g["id"],))
        conn.commit()
        conn.close()
