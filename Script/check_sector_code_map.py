# -*- coding: utf-8 -*-
"""麦蕊与东财板块码双向校验（Phase 7 Task 7.5）。

背景：麦蕊 ``/hibk/gnbk/``（概念）与 ``/hibk/zjhhy/``（证监会行业）返回的
``dm`` 实测就是东财 ``BK####`` 码（``_raw/实测记录-phase2接口.md`` §2.4，
``BK0812`` 双向验证；``BK0995`` 两边同为「华为昇腾」）。因此 Phase 7 的板块
K 线可以直接与 Phase 2 的 ``sector_daily`` join —— 前提是**每一类都真的同码**：

- 一致：麦蕊该类的码全部 ⊆ 东财同类列表 → 不需要映射表，本脚本只做双向
  校验并报告覆盖率 / 名称匹配率；
- 不一致：麦蕊存在东财没有的码（例如裁定改用 ``gn_*``）→ ``needs_map=True``，
  脚本**只列出未映射清单**，不猜映射、不写映射表；由人工确认后再补
  ``Data/sector_code_map.json`` 并复跑校验。

两类分别对照（不能混）：``sector_daily.sector_type='concept'`` ↔ 东财
``m:90+t:3``；``'csrc_industry'`` ↔ 东财 ``m:90+t:2``。

用法::

    # 用已落库的 sector_daily 与本地东财缓存校验
    PYTHONPATH=. python Script/check_sector_code_map.py

    # 东财缓存缺失时现场拉取（每页 2s）
    PYTHONPATH=. python Script/check_sector_code_map.py --fetch

    # 输出机器可读报告
    PYTHONPATH=. python Script/check_sector_code_map.py --report Data/sector_code_map_report.json

退出码：``0`` 全部一致；``1`` 存在未映射板块（需人工建映射表）；
``2`` 任一侧数据缺失（无法校验）。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from datetime import datetime

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from Data.eastmoney_sectors import (  # noqa: E402
    compare_sector_codes,
    fetch_sector_list,
    load_sector_list,
)

log = logging.getLogger("check_sector_code_map")

DEFAULT_DB_PATH = os.path.join(_ROOT, "Data", "kl_store.duckdb")
DEFAULT_CONCEPT_JSON = os.path.join(_ROOT, "Data", "eastmoney_concepts.json")
DEFAULT_INDUSTRY_JSON = os.path.join(_ROOT, "Data", "eastmoney_industries.json")

#: 麦蕊 ``sector_daily.sector_type`` → 东财板块类型。
_MAIRUI_TO_EASTMONEY = {
    "concept": "concept",
    "csrc_industry": "industry",
}


def load_mairui_sectors(db_path: str = DEFAULT_DB_PATH) -> dict[str, list[dict]]:
    """从 DuckDB ``sector_daily`` 读麦蕊板块（按 ``sector_type`` 分组）。

    库/表不存在时返回空字典（失败开放）——校验方会把它判成「数据缺失」，
    而不是伪造一份空对照得出「全部未映射」的错误结论。
    """
    if not os.path.exists(db_path):
        log.warning("DuckDB 不存在：%s", db_path)
        return {}

    import duckdb

    try:
        conn = duckdb.connect(db_path, read_only=True)
    except Exception as exc:  # noqa: BLE001 - 只读打开失败一律视为无数据
        log.warning("DuckDB 打开失败（%s）：%s", db_path, exc)
        return {}

    try:
        rows = conn.execute(
            "SELECT DISTINCT sector_type, sector_code, sector_name "
            "FROM sector_daily"
        ).fetchall()
    except Exception as exc:  # noqa: BLE001 - 表缺失/列缺失均视为无数据
        log.warning("读取 sector_daily 失败：%s", exc)
        return {}
    finally:
        conn.close()

    grouped: dict[str, list[dict]] = {}
    for sector_type, code, name in rows:
        kind = _MAIRUI_TO_EASTMONEY.get(str(sector_type))
        if kind is None:
            log.warning("未知 sector_type=%s（板块 %s），跳过对照", sector_type, code)
            continue
        grouped.setdefault(kind, []).append({"code": code, "name": name})
    return grouped


def load_eastmoney_sectors(
    concept_path: str = DEFAULT_CONCEPT_JSON,
    industry_path: str = DEFAULT_INDUSTRY_JSON,
    *,
    fetch: bool = False,
) -> dict[str, list[dict]]:
    """读东财板块缓存；``fetch=True`` 时缓存缺失则现场拉取（不覆盖坏缓存）。

    **现场拉取必须检查 ``complete``**：``fetch_sector_list`` 在翻页中途被限流
    （429 / 连接重置）时会失败开放返回**已取到的部分**，并把 ``complete=False``
    写进 ``stats``。拿残缺列表当东财侧全集做对照，会把「没取到」误报成
    「麦蕊有、东财无」——退出码 1 加上一份几百条的「未映射清单」，而真实原因
    只是数据没取全（实测：概念 576 个只取到第 1 页 100 个 → 报出 972 条未映射）。
    这里统一按**数据缺失**处理（该类型落入 ``missing``、退出码 2），不产出任何
    映射结论。
    """
    paths = {"concept": concept_path, "industry": industry_path}
    result: dict[str, list[dict]] = {}
    for kind, path in paths.items():
        rows = load_sector_list(path, kind)
        if rows is None and fetch:
            log.info("东财 %s 缓存缺失，现场拉取（每页 2s）", kind)
            stats: dict = {}
            rows = fetch_sector_list(kind, stats=stats)
            if rows and not stats.get("complete"):
                log.warning(
                    "东财 %s 列表未取全（已取 %d / 服务端声明 %s），"
                    "按数据缺失处理，不做对照",
                    kind,
                    len(rows),
                    stats.get("total"),
                )
                rows = None
        if rows:
            result[kind] = rows
        else:
            log.warning("东财 %s 板块列表缺失：%s", kind, path)
    return result


#: 对照的板块类型（两侧都必须有数据才可校验）。
_KINDS = ("concept", "industry")


def build_report(
    mairui_by_kind: dict[str, list[dict]],
    eastmoney_by_kind: dict[str, list[dict]],
) -> dict:
    """逐类型对照，汇总成一份报告。

    任一侧缺失的类型标 ``available=False`` 并记入 ``missing``——**不能**因为
    两侧都空就得出「一致」的结论。同理，一侧缺失时 ``compare_sector_codes``
    算出的差集只是「没取到」而非「码空间不一致」，所以该类型的
    ``needs_map`` / ``unmapped`` 一律清空：否则报告会把「无法校验」表述成
    「需人工建映射表」，并附上一份覆盖全部麦蕊板块的假未映射清单。
    （``mairui_only`` / ``eastmoney_only`` 原样保留，供排查用。）
    """
    kinds: dict[str, dict] = {}
    missing: list[str] = []
    for kind in _KINDS:
        mairui_rows = mairui_by_kind.get(kind) or []
        eastmoney_rows = eastmoney_by_kind.get(kind) or []
        available = bool(mairui_rows and eastmoney_rows)
        if not available:
            missing.append(kind)
        report = compare_sector_codes(mairui_rows, eastmoney_rows)
        report["available"] = available
        if not available:
            report["needs_map"] = False
            report["unmapped"] = []
        kinds[kind] = report

    return {
        "checked_at": datetime.now().isoformat(timespec="seconds"),
        "kinds": kinds,
        "missing": sorted(set(missing)),
        "needs_map": any(r.get("needs_map") for r in kinds.values()),
        "unmapped": [
            {"kind": kind, **item}
            for kind, r in kinds.items()
            for item in r.get("unmapped", [])
        ],
    }


def _print_summary(report: dict) -> None:
    for kind, r in report["kinds"].items():
        if not r.get("available"):
            print(f"[{kind}] 有一侧无数据，无法校验（麦蕊 {r['mairui_count']} / 东财 {r['eastmoney_count']}）")
            continue
        coverage = r.get("coverage")
        name_rate = r.get("name_match_rate")
        line = f"[{kind}] 麦蕊 {r['mairui_count']} / 东财 {r['eastmoney_count']} / 交集 {r['both_count']}"
        if coverage is not None:
            line += f"；覆盖 {coverage:.2%}"
        print(line)
        if name_rate is not None:
            print(f"    名称匹配率 {name_rate:.2%}，名称不一致 {len(r['name_mismatch'])} 个")
        if r["mairui_only"]:
            print(f"    麦蕊有东财无（拿不到 K 线）{len(r['mairui_only'])} 个：")
            for item in r["mairui_only"]:
                print(f"      {item['code']}  {item['name']}")
        if r["eastmoney_only"]:
            print(f"    东财有麦蕊无（拿不到资金/涨幅）{len(r['eastmoney_only'])} 个（仅报告）")
        if r["name_mismatch"]:
            print("    名称不一致（需人工确认，不自动配对）：")
            for item in r["name_mismatch"]:
                print(
                    f"      {item['code']}  麦蕊={item['mairui_name']}  "
                    f"东财={item['eastmoney_name']}"
                )
    if report["missing"]:
        print(f"数据缺失类型：{', '.join(report['missing'])}")
    if report["missing"]:
        print(
            "结论：数据缺失，无法判定（"
            + "、".join(report["missing"])
            + "）；补齐后复跑，不产出映射结论"
        )
    elif report["needs_map"]:
        print("结论：需要人工建映射表（未映射清单见上）")
    else:
        print("结论：同码空间一致，无需映射表")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="麦蕊与东财板块码双向校验")
    p.add_argument("--db-path", default=DEFAULT_DB_PATH, help="DuckDB 路径")
    p.add_argument("--concept-json", default=DEFAULT_CONCEPT_JSON,
                   help="东财概念板块缓存 JSON")
    p.add_argument("--industry-json", default=DEFAULT_INDUSTRY_JSON,
                   help="东财行业板块缓存 JSON")
    p.add_argument("--fetch", action="store_true",
                   help="缓存缺失时现场拉取东财列表")
    p.add_argument("--report", help="把 JSON 报告写入该路径")
    p.add_argument("--verbose", action="store_true", help="打印 DEBUG 日志")
    args = p.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    mairui = load_mairui_sectors(args.db_path)
    eastmoney = load_eastmoney_sectors(
        args.concept_json, args.industry_json, fetch=args.fetch
    )
    report = build_report(mairui, eastmoney)
    _print_summary(report)

    if args.report:
        with open(args.report, "w", encoding="utf-8") as fp:
            json.dump(report, fp, ensure_ascii=False, indent=2)
        print(f"报告已写入 {args.report}")

    if report["missing"]:
        return 2
    return 1 if report["needs_map"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
