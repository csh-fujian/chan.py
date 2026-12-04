# -*- coding: utf-8 -*-
"""
Agent 配置 DAO — agent_config（registry 骨架的 DB 覆盖，design §8.1 / §9.3）。

load_agent_overrides() 返回 {key: {"name", "system_prompt", "enabled"}}，
由 agents 层与注册表合并（空 system_prompt 表示沿用注册表默认）。

本任务先用固定 5 key 清单补种子行；Task 4 起改为从 agents.registry 导入。

连接约定与 qa_store / session_store 一致：强依赖 PG——连接失败直接 503、
不做内存回退；惰性建表 + 原生 SQL（psycopg2）。
"""

import logging
from typing import Any

from fastapi import HTTPException

from ..config import PG_DSN

log = logging.getLogger("wecom.agent_store")

# 注册表 5 个固定 agent（design §8.1）；Task 4 改为从 registry 导入
_AGENT_SEEDS = (
    ("structure", "结构解读"),
    ("market", "市场扫描"),
    ("monitor", "监控与自选"),
    ("helper", "系统助手"),
    ("fallback", "兜底"),
)


def _get_pg_conn():
    """获取 PG 连接，PG_DSN 未配置或 PG 不可达时抛 503（无内存回退）。"""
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


def _ensure_tables():
    """惰性建表并按固定 key 补种子行（幂等）。"""
    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS agent_config (
                    key           VARCHAR PRIMARY KEY,
                    name          VARCHAR NOT NULL,
                    system_prompt TEXT NOT NULL,
                    enabled       BOOLEAN NOT NULL DEFAULT TRUE,
                    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            for key, name in _AGENT_SEEDS:
                cur.execute(
                    """INSERT INTO agent_config (key, name, system_prompt, enabled)
                       VALUES (%s, %s, '', TRUE)
                       ON CONFLICT (key) DO NOTHING""",
                    (key, name),
                )
        conn.commit()
    finally:
        conn.close()


def load_agent_overrides() -> dict[str, dict[str, Any]]:
    """全部 agent 的 DB 覆盖配置：{key: {name, system_prompt, enabled}}。"""
    _ensure_tables()
    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT key, name, system_prompt, enabled FROM agent_config ORDER BY key"
            )
            rows = cur.fetchall()
        return {
            key: {"name": name, "system_prompt": prompt, "enabled": enabled}
            for key, name, prompt, enabled in rows
        }
    finally:
        conn.close()


def upsert_agent(key: str, name: str, system_prompt: str, enabled: bool) -> None:
    """写入/覆盖单个 agent 配置（updated_at 同步刷新）。"""
    _ensure_tables()
    conn = _get_pg_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """INSERT INTO agent_config (key, name, system_prompt, enabled)
                   VALUES (%s, %s, %s, %s)
                   ON CONFLICT (key) DO UPDATE
                       SET name = EXCLUDED.name,
                           system_prompt = EXCLUDED.system_prompt,
                           enabled = EXCLUDED.enabled,
                           updated_at = NOW()""",
                (key, name, system_prompt, enabled),
            )
        conn.commit()
    finally:
        conn.close()
