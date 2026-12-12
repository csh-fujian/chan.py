# -*- coding: utf-8 -*-
"""
枚举全部 A 股股票，生成 download_kl.py / intraday_poll.py 的批量灌数配置。

数据源（默认麦蕊，BaoStock 保留为备份源）：
- 麦蕊 `/hslt/list/{licence}`：返回 `dm`（`000001.SZ`）/`mc`/`jys`，需把代码转成
  项目格式 `sz.000001`；接口本身是 A 股代码池（不含指数），仍按代码前缀过滤
  B 股等非个股；
- BaoStock `bs.query_all_stock(day)`（备份源）：返回 code/tradeStatus/code_name，
  含指数/B股，需按代码前缀过滤出 A 股个股。

用法（麦蕊需环境变量 MAIRUI_LICENCE；BaoStock 需能访问 BaoStock）：
    PYTHONPATH=. python Data/gen_stock_list.py                         # 生成全部 A 股个股（K_DAY/QFQ）
    PYTHONPATH=. python Data/gen_stock_list.py --kl-types K_DAY,K_60M --autypes QFQ,HFQ
    PYTHONPATH=. python Data/gen_stock_list.py --include-index         # 含非个股（麦蕊列表本身无指数）
    PYTHONPATH=. python Data/gen_stock_list.py --limit 20              # 调试：分层抽样 20 只
    PYTHONPATH=. python Data/gen_stock_list.py --source baostock       # 备份源

生成的文件随后喂给灌数脚本：
    PYTHONPATH=. python Data/download_kl.py --config <输出文件>
"""

import argparse
import json
import os
import re
import sys
import collections
from datetime import date

# A 股个股代码前缀（过滤掉指数 sh.000/880、B股 sh.900/sz.200 等）
_A_SHARE_PREFIX = {
    "sh": ("600", "601", "603", "605", "688", "689"),
    "sz": ("000", "001", "002", "003", "300", "301", "302"),
    "bj": None,  # 北交所前缀内均为股票，不按数字段过滤
}


def is_a_share_stock(code: str) -> bool:
    """判断是否为 A 股个股（不含指数/基金/B股）。"""
    if not code or "." not in code:
        return False
    exch, num = code.split(".")
    if exch not in _A_SHARE_PREFIX:
        return False
    prefixes = _A_SHARE_PREFIX[exch]
    if prefixes is None:  # bj：全部视为股票
        return True
    return num[:3] in prefixes


# ST/*ST 名称前缀判定（exclude-st-stocks）。
# 语义与 WebAPI/stock_store.is_st_name 完全一致（来源：WebAPI/stock_store.py L63-L71）。
# 此处复制等价实现而非 `from WebAPI.stock_store import is_st_name`：
# stock_store 模块加载时会执行 `_ensure_tables()`（stock_store.py L1493）连接 PG 建表，
# 本脚本是纯 BaoStock 枚举脚本，不应在导入时引入 DB 连接/DDL 副作用。
_ST_NAME_RE = re.compile(r"^\*?ST", re.IGNORECASE)


def is_st_name(name: str) -> bool:
    """名称前缀判定 ST/*ST（大小写不敏感，忽略首尾空白）；None/空串不算 ST。"""
    return _ST_NAME_RE.match((name or "").strip()) is not None


#: 扩池前的生产股池（2026-12 之前 `Data/ingest_config.all_stocks.json` 的 40 只沪市）。
#: 扩池时始终保留现存且非 ST 的成员，其余名额按板块分层抽样补齐——避免「按接口
#: 返回顺序截断」把整池变成单一交易所/单一板块（麦蕊 /hslt/list 深市在前）。
_LEGACY_POOL = (
    "sh.600000", "sh.600004", "sh.600006", "sh.600007", "sh.600008",
    "sh.600009", "sh.600010", "sh.600011", "sh.600012", "sh.600015",
    "sh.600016", "sh.600017", "sh.600018", "sh.600019", "sh.600020",
    "sh.600021", "sh.600022", "sh.600023", "sh.600025", "sh.600026",
    "sh.600027", "sh.600028", "sh.600029", "sh.600030", "sh.600031",
    "sh.600032", "sh.600033", "sh.600035", "sh.600036", "sh.600037",
    "sh.600038", "sh.600039", "sh.600048", "sh.600050", "sh.600051",
    "sh.600052", "sh.600053", "sh.600054", "sh.600055", "sh.600056",
)

#: 200 只股池的板块配额（分层抽样，合计 200）。
#: 北交所当前 `/hslt/list` 未返回任何代码（实测 5230 只仅 sz/sh），故配额为 0；
#: 若接口恢复 BJ，应显式上调本项并同额度下调其它板块。
_BOARD_QUOTAS = {
    "sh_main": 65,   # 沪主板 600/601/603/605（含旧池 40 只）
    "star": 25,      # 科创板 688/689
    "sz_main": 60,   # 深主板 000/001/002/003
    "chinext": 50,   # 创业板 300/301/302
    "bj": 0,         # 北交所
}
_BOARD_ORDER = ("sh_main", "sz_main", "star", "chinext", "bj")

#: 数据源当前不可用的代码 → 扩池时跳过并替换为同板块最近的可选代码。
#: sz.301639（优邦科技）：2026-12-12 实测 `/hsstock/history/.../d/fr/` 持续 503，
#: 批量（3 次重试）与单股补数（多轮重试）均失败；待数据源恢复后可移出本表。
_UNAVAILABLE_CODES = {"sz.301639"}


def stock_board(code: str) -> str:
    """代码 → 板块（沪主板/科创板/深主板/创业板/北交所）。"""
    exch, num = code.split(".")
    if exch == "bj":
        return "bj"
    if exch == "sh":
        return "star" if num[:3] in ("688", "689") else "sh_main"
    return "chinext" if num[:3] in ("300", "301", "302") else "sz_main"


def _evenly_spaced(codes: list[str], n: int) -> list[str]:
    """升序代码中等距取 n 只（含首尾），稳定且覆盖整个代码区间。"""
    if n <= 0 or not codes:
        return []
    if n >= len(codes):
        return list(codes)
    if n == 1:
        return [codes[0]]
    step = (len(codes) - 1) / (n - 1)
    return [codes[int(round(i * step))] for i in range(n)]


def _allocate_quotas(total: int, available: dict, quotas: dict) -> dict:
    """按配额比例分配 total 个名额；超出板块可用量的缺口按固定顺序重分配。"""
    base_total = sum(quotas.values()) or 1
    exact = {b: quotas.get(b, 0) * total / base_total for b in quotas}
    alloc = {b: int(exact[b]) for b in quotas}
    # 最大余数法补齐向下取整损失（同余数按配额从大到小，结果稳定）
    remainder = total - sum(alloc.values())
    for b in sorted(quotas, key=lambda x: (exact[x] - alloc[x], quotas[x]),
                    reverse=True):
        if remainder <= 0:
            break
        alloc[b] += 1
        remainder -= 1
    # 板块供给不足：回收缺口，按固定顺序补给仍有余量的板块
    spare = 0
    for b in list(alloc):
        if alloc[b] > available.get(b, 0):
            spare += alloc[b] - available.get(b, 0)
            alloc[b] = available.get(b, 0)
    while spare > 0:
        progressed = False
        for b in _BOARD_ORDER:
            if spare <= 0:
                break
            room = available.get(b, 0) - alloc[b]
            if room > 0:
                take = min(room, spare)
                alloc[b] += take
                spare -= take
                progressed = True
        if not progressed:
            break
    return alloc


def _replace_unavailable(picked: list[str], board_codes: list[str],
                         selected: set[str]) -> list[str]:
    """把不可用代码替换为同板块内最近的未选代码（先向后、再向前）。"""
    result: list[str] = []
    for code in picked:
        if code not in _UNAVAILABLE_CODES:
            result.append(code)
            continue
        idx = board_codes.index(code)
        candidates = board_codes[idx + 1:] + list(reversed(board_codes[:idx]))
        replacement = next(
            (c for c in candidates
             if c not in selected and c not in result
             and c not in _UNAVAILABLE_CODES),
            None,
        )
        if replacement is None:
            raise RuntimeError(f"{code} 不可用，且同板块内没有可替换代码")
        print(f"警告：{code} 在数据源不可用，替换为同板块 {replacement}")
        result.append(replacement)
    return result


def select_pool(stocks, limit: int | None = None):
    """旧池保留 + 板块分层抽样，返回按代码排序的 ``[(code, name), ...]``。

    ``limit=None`` 保持原语义：返回全部证券（仅按代码排序）。给定 ``limit`` 时，
    旧池成员（现存且非 ST）优先入选，剩余名额按 ``_BOARD_QUOTAS`` 比例在板块间
    分配，并在板块内等距抽样。名单只取决于「代码集合 + 配额」，与接口返回顺序
    无关，可稳定复现。
    """
    if limit is None or limit >= len(stocks):
        return sorted(stocks, key=lambda item: item[0])

    by_code = {code: name for code, name in stocks}
    boards = {
        b: sorted(c for c, _ in stocks if stock_board(c) == b)
        for b in _BOARD_QUOTAS
    }
    available = {b: len(cs) for b, cs in boards.items()}
    alloc = _allocate_quotas(limit, available, _BOARD_QUOTAS)

    selected: set[str] = set()
    for b in _BOARD_ORDER:
        quota = alloc.get(b, 0)
        if quota <= 0:
            continue
        board_codes = boards[b]
        legacy = [c for c in _LEGACY_POOL if c in by_code]
        legacy = [c for c in legacy if stock_board(c) == b][:quota]
        picked = list(legacy)
        if len(picked) < quota:
            rest = [c for c in board_codes if c not in selected and c not in picked]
            picked += _evenly_spaced(rest, quota - len(picked))
        # 抽样后再替换不可用代码：只动单个成员，不让等距网格整体漂移
        picked = _replace_unavailable(picked, board_codes, selected)
        selected.update(picked)

    return [(c, by_code[c]) for c in sorted(selected)]


def latest_trading_day() -> str:
    """返回最近一个交易日（用于 query_all_stock，避免周末/节假日拿到空结果）。"""
    try:
        import exchange_calendars as xcals
        import pandas as pd

        cal = xcals.get_calendar("XSHG")
        today = pd.Timestamp.now().normalize()
        if cal.is_session(today):
            return today.strftime("%Y-%m-%d")
        sessions = cal.sessions_in_range(today - pd.Timedelta(days=10), today)
        return sessions[-1].strftime("%Y-%m-%d")
    except Exception:
        return date.today().strftime("%Y-%m-%d")


def query_all_a_share_baostock(day: str, include_index: bool):
    """BaoStock 备份源：返回 [(code, name), ...]，翻页遍历 query_all_stock。"""
    import baostock as bs

    bs.login()
    try:
        rs = bs.query_all_stock(day=day)
        if rs.error_code != "0":
            raise RuntimeError(f"query_all_stock 失败：{rs.error_msg}")
        out = []
        while rs.error_code == "0" and rs.next():
            row = rs.get_row_data()
            code, trade_status, code_name = row[0], row[1], row[2]
            if not include_index and not is_a_share_stock(code):
                continue
            out.append((code, code_name))
        # 完整性校验（exclude-st-stocks D4「已知风险」）：BaoStock 流被服务端截断时
        # error_code 会转为非 '0'（如 10001001），此时 while 条件恰好为假而退出，
        # 循环「正常」结束且不抛错——函数会静默返回**部分**列表，进而写出一份
        # 「股票不全」的配置（本仓库曾发生的事故成因）。此处显式校验退出原因，
        # 让截断以异常暴露而非静默降级。
        if rs.error_code != "0":
            raise RuntimeError(
                f"query_all_stock 流被截断：error_code={rs.error_code}, "
                f"error_msg={rs.error_msg}（已读到 {len(out)} 只）。"
                "请重试；若持续出现请检查网络/代理。"
            )
        return out
    finally:
        bs.logout()


#: 麦蕊股票列表接口（全市场 A 股代码池）。
_MAIRUI_LIST_PATH = "/hslt/list/{licence}"
_LICENCE_ENV = "MAIRUI_LICENCE"


def fetch_mairui_stock_list(client=None, licence: str | None = None) -> list:
    """调麦蕊 ``/hslt/list/{licence}``，返回原始行列表（`dm`/`mc`/`jys`）。

    许可证只从环境变量 ``MAIRUI_LICENCE`` 读取；缺失时抛 ``RuntimeError``
    （调用方应失败关闭——空列表会被误写成语数极少的配置）。
    """
    licence = (licence or os.environ.get(_LICENCE_ENV, "")).strip()
    if not licence:
        raise RuntimeError(f"未配置 {_LICENCE_ENV}，无法获取麦蕊股票列表")
    if client is None:
        from ChanAnalyse.DataAPI.mairui_client import MairuiClient

        client = MairuiClient(licence)
    rows = client.get(_MAIRUI_LIST_PATH.format(licence=licence))
    if not isinstance(rows, list):
        raise RuntimeError(f"麦蕊股票列表响应不是数组：{type(rows).__name__}")
    return rows


def parse_mairui_stock_list(rows: list, include_index: bool) -> list[tuple[str, str]]:
    """``dm``（``000001.SZ``）→ 项目格式 ``sz.000001``；按 A 股前缀过滤。

    麦蕊列表本身以 A 股为主，但不保证没有 B 股/其它证券；``include_index=True``
    时不做前缀过滤（接口不返回指数时该开关等价于「全部返回项」）。
    """
    from ChanAnalyse.DataAPI.MairuiAPI import from_mairui_code

    out: list[tuple[str, str]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        dm = row.get("dm")
        if not dm:
            continue
        try:
            code = from_mairui_code(dm)
        except ValueError:
            continue
        if not include_index and not is_a_share_stock(code):
            continue
        out.append((code, str(row.get("mc") or "")))
    return out


def query_all_a_share(
    day: str,
    include_index: bool,
    *,
    source: str = "mairui",
    client=None,
    licence: str | None = None,
):
    """按数据源枚举证券，返回 [(code, name), ...]。

    - ``source="mairui"``（默认）：``/hslt/list``，代码转项目格式；
    - ``source="baostock"``（备份）：``bs.query_all_stock(day)``，沿用旧行为。
    """
    source = (source or "mairui").strip().lower()
    if source == "baostock":
        return query_all_a_share_baostock(day, include_index)
    if source != "mairui":
        raise ValueError(f"不支持的数据源：{source!r}（可选：mairui、baostock）")
    return parse_mairui_stock_list(
        fetch_mairui_stock_list(client=client, licence=licence), include_index
    )


def build_config(stocks, kl_types, autypes, db_path, source="mairui"):
    return {
        "db_path": db_path,
        "source": source,
        "defaults": {"autype": autypes[0]},
        "poll_interval_seconds": 60,
        "trading_sessions": [["09:30", "11:30"], ["13:00", "15:00"]],
        "stocks": [
            {"code": code, "kl_types": kl_types, "autypes": autypes}
            for code, _name in stocks
        ],
    }


def main(argv=None):
    p = argparse.ArgumentParser(description="枚举 A 股并生成灌数配置")
    p.add_argument("--day", default=None,
                   help="查询日期 YYYY-MM-DD（仅 --source baostock 使用；默认最近交易日）")
    p.add_argument("--source", choices=("mairui", "baostock"), default="mairui",
                   help="数据源：mairui（默认，证书从 MAIRUI_LICENCE 读取）/ baostock（备份）")
    p.add_argument("--output", default="Data/ingest_config.all_stocks.json",
                   help="输出 JSON 路径")
    p.add_argument("--kl-types", default="K_DAY",
                   help="逗号分隔的 K 线级别，如 K_DAY,K_60M")
    p.add_argument("--autypes", default="QFQ", help="逗号分隔的复权类型")
    p.add_argument("--db-path", default="Data/kl_store.duckdb", help="DuckDB 库路径")
    p.add_argument("--include-index", action="store_true",
                   help="包含指数/基金/B股（默认仅 A 股个股；麦蕊列表本身不含指数）")
    p.add_argument("--limit", type=int, default=None,
                   help="目标只数（缺省生成全部 A 股）；给定值按板块分层抽样，"
                        "保留旧池并跨交易所")
    args = p.parse_args(argv)

    source = args.source
    day = args.day
    if source == "baostock" and day is None:
        day = latest_trading_day()
    kl_types = [x.strip() for x in args.kl_types.split(",") if x.strip()]
    autypes = [x.strip() for x in args.autypes.split(",") if x.strip()]
    if not kl_types or not autypes:
        p.error("--kl-types / --autypes 不能为空")

    if source == "baostock":
        print(f"数据源：BaoStock query_all_stock；查询交易日：{day}"
              f"  （include_index={args.include_index}）")
    else:
        print(f"数据源：麦蕊 /hslt/list（include_index={args.include_index}）")
    stocks = query_all_a_share(day or "", args.include_index, source=source)

    # 剔除 ST/*ST（名称前缀判定）。发生在分层抽样之前：
    # 先满足「排除 ST」这一正确性约束，再按板块配额选股。
    st_codes = {code for code, name in stocks if is_st_name(name)}
    if st_codes:
        print(f"剔除 ST 股票 {len(st_codes)} 只：{', '.join(sorted(st_codes))}")
    stocks = [(code, name) for code, name in stocks if code not in st_codes]

    # 旧池成员若已退市/戴帽/不在数据源列表中，显式告警并跳过
    available_codes = {code for code, _ in stocks}
    missing_legacy = [c for c in _LEGACY_POOL if c not in available_codes]
    if missing_legacy:
        print(f"旧池中已不可用（退市/ST/数据源缺失）{len(missing_legacy)} 只："
              f"{', '.join(missing_legacy)}")

    # 分层抽样（旧池优先），与接口返回顺序无关
    stocks = select_pool(stocks, args.limit)
    print(f"命中证券 {len(stocks)} 只")

    dist = collections.Counter(c.split(".")[0] for c, _ in stocks)
    board_dist = collections.Counter(stock_board(c) for c, _ in stocks)
    print("交易所分布：", dict(dist))
    print("板块分布：", dict(board_dist))
    if len(stocks) > 1 and len(dist) < 2:
        p.error("股池只含单一交易所（疑似按接口返回顺序截断），已中止；"
                "请检查 select_pool 的分层抽样逻辑")

    cfg = build_config(stocks, kl_types, autypes, args.db_path, source=source)
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)

    print(f"已写入 {args.output}")
    print(f"随后执行：PYTHONPATH=. python Data/download_kl.py --config {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
