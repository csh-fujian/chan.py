# -*- coding: utf-8 -*-
"""东财板块列表采集（概念 / 行业）。

东财 ``push2.eastmoney.com/api/qt/clist/get`` 返回板块清单：合约 ``fs=m:90+t:3``
（概念板块）或 ``m:90+t:2``（行业板块），``fields=f12,f14`` 分别对应板块码与
板块名。板块码**原样保存**（如 ``BK0812``）——它与麦蕊 ``/hibk/gnbk/`` 的
``dm`` 同源同码（见 ``_raw/实测记录-phase2接口.md`` §2.4），落库时才拼成
``bk.{code}`` 的独立 code 空间。

所有 HTTP 请求都经由 :class:`WebAPI.data.providers.eastmoney_client.EastmoneyClient`
（强制 IPv4、最小间隔 2s、串行、指数退避），本模块不直接 ``requests.get``。

失败开放：某一页失败时记 warning 并**停止翻页**，返回已取到的部分，不抛异常。
结果可缓存到本地 JSON（免费接口无 SLA，避免每次重拉全量）。

用法::

    python Data/eastmoney_sectors.py --kind concept --out Data/eastmoney_concepts.json
    python Data/eastmoney_sectors.py --kind industry --out Data/eastmoney_industries.json --refresh
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import unicodedata
from datetime import datetime

from ChanAnalyse.DataAPI.sector_code import normalize_sector_code
from WebAPI.data.providers.eastmoney_client import EastmoneyClient, EastmoneyError

log = logging.getLogger("eastmoney_sectors")

SECTOR_LIST_URL = "https://push2.eastmoney.com/api/qt/clist/get"

# 板块类型 → 东财 fs 过滤串。概念 t:3 / 行业 t:2。
_FS = {
    "concept": "m:90+t:3",
    "industry": "m:90+t:2",
}

# 每页条数；东财实测 pz=100 稳定。
DEFAULT_PAGE_SIZE = 100
# 翻页上限，防御接口异常时无限循环（概念板块共约 576 个，6 页足够）。
DEFAULT_MAX_PAGES = 100

# 对照时去掉的名称后缀（只影响比较，不影响落库名称）。
_NAME_SUFFIX = "概念"


def _diff_rows(payload: dict) -> list[dict]:
    """从东财响应里取出 ``data.diff`` 并归一为 ``{"code","name"}``。

    ``np=1`` 时 ``diff`` 是数组；少数情况下是以下标为键的对象，这里一并兼容。
    缺 ``f12``/``f14`` 的条目直接跳过。
    """
    data = payload.get("data") or {}
    diff = data.get("diff") or []
    if isinstance(diff, dict):
        diff = list(diff.values())

    rows: list[dict] = []
    for item in diff:
        if not isinstance(item, dict):
            continue
        code = item.get("f12")
        name = item.get("f14")
        if code is None or name is None:
            continue
        rows.append({"code": str(code).strip(), "name": str(name).strip()})
    return rows


def fetch_sector_list(
    kind: str,
    *,
    client: EastmoneyClient | None = None,
    page_size: int = DEFAULT_PAGE_SIZE,
    max_pages: int = DEFAULT_MAX_PAGES,
    stats: dict | None = None,
) -> list[dict]:
    """拉取板块列表，返回 ``[{"code": "BK0995", "name": "华为昇腾"}, ...]``。

    ``kind`` 只能是 ``"concept"``（概念）或 ``"industry"``（行业）。
    ``pz=100`` 逐页递增 ``pn``，直到返回空页、某页没有新增板块码或达到
    ``max_pages``；相邻页面之间由同一个 ``client`` 保证 ``min_interval`` 控频。

    某页请求失败（``EastmoneyError``）时记 warning 并停止翻页，返回已取到的
    部分（失败开放），不向上抛。

    :param stats: 可选输出字典，回填 ``complete``（是否取全）与 ``total``
        （服务端声明的总条数）。**调用方落缓存前必须检查 ``complete``**：
        否则一次 429 会把半截甚至空列表写进缓存，下次被当成有效缓存永久复用。
    """
    if kind not in _FS:
        raise ValueError(
            f"不支持的板块类型：{kind!r}（可选：{'、'.join(_FS)}）"
        )
    if client is None:
        client = EastmoneyClient()
    page_size = max(1, int(page_size))

    result: list[dict] = []
    seen: set[str] = set()
    complete = True
    declared_total: int | None = None
    pn = 1
    while pn <= max_pages:
        params = {
            "pn": pn,
            "pz": page_size,
            "po": 1,
            "np": 1,
            "fltt": 2,
            "invt": 2,
            # 按板块代码排序：f3（涨跌幅）盘中持续变化，逐页请求间排序会漂移，
            # 可能跨页漏项或重复（第二轮 review M6）。
            "fid": "f12",
            "fs": _FS[kind],
            "fields": "f12,f14",
        }
        try:
            payload = client.get(SECTOR_LIST_URL, params)
        except EastmoneyError as exc:
            log.warning(
                "东财板块列表第 %d 页获取失败，停止翻页（已取 %d 个）：%s",
                pn, len(result), exc,
            )
            complete = False
            break

        if declared_total is None:
            declared_total = _declared_total(payload)

        rows = _diff_rows(payload)
        if not rows:
            break

        added = 0
        for row in rows:
            if row["code"] in seen:
                continue
            seen.add(row["code"])
            result.append(row)
            added += 1
        # 页面返回了数据但全是重复码：接口在重复吐同一页，停止翻页。
        if added == 0:
            log.warning(
                "东财板块列表第 %d 页没有新增板块码，停止翻页（已取 %d 个）",
                pn, len(result),
            )
            complete = False
            break
        pn += 1
    else:
        log.warning(
            "东财板块列表翻页达到上限 %d 页，停止（已取 %d 个）",
            max_pages, len(result),
        )
        complete = False

    if declared_total is not None and len(result) < declared_total:
        log.warning(
            "东财板块列表条数不足：已取 %d / 服务端声明 %d",
            len(result), declared_total,
        )
        complete = False
    if stats is not None:
        stats["complete"] = complete and bool(result) and (
            declared_total is None or len(result) >= declared_total
        )
        stats["total"] = declared_total
    return result


def _declared_total(payload) -> int | None:
    """服务端声明总条数（``data.total``）；缺失/非法返回 ``None``。"""
    data = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(data, dict):
        return None
    raw = data.get("total")
    try:
        total = int(raw)
    except (TypeError, ValueError):
        return None
    return total if total >= 0 else None


def save_sector_list(
    path: str, kind: str, rows: list[dict], *, complete: bool = True
) -> bool:
    """把板块列表写入本地 JSON 缓存；**空或残缺结果不覆盖已有缓存**。

    一次 429/超时会让 ``fetch_sector_list`` 只返回部分数据。若照样覆盖缓存，
    下次运行会把半截（甚至空）列表当成有效缓存永久复用，再也不会请求接口
    （第二轮 review 7.2–7.4 C2）。返回是否真的写入。
    """
    if not rows or not complete:
        log.warning(
            "板块列表为空或不完整（%d 个，complete=%s），不覆盖缓存 %s",
            len(rows),
            complete,
            path,
        )
        return False
    payload = {
        "kind": kind,
        "fetched_at": datetime.now().isoformat(timespec="seconds"),
        "count": len(rows),
        "sectors": rows,
    }
    # 原子替换：写到临时文件再 rename，避免进程中断留下半截 JSON。
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fp:
        json.dump(payload, fp, ensure_ascii=False, indent=2)
    os.replace(tmp, path)
    return True


def load_sector_list(path: str, kind: str | None = None) -> list[dict] | None:
    """读取本地 JSON 缓存；文件不存在、格式不对、为空或 kind 不符时返回 ``None``。

    兼容两种形态：本模块写出的 ``{"kind", "sectors"}`` 包装，以及裸数组。
    **空列表视为无效缓存**（历史遗留的污染缓存就是这样来的）。
    """
    try:
        with open(path, "r", encoding="utf-8") as fp:
            payload = json.load(fp)
    except (OSError, ValueError):
        return None

    if isinstance(payload, list):
        return payload or None
    if isinstance(payload, dict):
        cached_kind = payload.get("kind")
        if kind is not None and cached_kind is not None and cached_kind != kind:
            log.warning(
                "缓存 %s 的 kind=%s 与请求 %s 不符，忽略缓存",
                path,
                cached_kind,
                kind,
            )
            return None
        rows = payload.get("sectors")
        if isinstance(rows, list):
            return rows or None
    return None


def normalize_sector_name(name) -> str:
    """板块名归一（**仅用于对照**，不改写落库名称）。

    规则：NFKC（全角→半角、罗马数字 Ⅱ→II）、去掉所有空白、去掉末尾的
    「概念」后缀。目的只是让「华为昇腾」与「华为昇腾概念」能对上，不做任何
    模糊匹配或相似度配对。
    """
    text = unicodedata.normalize("NFKC", str(name))
    text = re.sub(r"\s+", "", text)
    if text.endswith(_NAME_SUFFIX) and len(text) > len(_NAME_SUFFIX):
        text = text[: -len(_NAME_SUFFIX)]
    return text


def _index_by_code(rows) -> tuple[dict[str, str], list[str]]:
    """``[{"code","name"}]`` → ``({裸码: name}, 重复码列表)``（先到先得）。"""
    index: dict[str, str] = {}
    duplicates: list[str] = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        raw_code = row.get("code")
        if raw_code is None:
            continue
        code = normalize_sector_code(raw_code)
        if not code:
            continue
        if code in index:
            duplicates.append(code)
            continue
        index[code] = str(row.get("name") or "").strip()
    return index, duplicates


def compare_sector_codes(mairui_rows, eastmoney_rows) -> dict:
    """麦蕊 vs 东财板块码**双向**校验（Task 7.5）。

    :param mairui_rows: ``[{"code": "BK0995", "name": "华为昇腾"}, ...]``
        （来自 Phase 2 的 ``sector_daily``，同一 ``sector_type`` 内）。
    :param eastmoney_rows: 东财同类型板块列表（``fetch_sector_list`` 的输出）。

    返回报告字典（**只描述差异，不产出映射**）：

    - ``both`` / ``mairui_only`` / ``eastmoney_only``：交集与两侧差集；
    - ``name_mismatch``：两码都在、但归一后名称不同（人工确认项）；
    - ``coverage``：麦蕊板块码被东财覆盖的比例（``len(both)/len(mairui)``）；
    - ``name_match_rate``：交集内归一名称一致的比例；
    - ``needs_map``：麦蕊存在东财没有的码 → **必须人工建映射表**。

    ``mairui_only`` 里的每一个码都必须原样出现在 ``unmapped`` 中，绝不静默
    丢弃，也绝不按名称相似度自动配对（计划明令禁止）。
    """
    mairui, mairui_dupes = _index_by_code(mairui_rows)
    eastmoney, eastmoney_dupes = _index_by_code(eastmoney_rows)

    both = sorted(set(mairui) & set(eastmoney))
    mairui_only = sorted(set(mairui) - set(eastmoney))
    eastmoney_only = sorted(set(eastmoney) - set(mairui))

    name_mismatch = [
        {
            "code": code,
            "mairui_name": mairui[code],
            "eastmoney_name": eastmoney[code],
        }
        for code in both
        if normalize_sector_name(mairui[code])
        != normalize_sector_name(eastmoney[code])
    ]

    return {
        "mairui_count": len(mairui),
        "eastmoney_count": len(eastmoney),
        "both_count": len(both),
        "mairui_only": [{"code": c, "name": mairui[c]} for c in mairui_only],
        "eastmoney_only": [{"code": c, "name": eastmoney[c]} for c in eastmoney_only],
        "name_mismatch": name_mismatch,
        "duplicate_codes": {
            "mairui": sorted(set(mairui_dupes)),
            "eastmoney": sorted(set(eastmoney_dupes)),
        },
        "coverage": (len(both) / len(mairui)) if mairui else None,
        "name_match_rate": (
            (len(both) - len(name_mismatch)) / len(both) if both else None
        ),
        # 只有「麦蕊有、东财没有」才需要映射表（拿不到 K 线）；反向差集只需报告。
        "needs_map": bool(mairui_only),
        "unmapped": [{"code": c, "name": mairui[c]} for c in mairui_only],
    }


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="采集东财概念/行业板块列表")
    p.add_argument("--kind", choices=sorted(_FS), required=True,
                   help="concept（概念）/ industry（行业）")
    p.add_argument("--out", help="输出/缓存 JSON 路径")
    p.add_argument("--refresh", action="store_true",
                   help="忽略已有缓存，重新拉取")
    p.add_argument("--page-size", type=int, default=DEFAULT_PAGE_SIZE,
                   help="每页条数（默认 %d）" % DEFAULT_PAGE_SIZE)
    p.add_argument("--min-interval", type=float, default=2.0,
                   help="请求最小间隔秒数（默认 2.0）")
    p.add_argument("--verbose", action="store_true", help="打印 DEBUG 日志")
    args = p.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    rows = None
    if args.out and not args.refresh:
        rows = load_sector_list(args.out, args.kind)
        if rows is not None:
            log.info("复用本地缓存 %s（%d 个板块）", args.out, len(rows))

    if rows is None:
        client = EastmoneyClient(min_interval=args.min_interval)
        stats: dict = {}
        rows = fetch_sector_list(
            args.kind, client=client, page_size=args.page_size, stats=stats,
        )
        if args.out:
            if save_sector_list(
                args.out, args.kind, rows, complete=bool(stats.get("complete"))
            ):
                log.info("已写入 %s（%d 个板块）", args.out, len(rows))

    print(f"{args.kind}\t{len(rows)}")
    return 0 if rows else 1


if __name__ == "__main__":
    raise SystemExit(main())
