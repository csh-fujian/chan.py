# -*- coding: utf-8 -*-
"""
主 agent 路由器冒烟测试（Task 5）。

运行（worktree 根目录）：
    PYTHONPATH=. .venv/Scripts/python.exe Debug/test_agent_router.py

不依赖 PG / 网络：`wecom.settings.get_setting` 与 `llm_client.chat` 均在
测试内用赋值/补丁替换，只验证路由契约：
- tools 模式一次 chat、单 route 函数、强制 tool_choice；
- code 经 meta_sync.normalize_code 归一（6→sh、0/3→sz、4/8/9→bj）；
- 缺 code/period 时继承 last_code/last_period；
- 低置信度/未知 agent → clarify；LLMError/解析失败 → 关键词兜底；
- json 模式容忍 markdown 代码围栏，垃圾输出回落关键词。
"""

import json
import sys
import traceback
from contextlib import contextmanager

from WebAPI.agents import router
from WebAPI.llm_client import LLMError

PASS = 0
FAIL = 0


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


@contextmanager
def fake_settings(mode=None, conf_min=None):
    """替换路由读取的设置；未指定的键返回调用方传入的 default。"""

    def _get_setting(key, default=None):
        if key == "router_mode" and mode is not None:
            return mode
        if key == "router_confidence_min" and conf_min is not None:
            return conf_min
        return default

    with patch(router.wecom_settings, "get_setting", _get_setting):
        yield


def _tool_response(args=None, raw_args=None):
    """构造 llm_client.chat 的 tools 模式返回。"""
    arguments = raw_args if raw_args is not None else json.dumps(
        args or {}, ensure_ascii=False
    )
    return {
        "content": "",
        "tool_calls": [
            {"id": "call_1", "name": "route", "arguments": arguments}
        ],
        "finish_reason": "tool_calls",
        "usage": {},
    }


@contextmanager
def fake_chat(args=None, raw_args=None, tool_calls=None, content="", error=None):
    """替换 llm_client.chat，记录入参；error 非空时抛该异常。"""
    seen = {}

    def _chat(messages, tools=None, timeout=60, config=None, tool_choice=None, scene=None):
        seen["messages"] = messages
        seen["tools"] = tools
        seen["tool_choice"] = tool_choice
        seen["timeout"] = timeout
        if error is not None:
            raise error
        if tool_calls is not None:
            return {
                "content": content,
                "tool_calls": tool_calls,
                "finish_reason": "stop",
                "usage": {},
            }
        return _tool_response(args=args, raw_args=raw_args)

    with patch(router.llm_client, "chat", _chat):
        yield seen


def run(name: str, fn) -> None:
    global PASS, FAIL
    try:
        fn()
        PASS += 1
        print(f"  [PASS] {name}")
    except Exception:
        FAIL += 1
        print(f"  [FAIL] {name}")
        traceback.print_exc()


# ---------------------------------------------------------------------------
# tools 模式
# ---------------------------------------------------------------------------

def t_tool_mode_normal():
    """一次 chat + 单 route 函数 + 强制 tool_choice，正常解析。"""
    args = {
        "agent_key": "structure",
        "code": "600000",
        "period": "1d",
        "confidence": 0.9,
    }
    with fake_settings(), fake_chat(args=args) as seen:
        r = router.route(
            "600000 现在是什么结构",
            [{"role": "user", "content": "先看大盘"}],
            None,
            None,
        )

    check(r.agent_key == "structure", f"agent={r.agent_key}")
    check(r.code == "sh.600000", f"code={r.code}")
    check(r.period == "1d", f"period={r.period}")
    check(abs(r.confidence - 0.9) < 1e-9, f"confidence={r.confidence}")
    check(r.clarify is None, f"clarify={r.clarify}")

    check(len(seen["tools"]) == 1, "应只提供一个工具")
    fn = seen["tools"][0]["function"]
    check(fn["name"] == "route", f"tool name={fn['name']}")
    props = fn["parameters"]["properties"]
    check(
        set(props) == {"agent_key", "code", "period", "confidence", "reply_if_unclear"},
        f"properties={sorted(props)}",
    )
    check(
        fn["parameters"]["required"] == ["agent_key", "confidence"],
        f"required={fn['parameters']['required']}",
    )
    check(
        props["agent_key"]["enum"]
        == ["structure", "analysis", "market", "monitor", "helper", "fallback"],
        f"enum={props['agent_key'].get('enum')}",
    )
    check(
        seen["tool_choice"]
        == {"type": "function", "function": {"name": "route"}},
        f"tool_choice={seen['tool_choice']}",
    )
    msgs = seen["messages"]
    check(msgs[0]["role"] == "system", "首条应为 system")
    check(msgs[1]["content"] == "先看大盘", "历史应保留在 system 之后")
    check(
        msgs[-1] == {"role": "user", "content": "600000 现在是什么结构"},
        "当前问题应在最后",
    )


def t_code_prefixes():
    """裸 6 位代码按首位补市场前缀（统一走 normalize_code）。"""
    cases = [
        ("000001", "sz.000001"),
        ("600000", "sh.600000"),
        ("830799", "bj.830799"),
        ("000001.SZ", "sz.000001"),
        ("sh600000", "sh.600000"),
    ]
    for raw, expect in cases:
        args = {
            "agent_key": "structure",
            "code": raw,
            "period": "1d",
            "confidence": 0.9,
        }
        with fake_settings(), fake_chat(args=args):
            r = router.route("分析一下", [], None, None)
        check(r.code == expect, f"{raw} -> {r.code}，期望 {expect}")


def t_inherit_last():
    """问题没给 code/period 时继承上一轮。"""
    # 问题里明确说了 30 分钟：period 取 30m，code 继承
    args = {"agent_key": "structure", "confidence": 0.9}
    with fake_settings(), fake_chat(args=args):
        r = router.route("那 30 分钟呢", [], "600000", "1d")
    check(r.code == "sh.600000", f"code={r.code}")
    check(r.period == "30m", f"period={r.period}")

    # 问题和模型都没给 period：继承 last_period
    with fake_settings(), fake_chat(args=args):
        r = router.route("那它呢", [], "sh.600000", "1w")
    check(r.code == "sh.600000", f"code={r.code}")
    check(r.period == "1w", f"period={r.period}")

    # 模型给了无法归一的 text code：保持 None，不回填 last_code、不臆造前缀
    args_bad_code = {
        "agent_key": "structure",
        "code": "平安银行",
        "confidence": 0.9,
    }
    with fake_settings(), fake_chat(args=args_bad_code):
        r = router.route("看下这只", [], "sh.600000", "1d")
    check(r.code is None, f"无法归一应 code=None，实际 {r.code}")


def t_name_question_followup_rules():
    """名称问句不得静默沿用上一只票；只有追问句才继承 last_code。"""
    # 1) 只给名称、非追问 → code=None，交给下游 search_stock
    args = {"agent_key": "structure", "confidence": 0.9}
    with fake_settings(), fake_chat(args=args):
        r = router.route("看下平安银行", [], "sh.600000", "1d")
    check(r.code is None, f"名称问句不应继承，实际 code={r.code}")

    # 2) 指代式追问 → 继承 code，周期取问题里的 30 分钟
    with fake_settings(), fake_chat(args=args):
        r = router.route("那 30 分钟呢", [], "sh.600000", "1d")
    check(r.code == "sh.600000", f"追问应继承 code，实际 {r.code}")
    check(r.period == "30m", f"period={r.period}")

    # 3) 问题里有显式数字代码 → 不继承上一轮
    with fake_settings(), fake_chat(args=args):
        r = router.route("600000 30分钟", [], "sz.000001", "1d")
    check(r.code == "sh.600000", f"应取问题内代码，实际 {r.code}")
    check(r.period == "30m", f"period={r.period}")

    # 4) 模型把名称当 code 返回 → 归一失败后回落到问题内数字代码
    args_bad_name = {
        "agent_key": "structure",
        "code": "平安银行",
        "confidence": 0.9,
    }
    with fake_settings(), fake_chat(args=args_bad_name):
        r = router.route("600000 现在什么结构", [], "sz.000001", "1d")
    check(r.code == "sh.600000", f"应回落到问题内代码，实际 {r.code}")

    # 5) 只含「怎么样」但不含「呢」且非前缀 ⇒ 不算追问，不继承
    with fake_settings(), fake_chat(args=args):
        r = router.route("平安银行怎么样", [], "sh.600000", "1d")
    check(r.code is None, f"非追问不应继承，实际 code={r.code}")


def t_low_confidence_clarify():
    """confidence < router_confidence_min → clarify，agent_key 回落 fallback。"""
    args = {
        "agent_key": "structure",
        "code": "600000",
        "confidence": 0.2,
        "reply_if_unclear": "您想看结构还是全市场信号？",
    }
    with fake_settings(), fake_chat(args=args):
        r = router.route("这个怎么样", [], None, None)
    check(r.agent_key == "fallback", f"agent={r.agent_key}")
    check(r.clarify == "您想看结构还是全市场信号？", f"clarify={r.clarify}")

    # 模型没给 reply_if_unclear → 固定反问句
    args_no_reply = {"agent_key": "structure", "confidence": 0.1}
    with fake_settings(), fake_chat(args=args_no_reply):
        r = router.route("这个怎么样", [], None, None)
    check(r.agent_key == "fallback", f"agent={r.agent_key}")
    check(
        r.clarify == "您想问的是单只股票的结构、全市场的信号，还是您监控的票？",
        f"clarify={r.clarify}",
    )

    # 未知 agent → clarify
    args_unknown = {"agent_key": "news", "confidence": 0.99}
    with fake_settings(), fake_chat(args=args_unknown):
        r = router.route("今天有什么新闻", [], None, None)
    check(r.agent_key == "fallback", f"agent={r.agent_key}")
    check(bool(r.clarify), "未知 agent 应反问")

    # 设置阈值生效：0.7 < 0.8 → clarify
    args_mid = {"agent_key": "market", "confidence": 0.7}
    with fake_settings(conf_min=0.8), fake_chat(args=args_mid):
        r = router.route("最近有什么信号", [], None, None)
    check(r.agent_key == "fallback", f"agent={r.agent_key}")
    check(bool(r.clarify), "低于自定义阈值应反问")


def t_llm_error_keyword_fallback():
    """LLMError → 关键词兜底：帮助/监控自选/市场/结构/兜底。"""
    cases = [
        # question, agent_key, code, period
        ("帮助", "helper", None, None),
        ("系统帮助", "helper", None, None),
        ("监控里有哪些票", "monitor", None, None),
        ("自选今天怎么样", "monitor", None, None),
        ("今天有哪些新买点", "market", None, None),
        ("最近新出现的卖点", "market", None, None),
        ("600000 做一次综合分析", "analysis", "sh.600000", "1d"),
        ("600000 现在什么结构", "structure", "sh.600000", "1d"),
        ("600000 30分钟结构", "structure", "sh.600000", "30m"),
        ("600000 周线结构", "structure", "sh.600000", "1w"),
        ("600000 月线结构", "structure", "sh.600000", "1M"),
        ("看下平安银行", "structure", None, "1d"),
        ("你好", "fallback", None, None),
    ]
    for question, key, code, period in cases:
        with fake_settings(), fake_chat(error=LLMError("LLM 未配置")):
            r = router.route(question, [], None, None)
        check(r.agent_key == key, f"{question!r} -> {r.agent_key}，期望 {key}")
        check(r.code == code, f"{question!r} code={r.code}，期望 {code}")
        check(r.period == period, f"{question!r} period={r.period}，期望 {period}")
        check(r.clarify is None, f"{question!r} 兜底不应反问")

    # LLMError 时也继承上一轮标的
    with fake_settings(), fake_chat(error=LLMError("网络失败")):
        r = router.route("那它呢", [], "sh.600000", "1w")
    check(r.code == "sh.600000", f"code={r.code}")
    check(r.period == "1w", f"period={r.period}")


# ---------------------------------------------------------------------------
# json 模式
# ---------------------------------------------------------------------------

def t_json_mode_success():
    """json 模式：只发文本、不带 tools，容忍 ```json 围栏。"""
    payload = {
        "agent_key": "market",
        "code": None,
        "period": None,
        "confidence": 0.85,
        "reply_if_unclear": "",
    }
    content = "```json\n" + json.dumps(payload, ensure_ascii=False) + "\n```"
    with fake_settings(mode="json"), fake_chat(
        tool_calls=[], content=content
    ) as seen:
        r = router.route("最近哪些票有买点", [], None, None)

    check(r.agent_key == "market", f"agent={r.agent_key}")
    check(abs(r.confidence - 0.85) < 1e-9, f"confidence={r.confidence}")
    check(r.clarify is None, f"clarify={r.clarify}")
    check(seen["tools"] is None, "json 模式不应传 tools")
    check(seen["tool_choice"] is None, "json 模式不应传 tool_choice")


def t_json_mode_garbage():
    """json 模式垃圾输出 → 关键词兜底。"""
    with fake_settings(mode="json"), fake_chat(
        tool_calls=[], content="抱歉，我无法理解这个问题。"
    ):
        r = router.route("自选有哪些", [], None, None)
    check(r.agent_key == "monitor", f"agent={r.agent_key}")
    check(r.clarify is None, "兜底不应反问")

    # 合法 JSON 但不是对象（数组）→ 同样兜底
    with fake_settings(mode="json"), fake_chat(
        tool_calls=[], content="[]"
    ):
        r = router.route("600000 怎么样", [], None, None)
    check(r.agent_key == "structure", f"agent={r.agent_key}")
    check(r.code == "sh.600000", f"code={r.code}")


# ---------------------------------------------------------------------------
# 解析失败 / 设置不可用
# ---------------------------------------------------------------------------

def t_tool_parse_failures():
    """tool_calls 缺失 / arguments 非 JSON / 非对象 → 关键词兜底。"""
    with fake_settings(), fake_chat(tool_calls=[]):
        r = router.route("帮助", [], None, None)
    check(r.agent_key == "helper", f"agent={r.agent_key}")

    with fake_settings(), fake_chat(raw_args="{not json"):
        r = router.route("监控", [], None, None)
    check(r.agent_key == "monitor", f"agent={r.agent_key}")

    with fake_settings(), fake_chat(raw_args="[]"):
        r = router.route("看下 600000", [], None, None)
    check(r.agent_key == "structure", f"agent={r.agent_key}")
    check(r.code == "sh.600000", f"code={r.code}")


def t_settings_unavailable():
    """设置库不可用时按 tools 模式 + 默认阈值继续路由，不抛异常。"""

    def _boom(key, default=None):
        raise RuntimeError("PG 不可达")

    args = {"agent_key": "market", "confidence": 0.9}
    with patch(router.wecom_settings, "get_setting", _boom), fake_chat(args=args) as seen:
        r = router.route("今天有什么信号", [], None, None)
    check(r.agent_key == "market", f"agent={r.agent_key}")
    check(seen["tools"] is not None, "设置失败时应默认 tools 模式")


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def main() -> int:
    tests = [
        ("tools 模式正常路由 + 工具 schema", t_tool_mode_normal),
        ("6 位代码补市场前缀", t_code_prefixes),
        ("继承 last_code/last_period", t_inherit_last),
        ("名称问句不继承 + 追问规则", t_name_question_followup_rules),
        ("低置信度/未知 agent → clarify", t_low_confidence_clarify),
        ("LLMError → 关键词兜底各家族", t_llm_error_keyword_fallback),
        ("json 模式成功", t_json_mode_success),
        ("json 模式垃圾 → 兜底", t_json_mode_garbage),
        ("tools 解析失败 → 兜底", t_tool_parse_failures),
        ("设置不可用 → 默认 tools", t_settings_unavailable),
    ]
    for name, fn in tests:
        run(name, fn)

    print(f"\n{PASS} passed, {FAIL} failed")
    if FAIL:
        print("FAIL")
        return 1
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(main())
