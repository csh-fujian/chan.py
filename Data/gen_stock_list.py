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
    PYTHONPATH=. python Data/gen_stock_list.py --limit 20              # 调试：只取前 20 只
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
    p.add_argument("--limit", type=int, default=None, help="调试用：只取前 N 只")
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

    # 剔除 ST/*ST（名称前缀判定）。发生在 --limit 截断之前：
    # --limit 是最终输出规模的调试上限，应先满足「排除 ST」这一正确性约束，
    # 保证 `--limit 20` 得到的是 20 只非 ST 股票（而非「20 只原始证券再剔 ST」）。
    st_codes = {code for code, name in stocks if is_st_name(name)}
    if st_codes:
        print(f"剔除 ST 股票 {len(st_codes)} 只：{', '.join(sorted(st_codes))}")
    stocks = [(code, name) for code, name in stocks if code not in st_codes]

    if args.limit:
        stocks = stocks[: args.limit]
    print(f"命中证券 {len(stocks)} 只")

    # 交易所分布统计
    dist = collections.Counter(c.split(".")[0] for c, _ in stocks)
    print("交易所分布：", dict(dist))

    cfg = build_config(stocks, kl_types, autypes, args.db_path, source=source)
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)

    print(f"已写入 {args.output}")
    print(f"随后执行：PYTHONPATH=. python Data/download_kl.py --config {args.output}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
