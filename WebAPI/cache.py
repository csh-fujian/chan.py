# -*- coding: utf-8 -*-
"""
稳定前缀缓存模块 — design.md D8 缓存边界。

Spike 结论（任务 3.2）：
  open-source CChan 的 trigger_load 支持向已有实例追加新K线，但无法从
  「缓存前缀」恢复计算状态（chan_dump_pickle 是完整状态的序列化，无法
  只恢复稳定前缀部分）。因此退化为「全量重算 + 仅缓存已确认前缀去重」方案：
  - 每次请求仍全量计算 CChan
  - 计算完成后提取稳定前缀（is_sure==True的元素）
  - 与缓存对比：若稳定前缀的时间戳未变，说明已确认部分相同，缓存命中
  - 缓存命中时可以返回缓存中的 JSON 而非重新序列化（但计算仍需全量执行）

缓存表: chan_stable_prefix
键: (code, kl_type)
值: 已确认笔/线段/中枢/买卖点的序列化 JSON + 最后已确认时间戳
"""

import json
import os
from typing import Any, Dict, Optional, Tuple

from ChanAnalyse.Common.CEnum import KL_TYPE


class ChanCache:
    """缠论结果缓存 — 以 PG 表 chan_stable_prefix 为存储后端。

    若 PG 不可用则自动降级为无缓存模式（每次全量计算+序列化）。

    Usage:
        cache = ChanCache(pg_dsn=os.environ.get("PG_DSN"))
        hit, cached = cache.get(code, kl_type)
        if hit:
            return cached
        result = serialize_chan(chan, kl_type)
        cache.set(code, kl_type, result)
    """

    def __init__(self, pg_dsn: Optional[str] = None):
        self.pg_dsn = pg_dsn
        self._conn = None
        self._ensure_cols()

    def _ensure_cols(self) -> None:
        """惰性 DDL：klines_json/pattern_json 列（完整响应体短路缓存）。

        2026-11-29 新增：22 种形态检测让单股 /api/klines 涨到 10~15 秒，
        超过前端 15 秒超时。形态结果与缠论结构同源同版本，一并缓存后
        命中时无需重算。失败静默（无此两列时 get 返回未命中，走全量路径）。
        """
        if not self.pg_dsn:
            return
        try:
            import psycopg2
            conn = psycopg2.connect(self.pg_dsn)
            with conn.cursor() as cur:
                cur.execute(
                    """SELECT column_name
                         FROM information_schema.columns
                        WHERE table_schema = current_schema()
                          AND table_name = 'chan_stable_prefix'"""
                )
                existing_cols = {r[0] for r in cur.fetchall()}
                for col, col_type in (
                    ("klines_json", "JSONB"),
                    ("pattern_json", "JSONB"),
                    ("kline_last_ts", "BIGINT"),
                ):
                    if col not in existing_cols:
                        cur.execute(
                            f"ALTER TABLE chan_stable_prefix "
                            f"ADD COLUMN IF NOT EXISTS {col} {col_type}"
                        )
            conn.commit()
            conn.close()
        except Exception:
            pass

    def _ensure_conn(self) -> bool:
        """建立 PG 连接（启用 autocommit 防止只读查询滞留 idle in transaction），失败返回 False。"""
        if self._conn is not None and not getattr(self._conn, "closed", 0):
            return True
        self._conn = None
        if not self.pg_dsn:
            return False
        try:
            import psycopg2
            conn = psycopg2.connect(self.pg_dsn)
            conn.autocommit = True
            self._conn = conn
            return True
        except Exception:
            return False

    def get(self, code: str, kl_type: KL_TYPE,
            fingerprint: Optional[str] = None,
            kline_last_ts: Optional[int] = None
            ) -> Tuple[bool, Optional[Dict[str, Any]]]:
        """查询缓存。

        参数:
            fingerprint: 当前买卖点配置的指纹。为 None 时跳过指纹校验
                （兼容尚无配置上下文的只读调用方）；提供时，与缓存行中
                记录的指纹不一致即视为未命中——否则切档位后会直接返回
                旧口径的 JSON，表现为「改了配置但输出没变」。
            kline_last_ts: 当前 DuckDB 里该股该周期最新 K 线的时间戳（毫秒）。
                提供时与缓存行 kline_last_ts 比对——不等即未命中（新 K 线
                落库后缠论结构/形态都可能变化，缓存必须失效）。为 None 时
                跳过该校验（DuckDB 不可读时不因数据层故障拒绝缓存）。

        Returns:
            (True, data_dict) — 缓存命中，data_dict 就是 API 返回体
            (False, None) — 缓存未命中或 PG 不可用
        """
        if not self._ensure_conn():
            return False, None
        try:
            with self._conn.cursor() as cur:
                cur.execute(
                    """SELECT last_sure_ts, bi_json, seg_json, zs_json,
                              seg_zs_json, bsp_json, config_fingerprint,
                              klines_json, pattern_json, kline_last_ts
                       FROM chan_stable_prefix
                       WHERE code=%s AND kl_type=%s""",
                    (code, kl_type.name),
                )
                row = cur.fetchone()
                if row is None:
                    return False, None
                (last_sure_ts, bi_json, seg_json, zs_json,
                 seg_zs_json, bsp_json, cached_fp,
                 klines_json, pattern_json, cached_kl_ts) = row
                if fingerprint is not None and cached_fp != fingerprint:
                    return False, None
                if kline_last_ts is not None and cached_kl_ts != kline_last_ts:
                    return False, None
                # 完整响应体短路（2026-11-29）：klines/pattern 与缠论结构同源
                # （同一 DuckDB 快照 + 同一形态检测版本），一并缓存后命中时
                # 无需重算 17 秒的形态检测。klines_json 为 NULL 的存量行
                # 视为未命中（走旧全量路径，回写时补上）。
                if klines_json is None or pattern_json is None:
                    return False, None
                return True, {
                    "last_sure_ts": last_sure_ts,
                    "bi": bi_json,
                    "seg": seg_json,
                    "zs": zs_json,
                    "seg_zs": seg_zs_json,
                    "bsp": bsp_json,
                    "klines": klines_json,
                    "pattern": pattern_json,
                }
        except Exception:
            if getattr(self._conn, "closed", 0):
                self._conn = None
            return False, None

    def set(self, code: str, kl_type: KL_TYPE, result: Dict[str, Any],
            fingerprint: Optional[str] = None,
            kline_last_ts: Optional[int] = None) -> None:
        """写入缓存（upsert）。"""
        if not self._ensure_conn():
            return
        # 计算稳定前缀的最后时间戳（最后一个 is_sure 元素）
        last_sure_ts = 0
        for key in ("bi", "seg"):
            items = result.get(key, [])
            for item in reversed(items):
                if item.get("is_sure"):
                    last_sure_ts = max(last_sure_ts, item["end"]["t"])
                    break

        try:
            with self._conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO chan_stable_prefix
                          (code, kl_type, last_sure_ts, bi_json, seg_json,
                           zs_json, seg_zs_json, bsp_json, config_fingerprint,
                           klines_json, pattern_json, kline_last_ts)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                       ON CONFLICT (code, kl_type) DO UPDATE SET
                          last_sure_ts = EXCLUDED.last_sure_ts,
                          bi_json = EXCLUDED.bi_json,
                          seg_json = EXCLUDED.seg_json,
                          zs_json = EXCLUDED.zs_json,
                          seg_zs_json = EXCLUDED.seg_zs_json,
                          bsp_json = EXCLUDED.bsp_json,
                          config_fingerprint = EXCLUDED.config_fingerprint,
                          klines_json = EXCLUDED.klines_json,
                          pattern_json = EXCLUDED.pattern_json,
                          kline_last_ts = EXCLUDED.kline_last_ts""",
                    (
                        code,
                        kl_type.name,
                        last_sure_ts,
                        json.dumps(result.get("bi", []), ensure_ascii=False),
                        json.dumps(result.get("seg", []), ensure_ascii=False),
                        json.dumps(result.get("zs", []), ensure_ascii=False),
                        json.dumps(result.get("seg_zs", []), ensure_ascii=False),
                        json.dumps(result.get("bsp", []), ensure_ascii=False),
                        fingerprint,
                        json.dumps(result.get("klines", []), ensure_ascii=False),
                        json.dumps(result.get("pattern", []), ensure_ascii=False),
                        kline_last_ts,
                    ),
                )
            if not getattr(self._conn, "autocommit", False):
                self._conn.commit()
        except Exception:
            # 缓存写入失败不应影响请求响应
            if getattr(self._conn, "closed", 0):
                self._conn = None
            pass

    def close(self):
        """关闭 PG 连接。"""
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None


# 模块级单例
_chan_cache: Optional[ChanCache] = None


def get_chan_cache() -> ChanCache:
    """获取缓存实例（懒初始化）。"""
    global _chan_cache
    if _chan_cache is None:
        pg_dsn = os.environ.get("PG_DSN")
        _chan_cache = ChanCache(pg_dsn=pg_dsn)
    return _chan_cache