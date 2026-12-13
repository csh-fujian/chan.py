# -*- coding: utf-8 -*-
"""
agent 注册表与领域工具集冒烟测试（Task 4）。

运行（worktree 根目录）：
    PYTHONPATH=. .venv/Scripts/python.exe Debug/test_agent_tools.py

不依赖 PG / DuckDB：所有 store 函数均在测试内 stub，只验证
- 注册表 6 键与 effective_agents 的 DB 覆盖/禁用语义；
- 工具函数三分支、错误不外抛；
- 结构上下文与 qa.py 现行为等价（同一函数、同一输出）；
- add/remove_watchlist 的角色校验与真函数调用；
- TOOL_SPECS 只暴露业务参数（无 user_role）。
"""

import sys
import traceback
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal

from WebAPI import bsp_store, monitor_store, pattern_store, stock_store, watchlist_store
from WebAPI.agents import registry
from WebAPI.agents.tools import chan_structure, helper, market_scan, monitor
from WebAPI.disclaimer import FORBIDDEN_WORDS
from WebAPI.wecom import agent_store

FAILURES: list[str] = []


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def check(cond: bool, msg: str) -> None:
    """断言失败即抛 AssertionError（由 run 统一收集）。"""
    if not cond:
        raise AssertionError(msg)


@contextmanager
def patch(obj, name: str, value):
    """临时替换对象属性，退出时恢复。"""
    old = getattr(obj, name)
    setattr(obj, name, value)
    try:
        yield
    finally:
        setattr(obj, name, old)


def _ts(ms: int) -> str:
    """与工具模块相同的毫秒 → 文本格式（仅测试断言用）。"""
    return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M")


def _fake_chan(base_ms: int = 1700000000000) -> dict:
    """构造足量结构数据，用于验证 CTX_* 裁剪与各段拼装。"""
    klines = [
        {
            # 分钟级递增，避免与其他段（小时/日级）的时间戳撞车
            "timestamp": base_ms + i * 60_000,
            "open": 10.0 + i,
            "high": 10.5 + i,
            "low": 9.8 + i,
            "close": 10.2 + i,
            "volume": 1000 + i,
        }
        for i in range(25)
    ]
    bi = [
        {
            "dir": "up" if i % 2 == 0 else "down",
            "begin": {"t": base_ms + i * 7200_000, "v": 10.0 + i},
            "end": {"t": base_ms + (i + 1) * 7200_000, "v": 10.5 + i},
            "is_sure": i % 3 != 0,
        }
        for i in range(12)
    ]
    seg = [
        {
            "dir": "up" if i % 2 == 0 else "down",
            "begin": {"t": base_ms + i * 86400_000, "v": 10.0 + i},
            "end": {"t": base_ms + (i + 1) * 86400_000, "v": 11.0 + i},
            "is_sure": i % 2 == 0,
        }
        for i in range(5)
    ]

    def _zs(prefix: int, n: int) -> list[dict]:
        return [
            {
                "begin_t": base_ms + (prefix + i) * 86400_000,
                "end_t": base_ms + (prefix + i + 1) * 86400_000,
                "high": 10.6 + i,
                "low": 10.0 + i,
                "mid": 10.3 + i,
            }
            for i in range(n)
        ]

    return {
        "klines": klines,
        "bi": bi,
        "seg": seg,
        "zs": _zs(0, 5),
        "seg_zs": _zs(10, 2),
        "bsp": [
            {
                "is_buy": i % 2 == 0,
                "types": ["1", "1p"] if i % 2 == 0 else [],
                "t": base_ms + i * 3600_000,
                "v": 10.0 + i,
            }
            for i in range(7)
        ],
    }


# ---------------------------------------------------------------------------
# 注册表
# ---------------------------------------------------------------------------

def test_registry_agents() -> None:
    """6 个 agent 键齐全，工具名与角色符合约定。"""
    check(
        set(registry.AGENTS)
        == {"structure", "analysis", "market", "monitor", "helper", "fallback"},
        "AGENTS 键必须恰为 structure/analysis/market/monitor/helper/fallback",
    )
    for key, spec in registry.AGENTS.items():
        check(spec.key == key, f"AgentSpec.key 与字典键不一致: {key}")
        check(bool(spec.name), f"{key} 缺少名称")
        check(bool(spec.default_prompt), f"{key} 缺少默认提示词")
        check(spec.min_role in ("viewer", "trader"), f"{key} min_role 非法: {spec.min_role}")
        check(len(spec.default_prompt.splitlines()) <= 60, f"{key} 提示词超过 60 行")
        # 纪律：统一禁用词表 + 不承诺胜率
        for banned in (*FORBIDDEN_WORDS, "胜率承诺"):
            check(banned not in spec.default_prompt, f"{key} 提示词仍含禁用表述: {banned}")

    check(registry.AGENTS["fallback"].tools == [], "fallback 不应有工具")
    check(registry.AGENTS["fallback"].min_role == "viewer", "fallback min_role 应为 viewer")
    check(
        registry.AGENTS["structure"].tools
        == [
            "search_stock",
            "get_chan_structure",
            "get_multi_level_structure",
            "query_signal_outcome",
            "get_market_sentiment",
            "get_money_flow",
        ],
        "structure 工具白名单不符",
    )
    check(
        registry.AGENTS["analysis"].tools
        == [
            "search_stock",
            "get_stock_analysis",
            "get_multi_level_structure",
            "query_signal_outcome",
            "get_market_sentiment",
            "get_money_flow",
            "get_sector_ranking",
        ],
        "analysis 工具白名单不符",
    )
    check(
        registry.AGENTS["analysis"].name == "单股综合分析",
        "analysis 名称不符",
    )
    check(
        registry.AGENTS["analysis"].min_role == "viewer",
        "analysis min_role 应为 viewer",
    )
    check(
        registry.AGENTS["market"].tools
        == [
            "query_recent_bsp",
            "query_recent_patterns",
            "query_signal_outcome",
            "get_multi_level_structure",
            "get_market_sentiment",
            "get_money_flow",
            "get_sector_ranking",
        ],
        "market 工具白名单不符",
    )
    check(
        registry.AGENTS["monitor"].tools
        == [
            "search_stock",
            "list_watchlist",
            "list_monitoring",
            "add_watchlist",
            "remove_watchlist",
        ],
        "monitor 工具白名单不符",
    )
    check(registry.AGENTS["helper"].tools == ["get_help"], "helper 工具白名单不符")
    check("自选 加" in registry.AGENTS["helper"].default_prompt, "helper 提示词应含命令清单")

    expected_tools = {
        "search_stock",
        "get_chan_structure",
        "get_stock_analysis",
        "get_multi_level_structure",
        "query_recent_bsp",
        "query_recent_patterns",
        "query_signal_outcome",
        "list_watchlist",
        "list_monitoring",
        "add_watchlist",
        "remove_watchlist",
        "get_help",
        "get_market_sentiment",
        "get_money_flow",
        "get_sector_ranking",
    }
    check(set(registry.TOOL_SPECS) == expected_tools, "TOOL_SPECS 工具名集合不符")
    for name, spec in registry.TOOL_SPECS.items():
        check(spec.get("type") == "function", f"{name} 缺少 type=function")
        fn = spec.get("function", {})
        check(fn.get("name") == name, f"{name} function.name 不一致")
        check(isinstance(fn.get("parameters"), dict), f"{name} 缺少 parameters")
    check(
        registry.TOOL_MIN_ROLE
        == {
            "monitor.add_watchlist": "trader",
            "monitor.remove_watchlist": "trader",
            "query_signal_outcome": "viewer",
            "get_multi_level_structure": "viewer",
            "get_market_sentiment": "viewer",
            "get_money_flow": "viewer",
            "get_sector_ranking": "viewer",
        },
        "TOOL_MIN_ROLE 不符",
    )
    pattern_props = registry.TOOL_SPECS["query_recent_patterns"]["function"]["parameters"][
        "properties"
    ]
    check(
        set(pattern_props) == {"days", "direction"},
        f"形态工具 Schema 应为 days/direction: {set(pattern_props)}",
    )
    # 裁决：Schema 只暴露业务参数，user_role 由 runner 注入
    for name, spec in registry.TOOL_SPECS.items():
        props = spec["function"]["parameters"].get("properties", {})
        check("user_role" not in props, f"{name} Schema 不应暴露 user_role")


def test_effective_agents() -> None:
    """DB 覆盖：非空 system_prompt 覆盖，空串用默认，enabled=false 剔除，缺行保留默认。"""
    overrides = {
        "structure": {"name": "结构", "system_prompt": "自定义结构提示", "enabled": True},
        "market": {"name": "市场", "system_prompt": "", "enabled": True},
        "helper": {"name": "助手", "system_prompt": "不该生效", "enabled": False},
    }
    with patch(agent_store, "load_agent_overrides", lambda: overrides):
        agents = registry.effective_agents()

    check(
        set(agents) == {"structure", "analysis", "market", "monitor", "fallback"},
        "effective_agents 键集合不符",
    )
    check(agents["structure"].default_prompt == "自定义结构提示", "非空 system_prompt 应覆盖默认")
    check(
        agents["structure"].name == registry.AGENTS["structure"].name,
        "effective_agents 只覆盖 system_prompt/enabled，不应改 name",
    )
    check(
        agents["market"].default_prompt == registry.AGENTS["market"].default_prompt,
        "空 system_prompt 应沿用注册表默认",
    )
    check(
        agents["monitor"].default_prompt == registry.AGENTS["monitor"].default_prompt,
        "DB 缺行时应用注册表默认",
    )
    check("helper" not in agents, "enabled=false 的 agent 必须剔除")


# ---------------------------------------------------------------------------
# 结构工具
# ---------------------------------------------------------------------------

def test_search_stock_branches() -> None:
    """搜索 0 / 1 / 多候选三分支。"""
    # 0 个
    with patch(stock_store, "list_stocks", lambda q="", page_size=20: {"items": []}):
        out = chan_structure.search_stock("不存在的票")
    check("未找到" in out, f"0 命中应提示未找到: {out!r}")

    # 1 个
    one = [{"code": "sz.000001", "name": "平安银行"}]
    captured = {}

    def _one(**kwargs):
        captured.update(kwargs)
        return {"items": one}

    with patch(stock_store, "list_stocks", _one):
        out = chan_structure.search_stock("平安银行")
    check(out == "sz.000001 平安银行", f"单命中输出不符: {out!r}")
    check(captured.get("q") == "平安银行", "search_stock 应传 q=query")
    check(captured.get("page_size") == 5, "search_stock 应传 page_size=5")

    # 多候选
    many = [
        {"code": "sz.000001", "name": "平安银行"},
        {"code": "sh.600000", "name": "浦发银行"},
    ]
    with patch(stock_store, "list_stocks", lambda **kwargs: {"items": many}):
        out = chan_structure.search_stock("银行")
    check("sz.000001" in out and "sh.600000" in out, f"多候选应列出代码: {out!r}")
    check("明确" in out or "具体" in out, f"多候选应要求用户明确: {out!r}")


def test_structure_context_matches_qa() -> None:
    """build_structure_context 与 qa.py 现行为等价（同一函数、裁剪与分段一致）。"""
    from WebAPI.routers import qa

    check(
        qa.build_structure_context is chan_structure.build_structure_context,
        "qa.py 必须导入同一个 build_structure_context",
    )

    fake = _fake_chan()
    seen: list[tuple] = []

    def _fake_serialized(code, period, **kwargs):
        seen.append((code, period))
        return fake

    with patch(chan_structure, "get_serialized_chan", _fake_serialized):
        text = chan_structure.build_structure_context("sz.000001", "1d")

    check(seen == [("sz.000001", "1d")], f"get_serialized_chan 入参不符: {seen}")
    check(text.startswith("【缠论结构上下文】标的 sz.000001 周期 1d"), f"头部不符: {text[:60]!r}")
    for head in ("一、最近K线", "二、笔:", "三、线段:", "四、笔中枢:", "五、线段中枢:", "六、买卖点:"):
        check(head in text, f"缺少分段: {head}")
    # CTX_KLINES=20：25 根只保留后 20 根
    check(text.count(" O=") == 20, f"K线裁剪应为 20 行，实际 {text.count(' O=')}")
    check(_ts(fake["klines"][4]["timestamp"]) not in text, "最早的 5 根 K 线应被裁掉")
    check(_ts(fake["klines"][24]["timestamp"]) in text, "最近的 K 线应保留")
    # CTX_BSP=5
    check(text.count(" @") == 5, f"买卖点裁剪应为 5 行，实际 {text.count(' @')}")
    check("（未确认）" in text, "is_sure=false 的结构应标注未确认")
    check("买 1/1p @" in text, "买点类型应拼接")


def test_get_chan_structure_and_errors() -> None:
    """结构工具：正常返回上下文；数据源失败返回错误文案且不外抛。"""
    fake = _fake_chan()
    calls: list[tuple] = []

    def _fake_serialized(code, period, **kwargs):
        calls.append((code, period))
        return fake

    with patch(chan_structure, "get_serialized_chan", _fake_serialized):
        out = chan_structure.get_chan_structure("sz.000001")
    check("【缠论结构上下文】" in out, "get_chan_structure 应返回结构上下文")
    check(calls == [("sz.000001", "1d")], f"period 默认应为 1d: {calls}")

    def _boom(*args, **kwargs):
        raise RuntimeError("duckdb down")

    with patch(chan_structure, "get_serialized_chan", _boom):
        check(chan_structure.build_structure_context("sz.000001", "1d") == "", "失败应静默返回空串")
        out = chan_structure.get_chan_structure("sz.000001", "1d")
    check(isinstance(out, str) and "取不到" in out, f"失败应返回中文错误文案: {out!r}")

    # search_stock 异常也不外抛
    with patch(stock_store, "list_stocks", _boom):
        out = chan_structure.search_stock("平安银行")
    check(isinstance(out, str) and "取不到" in out, f"搜索异常应返回错误文案: {out!r}")


# ---------------------------------------------------------------------------
# 市场扫描
# ---------------------------------------------------------------------------

def test_query_recent_bsp() -> None:
    """买卖点摘要：日期窗口、类型/方向解析、min_grade 过滤、20 条上限。"""
    items = [
        {
            "code": "sz.000001",
            "name": "平安银行",
            "bsp_date": "2026-12-03",
            "bsp_type": "2",
            "is_buy": True,
            "grade_score": 80,
            "is_sure": True,
        },
        {
            "code": "sh.600000",
            "name": "浦发银行",
            "bsp_date": "2026-12-02",
            "bsp_type": "3a",
            "is_buy": False,
            "grade_score": 50,
            "is_sure": False,
        },
        {
            "code": "sz.000002",
            "name": "万科A",
            "bsp_date": "2026-12-01",
            "bsp_type": "1",
            "is_buy": True,
            "grade_score": None,
            "is_sure": False,
        },
    ]
    captured: list[dict] = []

    def _fake_query(**kwargs):
        captured.append(kwargs)
        return {"items": items, "total": len(items)}

    with patch(bsp_store, "query_bsp", _fake_query):
        out = market_scan.query_recent_bsp(days=3, min_grade=60, bsp_type="2B")

    check(captured, "应调用 query_bsp")
    kw = captured[0]
    check(kw.get("page_size") == 50, "page_size 应为 50")
    check(kw.get("date_from"), "应传 date_from")
    check(kw.get("bsp_types") == ["2"], f"2B 应解析为 ['2']: {kw.get('bsp_types')}")
    check(kw.get("is_buy") is True, "2B 应约束 is_buy=True")
    check("平安银行" in out and "sz.000001" in out, "保留分数达标的行")
    check("浦发银行" not in out, "低于 min_grade 的行应过滤")
    check("万科A" not in out, "无分行的行在 min_grade>0 时应过滤")
    check("已确认" in out, "应展示确认态")


def test_query_recent_patterns() -> None:
    """形态摘要：direction 直传；预测信息仅在 detail.predict 为 dict 时追加。"""
    items = [
        {
            "code": "sz.000001",
            "pattern_type": "bottom_divergence",
            "pattern_date": "2026-12-03",
            "score": 72,
            "direction": "buy",
            "invalid": False,
            "detail": {
                "name": "平安银行",
                "predict": {"state": "pending", "outcome": "up"},
            },
        },
        {
            "code": "sh.600000",
            "pattern_type": "top_divergence",
            "pattern_date": "2026-12-02",
            "score": 60,
            "direction": "sell",
            "invalid": True,
            "detail": {"name": "浦发银行"},
        },
    ]
    captured: list[dict] = []

    def _fake_query(**kwargs):
        captured.append(kwargs)
        return {"items": items, "total": len(items)}

    with patch(pattern_store, "query_patterns", _fake_query):
        out = market_scan.query_recent_patterns(days=5, direction="buy")

    kw = captured[0]
    check(kw.get("direction") == "buy", f"direction 应直传: {kw}")
    check(kw.get("date_from"), "应传 date_from")
    check(kw.get("page_size") == 50, "page_size 应为 50")
    check("平安银行" in out and "bottom_divergence" in out, f"摘要字段缺失: {out!r}")
    check("72" in out and "有效" in out, f"分数/有效性缺失: {out!r}")
    # 第一行 detail.predict 存在 → 追加预测；第二行缺失 → 不追加
    check("预测:pending" in out, f"存在 detail.predict 时应追加预测信息: {out!r}")
    check(out.count("预测:") == 1, f"无 predict 的行不应追加预测信息: {out!r}")

    captured.clear()
    with patch(pattern_store, "query_patterns", _fake_query):
        market_scan.query_recent_patterns()
    check(captured[0].get("direction") == "", "默认 direction 为空串（全部）")

    # pred 为 dict 但无 state/outcome → 退化为「有」；非 dict → 不追加
    items[0]["detail"]["predict"] = {"score": 0.8}
    items[1]["detail"]["predict"] = "up"
    captured.clear()
    with patch(pattern_store, "query_patterns", _fake_query):
        out = market_scan.query_recent_patterns()
    check("预测:有" in out, f"dict 无 state/outcome 时应显示「有」: {out!r}")
    check(out.count("预测:") == 1, f"非 dict 的 predict 不应追加: {out!r}")

    def _boom(**kwargs):
        raise RuntimeError("pg down")

    with patch(pattern_store, "query_patterns", _boom):
        out = market_scan.query_recent_patterns()
    check(isinstance(out, str) and "取不到" in out, f"异常应返回错误文案: {out!r}")


# ---------------------------------------------------------------------------
# 监控与自选
# ---------------------------------------------------------------------------

def test_list_watchlist_and_monitoring() -> None:
    """自选文件夹/股票与监控列表摘要。"""
    folders = [
        {"id": 1, "name": "默认自选", "codes": ["sz.000001"], "stock_count": 1},
        {"id": 2, "name": "观察", "codes": [], "stock_count": 0},
    ]
    stocks = {"1": [{"code": "sz.000001", "name": "平安银行"}], "2": []}

    def _fake_stocks(folder_id, q=""):
        return stocks[str(folder_id)]

    with patch(watchlist_store, "list_folders", lambda: folders), patch(
        watchlist_store, "get_folder_stocks", _fake_stocks
    ):
        out = monitor.list_watchlist()
    check("默认自选" in out and "平安银行" in out, f"应列出文件夹与股票: {out!r}")
    check("观察" in out, "应列出空文件夹")

    with patch(watchlist_store, "list_folders", lambda: []), patch(
        watchlist_store, "get_folder_stocks", _fake_stocks
    ):
        out = monitor.list_watchlist()
    check("空" in out, f"无文件夹应提示为空: {out!r}")

    rows = [
        {
            "code": "sh.600000",
            "name": "浦发银行",
            "kl_type": "K_DAY",
            "entry_price": Decimal("10.0"),
            "status": "monitoring",
            "pnl_pct": Decimal("1.25"),
        }
    ]
    captured = {}

    def _fake_mon(keyword="", group_id=None):
        captured["keyword"] = keyword
        return rows

    with patch(monitor_store, "list_monitoring", _fake_mon):
        out = monitor.list_monitoring("浦发")
    check(captured.get("keyword") == "浦发", "应透传 keyword")
    check("浦发银行" in out and "sh.600000" in out, f"监控摘要缺失: {out!r}")
    check("+1.25%" in out, f"Decimal 盈亏应格式化输出: {out!r}")

    with patch(monitor_store, "list_monitoring", lambda keyword="", **kwargs: []):
        out = monitor.list_monitoring()
    check("没有" in out or "空" in out, f"无监控应提示: {out!r}")


def test_watchlist_write_roles() -> None:
    """viewer 拒绝（不触库），trader/admin 调用真函数；remove 同口径。"""
    state = {"added": [], "removed": [], "folders": 0}

    def _folders():
        state["folders"] += 1
        return [{"id": 7, "name": "默认自选", "codes": ["sz.000002"]}]

    def _add(folder_id, code):
        state["added"].append((folder_id, code))
        return True

    def _remove(folder_id, code):
        state["removed"].append((folder_id, code))
        return True

    with patch(watchlist_store, "list_folders", _folders), patch(
        watchlist_store, "add_stock", _add
    ), patch(watchlist_store, "remove_stock", _remove):
        viewer_add = monitor.add_watchlist("sz.000001", "viewer")
        viewer_remove = monitor.remove_watchlist("sz.000001", "viewer")
        check("权限" in viewer_add, f"viewer 加自选应拒绝: {viewer_add!r}")
        check("权限" in viewer_remove, f"viewer 删自选应拒绝: {viewer_remove!r}")
        check(state["added"] == [] and state["removed"] == [], "viewer 不应触库")
        check(state["folders"] == 0, "viewer 不应读取文件夹")

        trader_add = monitor.add_watchlist("000001", "trader")
        check(state["added"] == [(7, "sz.000001")], f"trader 应调用 add_stock 且补前缀: {state['added']}")
        check("已加入" in trader_add, f"成功文案不符: {trader_add!r}")

        admin_add = monitor.add_watchlist("sh.600000", "admin")
        check(state["added"][-1] == (7, "sh.600000"), "admin 应允许加自选")
        check("已加入" in admin_add, "admin 成功文案不符")

        trader_remove = monitor.remove_watchlist("sz.000002", "trader")
        check(state["removed"] == [(7, "sz.000002")], f"trader 应调用 remove_stock: {state['removed']}")
        check("移出" in trader_remove, f"移出文案不符: {trader_remove!r}")

    # 无文件夹时自动建默认文件夹
    created = []

    def _create(name):
        created.append(name)
        return {"id": 9, "name": name, "codes": []}

    with patch(watchlist_store, "list_folders", lambda: []), patch(
        watchlist_store, "create_folder", _create
    ), patch(watchlist_store, "add_stock", _add):
        out = monitor.add_watchlist("sz.000001", "trader")
    check(created == ["默认自选"], f"无文件夹应创建默认自选: {created}")
    check(state["added"][-1] == (9, "sz.000001"), "应加入新建的默认文件夹")
    check("已加入" in out, f"建夹后文案不符: {out!r}")

    # 已在自选中：add_stock 返回 False
    with patch(watchlist_store, "list_folders", _folders), patch(
        watchlist_store, "add_stock", lambda folder_id, code: False
    ):
        out = monitor.add_watchlist("sz.000002", "trader")
    check("已在" in out, f"重复添加文案不符: {out!r}")

    # 异常不外抛
    def _boom():
        raise RuntimeError("pg down")

    with patch(watchlist_store, "list_folders", _boom):
        out = monitor.add_watchlist("sz.000001", "trader")
        out2 = monitor.list_watchlist()
    check(isinstance(out, str) and "取不到" in out, f"加自选异常应返回错误文案: {out!r}")
    check(isinstance(out2, str) and "取不到" in out2, f"自选读取异常应返回错误文案: {out2!r}")


def test_watchlist_code_normalization() -> None:
    """写路径复用 meta_sync.normalize_code：6→sh、0/3→sz、4/8/9→bj；无法归一回中文提示且不写库。"""
    state = {"added": [], "removed": [], "folders": 0}

    def _folders():
        state["folders"] += 1
        return [{"id": 7, "name": "默认自选", "codes": []}]

    def _add(folder_id, code):
        state["added"].append((folder_id, code))
        return True

    def _remove(folder_id, code):
        state["removed"].append((folder_id, code))
        return True

    with patch(watchlist_store, "list_folders", _folders), patch(
        watchlist_store, "add_stock", _add
    ), patch(watchlist_store, "remove_stock", _remove):
        # 裸 6 位与异构格式统一落到权威归一格式
        monitor.add_watchlist("000001", "trader")
        monitor.add_watchlist("600000", "trader")
        monitor.add_watchlist("830799", "trader")
        monitor.add_watchlist("SH600000", "trader")
        monitor.add_watchlist("000001.SZ", "trader")
        check(
            state["added"]
            == [
                (7, "sz.000001"),
                (7, "sh.600000"),
                (7, "bj.830799"),
                (7, "sh.600000"),
                (7, "sz.000001"),
            ],
            f"市场前缀归一不符: {state['added']}",
        )

        # 名称无法归一：返回中文提示，不读文件夹、不写库
        before = len(state["added"])
        out = monitor.add_watchlist("平安银行", "trader")
        check("6 位" in out and "000001" in out, f"无法归一应提示 6 位代码: {out!r}")
        check(len(state["added"]) == before, f"无法归一不应写入: {state['added']}")
        check(state["folders"] == 5, f"无法归一不应读取文件夹: {state['folders']}")

        # remove 同口径
        out = monitor.remove_watchlist("平安银行", "trader")
        check("6 位" in out, f"删自选无法归一应提示: {out!r}")
        check(state["removed"] == [], f"无法归一不应移出: {state['removed']}")
        check(state["folders"] == 5, "删自选无法归一不应读取文件夹")


# ---------------------------------------------------------------------------
# 帮助
# ---------------------------------------------------------------------------

def test_get_help() -> None:
    """静态帮助含能力、示例问法、命令与推送时点。"""
    out = helper.get_help()
    check(isinstance(out, str) and out, "get_help 应返回非空字符串")
    for kw in ("能力", "示例", "帮助", "新话题", "自选 加", "自选 删", "09:26", "17:00"):
        check(kw in out, f"帮助文案缺少: {kw}")


# ---------------------------------------------------------------------------
# 运行器
# ---------------------------------------------------------------------------

TESTS = [
    ("注册表 6 键与工具元数据", test_registry_agents),
    ("effective_agents 覆盖/禁用", test_effective_agents),
    ("search_stock 三分支", test_search_stock_branches),
    ("结构上下文与 qa.py 等价", test_structure_context_matches_qa),
    ("get_chan_structure 与异常兜底", test_get_chan_structure_and_errors),
    ("query_recent_bsp 摘要", test_query_recent_bsp),
    ("query_recent_patterns 摘要", test_query_recent_patterns),
    ("自选/监控列表", test_list_watchlist_and_monitoring),
    ("自选写操作角色校验", test_watchlist_write_roles),
    ("自选代码归一（meta_sync.normalize_code）", test_watchlist_code_normalization),
    ("get_help 帮助文案", test_get_help),
]


def main() -> int:
    for name, fn in TESTS:
        try:
            fn()
        except Exception as exc:
            FAILURES.append(name)
            print(f"[FAIL] {name}: {exc}")
            traceback.print_exc()
        else:
            print(f"[OK] {name}")
    if FAILURES:
        print(f"\n{len(FAILURES)} 个测试失败: {', '.join(FAILURES)}")
        return 1
    print("\nALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
