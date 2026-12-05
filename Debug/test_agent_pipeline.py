# -*- coding: utf-8 -*-
"""
工具循环 runner、上下文构造与异步管线冒烟测试（Task 6）。

运行（worktree 根目录）：
    PYTHONPATH=. .venv/Scripts/python.exe Debug/test_agent_pipeline.py

覆盖：
- 两步工具调用（tool_calls → tool 回填 → 纯文本收尾）与 tokens 累计；
- max_steps 到顶强制收尾；
- 超时路径 status='timeout' 与固定收尾句；
- 连续两次同类工具异常 → 放弃并追加固定文案；
- 工具白名单与角色校验（user_role 由 runner 注入，LLM 传入被忽略）；
- context.build_messages 的 system 约束与历史窗口；
- pipeline.run 端到端（真 PG 临时用户）：增量有序无损、落库字段、
  touch_session、clarify / disabled / 路由异常 / LLM 异常路径。

不依赖真实 LLM/DuckDB：chat_stream、工具函数、route 均按任务约定 stub。
PG 为真实依赖，结束时按 FK 顺序清理 qa_message → qa_session → app_user。
"""

import os

os.environ.setdefault(
    "PG_DSN",
    "host=127.0.0.1 port=5432 dbname=chan user=postgres password=postgres",
)

import asyncio
import time
import traceback
from contextlib import contextmanager
from datetime import datetime

import psycopg2

from WebAPI import auth, llm_client, system_store
from WebAPI.agents import context, pipeline, registry, runner
from WebAPI.agents.router import RouteResult
from WebAPI.wecom import session_store

FAILURES: list[str] = []

# 契约固定文案（测试里写死，防止实现漂移）
TIMEOUT_TEXT = "这个问题我没想完，稍后再试"
TOOL_ERROR_TEXT = "数据暂时取不到，请稍后再试"


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------

def check(cond: bool, msg: str) -> None:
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


def make_stream(script: list[list[dict]]):
    """按调用次序回放事件脚本；第 N 次调用取 script[N]（越界复用最后一段）。"""
    calls: list[dict] = []

    def fake_stream(messages, tools=None, timeout=60, config=None, tool_choice=None):
        index = len(calls)
        calls.append(
            {
                "messages": messages,
                "tools": tools,
                "timeout": timeout,
                "config": config,
                "tool_choice": tool_choice,
            }
        )
        events = script[min(index, len(script) - 1)]
        for event in events:
            yield event

    fake_stream.calls = calls  # type: ignore[attr-defined]
    return fake_stream


def done_event(tool_calls=None, prompt=1, completion=2) -> dict:
    return {
        "type": "done",
        "finish_reason": "tool_calls" if tool_calls else "stop",
        "tool_calls": tool_calls or [],
        "usage": {"prompt_tokens": prompt, "completion_tokens": completion},
    }


def tool_call(name: str, arguments: str, call_id: str = "call-1") -> dict:
    return {"id": call_id, "name": name, "arguments": arguments}


# ---------------------------------------------------------------------------
# 1. 两步工具调用
# ---------------------------------------------------------------------------

def test_two_step_tool_use() -> None:
    spec = registry.AGENTS["structure"]
    script = [
        [
            {"type": "text", "text": "正在查看"},
            done_event(
                [tool_call("get_chan_structure", '{"code":"sh.600000","period":"1d"}', "c1")],
                prompt=10,
                completion=5,
            ),
        ],
        [
            {"type": "text", "text": "贵州茅台"},
            {"type": "text", "text": "当前处于中枢震荡。"},
            done_event(prompt=3, completion=4),
        ],
    ]
    fake_stream = make_stream(script)
    tool_calls: list[tuple] = []

    def fake_tool(code: str, period: str = "1d") -> str:
        tool_calls.append((code, period))
        return "结构摘要：中枢震荡"

    old_tool = runner.TOOL_FUNCS["get_chan_structure"]
    runner.TOOL_FUNCS["get_chan_structure"] = fake_tool
    try:
        with patch(llm_client, "chat_stream", fake_stream):
            deltas: list[str] = []
            messages = [{"role": "user", "content": "看下贵州茅台"}]
            result = runner.run_agent(spec, messages, "viewer", deltas.append, timeout=5)
    finally:
        runner.TOOL_FUNCS["get_chan_structure"] = old_tool

    check(len(fake_stream.calls) == 2, "应进行两步 LLM 调用")
    first_tools = fake_stream.calls[0]["tools"] or []
    names = [t["function"]["name"] for t in first_tools]
    check(names == ["search_stock", "get_chan_structure"], f"工具 Schema 不符: {names}")
    check(tool_calls == [("sh.600000", "1d")], f"工具参数未正确传入: {tool_calls}")

    # 工具消息已回填到 messages
    tool_msgs = [m for m in messages if m.get("role") == "tool"]
    check(len(tool_msgs) == 1, f"应回填 1 条 tool 消息: {messages}")
    check(tool_msgs[0]["tool_call_id"] == "c1", "tool_call_id 未对应")
    check("结构摘要" in tool_msgs[0]["content"], "tool 消息内容不符")
    assistant_msgs = [m for m in messages if m.get("role") == "assistant"]
    check(len(assistant_msgs) == 1 and assistant_msgs[0]["tool_calls"][0]["id"] == "c1",
          "assistant tool_calls 消息未按 OpenAI 格式追加")

    check(result.content == "正在查看贵州茅台当前处于中枢震荡。", f"最终文本不符: {result.content!r}")
    check(result.tokens_in == 13 and result.tokens_out == 9,
          f"tokens 未累计: in={result.tokens_in} out={result.tokens_out}")
    check(result.status == "ok", f"状态应为 ok: {result.status}")
    check(len(result.tool_calls) == 1, "tool_calls 元数据条数不符")
    meta = result.tool_calls[0]
    check(meta["name"] == "get_chan_structure", f"元数据工具名不符: {meta}")
    check(meta["ok"] is True, "成功工具 ok 应为 True")
    check(isinstance(meta["ms"], int) and meta["ms"] >= 0, f"ms 应为非负整数: {meta}")
    check(deltas == ["正在查看", "贵州茅台", "当前处于中枢震荡。"], f"增量顺序不符: {deltas}")


# ---------------------------------------------------------------------------
# 2. 循环上限
# ---------------------------------------------------------------------------

def test_max_steps_limit() -> None:
    spec = registry.AGENTS["structure"]
    fake_stream = make_stream([[done_event([tool_call("get_chan_structure", '{"code":"sh.1"}')])]])
    executed: list[str] = []

    def fake_tool(code: str, period: str = "1d") -> str:
        executed.append(code)
        return "ok"

    old_tool = runner.TOOL_FUNCS["get_chan_structure"]
    runner.TOOL_FUNCS["get_chan_structure"] = fake_tool
    try:
        with patch(llm_client, "chat_stream", fake_stream):
            result = runner.run_agent(
                spec, [{"role": "user", "content": "循环"}], "viewer", lambda _t: None, timeout=5
            )
    finally:
        runner.TOOL_FUNCS["get_chan_structure"] = old_tool

    check(len(fake_stream.calls) == runner.MAX_STEPS, f"应恰好调用 {runner.MAX_STEPS} 次")
    check(len(executed) == runner.MAX_STEPS, "每一步都应执行工具")
    check(len(result.tool_calls) == runner.MAX_STEPS, "tool_calls 元数据应覆盖每一步")
    check(bool(result.content), "循环到顶应返回收尾文案而不是空串")
    check(result.status == "ok", f"循环上限不是异常: {result.status}")


# ---------------------------------------------------------------------------
# 3. 超时
# ---------------------------------------------------------------------------

def test_timeout_path() -> None:
    spec = registry.AGENTS["structure"]

    def slow_stream(messages, tools=None, timeout=60, config=None, tool_choice=None):
        yield {"type": "text", "text": "半句"}
        time.sleep(0.25)
        yield {"type": "text", "text": "后半句"}
        yield done_event()

    with patch(llm_client, "chat_stream", slow_stream):
        deltas: list[str] = []
        result = runner.run_agent(
            spec, [{"role": "user", "content": "超时"}], "viewer", deltas.append, timeout=0.1
        )

    check(result.status == "timeout", f"超时状态不符: {result.status}")
    check(result.content.startswith("半句"), f"应保留已累积文本: {result.content!r}")
    check(result.content.endswith(TIMEOUT_TEXT), f"应追加固定收尾句: {result.content!r}")
    check("后半句" not in result.content, "超时后不应再追加文本")
    check(bool(result.error), "timeout 也应记录原因")
    # 固定收尾句必须经 on_delta 送达用户（C1）
    check(deltas and deltas[-1] == TIMEOUT_TEXT, f"超时收尾句未回调: {deltas}")


def test_llm_error_after_deadline_is_timeout() -> None:
    """HTTP 读超时被包成 LLMError：到达 deadline 后必须记为 timeout 而非 error。"""
    spec = registry.AGENTS["structure"]

    def stalled_stream(messages, tools=None, timeout=60, config=None, tool_choice=None):
        time.sleep(0.2)
        raise llm_client.LLMError("LLM 请求失败: ReadTimeout(...)")
        yield  # pragma: no cover

    with patch(llm_client, "chat_stream", stalled_stream):
        result = runner.run_agent(
            spec, [{"role": "user", "content": "读超时"}], "viewer", lambda _t: None, timeout=0.1
        )

    check(result.status == "timeout", f"到截止时间的 LLMError 应为 timeout: {result.status}")
    check(result.content.endswith(TIMEOUT_TEXT), f"收尾句不符: {result.content!r}")
    check("ReadTimeout" in (result.error or ""), f"error 未保留原因: {result}")


def test_tool_execution_bounded_by_deadline() -> None:
    """挂起的工具不得拖住 run_agent：截止时间到即按工具错误收尾。"""
    spec = registry.AGENTS["structure"]
    fake_stream = make_stream([[done_event([tool_call("get_chan_structure", '{"code":"sh.1"}')])]])

    def hanging_tool(code: str, period: str = "1d") -> str:
        time.sleep(0.6)
        return "迟到的结果"

    old_tool = runner.TOOL_FUNCS["get_chan_structure"]
    runner.TOOL_FUNCS["get_chan_structure"] = hanging_tool
    started = time.monotonic()
    try:
        with patch(llm_client, "chat_stream", fake_stream):
            result = runner.run_agent(
                spec, [{"role": "user", "content": "挂起"}], "viewer", lambda _t: None, timeout=0.15
            )
    finally:
        runner.TOOL_FUNCS["get_chan_structure"] = old_tool
    elapsed = time.monotonic() - started

    check(elapsed < 0.5, f"run_agent 应被 deadline 截断，实际耗时 {elapsed:.2f}s")
    check(result.status == "ok", f"工具超时按工具错误收尾: {result.status}")
    check(result.content.endswith(TOOL_ERROR_TEXT), f"应追加固定文案: {result.content!r}")
    check(len(fake_stream.calls) == 1, "工具超时后不应再请求 LLM")
    check(len(result.tool_calls) == 1 and result.tool_calls[0]["ok"] is False,
          f"tool_calls 元数据不符: {result.tool_calls}")


# ---------------------------------------------------------------------------
# 4. 连续两次同类工具异常
# ---------------------------------------------------------------------------

def test_repeated_tool_error_stops() -> None:
    spec = registry.AGENTS["structure"]
    fake_stream = make_stream([[done_event([tool_call("get_chan_structure", '{"code":"sh.1"}')])]])
    calls: list[int] = []

    def broken_tool(code: str, period: str = "1d") -> str:
        calls.append(1)
        raise RuntimeError("数据源挂了")

    old_tool = runner.TOOL_FUNCS["get_chan_structure"]
    runner.TOOL_FUNCS["get_chan_structure"] = broken_tool
    deltas: list[str] = []
    try:
        with patch(llm_client, "chat_stream", fake_stream):
            result = runner.run_agent(
                spec, [{"role": "user", "content": "错误"}], "viewer", deltas.append, timeout=5
            )
    finally:
        runner.TOOL_FUNCS["get_chan_structure"] = old_tool

    check(len(calls) == 2, f"同类异常两次后应停止，实际执行 {len(calls)} 次")
    check(len(fake_stream.calls) == 2, "第二次异常后不应再请求 LLM")
    check(result.content.endswith(TOOL_ERROR_TEXT), f"应追加固定文案: {result.content!r}")
    check(deltas and deltas[-1] == TOOL_ERROR_TEXT, f"工具失败收尾文案未回调: {deltas}")
    check(result.status == "ok", f"放弃工具不是管线异常: {result.status}")
    check(len(result.tool_calls) == 2, "两次失败都应记入 tool_calls 元数据")
    check(all(item["ok"] is False for item in result.tool_calls), "失败工具 ok 应为 False")


# ---------------------------------------------------------------------------
# 5. 角色校验与 user_role 注入
# ---------------------------------------------------------------------------

def _run_watchlist_case(role: str, arguments: str, spec=None):
    spec = spec or registry.AGENTS["monitor"]
    fake_stream = make_stream(
        [
            [done_event([tool_call("add_watchlist", arguments, "w1")])],
            [{"type": "text", "text": "缺少交易员权限。"}, done_event()],
        ]
    )
    seen: list[dict] = []

    def fake_add(code: str, user_role: str) -> str:
        seen.append({"code": code, "user_role": user_role})
        return "已加入自选"

    old_tool = runner.TOOL_FUNCS["add_watchlist"]
    runner.TOOL_FUNCS["add_watchlist"] = fake_add
    try:
        with patch(llm_client, "chat_stream", fake_stream):
            result = runner.run_agent(
                spec, [{"role": "user", "content": "加自选"}], role, lambda _t: None, timeout=5
            )
    finally:
        runner.TOOL_FUNCS["add_watchlist"] = old_tool
    return result, seen


def test_role_enforcement_and_injection() -> None:
    # viewer：权限不足，工具不应被调用
    viewer_result, viewer_seen = _run_watchlist_case("viewer", '{"code":"000001"}')
    check(viewer_seen == [], "viewer 不应执行 add_watchlist")
    check("交易员权限" in viewer_result.content, f"应返回权限文案: {viewer_result.content!r}")
    check(viewer_result.tool_calls[0]["ok"] is False, "权限拒绝 ok 应为 False")

    # trader：执行，且 runner 注入 user_role
    trader_result, trader_seen = _run_watchlist_case("trader", '{"code":"000001"}')
    check(trader_seen == [{"code": "000001", "user_role": "trader"}],
          f"trader 应执行且注入角色: {trader_seen}")
    check(trader_result.tool_calls[0]["ok"] is True, "trader 工具应成功")

    # LLM 伪造 user_role=admin：必须被忽略，使用 runner 的 trader
    forged_result, forged_seen = _run_watchlist_case(
        "trader", '{"code":"000001","user_role":"admin"}'
    )
    check(forged_seen == [{"code": "000001", "user_role": "trader"}],
          f"LLM 传入的 user_role 必须被忽略: {forged_seen}")
    check(forged_result.tool_calls[0]["ok"] is True, "伪造角色不应影响执行")

    # admin：全部放行
    admin_result, admin_seen = _run_watchlist_case("admin", '{"code":"000001"}')
    check(admin_seen == [{"code": "000001", "user_role": "admin"}], f"admin 应执行: {admin_seen}")


# ---------------------------------------------------------------------------
# 6. 工具白名单
# ---------------------------------------------------------------------------

def test_tool_whitelist() -> None:
    spec = registry.AGENTS["structure"]  # 只允许 search_stock / get_chan_structure
    fake_stream = make_stream(
        [[done_event([tool_call("list_watchlist", "{}", "w1")])], [done_event()]]
    )
    executed: list[int] = []

    def fake_list() -> str:
        executed.append(1)
        return "不应被调用"

    old_tool = runner.TOOL_FUNCS["list_watchlist"]
    runner.TOOL_FUNCS["list_watchlist"] = fake_list
    try:
        with patch(llm_client, "chat_stream", fake_stream):
            result = runner.run_agent(
                spec, [{"role": "user", "content": "越权"}], "admin", lambda _t: None, timeout=5
            )
    finally:
        runner.TOOL_FUNCS["list_watchlist"] = old_tool

    check(executed == [], "不在 spec.tools 中的工具绝不能执行")
    tool_msgs = [m for m in fake_stream.calls[0]["messages"] if m.get("role") == "tool"]
    # 第一次调用的 messages 是 function 入参的浅引用，执行后会原地追加
    check("不在当前能力范围" in result.content or any(
        "不在当前能力范围" in m["content"] for m in tool_msgs
    ), f"应给出拒绝说明: {result.content!r}")
    check(result.tool_calls[0]["ok"] is False, "白名单拒绝 ok 应为 False")


# ---------------------------------------------------------------------------
# 7. 上下文构造
# ---------------------------------------------------------------------------

def test_build_messages() -> None:
    spec = registry.AGENTS["structure"]
    history = []
    for i in range(20):
        history.append({"role": "user", "content": f"u{i}"})
        history.append({"role": "assistant", "content": f"a{i}"})

    real_get = context.wecom_settings.get_setting
    context.wecom_settings.get_setting = (
        lambda key, default=None: 8 if key == "max_history_turns" else real_get(key, default)
    )
    try:
        messages = context.build_messages(
            {"id": 1}, history, "本轮问题", spec, "2026-12-05", "viewer"
        )
    finally:
        context.wecom_settings.get_setting = real_get

    check(messages[0]["role"] == "system", "首条应为 system")
    system = messages[0]["content"]
    check(spec.default_prompt in system, "system 应包含 agent 默认提示词")
    check("今天是 2026-12-05" in system, "system 应包含日期")
    check("当前用户角色 viewer" in system, "system 应包含角色")
    check("300 字" in system and "简洁中文" in system and "手机端" in system,
          "system 应包含输出风格约束")
    check(messages[-1] == {"role": "user", "content": "本轮问题"}, "末尾应为当前问题")
    check(len(messages) == 1 + 16 + 1, f"历史窗口应为最近 8 轮: {len(messages)}")
    check(messages[1]["content"] == "u12", f"窗口起点不符: {messages[1]}")
    check(messages[-2]["content"] == "a19", "窗口终点不符")


# ---------------------------------------------------------------------------
# 8. 管线端到端（真 PG）
# ---------------------------------------------------------------------------

def _conn():
    return psycopg2.connect(os.environ["PG_DSN"])


def _purge_user(username: str) -> None:
    """清掉上次失败运行残留：qa_message → qa_session → app_user。"""
    conn = _conn()
    uid = None
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT id FROM app_user WHERE username = %s", (username,))
            row = cur.fetchone()
            if not row:
                return
            uid = row[0]
            cur.execute("SELECT to_regclass('qa_message')")
            if cur.fetchone()[0]:
                cur.execute("DELETE FROM qa_message WHERE user_id = %s", (uid,))
            cur.execute("SELECT to_regclass('qa_session')")
            if cur.fetchone()[0]:
                cur.execute("DELETE FROM qa_session WHERE user_id = %s", (uid,))
        conn.commit()
    finally:
        conn.close()
    if uid is not None:
        system_store.delete_user(uid)


async def _pipeline_scenarios(uid: int, session: dict) -> None:
    sid = session["id"]
    question = "看下 600000 日线结构"
    user = {"id": uid, "role": "viewer", "username": "pipe_smoke"}

    # 预置上一轮问答 + 本轮用户消息（模拟 handler 先落库）
    session_store.append_user_message(sid, uid, "wecom", "上一问", "text", "m-prior-u", None)
    session_store.append_assistant_message(
        sid, uid, "wecom", "上一答", "structure", "structure", 0.9,
        None, None, 1, 2, 10, "ok", None, None,
    )
    session_store.append_user_message(sid, uid, "wecom", question, "text", "m-cur", None)

    # ---- 正常路径：5 个增量有序无损 ----
    route_calls: list[dict] = []

    def fake_route(q, history, last_code, last_period):
        route_calls.append(
            {"q": q, "history": list(history), "last_code": last_code, "last_period": last_period}
        )
        return RouteResult(
            agent_key="structure", code="sh.600000", period="1d", confidence=0.92, clarify=None
        )

    delta_script = ["甲", "乙", "丙", "丁", "戊"]

    def fake_stream(messages, tools=None, timeout=60, config=None, tool_choice=None):
        pipeline_run_streams.append(messages)
        for text in delta_script:
            yield {"type": "text", "text": text}
        yield done_event(prompt=7, completion=11)

    pipeline_run_streams: list[list[dict]] = []
    real_route = pipeline.route
    real_stream = llm_client.chat_stream
    pipeline.route = fake_route
    llm_client.chat_stream = fake_stream
    try:
        deltas: list[str] = []

        async def on_delta(text: str) -> None:
            await asyncio.sleep(0)  # 模拟异步/慢消费，验证串行有序
            deltas.append(text)

        result = await pipeline.run(user, session, question, on_delta)
    finally:
        pipeline.route = real_route
        llm_client.chat_stream = real_stream

    check(deltas == delta_script, f"增量应有序无损: {deltas}")
    message = result["message"]
    check(message["role"] == "assistant" and message["content"] == "甲乙丙丁戊",
          f"落库内容不符: {message}")
    check(message["agent"] == "structure" and message["intent"] == "structure",
          f"agent/intent 不符: {message}")
    check(message["confidence"] == 0.92, "confidence 未透传")
    check(message["entities"] == {"code": "sh.600000", "period": "1d"},
          f"entities 不符: {message['entities']}")
    check(message["tokens_in"] == 7 and message["tokens_out"] == 11, "tokens 未落库")
    check(message["status"] == "ok" and message["error"] is None, "正常路径状态应为 ok")
    check(isinstance(message["latency_ms"], int) and message["latency_ms"] >= 0, "latency_ms 异常")

    # 当前问题只出现一次（handler 已落库，构造 messages 时不得重复）
    sent_messages = pipeline_run_streams[0]
    user_questions = [
        m for m in sent_messages
        if m.get("role") == "user" and m.get("content") == question
    ]
    check(len(user_questions) == 1, f"当前问题不应重复: {sent_messages}")
    check(sent_messages[-1]["content"] == question, "最后一条应为当前问题")
    check(any(m.get("content") == "上一答" for m in sent_messages), "历史轮次未带入")
    check(route_calls and route_calls[0]["q"] == question, "route 未收到当前问题")
    check(all(m.get("content") != question for m in route_calls[0]["history"]),
          f"route 历史不应包含当前问题: {route_calls[0]['history']}")

    # 数据库读回与 touch_session
    rows = session_store.list_messages(sid)
    check(rows[-1]["id"] == message["id"] and rows[-1]["content"] == "甲乙丙丁戊",
          "数据库中的 assistant 行不符")
    reopened = session_store.get_open_session(uid, "wecom")
    check(reopened is not None and reopened["last_code"] == "sh.600000",
          f"last_code 未更新: {reopened}")
    check(reopened["last_period"] == "1d", f"last_period 未更新: {reopened}")

    # ---- clarify 路径：不跑 agent ----
    pipeline_run_streams.clear()

    def clarify_route(q, history, last_code, last_period):
        return RouteResult(agent_key="fallback", confidence=0.2, clarify="您想问哪只股票？")

    def must_not_call(*args, **kwargs):
        raise AssertionError("clarify 路径不应调用 LLM")
        yield  # pragma: no cover

    pipeline.route = clarify_route
    llm_client.chat_stream = must_not_call
    clarify_deltas: list[str] = []

    async def clarify_delta(text: str) -> None:
        clarify_deltas.append(text)

    try:
        clarify = await pipeline.run(user, session, "那个呢", clarify_delta)
    finally:
        pipeline.route = real_route
        llm_client.chat_stream = real_stream

    cmsg = clarify["message"]
    check(cmsg["intent"] == "clarify" and cmsg["agent"] == "fallback",
          f"clarify 落库字段不符: {cmsg}")
    check(cmsg["content"] == "您想问哪只股票？" and cmsg["status"] == "ok",
          f"clarify 内容/状态不符: {cmsg}")
    check(clarify_deltas == ["您想问哪只股票？"], f"clarify 文案未经 on_delta 送达: {clarify_deltas}")

    # ---- disabled 路径：不进 runner ----
    pipeline_run_streams.clear()

    def disabled_route(q, history, last_code, last_period):
        return RouteResult(agent_key="structure", confidence=0.9)

    real_effective = pipeline.effective_agents
    pipeline.route = disabled_route
    pipeline.effective_agents = lambda: {}
    llm_client.chat_stream = must_not_call
    disabled_deltas: list[str] = []

    async def disabled_delta(text: str) -> None:
        disabled_deltas.append(text)

    try:
        disabled = await pipeline.run(user, session, "看结构", disabled_delta)
    finally:
        pipeline.route = real_route
        pipeline.effective_agents = real_effective
        llm_client.chat_stream = real_stream

    dmsg = disabled["message"]
    check(dmsg["intent"] == "disabled", f"disabled intent 不符: {dmsg}")
    check(dmsg["content"] == "这个能力暂时关闭了", f"disabled 文案不符: {dmsg['content']!r}")
    check(disabled_deltas == ["这个能力暂时关闭了"],
          f"disabled 文案未经 on_delta 送达: {disabled_deltas}")

    # ---- 路由异常：落 error 行且不向调用方抛 ----
    def broken_route(q, history, last_code, last_period):
        raise RuntimeError("路由炸了")

    pipeline.route = broken_route
    failed_deltas: list[str] = []

    async def failed_delta(text: str) -> None:
        failed_deltas.append(text)

    try:
        failed = await pipeline.run(user, session, "异常", failed_delta)
    finally:
        pipeline.route = real_route

    emsg = failed["message"]
    check(emsg["status"] == "error", f"路由异常应落 error: {emsg}")
    check("路由炸了" in (emsg["error"] or ""), f"error 未记录原因: {emsg}")
    check(emsg["content"].endswith(TIMEOUT_TEXT), "异常收尾句不符")
    check(failed_deltas == [TIMEOUT_TEXT], f"路由异常收尾句未送达: {failed_deltas}")

    # ---- LLM 异常：同样落 error 行 ----
    pipeline.route = fake_route

    def broken_stream(*args, **kwargs):
        raise llm_client.LLMError("模拟网络失败")
        yield  # pragma: no cover

    llm_client.chat_stream = broken_stream
    llm_deltas: list[str] = []

    async def llm_delta(text: str) -> None:
        llm_deltas.append(text)

    try:
        llm_failed = await pipeline.run(user, session, "网络异常", llm_delta)
    finally:
        pipeline.route = real_route
        llm_client.chat_stream = real_stream

    lmsg = llm_failed["message"]
    check(lmsg["status"] == "error", f"LLM 异常应落 error: {lmsg}")
    check("模拟网络失败" in (lmsg["error"] or ""), f"error 未记录 LLM 原因: {lmsg}")
    check(llm_deltas and llm_deltas[-1] == TIMEOUT_TEXT,
          f"LLM 异常收尾句未送达: {llm_deltas}")


async def on_delta_noop(text: str) -> None:
    """异步 no-op 增量回调。"""
    return None


def test_pipeline_end_to_end() -> None:
    username = "agent_pipe_smoke"
    _purge_user(username)
    user = None
    try:
        user = system_store.create_user(
            username=username,
            nickname="管线冒烟",
            password_hash=auth.hash_password("x" * 12),
            role_code="viewer",
        )
        uid = user["id"]
        session = session_store.create_session(uid, "wecom")
        asyncio.run(_pipeline_scenarios(uid, session))
    finally:
        if user is not None:
            conn = _conn()
            try:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM qa_message WHERE user_id = %s", (uid,))
                    cur.execute("DELETE FROM qa_session WHERE user_id = %s", (uid,))
                conn.commit()
            finally:
                conn.close()
            system_store.delete_user(uid)


def test_llm_timeout_null_fallback() -> None:
    """llm_timeout=null（旧数据/绕过前端）→ 硬回退 180 秒，而不是静默 90 秒。"""
    real_limit = pipeline.wecom_settings.role_limit
    pipeline.wecom_settings.role_limit = (
        lambda role_code, is_admin: {"per_minute": None, "per_day": None, "llm_timeout": None}
    )
    try:
        check(pipeline._llm_timeout({}, "viewer") == 180.0, "null llm_timeout 应回退 180")
    finally:
        pipeline.wecom_settings.role_limit = real_limit

    pipeline.wecom_settings.role_limit = (
        lambda role_code, is_admin: {"per_minute": None, "per_day": None, "llm_timeout": 120}
    )
    try:
        check(pipeline._llm_timeout({}, "trader") == 120.0, "显式数值应原样返回")
    finally:
        pipeline.wecom_settings.role_limit = real_limit


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

TESTS = [
    ("两步工具调用", test_two_step_tool_use),
    ("max_steps 上限", test_max_steps_limit),
    ("超时路径", test_timeout_path),
    ("LLM 读超时状态", test_llm_error_after_deadline_is_timeout),
    ("工具执行受整体 deadline 约束", test_tool_execution_bounded_by_deadline),
    ("同类工具异常两次", test_repeated_tool_error_stops),
    ("角色校验与注入", test_role_enforcement_and_injection),
    ("工具白名单", test_tool_whitelist),
    ("上下文构造", test_build_messages),
    ("llm_timeout null 回退", test_llm_timeout_null_fallback),
    ("管线端到端", test_pipeline_end_to_end),
]

if __name__ == "__main__":
    failed = 0
    for name, fn in TESTS:
        try:
            fn()
            print(f"[PASS] {name}")
        except Exception:
            failed += 1
            print(f"[FAIL] {name}")
            traceback.print_exc()
    if failed:
        print(f"\n{failed} FAILED")
        raise SystemExit(1)
    print("\nALL PASS")
