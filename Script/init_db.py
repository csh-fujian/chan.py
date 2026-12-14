#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""数据库结构初始化与校验（跨平台：macOS / Linux / Windows 通用）。

做四件事，全部幂等可重复执行：

1. **PG 表结构**：先按依赖顺序导入 ``stock_store`` / ``strategy_store`` 等
   （``monitor`` 的 FK 依赖 ``strategy_task``，全新库不能先导入 app），再导入
   ``WebAPI.app`` 补齐其余模块；随后对全部模块的 ``_ensure_tables()`` /
   ``ensure_tables()`` 逐个调用。惰性 DDL 才是真正的 schema 契约（见 CLAUDE.md）。
2. **DuckDB**：写模式打开 ``Data/kl_store.duckdb``，建 ``kline`` 表与索引；
   文件不存在时自动创建。
3. **交易日历**（``--calendar``）：调 ``trade_calendar.ensure_calendar()`` 把
   麦蕊年度日历落 PG。未配置 ``MAIRUI_LICENCE`` 时失败开放（只跳过联网，
   保留 PG 既有日历）。
4. **校验**（``--verify``）：关键表存在性 + 种子账号/角色数量 + DuckDB 行数。

本脚本不负责建库/建角色、也不执行 ``WebAPI/init.sql``：那两步由
``Script/init_mac.sh`` 用 ``psql`` 完成（``init.sql`` 含 RBAC 种子与
``chan_stable_prefix`` 等只在该文件里建的表）。

用法（在仓库根目录）：

    PG_DSN="host=127.0.0.1 port=5432 dbname=chan user=postgres password=postgres" \
    PYTHONPATH=. .venv/bin/python Script/init_db.py --calendar --verify

退出码：0 成功；1 有失败；2 明确要求 PG 但 PG 不可用。
"""

from __future__ import annotations

import argparse
import inspect
import os
import sys
import traceback

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

#: 初始化后必须存在的关键表（缺失即视为失败）。
#: 只列「建表分散在 init.sql / 惰性 DDL / update-*.sql 三处」的核心业务表，
#: 避免把可选功能表（预警、企微、组合等）也设成硬门槛。
_CRITICAL_TABLES = (
    "chan_user",
    "chan_user_permission",
    "app_user",
    "role",
    "permission",
    "role_permission",
    "stock",
    "stock_industry",
    "trade_calendar",
    "chan_stable_prefix",
    "chan_structure",
    "chan_snapshot",
    "bsp_index",
    "chan_config",
    "strategy",
    "strategy_signal",
    "sync_watermark",
    "sync_job",
    "watchlist_folder",
    "watchlist_item",
    "monitor",
    "qa_record",
    "user_setting",
    "llm_provider",
    "llm_usage",
    "notify_route",
    "notify_delivery",
    "task_run",
    "recompute_cursor",
)


def _say(msg: str) -> None:
    print(f"[init_db] {msg}")


def _warn(msg: str) -> None:
    print(f"[init_db] ⚠ {msg}", file=sys.stderr)


def _pg_dsn() -> str:
    from WebAPI.config import PG_DSN

    return (PG_DSN or "").strip()


def _pg_available() -> bool:
    dsn = _pg_dsn()
    if not dsn or dsn.lower() in ("none", "off", "0"):
        return False
    try:
        import psycopg2

        conn = psycopg2.connect(dsn)
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
        finally:
            conn.close()
        return True
    except Exception as exc:  # noqa: BLE001 - 这里只需要布尔结果
        _warn(f"PG 不可用：{exc}")
        return False


# ---------------------------------------------------------------------------
# PG 惰性 DDL
# ---------------------------------------------------------------------------
#: 导入顺序有依赖的 store：monitor_store 在导入时给 monitor 加
#: ``FK (task_id) REFERENCES strategy_task``，而 strategy_task 由 strategy_store
#: 建表。全新库上若先导入 WebAPI.app（其路由导入顺序会先到 monitor_store），
#: 建 FK 会报 ``relation "strategy_task" does not exist``。因此先按依赖顺序
#: 显式导入并建表，再导入 app 补齐其余模块。
_BOOTSTRAP_MODULES = (
    "WebAPI.stock_store",
    "WebAPI.strategy_store",
    "WebAPI.chan_config_store",
    "WebAPI.watchlist_store",
    "WebAPI.bsp_store",
    "WebAPI.monitor_store",
    "WebAPI.pattern_store",
    "WebAPI.qa_store",
    "WebAPI.llm_store",
    "WebAPI.llm_usage_store",
    "WebAPI.sector_structure_store",
    "WebAPI.alerts.alert_store",
    "WebAPI.data.health_store",
    "WebAPI.news.news_store",
    "WebAPI.notify.route_store",
    "WebAPI.portfolio.portfolio_store",
    "WebAPI.predictions.prediction_store",
    "WebAPI.review.review_store",
    "WebAPI.screening.screener_store",
    "WebAPI.signals.signal_store",
    "WebAPI.tasks.task_store",
    "WebAPI.wecom.identity",
    "WebAPI.wecom.settings",
    "WebAPI.wecom.session_store",
    "WebAPI.wecom.push_store",
    "WebAPI.wecom.agent_store",
)


def _zero_arg_ensure_functions(mod):
    """返回模块上可直接无参调用的建表函数 ``[(attr, fn), ...]``。"""
    out = []
    for attr in ("_ensure_tables", "ensure_tables"):
        fn = getattr(mod, attr, None)
        if not callable(fn):
            continue
        try:
            sig = inspect.signature(fn)
        except (TypeError, ValueError):
            continue
        # 只调用无必填位置参数的版本（trade_calendar._ensure_tables(conn)
        # 由 ensure_calendar 自己负责，不在此处重复）。
        required = [
            p
            for p in sig.parameters.values()
            if p.default is p.empty
            and p.kind
            in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        if required:
            continue
        out.append((attr, fn))
    return out


def ensure_pg_tables() -> bool:
    """按依赖顺序导入 store 并调用建表函数；返回是否全部成功。"""
    import importlib

    called = set()
    failures = []

    def call(label, fn):
        if id(fn) in called:
            return
        called.add(id(fn))
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 - 汇总所有失败再统一退出
            failures.append((label, exc))
            _warn(f"建表失败：{label}: {exc.__class__.__name__}: {exc}")

    # 1) 依赖顺序敏感的 store（模块导入时可能已自动建表，再调一次幂等）
    for name in _BOOTSTRAP_MODULES:
        try:
            mod = importlib.import_module(name)
        except Exception as exc:  # noqa: BLE001
            failures.append((name, exc))
            _warn(f"导入失败：{name}: {exc.__class__.__name__}: {exc}")
            continue
        for attr, fn in _zero_arg_ensure_functions(mod):
            call(f"{name}.{attr}", fn)

    # 2) 加载 app（其余 store / 路由），再扫一遍尚未调用过的建表函数
    try:
        import WebAPI.app  # noqa: F401
    except Exception as exc:  # noqa: BLE001
        failures.append(("WebAPI.app", exc))
        _warn(f"导入 WebAPI.app 失败：{exc.__class__.__name__}: {exc}")
    for name in sorted(sys.modules):
        mod = sys.modules.get(name)
        if mod is None or not name.startswith("WebAPI."):
            continue
        for attr, fn in _zero_arg_ensure_functions(mod):
            call(f"{name}.{attr}", fn)

    if failures:
        _warn(f"{len(failures)} 个建表/导入步骤失败（见上）")
        return False
    _say(f"PG 建表完成：{len(called)} 个函数全部成功")
    return True


# ---------------------------------------------------------------------------
# DuckDB
# ---------------------------------------------------------------------------
def ensure_duckdb(db_path: str) -> bool:
    """写模式打开 DuckDB 建表（首次自动建库）。"""
    parent = os.path.dirname(db_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    try:
        from ChanAnalyse.DataAPI.KLineStore import KLineStore

        with KLineStore(db_path):
            pass  # 构造函数在写模式下 _ensure_schema：建表 + 补列 + 建索引
    except Exception as exc:  # noqa: BLE001
        _warn(f"DuckDB 初始化失败（{db_path}）：{exc}")
        if "lock" in str(exc).lower() or "Conflicting" in str(exc):
            _warn("DuckDB 单文件只允许一个写进程：请先停掉后端/灌数进程再重跑")
        return False
    _say(f"DuckDB 就绪：{db_path}")
    return True


# ---------------------------------------------------------------------------
# 交易日历
# ---------------------------------------------------------------------------
def ensure_calendar() -> bool:
    """确保 PG 有可用交易日历；缺证书/接口失败时失败开放（返回 False 但不抛）。"""
    try:
        from ChanAnalyse.DataAPI import trade_calendar

        cal = trade_calendar.ensure_calendar()
    except Exception as exc:  # noqa: BLE001
        _warn(f"交易日历初始化异常（失败开放）：{exc}")
        return False
    if cal is None:
        _warn(
            "交易日历未落库：需要 PG_DSN 可连 + MAIRUI_LICENCE 可用。"
            "运行期会回退 exchange_calendars（功能不受阻，但 --check-gaps 范围变窄）"
        )
        return False
    sessions = list(cal.sessions())
    if not sessions:
        _warn("交易日历为空")
        return False
    _say(
        "交易日历就绪："
        f"{sessions[0].strftime('%Y-%m-%d')} ~ {sessions[-1].strftime('%Y-%m-%d')}"
        f"，共 {len(sessions)} 个交易日"
    )
    return True


# ---------------------------------------------------------------------------
# 校验
# ---------------------------------------------------------------------------
def verify(duckdb_path: str, pg_ok: bool | None = None) -> bool:
    ok = True

    if pg_ok is None:
        pg_ok = _pg_available()
    if pg_ok:
        import psycopg2

        conn = psycopg2.connect(_pg_dsn())
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT table_name FROM information_schema.tables "
                    "WHERE table_schema = current_schema()"
                )
                existing = {row[0] for row in cur.fetchall()}
                missing = [t for t in _CRITICAL_TABLES if t not in existing]
                if missing:
                    ok = False
                    _warn("PG 缺少关键表：" + ", ".join(missing))
                else:
                    _say(f"PG 关键表齐全（{len(_CRITICAL_TABLES)} 张）")

                for table in ("app_user", "chan_user", "role", "permission"):
                    if table in existing:
                        cur.execute(f"SELECT COUNT(*) FROM {table}")  # noqa: S608 - 固定白名单
                        _say(f"  PG.{table}: {cur.fetchone()[0]} 行")
        finally:
            conn.close()
    else:
        if _pg_dsn():
            _warn("PG 已配置但不可达：跳过 PG 校验")
            ok = False
        else:
            _warn("未配置 PG_DSN：跳过 PG 校验（仅校验 DuckDB）")

    try:
        import duckdb

        if not os.path.exists(duckdb_path):
            _warn(f"DuckDB 文件不存在：{duckdb_path}")
            return False
        conn = duckdb.connect(duckdb_path, read_only=True)
        try:
            tables = {row[0] for row in conn.execute("SHOW TABLES").fetchall()}
            if "kline" not in tables:
                _warn("DuckDB 缺少 kline 表")
                return False
            rows = conn.execute("SELECT COUNT(*) FROM kline").fetchone()[0]
            codes = conn.execute("SELECT COUNT(DISTINCT code) FROM kline").fetchone()[0]
            _say(f"DuckDB 就绪：kline {rows} 行 / {codes} 个标的")
        finally:
            conn.close()
    except Exception as exc:  # noqa: BLE001
        _warn(f"DuckDB 校验失败：{exc}")
        ok = False

    return ok


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------
def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="PG/DuckDB 结构初始化与校验（幂等）")
    parser.add_argument(
        "--duckdb",
        default=os.path.join(_ROOT, "Data", "kl_store.duckdb"),
        help="DuckDB 文件路径（默认 Data/kl_store.duckdb）",
    )
    parser.add_argument(
        "--ensure",
        action="store_true",
        help="执行建表（默认；可用 --no-ensure 关闭，例如只跑 --verify）",
    )
    parser.add_argument("--no-ensure", dest="ensure", action="store_false")
    parser.add_argument("--calendar", action="store_true", help="拉取/刷新交易日历（需麦蕊证书）")
    parser.add_argument("--verify", action="store_true", help="校验关键表与数据量")
    parser.add_argument(
        "--require-pg",
        action="store_true",
        help="PG 不可用时以退出码 2 失败（默认仅告警并跳过 PG 部分）",
    )
    args = parser.parse_args(argv)
    if not (args.ensure or args.calendar or args.verify):
        args.ensure = True  # 什么都不指定时做默认初始化

    duckdb_path = (
        args.duckdb
        if os.path.isabs(args.duckdb)
        else os.path.join(_ROOT, args.duckdb)
    )

    pg_ok = _pg_available()
    if not pg_ok and _pg_dsn() and args.require_pg:
        _warn("PG 不可用，且指定了 --require-pg")
        return 2
    if not pg_ok:
        _warn("PG 不可用：跳过 PG 建表（只初始化 DuckDB）")
    elif _pg_dsn().lower() in ("none", "off", "0"):
        _warn("PG_DSN=none：按纯 DuckDB 模式运行")

    ok = True
    if args.ensure:
        if pg_ok:
            ok = ensure_pg_tables() and ok
        ok = ensure_duckdb(duckdb_path) and ok
    if args.calendar:
        if pg_ok:
            ensure_calendar()  # 失败开放，不影响退出码
        else:
            _warn("PG 不可用：跳过交易日历")
    if args.verify:
        ok = verify(duckdb_path, pg_ok) and ok

    if ok:
        _say("初始化完成 ✓")
        return 0
    _warn("初始化完成，但有失败项（见上）")
    return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n[init_db] 已中断", file=sys.stderr)
        sys.exit(130)
    except Exception:  # noqa: BLE001 - 顶层兜底，输出完整栈便于排查
        traceback.print_exc()
        sys.exit(1)
