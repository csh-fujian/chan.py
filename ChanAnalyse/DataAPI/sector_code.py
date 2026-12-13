# -*- coding: utf-8 -*-
"""板块代码归一（唯一实现）。

板块码在系统里有三种形态，散落在多处曾经各写一份，曾出现「服务层不
``upper()`` 导致 ``bk.bk0995`` 与 ``sector_daily.sector_code='BK0995'``
不是同一码空间」的问题（第二轮 review M3）。本模块是唯一实现：

- 裸码：``BK0995`` —— 写进 PG（``sector_structure.sector_code``）与
  ``sector_daily.sector_code``，两者同码空间；
- DuckDB ``kline.code``：``bk.BK0995`` —— 与个股 ``sh.000001`` 隔离；
- 东财 secid 前缀：``90.BK0995``（90 = 板块/概念）—— 只在采集入口出现。

**不做市场归一化**：``markets.normalize_code`` 会把板块码改写成
``US.BK0995``，``meta_sync.normalize_code`` 直接返回 ``None``，都不能用。
"""

from __future__ import annotations

#: DuckDB ``kline.code`` 的板块前缀（``bk.BK0995``）。
SECTOR_CODE_PREFIX = "bk."

#: 东财 secid 的板块前缀（``90.BK0995``）。
_EASTMONEY_SECTOR_PREFIX = "90."


def normalize_sector_code(raw) -> str:
    """任意形态 → 裸码 ``BK0995``（大写，无前缀）。

    >>> normalize_sector_code("BK0995")
    'BK0995'
    >>> normalize_sector_code("bk.BK0995")
    'BK0995'
    >>> normalize_sector_code("90.BK0995")
    'BK0995'
    >>> normalize_sector_code("bk0995")
    'BK0995'
    """
    text = str(raw).strip()
    lowered = text.lower()
    if lowered.startswith(SECTOR_CODE_PREFIX):
        text = text[len(SECTOR_CODE_PREFIX):]
    elif lowered.startswith(_EASTMONEY_SECTOR_PREFIX):
        text = text[len(_EASTMONEY_SECTOR_PREFIX):]
    return text.upper()


def sector_kline_code(raw) -> str:
    """任意形态 → DuckDB ``kline.code``（``bk.BK0995``）。"""
    return SECTOR_CODE_PREFIX + normalize_sector_code(raw)


def split_sector_code(raw) -> tuple[str, str]:
    """任意形态 → ``(bk.BK0995, BK0995)``。"""
    bare = normalize_sector_code(raw)
    return SECTOR_CODE_PREFIX + bare, bare


def exclude_sectors_sql(column: str = "code") -> str:
    """SQL 谓词：排除板块行（``bk.*``），用于共享 ``kline`` 表的个股枚举。

    板块 K 线落在同一张 ``kline`` 表（``bk.BK0995``），主键不冲突，但**所有
    不带 code 过滤的枚举**都会把板块当个股：``catch_up`` 的 ``list_stale_keys``
    会给板块跑个股补算并把买卖点写进 ``bsp_index``（计划明令禁止，会污染
    Phase 5 胜率统计）。这里是唯一谓词，调用方只拼列名。
    """
    return f"{column} NOT LIKE '{SECTOR_CODE_PREFIX}%'"
