#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""麦蕊板块树 → ``stock_industry`` 多类型归属同步（Phase 2 Task 2.5）。

数据来源（正式证书实测，2026-12-13）：

- ``/hszg/list/{licence}``          板块树，1464 节点；
- ``/hszg/gg/{leaf_code}/{licence}`` 叶子板块成分股 ``[{"dm","mc","jys"}]``；
- ``/hszg/zg/{6位代码}/{licence}``   个股所属板块 ``[{"code","name"}]``。

``/hslt/sectorslist/``（2257 条 ``101075.BKZS``）与 ``/hslt/primarylist/``
（8638 条只有 ``mc``）经实测数据异常、编码体系不互通，本脚本**不调用**。

``sector_type`` 映射（板块码前缀 → 类型）：

- ``sw_*``     → ``sw1``（申万一级）
- ``sw2_*``    → ``sw2``（申万二级）
- ``gn_*``     → ``gn``（A股-概念板块）
- ``chgn_*``   → ``gn``（热门概念）
- ``hangye_*`` → ``csrc``（证监会行业）
- ``diyu_*``   → ``region``（地域）

其它前缀（``zhishu_*``/``hk_*`` 等）跳过并计数。

已知限制：

- ``gn_*`` 只有 214 个概念，昇腾等 ``.BKZS``-only 概念拿不到成分股；
  ``.BKZS`` 与 ``gn_*`` 是两套互不相通的代码体系。
- 申万一级分类与成分可得，但该板块 K 线接口 404。
- ``stock_industry.code`` 有 ``REFERENCES stock(code) ON DELETE CASCADE``：
  成分股必须先在 ``stock`` 表存在；未知代码记 warning 跳过，不中断整批。

用法::

    export MAIRUI_LICENCE=... PG_DSN='postgresql://...'
    PYTHONPATH=. python Data/sync_sector_map.py --kind tree --dry-run
    PYTHONPATH=. python Data/sync_sector_map.py --kind constituents
    PYTHONPATH=. python Data/sync_sector_map.py --kind sw1
    PYTHONPATH=. python Data/sync_sector_map.py --kind reverse
    PYTHONPATH=. python Data/sync_sector_map.py --kind reverse --codes-file Data/codes.txt

``--codes-file`` 一行一个代码，推荐项目格式（``sz.000001``）；裸 6 位代码会
按 ``stock`` 表唯一后缀反查补全。
"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from collections import Counter
from typing import Callable, Iterable, Optional

# 允许直接运行本脚本（免 PYTHONPATH）：把项目根插入 sys.path
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

log = logging.getLogger("sync_sector_map")

#: 板块码前缀 → sector_type；顺序敏感（``sw2_`` 必须先于 ``sw_``）。
_PREFIX_TO_TYPE: tuple[tuple[str, str], ...] = (
    ("sw2_", "sw2"),
    ("sw_", "sw1"),
    ("chgn_", "gn"),
    ("gn_", "gn"),
    ("hangye_", "csrc"),
    ("diyu_", "region"),
)

#: 默认数据来源标记（写入 stock_industry.source）
DEFAULT_SOURCE = "mairui"


def sector_type_of(sector_code: str) -> Optional[str]:
    """板块码 → ``sector_type``；未知前缀返回 ``None``（调用方计数跳过）。"""
    code = (sector_code or "").strip()
    for prefix, sector_type in _PREFIX_TO_TYPE:
        if code.startswith(prefix):
            return sector_type
    return None


def bare_stock_code(code: str) -> str:
    """去掉交易所前缀：``sz.000001`` / ``SZ000001`` → ``000001``。"""
    text = (code or "").strip()
    if "." in text:
        return text.split(".", 1)[1]
    if len(text) > 6 and text[:2].lower() in ("sh", "sz", "bj"):
        return text[2:]
    return text


def to_project_code(short_code: str, exchange: str = "") -> str:
    """成分股 ``dm`` + ``jys`` → 项目格式 ``sz.000001``。"""
    text = (short_code or "").strip()
    if not text:
        return ""
    if "." in text:
        return text
    ex = (exchange or "").strip().lower()
    return f"{ex}.{text}" if ex else text


def _is_leaf(node: dict) -> bool:
    """``isleaf`` 兼容 1/True/"1" 三种返回形态。"""
    value = node.get("isleaf", 0)
    if isinstance(value, str):
        return value.strip() in ("1", "true", "True")
    return bool(value)


def fetch_tree(client, licence: str) -> list[dict]:
    """拉板块树 ``/hszg/list/``；非数组响应返回 ``[]``。"""
    data = client.get(f"/hszg/list/{licence}")
    return data if isinstance(data, list) else []


def leaves_of(nodes: Iterable[dict]) -> list[dict]:
    """筛出 ``isleaf=1`` 的节点（只有叶子节点可查成分股）。"""
    return [node for node in nodes if _is_leaf(node)]


def tree_stats(nodes: Iterable[dict]) -> dict:
    """树节点统计：总数、叶子数、按 sector_type 分类、被跳过的前缀。"""
    by_type: Counter[str] = Counter()
    skipped: Counter[str] = Counter()
    total = 0
    leaves = 0
    for node in nodes:
        total += 1
        if _is_leaf(node):
            leaves += 1
        code = node.get("code", "") or ""
        sector_type = sector_type_of(code)
        if sector_type is None:
            skipped[code.split("_", 1)[0] if "_" in code else code] += 1
        else:
            by_type[sector_type] += 1
    return {
        "total": total,
        "leaves": leaves,
        "by_type": dict(by_type),
        "skipped_prefix": dict(skipped),
    }


def run_tree(client, licence: str) -> tuple[list[dict], dict]:
    """拉取树并打印统计（``tree`` 模式的主体，dry-run 到此为止）。"""
    nodes = fetch_tree(client, licence)
    stats = tree_stats(nodes)
    print(f"板块树节点：total={stats['total']} leaves={stats['leaves']}")
    print("按 sector_type：")
    for sector_type, count in sorted(stats["by_type"].items()):
        print(f"  {sector_type:6s} {count}")
    if stats["skipped_prefix"]:
        print("跳过的前缀：")
        for prefix, count in sorted(stats["skipped_prefix"].items()):
            print(f"  {prefix:10s} {count}")
    return nodes, stats


def _make_row(
    stock_code: str,
    sector_code: str,
    sector_name: str,
    sector_type: str,
    source: str,
) -> dict:
    """构造 ``upsert_sector_map`` 行；申万一级标记为主行业。"""
    return {
        "code": stock_code,
        "sector_type": sector_type,
        "industry_name": sector_name or sector_code,
        "sector_code": sector_code,
        "source": source,
        "rank": 0,
        "is_primary": sector_type == "sw1",
    }


def collect_constituents(
    client,
    licence: str,
    leaves: Iterable[dict],
    *,
    known_codes: Optional[set[str]] = None,
    writer: Optional[Callable[[list[dict]], int]] = None,
    dry_run: bool = False,
    source: str = DEFAULT_SOURCE,
    stats: Optional[dict] = None,
) -> dict:
    """逐叶子板块拉成分股 → 组装行并调用 ``writer`` 落库。

    :param known_codes: ``stock`` 表已存在的代码集合；``None`` 表示不预校验
        （外键不存在时由 PG 抛错）。不在集合内的成分股记 warning 跳过。
    :param writer: 批量写入函数（通常是 ``stock_store.upsert_sector_map``）；
        ``dry_run=True`` 时为 ``None``。
    :returns: 统计 dict（``nodes/rows/skipped_unknown/skipped_prefix/failed_nodes``）。
    """
    if stats is None:
        stats = {
            "nodes": 0,
            "rows": 0,
            "skipped_unknown": 0,
            "skipped_prefix": 0,
            "failed_nodes": 0,
        }

    for node in leaves:
        sector_code = (node.get("code") or "").strip()
        sector_type = sector_type_of(sector_code)
        if sector_type is None:
            stats["skipped_prefix"] += 1
            continue
        sector_name = node.get("name") or sector_code

        try:
            items = client.get(f"/hszg/gg/{sector_code}/{licence}")
        except Exception as exc:  # noqa: BLE001 - 单板块失败隔离，继续下一个
            log.warning("板块 %s(%s) 成分股拉取失败：%s", sector_code, sector_name, exc)
            stats["failed_nodes"] += 1
            continue
        stats["nodes"] += 1

        batch: list[dict] = []
        for item in items if isinstance(items, list) else []:
            stock_code = to_project_code(item.get("dm", ""), item.get("jys", ""))
            if not stock_code:
                continue
            if known_codes is not None and stock_code not in known_codes:
                log.warning(
                    "成分股 %s（%s）不在 stock 表，跳过（板块 %s/%s）",
                    stock_code,
                    item.get("mc", ""),
                    sector_code,
                    sector_name,
                )
                stats["skipped_unknown"] += 1
                continue
            batch.append(
                _make_row(stock_code, sector_code, sector_name, sector_type, source)
            )

        if not batch:
            continue
        if dry_run or writer is None:
            stats["rows"] += len(batch)
        else:
            stats["rows"] += writer(batch)

    return stats


def collect_reverse(
    client,
    licence: str,
    codes: Iterable[str],
    *,
    known_codes: Optional[set[str]] = None,
    writer: Optional[Callable[[list[dict]], int]] = None,
    dry_run: bool = False,
    source: str = DEFAULT_SOURCE,
    stats: Optional[dict] = None,
) -> dict:
    """逐股拉 ``/hszg/zg/{code}/``（反向映射）→ 组装行并落库。

    ``codes`` 推荐项目格式 ``sz.000001``；请求时自动去掉前缀。
    """
    if stats is None:
        stats = {
            "stocks": 0,
            "rows": 0,
            "skipped_unknown": 0,
            "skipped_prefix": 0,
            "failed_stocks": 0,
        }

    for code in codes:
        if known_codes is not None and code not in known_codes:
            log.warning("个股 %s 不在 stock 表，跳过反向板块同步", code)
            stats["skipped_unknown"] += 1
            continue
        try:
            items = client.get(f"/hszg/zg/{bare_stock_code(code)}/{licence}")
        except Exception as exc:  # noqa: BLE001 - 单股失败隔离
            log.warning("个股 %s 所属板块拉取失败：%s", code, exc)
            stats["failed_stocks"] += 1
            continue
        stats["stocks"] += 1

        batch: list[dict] = []
        for item in items if isinstance(items, list) else []:
            sector_code = (item.get("code") or "").strip()
            sector_type = sector_type_of(sector_code)
            if sector_type is None:
                stats["skipped_prefix"] += 1
                continue
            batch.append(
                _make_row(code, sector_code, item.get("name", ""), sector_type, source)
            )

        if not batch:
            continue
        if dry_run or writer is None:
            stats["rows"] += len(batch)
        else:
            stats["rows"] += writer(batch)

    return stats


def resolve_codes(codes: Iterable[str], known_codes: set[str]) -> list[str]:
    """把裸 6 位代码补成 stock 表里的项目格式；无法匹配的保留原样。"""
    index: dict[str, str] = {}
    for known in known_codes:
        index.setdefault(bare_stock_code(known), known)
    resolved: list[str] = []
    for code in codes:
        if code in known_codes:
            resolved.append(code)
        else:
            resolved.append(index.get(bare_stock_code(code), code))
    return resolved


def read_codes_file(path: str) -> list[str]:
    """读取代码文件：一行一个，忽略空行与 ``#`` 注释。"""
    codes: list[str] = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            text = line.strip()
            if text and not text.startswith("#"):
                codes.append(text)
    return codes


def _load_known_codes(codes: Optional[list[str]] = None) -> set[str]:
    """读取 stock 表代码白名单（惰性导入，避免模块加载即连 PG）。"""
    from WebAPI import stock_store

    return set(stock_store.list_stock_codes(codes))


def _make_writer(dry_run: bool):
    """dry-run 时不落库；否则返回「只在首批建表」的 ``upsert_sector_map`` 包装。

    ``_ensure_tables`` 每次新开连接跑约 40 条 DDL；按叶子板块逐批写入时
    （1464 个节点）如果每批都建表，会变成上千次全量 DDL。
    """
    if dry_run:
        return None
    from WebAPI import stock_store

    state = {"first": True}

    def writer(rows):
        result = stock_store.upsert_sector_map(rows, ensure=state["first"])
        # 只有真的写了行才消耗「首批」名额：空批会让 upsert_sector_map 直接
        # return 0 而不建表，若此时翻转，后续所有批都会跳过 DDL 而 INSERT 失败。
        if rows:
            state["first"] = False
        return result

    return writer


def _print_stats(kind: str, stats: dict) -> None:
    pairs = " ".join(f"{key}={value}" for key, value in stats.items())
    print(f"sync_sector_map[{kind}]: {pairs}")


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="麦蕊板块树/成分/反向映射 → stock_industry（多类型归属）"
    )
    parser.add_argument(
        "--kind",
        required=True,
        choices=["tree", "constituents", "reverse", "sw1"],
        help="tree=只统计板块树；constituents=全部叶子板块成分；"
        "sw1=仅申万一级；reverse=按个股反查所属板块",
    )
    parser.add_argument("--dry-run", action="store_true", help="只拉取统计，不写 PG")
    parser.add_argument(
        "--codes-file",
        help="reverse 模式的代码清单（一行一个，推荐 sz.000001 格式）",
    )
    parser.add_argument(
        "--min-interval",
        type=float,
        default=0.1,
        help="麦蕊请求最小间隔秒数（默认 0.1，串行限速）",
    )
    parser.add_argument("--verbose", action="store_true", help="打印 DEBUG 日志")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    licence = os.environ.get("MAIRUI_LICENCE", "").strip()
    if not licence:
        print(
            "ERROR: MAIRUI_LICENCE 未配置。请设置环境变量 MAIRUI_LICENCE。",
            file=sys.stderr,
        )
        return 2
    if not os.environ.get("PG_DSN", "").strip():
        print(
            "ERROR: PG_DSN 未配置。请设置环境变量 PG_DSN，例如：\n"
            "  export PG_DSN='postgresql://postgres:postgres@localhost:5432/chan'",
            file=sys.stderr,
        )
        return 2

    from ChanAnalyse.DataAPI.mairui_client import MairuiClient

    client = MairuiClient(licence, min_interval=args.min_interval)
    writer = _make_writer(args.dry_run)

    if args.kind == "tree":
        run_tree(client, licence)
        return 0

    known = _load_known_codes()
    if args.kind in ("constituents", "sw1"):
        nodes = fetch_tree(client, licence)
        leaves = leaves_of(nodes)
        if args.kind == "sw1":
            leaves = [n for n in leaves if sector_type_of(n.get("code", "")) == "sw1"]
        stats = collect_constituents(
            client,
            licence,
            leaves,
            known_codes=known,
            writer=writer,
            dry_run=args.dry_run,
        )
        _print_stats(args.kind, stats)
        return 1 if stats.get("failed_nodes") else 0

    # reverse
    if args.codes_file:
        codes = resolve_codes(read_codes_file(args.codes_file), known)
    else:
        codes = sorted(known)
    stats = collect_reverse(
        client,
        licence,
        codes,
        known_codes=known,
        writer=writer,
        dry_run=args.dry_run,
    )
    _print_stats("reverse", stats)
    return 1 if stats.get("failed_stocks") else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\ninterrupted: 已写入部分板块归属", file=sys.stderr)
        sys.exit(130)
