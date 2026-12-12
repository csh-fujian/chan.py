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
from datetime import datetime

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
) -> list[dict]:
    """拉取板块列表，返回 ``[{"code": "BK0995", "name": "华为昇腾"}, ...]``。

    ``kind`` 只能是 ``"concept"``（概念）或 ``"industry"``（行业）。
    ``pz=100`` 逐页递增 ``pn``，直到返回空页、某页没有新增板块码或达到
    ``max_pages``；相邻页面之间由同一个 ``client`` 保证 ``min_interval`` 控频。

    某页请求失败（``EastmoneyError``）时记 warning 并停止翻页，返回已取到的
    部分（失败开放），不向上抛。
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
    pn = 1
    while pn <= max_pages:
        params = {
            "pn": pn,
            "pz": page_size,
            "po": 1,
            "np": 1,
            "fltt": 2,
            "invt": 2,
            "fid": "f3",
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
            break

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
            break
        pn += 1
    else:
        log.warning(
            "东财板块列表翻页达到上限 %d 页，停止（已取 %d 个）",
            max_pages, len(result),
        )

    return result


def save_sector_list(path: str, kind: str, rows: list[dict]) -> None:
    """把板块列表写入本地 JSON 缓存（含 ``kind`` 与抓取时间）。"""
    payload = {
        "kind": kind,
        "fetched_at": datetime.now().isoformat(timespec="seconds"),
        "count": len(rows),
        "sectors": rows,
    }
    with open(path, "w", encoding="utf-8") as fp:
        json.dump(payload, fp, ensure_ascii=False, indent=2)


def load_sector_list(path: str) -> list[dict] | None:
    """读取本地 JSON 缓存；文件不存在或格式不对时返回 ``None``。

    兼容两种形态：本模块写出的 ``{"kind", "sectors"}`` 包装，以及裸数组。
    """
    try:
        with open(path, "r", encoding="utf-8") as fp:
            payload = json.load(fp)
    except (OSError, ValueError):
        return None

    if isinstance(payload, list):
        return payload
    if isinstance(payload, dict):
        rows = payload.get("sectors")
        if isinstance(rows, list):
            return rows
    return None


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
        rows = load_sector_list(args.out)
        if rows is not None:
            log.info("复用本地缓存 %s（%d 个板块）", args.out, len(rows))

    if rows is None:
        client = EastmoneyClient(min_interval=args.min_interval)
        rows = fetch_sector_list(
            args.kind, client=client, page_size=args.page_size,
        )
        if args.out:
            save_sector_list(args.out, args.kind, rows)
            log.info("已写入 %s（%d 个板块）", args.out, len(rows))

    print(f"{args.kind}\t{len(rows)}")
    return 0 if rows else 1


if __name__ == "__main__":
    raise SystemExit(main())
