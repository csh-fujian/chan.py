"""股池配置测试（纯静态，不触网、不连库）。

覆盖 Task 10 对 ``Data/ingest_config.all_stocks.json`` 的约束：

1. 扩展后的股池恰好 200 只，每只声明日线 ``K_DAY`` + 前复权 ``QFQ``；
2. 配置显式声明数据源 ``mairui``（不依赖命令行 ``--source``）；
3. 所有代码均为项目规范格式 ``exch.NNNNNN``（如 ``sz.000001``）；
4. 扩池是「扩容」而非「替换」：旧生产池（现存且非 ST）全部保留；
5. 股池跨交易所（不能退化成单一交易所）。

配置由 ``Data/gen_stock_list.py --limit 200`` 生成，本测试只读 JSON。
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from ChanAnalyse.Common.CEnum import KL_TYPE

CONFIG_PATH = (
    Path(__file__).resolve().parents[2] / "Data" / "ingest_config.all_stocks.json"
)
EXAMPLE_CONFIG_PATH = (
    Path(__file__).resolve().parents[2] / "Data" / "ingest_config.example.json"
)
INDEX_CONFIG_PATH = (
    Path(__file__).resolve().parents[2] / "Data" / "ingest_config.index.json"
)
MINUTE_CONFIG_PATH = (
    Path(__file__).resolve().parents[2] / "Data" / "ingest_config.minute.json"
)

#: 项目内统一的股票代码格式（交易所小写 + 6 位数字）。
_CODE_RE = re.compile(r"^(sh|sz|bj)\.\d{6}$")

#: 扩池前的生产股池（2026-12 之前配置的 40 只沪市），扩池后必须仍在池内。
LEGACY_POOL = {
    "sh.600000", "sh.600004", "sh.600006", "sh.600007", "sh.600008",
    "sh.600009", "sh.600010", "sh.600011", "sh.600012", "sh.600015",
    "sh.600016", "sh.600017", "sh.600018", "sh.600019", "sh.600020",
    "sh.600021", "sh.600022", "sh.600023", "sh.600025", "sh.600026",
    "sh.600027", "sh.600028", "sh.600029", "sh.600030", "sh.600031",
    "sh.600032", "sh.600033", "sh.600035", "sh.600036", "sh.600037",
    "sh.600038", "sh.600039", "sh.600048", "sh.600050", "sh.600051",
    "sh.600052", "sh.600053", "sh.600054", "sh.600055", "sh.600056",
}

#: 扩池时已戴帽（ST）的旧池成员：按既定 ST 排除策略剔除，属预期缺失。
LEGACY_ST_AT_EXPANSION = {"sh.600053"}


def load_config() -> dict:
    return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))


def config_codes() -> list[str]:
    return [s["code"] for s in load_config()["stocks"]]


def test_config_has_200_stocks():
    """股池恰好 200 只、无重复，且每只至少要求日线 K_DAY + 前复权。"""
    stocks = load_config()["stocks"]

    assert len(stocks) == 200
    assert len({s["code"] for s in stocks}) == 200
    # 用「包含」而非「等于」：将来加入 K_5M/K_60M 不应误红。
    assert all("K_DAY" in s["kl_types"] for s in stocks)
    assert all("QFQ" in s["autypes"] for s in stocks)


def test_config_declares_source_mairui():
    """配置自身声明麦蕊主源（灌数命令可省略 ``--source``）。"""
    assert load_config().get("source") == "mairui"


def test_all_codes_are_normalized_format():
    """所有代码均为 ``exch.NNNNNN``，不含麦蕊原始 ``000001.SZ`` 形态。"""
    assert [c for c in config_codes() if not _CODE_RE.match(c)] == []


def test_config_keeps_legacy_pool():
    """扩容不能替换旧池：旧 40 只中除已戴帽的 sh.600053 外必须全部保留。"""
    codes = set(config_codes())
    expected = LEGACY_POOL - LEGACY_ST_AT_EXPANSION

    assert expected - codes == set()
    # 被剔除的只能是被 ST 规则排除的那只，不能有其它旧成员丢失
    assert LEGACY_POOL - codes == LEGACY_ST_AT_EXPANSION


def test_config_covers_multiple_exchanges():
    """股池必须跨交易所，防止再次退化成「接口返回顺序前 200 只」。"""
    exchanges = {c.split(".")[0] for c in config_codes()}

    assert len(exchanges) >= 2


def _load_config(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize(
    ("name", "path"),
    [
        ("example", EXAMPLE_CONFIG_PATH),
        ("index", INDEX_CONFIG_PATH),
        ("minute", MINUTE_CONFIG_PATH),
    ],
)
def test_minute_levels_use_none_autype(name, path):
    """分钟级 autype 必须是 NONE（或空，走 autype_for 默认）；日线不受此限。"""
    if not path.exists():
        pytest.skip(f"{name} 配置不存在（外部维护/gitignore）：{path.name}")

    cfg = _load_config(path)
    default_autype = cfg.get("defaults", {}).get("autype", "QFQ")
    offenders = []
    for stock in cfg.get("stocks", []):
        autypes = stock.get("autypes") or [default_autype]
        for kt_name in stock.get("kl_types", ["K_DAY"]):
            kt = KL_TYPE[kt_name]
            if kt.value < KL_TYPE.K_DAY.value:
                offenders.extend(
                    (stock["code"], kt_name, au)
                    for au in autypes
                    if au != "NONE"
                )
    assert not offenders, f"{name} 分钟级 autype 必须 NONE：{offenders[:10]}"


def test_minute_config_defaults_to_none():
    """分钟线配置的缺省复权口径必须是 NONE。"""
    if not MINUTE_CONFIG_PATH.exists():
        pytest.skip("分钟配置不存在（外部维护/gitignore）")

    cfg = _load_config(MINUTE_CONFIG_PATH)
    assert cfg.get("defaults", {}).get("autype") == "NONE"


def test_minute_config_all_stocks_declare_none():
    """分钟线配置的每只股票都必须显式声明 ``autypes=['NONE']``。"""
    if not MINUTE_CONFIG_PATH.exists():
        pytest.skip("分钟配置不存在（外部维护/gitignore）")

    cfg = _load_config(MINUTE_CONFIG_PATH)
    bad = [
        (stock["code"], stock.get("autypes"))
        for stock in cfg.get("stocks", [])
        if stock.get("autypes") != ["NONE"]
    ]
    assert not bad, f"分钟配置仍有非 NONE autypes：{bad[:10]}"
    assert cfg.get("stocks"), "分钟配置为空"


def test_example_config_splits_mixed_levels():
    """示例配置同一标的不得混排日线与分钟级（否则单一 autypes 无法同时正确）。"""
    cfg = _load_config(EXAMPLE_CONFIG_PATH)
    for stock in cfg.get("stocks", []):
        levels = [KL_TYPE[name] for name in stock.get("kl_types", ["K_DAY"])]
        has_minute = any(level.value < KL_TYPE.K_DAY.value for level in levels)
        has_day = any(level.value >= KL_TYPE.K_DAY.value for level in levels)
        assert not (has_minute and has_day), (
            f"{stock['code']} 同时声明日线与分钟级，应拆成多条并分别设置 autypes"
        )
