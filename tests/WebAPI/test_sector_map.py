# -*- coding: utf-8 -*-
"""sector_map：多类型板块归属写入 ``stock_industry``（Phase 2 Task 2.5）。

覆盖两类关注点：

1. ``stock_store._ensure_tables`` 把 ``stock_industry`` 的主键从
   ``(code, industry_name)`` 迁到 ``UNIQUE (code, sector_type, industry_name)``，
   并补齐 ``sector_type/sector_code/source/updated_at`` 四列（幂等）；
2. 新入口 ``upsert_sector_map`` 按 ``(code, sector_type, industry_name)`` 幂等，
   与旧入口 ``upsert_industries``（整 code 替换，仅限 ``sector_type IS NULL`` 的旧行）
   互不干扰；
3. ``Data/sync_sector_map.py`` 只调 ``/hszg/*``（不碰 ``/hslt/sectors*``），
   成分股未知代码记 warning 跳过。

PG 用例需要 ``TEST_PG_DSN``，未设置时整条跳过；脚本层用例不触网、不连 PG。
"""

from __future__ import annotations

import importlib.util
import logging
import os
import sys
from pathlib import Path

import pytest

from tests.conftest import use_pg
from WebAPI import stock_store

TEST_PG_DSN = os.environ.get("TEST_PG_DSN")
pg_only = pytest.mark.skipif(not TEST_PG_DSN, reason="需要 TEST_PG_DSN")

ROOT = Path(__file__).resolve().parents[2]
LICENCE = "TEST-LICENCE-FAKE-0000"


def _load_script(name: str):
    """按文件路径加载 Data/ 下的脚本（不在包里，不能直接 import）。"""
    path = ROOT / "Data" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


class FakeMairui:
    """按路径返回预设响应；记录全部请求路径。"""

    def __init__(self, responses=None):
        self.responses = responses or {}
        self.paths = []

    def get(self, path, params=None, *, pro=False):
        self.paths.append(path)
        try:
            return self.responses[path]
        except KeyError:  # pragma: no cover - 测试自身错误
            raise AssertionError(f"未预期的麦蕊路径：{path}")


# ---------------------------------------------------------------------------
# PG 辅助
# ---------------------------------------------------------------------------


def _seed_stock(conn, code: str, name: str = "测试股") -> None:
    """在测试 schema 的 stock 表插入一行（满足 stock_industry 外键）。"""
    with conn.cursor() as cur:
        cur.execute(
            "INSERT INTO stock (code, name) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            (code, name),
        )


def _industry_columns(conn) -> dict[str, str]:
    """返回 ``stock_industry`` 的 列名 → is_nullable。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT column_name, is_nullable
            FROM information_schema.columns
            WHERE table_schema = current_schema()
              AND table_name = 'stock_industry'
            """
        )
        return {name: nullable for name, nullable in cur.fetchall()}


def _industry_constraints(conn, constraint_type: str) -> list[str]:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT constraint_name
            FROM information_schema.table_constraints
            WHERE table_schema = current_schema()
              AND table_name = 'stock_industry'
              AND constraint_type = %s
            """,
            (constraint_type,),
        )
        return [row[0] for row in cur.fetchall()]


def _industry_rows(conn, code: str) -> list[tuple]:
    """返回 (sector_type, industry_name, rank, sector_code)。"""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT sector_type, industry_name, rank, sector_code
            FROM stock_industry
            WHERE code = %s
            ORDER BY sector_type NULLS FIRST, industry_name
            """,
            (code,),
        )
        return cur.fetchall()


# ---------------------------------------------------------------------------
# 1. DDL：补列 + 主键迁移幂等
# ---------------------------------------------------------------------------


@pg_only
def test_ensure_tables_adds_new_columns_idempotently(pg_conn, monkeypatch):
    use_pg(monkeypatch, stock_store, pg_conn)

    # 连调两次：第二次不得因「列/约束已存在」报错（幂等）
    stock_store._ensure_tables()
    stock_store._ensure_tables()

    columns = _industry_columns(pg_conn)
    for name in ("sector_type", "sector_code", "source", "updated_at"):
        assert name in columns, f"stock_industry 缺少列 {name}"
        assert columns[name] == "YES", f"{name} 应为可空（旧行没有此值）"

    # 旧主键 (code, industry_name) 已迁移掉；新唯一约束存在
    assert _industry_constraints(pg_conn, "PRIMARY KEY") == []
    assert "uq_stock_industry_code_type_name" in _industry_constraints(
        pg_conn, "UNIQUE"
    )


# ---------------------------------------------------------------------------
# 2/3. upsert_sector_map：多类型共存 + 幂等
# ---------------------------------------------------------------------------


@pg_only
def test_migrates_legacy_primary_key_table(pg_conn, monkeypatch):
    """存量库（旧 PK ``(code, industry_name)``）→ DROP PK + 新 UNIQUE，旧行保留。

    新建库走 ``_SI_CREATE_DDL``（直接是新形态），因此上一条用例不再覆盖迁移
    分支；这里手工造一张 Phase 2 之前的旧表，验证 ``_SI_SECTOR_MAP_DDL`` 真正
    能把它迁过来，且旧 akshare 行（``sector_type IS NULL``）不丢。
    """
    from WebAPI import stock_store

    use_pg(monkeypatch, stock_store, pg_conn)
    stock_store._ensure_tables()  # 先建出 stock 表（外键依赖）
    _seed_stock(pg_conn, "sz.000001", "平安银行")
    with pg_conn.cursor() as cur:
        # 把 stock_industry 回退成 Phase 2 之前的形态（旧 PK）
        cur.execute("DROP TABLE stock_industry")
        cur.execute(
            """
            CREATE TABLE stock_industry (
                code          VARCHAR NOT NULL REFERENCES stock(code) ON DELETE CASCADE,
                industry_name VARCHAR NOT NULL,
                rank          INT NOT NULL DEFAULT 0,
                is_primary    BOOLEAN NOT NULL DEFAULT FALSE,
                PRIMARY KEY (code, industry_name)
            )
            """
        )
        cur.execute(
            "INSERT INTO stock_industry (code, industry_name, rank, is_primary) "
            "VALUES ('sz.000001', '银行', 1, TRUE)"
        )
    pg_conn.commit()

    stock_store._ensure_tables()
    stock_store._ensure_tables()  # 幂等：第二次不得报「约束已存在」

    assert _industry_constraints(pg_conn, "PRIMARY KEY") == []
    assert "uq_stock_industry_code_type_name" in _industry_constraints(
        pg_conn, "UNIQUE"
    )
    # 旧行仍在，sector_type/sector_code 为 NULL，rank/is_primary 原样
    assert _industry_rows(pg_conn, "sz.000001") == [(None, "银行", 1, None)]

    # 迁移后两条写入路径都能用
    stock_store.upsert_industries("sz.000001", [{"name": "金融", "rank": 2}])
    stock_store.upsert_sector_map(
        [
            {
                "code": "sz.000001",
                "sector_type": "gn",
                "industry_name": "概念X",
                "sector_code": "gn_x",
            }
        ]
    )
    names = {(row[0], row[1]) for row in _industry_rows(pg_conn, "sz.000001")}
    assert names == {(None, "金融"), ("gn", "概念X")}


@pg_only
def test_upsert_sector_map_keeps_multiple_types_for_same_code(pg_conn, monkeypatch):
    use_pg(monkeypatch, stock_store, pg_conn)
    stock_store._ensure_tables()
    _seed_stock(pg_conn, "sz.000001", "平安银行")

    written = stock_store.upsert_sector_map(
        [
            {
                "code": "sz.000001",
                "sector_type": "sw1",
                "industry_name": "A股-申万行业-银行",
                "sector_code": "sw_yh",
                "source": "mairui",
            },
            {
                "code": "sz.000001",
                "sector_type": "gn",
                "industry_name": "A股-概念板块-贬值受益",
                "sector_code": "gn_bzsy",
                "source": "mairui",
            },
        ]
    )
    assert written == 2

    rows = _industry_rows(pg_conn, "sz.000001")
    # 关键断言：同一 code 的 sw1 与 gn 两行都在（不再互相删除）
    assert len(rows) == 2
    assert {(r[0], r[1]) for r in rows} == {
        ("sw1", "A股-申万行业-银行"),
        ("gn", "A股-概念板块-贬值受益"),
    }


@pg_only
def test_upsert_sector_map_is_idempotent(pg_conn, monkeypatch):
    use_pg(monkeypatch, stock_store, pg_conn)
    stock_store._ensure_tables()
    _seed_stock(pg_conn, "sz.000001", "平安银行")

    def rows(sector_code: str):
        return [
            {
                "code": "sz.000001",
                "sector_type": "sw1",
                "industry_name": "A股-申万行业-银行",
                "sector_code": sector_code,
                "source": "mairui",
                "rank": 0,
                "is_primary": True,
            },
            {
                "code": "sz.000001",
                "sector_type": "gn",
                "industry_name": "A股-概念板块-贬值受益",
                "sector_code": "gn_bzsy",
                "source": "mairui",
            },
        ]

    assert stock_store.upsert_sector_map(rows("sw_old")) == 2
    # 同一 (code, sector_type, industry_name) 再写：只更新，不新增
    assert stock_store.upsert_sector_map(rows("sw_new")) == 2

    result = _industry_rows(pg_conn, "sz.000001")
    assert len(result) == 2
    sw1 = [r for r in result if r[0] == "sw1"]
    assert len(sw1) == 1
    assert sw1[0][3] == "sw_new"


# ---------------------------------------------------------------------------
# 4. 旧入口 upsert_industries：整 code 替换语义不变（只碰 sector_type IS NULL）
# ---------------------------------------------------------------------------


@pg_only
def test_legacy_upsert_industries_behavior_unchanged(pg_conn, monkeypatch):
    use_pg(monkeypatch, stock_store, pg_conn)
    stock_store._ensure_tables()
    _seed_stock(pg_conn, "sz.000001", "平安银行")

    # 先有一条新语义的板块行
    stock_store.upsert_sector_map(
        [
            {
                "code": "sz.000001",
                "sector_type": "sw1",
                "industry_name": "A股-申万行业-银行",
                "sector_code": "sw_yh",
                "source": "mairui",
            }
        ]
    )

    # 旧路径仍表现为「整体替换」：A → B
    stock_store.upsert_industries("sz.000001", [{"name": "行业A", "rank": 1}])
    stock_store.upsert_industries("sz.000001", [{"name": "行业B", "rank": 2}])

    rows = _industry_rows(pg_conn, "sz.000001")
    legacy = [(r[1], r[2]) for r in rows if r[0] is None]
    assert legacy == [("行业B", 2)], "旧路径应整 code 替换自己的行"
    # 新语义行不受旧路径删除影响
    assert any(r[0] == "sw1" and r[1] == "A股-申万行业-银行" for r in rows)


# ---------------------------------------------------------------------------
# 5. 成分股未知代码：warning 跳过，不中断、不写库
# ---------------------------------------------------------------------------


def test_unknown_code_is_skipped_with_warning(caplog):
    mod = _load_script("sync_sector_map")
    leaf = {"code": "gn_test", "name": "A股-概念板块-测试概念", "isleaf": 1}
    client = FakeMairui(
        {
            f"/hszg/gg/gn_test/{LICENCE}": [
                {"dm": "000001", "mc": "平安银行", "jys": "sz"},
                {"dm": "999999", "mc": "库外股", "jys": "sz"},
            ]
        }
    )
    written: list[dict] = []

    caplog.set_level(logging.WARNING, logger="sync_sector_map")
    stats = mod.collect_constituents(
        client,
        LICENCE,
        [leaf],
        known_codes={"sz.000001"},
        writer=lambda batch: written.extend(batch) or len(batch),
    )

    assert stats["skipped_unknown"] == 1
    assert [row["code"] for row in written] == ["sz.000001"]
    assert written[0]["sector_type"] == "gn"
    assert any("sz.999999" in rec.getMessage() for rec in caplog.records)


# ---------------------------------------------------------------------------
# 6. 只走 /hszg/*：不调已被实测否定的 /hslt/sectors*
# ---------------------------------------------------------------------------


def test_sectors_endpoint_uses_primary_market_name():
    mod = _load_script("sync_sector_map")
    client = FakeMairui(
        {
            f"/hszg/list/{LICENCE}": [
                {
                    "name": "A股-申万行业-银行",
                    "code": "sw_yh",
                    "level": 2,
                    "pcode": "swhy",
                    "isleaf": 1,
                },
                {
                    "name": "A股-概念板块-测试概念",
                    "code": "gn_test",
                    "level": 2,
                    "pcode": "gainianbankuai",
                    "isleaf": 1,
                },
            ],
            f"/hszg/gg/sw_yh/{LICENCE}": [
                {"dm": "000001", "mc": "平安银行", "jys": "sz"}
            ],
            f"/hszg/zg/000001/{LICENCE}": [
                {"code": "sw_yh", "name": "A股-申万行业-银行"},
                {"code": "gn_test", "name": "A股-概念板块-测试概念"},
            ],
        }
    )

    mod.run_tree(client, LICENCE)  # 树：/hszg/list/
    mod.collect_constituents(
        client,
        LICENCE,
        mod.leaves_of(mod.fetch_tree(client, LICENCE)),
        writer=lambda batch: len(batch),
    )
    mod.collect_reverse(
        client,
        LICENCE,
        ["sz.000001"],
        writer=lambda batch: len(batch),
    )

    assert client.paths, "应至少发出一次请求"
    # 全部只走 /hszg/*；被放弃的 /hslt/sectorslist、/hslt/primarylist、
    # /hslt/sectors/{一级市场板块名称} 一律不出现。
    assert all(path.startswith("/hszg/") for path in client.paths)
    assert not any("sectors" in path for path in client.paths)
    assert not any("primarylist" in path for path in client.paths)


def test_legacy_upsert_dedupes_duplicate_names(pg_conn, monkeypatch):
    """旧路径同一次输入含重名行业时只落一行。

    主键迁移为 UNIQUE(code, sector_type, industry_name) 后，旧行 sector_type 为
    NULL，而 PostgreSQL 的 UNIQUE 认为 NULL 互不相等 → ON CONFLICT 不再生效。
    若不显式去重，旧路径会从「去重」退化为「重复插入」。
    """
    from WebAPI import stock_store

    use_pg(monkeypatch, stock_store, pg_conn)
    stock_store._ensure_tables()
    _seed_stock(pg_conn, "sz.000001", "平安银行")

    stock_store.upsert_industries(
        "sz.000001",
        [
            {"name": "银行", "rank": 1, "is_primary": True},
            {"name": "银行", "rank": 2, "is_primary": False},
        ],
    )
    with pg_conn.cursor() as cur:
        cur.execute(
            "SELECT rank, is_primary FROM stock_industry "
            "WHERE code='sz.000001' AND industry_name='银行'"
        )
        rows = cur.fetchall()
    assert len(rows) == 1
    # 后到覆盖：迁移前第二条 INSERT 会触发 ON CONFLICT DO UPDATE，留下的
    # 是最后一条的 rank/is_primary（不是第一条）。
    assert rows[0] == (2, False)


@pg_only
def test_legacy_read_paths_ignore_sector_map_rows(pg_conn, monkeypatch):
    """sector_map 行不得污染既有读路径（钉住 review C2）。

    同一 code 同时有 akshare 旧行（rank 0/1）与 sector_map 行（rank 全 0）：
    - ``get_top_industries`` 仍返回 akshare 那两条；
    - ``_get_industries_for_code`` 不膨胀；
    - ``list_stocks(industry=...)`` 的 COUNT 不因 JOIN 重复而虚高。
    """
    from WebAPI import stock_store

    use_pg(monkeypatch, stock_store, pg_conn)
    stock_store._ensure_tables()
    _seed_stock(pg_conn, "sz.000001", "平安银行")

    # akshare 旧行（sector_type 为 NULL，rank 0/1）
    stock_store.upsert_industries(
        "sz.000001",
        [
            {"name": "银行", "rank": 0, "is_primary": True},
            {"name": "金融", "rank": 1, "is_primary": False},
        ],
    )
    # sector_map 行（rank 也是 0，若不过滤会顶掉 akshare）
    stock_store.upsert_sector_map(
        [
            {"code": "sz.000001", "sector_type": "sw1", "industry_name": "A股-申万行业-银行", "sector_code": "sw_yx", "rank": 0, "is_primary": True},
            {"code": "sz.000001", "sector_type": "gn", "industry_name": "概念X", "sector_code": "gn_x", "rank": 0, "is_primary": False},
            {"code": "sz.000001", "sector_type": "csrc", "industry_name": "证监会Y", "sector_code": "hangye_Y", "rank": 0, "is_primary": False},
        ]
    )

    top = stock_store.get_top_industries("sz.000001", 2)
    assert [row["name"] for row in top] == ["银行", "金融"]

    listed = stock_store._get_industries_for_code("sz.000001")
    assert sorted(row["name"] for row in listed) == ["金融", "银行"]

    page = stock_store.list_stocks(industry="银行", page=1, page_size=10)
    assert page["total"] == 1
    assert [item["code"] for item in page["items"]] == ["sz.000001"]


def test_upsert_sector_map_skips_ddl_when_ensure_false(monkeypatch):
    """``ensure=False`` 时不再执行惰性 DDL（钉住 review M4）。

    批量循环（1464 个板块节点）只应在第一批建表，否则变成上千次全量 DDL。
    """
    from WebAPI import stock_store

    calls: list[int] = []
    monkeypatch.setattr(stock_store, "_ensure_tables", lambda: calls.append(1))
    monkeypatch.setattr(stock_store, "_get_pg_conn", lambda: None)

    rows = [{"code": "sz.000001", "sector_type": "sw1", "industry_name": "银行"}]
    stock_store.upsert_sector_map(rows)
    assert len(calls) == 1
    stock_store.upsert_sector_map(rows, ensure=False)
    assert len(calls) == 1, "ensure=False 不应再跑 DDL"


# ---------------------------------------------------------------------------
# 7. 无 PG 也能跑的契约护栏（迁移 DDL 文本 / 变更记录一致）
# ---------------------------------------------------------------------------


def test_sector_map_migration_ddl_contract():
    """主键迁移的 DDL 文本必须同时含「DROP 旧 PK」和「新 UNIQUE」（钉住 M6）。

    这条不连 PG：``_ensure_tables`` 在默认门禁里是 skip 的（无 TEST_PG_DSN），
    迁移这条最危险的路径至少要有文本级护栏，防有人删掉 DO 块或改错约束名。
    """
    from WebAPI import stock_store

    ddl = stock_store._SI_SECTOR_MAP_DDL
    assert "DROP CONSTRAINT" in ddl
    assert "uq_stock_industry_code_type_name" in ddl
    assert "UNIQUE (code, sector_type, industry_name)" in ddl
    assert "information_schema.table_constraints" in ddl, "必须靠 information_schema 保证幂等"

    # 新建库直接按新形态建表：不能先建旧主键再让 DO 块 DROP（否则每次首建
    # 都要拿 ACCESS EXCLUSIVE 锁），且约束名必须与 DO 块一致（否则会多一条
    # 同名 UNIQUE）。
    create = stock_store._SI_CREATE_DDL
    assert "uq_stock_industry_code_type_name" in create
    assert "UNIQUE (code, sector_type, industry_name)" in create
    assert "PRIMARY KEY (code, industry_name)" not in create
    for column in ("sector_type", "sector_code", "source", "updated_at"):
        assert column in create

    # 四个新列都在补列清单里（存量库）
    alters = "\n".join(stock_store._SI_COLUMN_ALTERS)
    for column in ("sector_type", "sector_code", "source", "updated_at"):
        assert f"ADD COLUMN IF NOT EXISTS {column}" in alters

    # update-win.sql / init.sql 必须记录同一变更（CLAUDE.md：DDL 变更要留记录）
    sql = (ROOT / "WebAPI" / "update-win.sql").read_text(encoding="utf-8")
    assert "uq_stock_industry_code_type_name" in sql
    assert "sector_type" in sql
    assert "idx_si_type" in sql

    init_sql = (ROOT / "WebAPI" / "init.sql").read_text(encoding="utf-8")
    assert "uq_stock_industry_code_type_name" in init_sql
    assert "PRIMARY KEY (code, industry_name)" not in init_sql
