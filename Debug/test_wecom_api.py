# -*- coding: utf-8 -*-
"""
企微管理接口 / 内部 agent 接口冒烟测试 — routers/wecom.py + routers/agent.py。

运行（worktree 根目录）：
    PYTHONPATH=. .venv/Scripts/python.exe Debug/test_wecom_api.py

写法说明：仓库未安装 httpx，`fastapi.testclient.TestClient` 不可用（且本任务
不允许新增依赖）。这里用一个零依赖的进程内 ASGI 驱动器直接调用 FastAPI app，
仍然经过真实的依赖注入（`app.dependency_overrides[get_current_user]`）、
路由、请求体校验与 `StreamingResponse`（SSE）。不启动 uvicorn、不做真实登录。

覆盖：
    1. 权限闸门：viewer 写 403 / 读 200；非管理员看他人会话 403
    2. /status：假 bot 反映状态；app.state.wecom_bot=None → disabled
    3. agent PUT 生效 + 未知 key 404
    4. settings 未知键 422 / 非法类型 422 / 合法键持久化
    5. 推送任务 CRUD、手动执行（打桩 execute_task）、reload 失败被吞掉
    6. 会话列表/消息隔离（真实 PG 临时会话）
    7. 身份绑定 + 会话迁移；解绑保留 app_user
    8. /logs 按 user/date/level 过滤并跳过坏行
    9. POST /api/agent/ask：SSE delta→done，用户消息落库到正确会话

依赖本机 PG（PG_DSN 可覆盖）。只创建临时用户/会话/任务；结束后按 FK 顺序
清理（qa_message → qa_session → wecom_identity → app_user），并恢复被改动的
agent 配置与 settings。断言失败也会清理。
"""

import os
import tempfile

os.environ.setdefault(
    "PG_DSN",
    "host=127.0.0.1 port=5432 dbname=chan user=postgres password=postgres",
)
# 交互日志目录指向临时目录（测试自己写文件，不污染真实 Log/wecom）
_TMP_LOG_DIR = tempfile.mkdtemp(prefix="wecom_api_logs_")
os.environ["WECOM_LOG_DIR"] = _TMP_LOG_DIR

import asyncio
import json
import time
import uuid

import psycopg2
from psycopg2.extras import Json

from fastapi import FastAPI

from WebAPI import auth as auth_mod
from WebAPI import system_store
from WebAPI.auth import get_current_user
from WebAPI.routers import agent as agent_router
from WebAPI.routers import wecom as wecom_router
from WebAPI.wecom import (
    agent_store,
    identity,
    interaction_log,
    push_scheduler,
    push_store,
    session_store,
)
from WebAPI.wecom import settings as wecom_settings

SUFFIX = "%s%s" % (int(time.time()), uuid.uuid4().hex[:6])
CHANNEL_WEB = "web"

PUSH_KEY = "_test_api_push_%s" % SUFFIX
PUSH_KEY_2 = "_test_api_push_%s_b" % SUFFIX
WECOM_USERID = "wecomid_%s" % SUFFIX

CREATED_USER_IDS: list[int] = []
# 测试开始前保存的原始数据（finally 恢复）
_ORIGINAL_AGENT = None
_ORIGINAL_SETTINGS: dict[str, object] = {}
_TOUCHED_SETTING_KEYS = ("router_mode", "max_history_turns")


# ---------------------------------------------------------------------------
# 断言计数
# ---------------------------------------------------------------------------

_PASS = 0
_FAIL: list[str] = []


def check(label: str, cond: bool, detail: str = "") -> None:
    global _PASS
    if cond:
        _PASS += 1
        print("  [OK]   %s" % label)
    else:
        _FAIL.append(label)
        print("  [FAIL] %s  %s" % (label, detail))


# ---------------------------------------------------------------------------
# 零依赖 ASGI 客户端（替代 TestClient）
# ---------------------------------------------------------------------------

def call(app: FastAPI, method: str, path: str, body=None):
    """进程内发一个 HTTP 请求，返回 (status_code, parsed_json_or_text)。

    receive 在请求体之后永久阻塞，从而与 `StreamingResponse` 的断连监听和
    路由内的 `request.receive()` 协程兼容；流结束后由 Starlette 取消监听。
    """
    from urllib.parse import urlsplit

    parsed = urlsplit(path)
    path_only = parsed.path
    query = parsed.query.encode()
    raw = json.dumps(body).encode("utf-8") if body is not None else b""

    async def _run():
        sent = []
        queue: "asyncio.Queue" = asyncio.Queue()
        queue.put_nowait({"type": "http.request", "body": raw, "more_body": False})

        async def receive():
            return await queue.get()

        async def send(message):
            sent.append(message)

        headers = []
        if body is not None:
            headers.append((b"content-type", b"application/json"))
        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method.upper(),
            "scheme": "http",
            "path": path_only,
            "raw_path": path_only.encode(),
            "query_string": query,
            "headers": headers,
            "client": ("testclient", 1),
            "server": ("testserver", 80),
            "root_path": "",
        }
        await app(scope, receive, send)
        return sent

    sent = asyncio.run(asyncio.wait_for(_run(), timeout=30))

    status = 500
    chunks: list[bytes] = []
    for message in sent:
        if message["type"] == "http.response.start":
            status = message["status"]
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))

    raw_body = b"".join(chunks).decode("utf-8", errors="replace")
    if not raw_body:
        return status, None
    try:
        return status, json.loads(raw_body)
    except ValueError:
        return status, raw_body


# ---------------------------------------------------------------------------
# PG 辅助（清理 / 直查）
# ---------------------------------------------------------------------------

def _conn():
    return psycopg2.connect(os.environ["PG_DSN"])


def _create_user(prefix: str, role: str = "viewer") -> int:
    """建临时 app_user（bcrypt 口令随意），返回 id。"""
    username = "%s_%s" % (prefix, SUFFIX)
    created = system_store.create_user(
        username=username,
        nickname=username,
        password_hash=auth_mod.hash_password("smoke-pass"),
        role_code=role,
    )
    CREATED_USER_IDS.append(created["id"])
    return created["id"]


def _snapshot_original_data() -> None:
    """记录将被改动/污染的原始行（finally 恢复）。"""
    global _ORIGINAL_AGENT
    _ORIGINAL_AGENT = agent_store.load_agent_overrides().get("structure")
    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT key, value FROM wecom_setting WHERE key = ANY(%s)",
                (list(_TOUCHED_SETTING_KEYS),),
            )
            for key, value in cur.fetchall():
                _ORIGINAL_SETTINGS[key] = value
    finally:
        conn.close()


def _restore_original_data() -> None:
    """恢复 agent 配置与 settings（原始不存在则删除测试写入的行）。"""
    conn = _conn()
    try:
        conn.autocommit = True
        with conn.cursor() as cur:
            if _ORIGINAL_AGENT is None:
                cur.execute("DELETE FROM agent_config WHERE key = 'structure'")
            else:
                cur.execute(
                    """INSERT INTO agent_config (key, name, system_prompt, enabled)
                       VALUES ('structure', %s, %s, %s)
                       ON CONFLICT (key) DO UPDATE
                           SET name = EXCLUDED.name,
                               system_prompt = EXCLUDED.system_prompt,
                               enabled = EXCLUDED.enabled,
                               updated_at = NOW()""",
                    (
                        _ORIGINAL_AGENT.get("name") or "结构解读",
                        _ORIGINAL_AGENT.get("system_prompt") or "",
                        bool(_ORIGINAL_AGENT.get("enabled", True)),
                    ),
                )
            for key in _TOUCHED_SETTING_KEYS:
                if key in _ORIGINAL_SETTINGS:
                    cur.execute(
                        """INSERT INTO wecom_setting (key, value)
                           VALUES (%s, %s)
                           ON CONFLICT (key) DO UPDATE
                               SET value = EXCLUDED.value, updated_at = NOW()""",
                        (key, Json(_ORIGINAL_SETTINGS[key])),
                    )
                else:
                    cur.execute("DELETE FROM wecom_setting WHERE key = %s", (key,))
    finally:
        conn.close()


def _cleanup() -> None:
    """按 FK 顺序清理临时数据；只删自己的 push 任务与日志。"""
    conn = _conn()
    try:
        conn.autocommit = True
        with conn.cursor() as cur:
            ids = list(CREATED_USER_IDS)
            if ids:
                cur.execute("DELETE FROM qa_message WHERE user_id = ANY(%s)", (ids,))
                cur.execute("DELETE FROM qa_session WHERE user_id = ANY(%s)", (ids,))
                cur.execute("DELETE FROM wecom_identity WHERE user_id = ANY(%s)", (ids,))
            # 身份行也可能仍挂在我们的 wecom_userid 上
            cur.execute(
                "DELETE FROM wecom_identity WHERE wecom_userid = %s", (WECOM_USERID,)
            )
            for key in (PUSH_KEY, PUSH_KEY_2):
                cur.execute("SELECT id FROM push_task WHERE key = %s", (key,))
                rows = [r[0] for r in cur.fetchall()]
                for task_id in rows:
                    cur.execute("DELETE FROM push_log WHERE task_id = %s", (task_id,))
                    cur.execute("DELETE FROM push_task WHERE id = %s", (task_id,))
            if ids:
                cur.execute("DELETE FROM app_user WHERE id = ANY(%s)", (ids,))
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 测试用假对象
# ---------------------------------------------------------------------------

class FakeBot:
    """测试替身：不连网，记录 start/stop。"""

    def __init__(self) -> None:
        self.state = "online"
        self.calls: list[str] = []

    def get_status(self) -> dict:
        return {
            "state": self.state,
            "last_connected_at": 1,
            "last_ping_at": 2,
            "last_frame_at": 3,
            "reconnect_count": 4,
            "last_error": None,
        }

    async def stop(self) -> None:
        self.calls.append("stop")
        self.state = "offline"

    async def start(self) -> None:
        self.calls.append("start")
        self.state = "online"


class Patch:
    """最小属性替换上下文。"""

    def __init__(self, obj, name, value):
        self.obj = obj
        self.name = name
        self.value = value

    def __enter__(self):
        self.old = getattr(self.obj, self.name)
        setattr(self.obj, self.name, self.value)
        return self

    def __exit__(self, *exc):
        setattr(self.obj, self.name, self.old)
        return False


def _sse_events(raw: str) -> list[dict]:
    """从 SSE 文本中解析所有 `data: {...}` 事件。"""
    events = []
    for line in (raw or "").splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        payload = line[len("data:"):].strip()
        try:
            events.append(json.loads(payload))
        except ValueError:
            continue
    return events


# ---------------------------------------------------------------------------
# 各测试段
# ---------------------------------------------------------------------------

def _make_app() -> tuple[FastAPI, dict]:
    app = FastAPI()
    app.include_router(agent_router.router)
    app.include_router(wecom_router.router)
    holder = {"user": None}

    def _stub_user():
        return holder["user"]

    app.dependency_overrides[get_current_user] = _stub_user
    return app, holder


def _admin(admin_id: int) -> dict:
    return {
        "id": admin_id,
        "username": "smoke_admin",
        "role": "admin",
        "is_admin": True,
        "perms": [],
    }


def _viewer(user_id: int) -> dict:
    return {
        "id": user_id,
        "username": "smoke_viewer",
        "role": "viewer",
        "is_admin": False,
        "perms": ["menu:system"],
    }


def test_mounts() -> None:
    print("\n[0] 真实 app 已挂载新路由")
    from WebAPI.app import app as real_app

    # FastAPI 0.141 的 include_router 是惰性挂载（app.routes 里是 _IncludedRouter），
    # 用 OpenAPI 汇总后的 paths 判断实际暴露的接口更可靠。
    paths = set(real_app.openapi().get("paths", {}))
    check("挂载 /api/agent/ask", "/api/agent/ask" in paths, str(sorted(paths))[:400])
    check("挂载 /api/wecom/status", "/api/wecom/status" in paths)


def test_permissions(app, holder, admin_id, viewer_id, session_user_id, session_id) -> None:
    print("\n[1] 权限闸门")
    holder["user"] = _viewer(viewer_id)

    st, _ = call(app, "GET", "/api/wecom/status")
    check("viewer 读 /status = 200", st == 200, str(st))

    st, _ = call(
        app,
        "POST",
        "/api/wecom/push-tasks",
        {"key": PUSH_KEY + "_denied", "name": "x", "time": "09:30"},
    )
    check("viewer 写 push-tasks = 403", st == 403, str(st))

    st, _ = call(app, "PUT", "/api/wecom/agents/structure", {"enabled": True})
    check("viewer 改 agent = 403", st == 403, str(st))

    st, _ = call(
        app, "GET", "/api/wecom/sessions?user_id=%s" % session_user_id
    )
    check("非管理员查他人会话 = 403", st == 403, str(st))

    st, _ = call(app, "GET", "/api/wecom/sessions/%s/messages" % session_id)
    check("非管理员查他人消息 = 403", st == 403, str(st))

    st, body = call(app, "GET", "/api/wecom/sessions")
    check("非管理员会话列表仅自己", st == 200 and isinstance(body, list) and all(
        row.get("user_id") == viewer_id for row in body
    ), str(body)[:200])

    holder["user"] = _admin(admin_id)
    st, _ = call(app, "GET", "/api/wecom/status")
    check("admin 读 /status = 200", st == 200, str(st))


def test_status(app, holder, admin_id) -> None:
    print("\n[2] /status 与 reconnect")
    holder["user"] = _admin(admin_id)
    bot = FakeBot()
    app.state.wecom_bot = bot
    st, body = call(app, "GET", "/api/wecom/status")
    check("status 200", st == 200, str(st))
    check(
        "假 bot 状态透出",
        isinstance(body, dict) and body.get("bot", {}).get("state") == "online",
        str(body)[:300],
    )
    check(
        "推送摘要结构",
        isinstance(body, dict)
        and isinstance(body.get("push"), dict)
        and isinstance(body["push"].get("tasks"), int)
        and isinstance(body["push"].get("last"), list),
        str(body)[:300],
    )

    app.state.wecom_bot = None
    st, body = call(app, "GET", "/api/wecom/status")
    check("disabled 结构", st == 200 and body.get("bot") == {"state": "disabled"}, str(body)[:200])

    st, _ = call(app, "POST", "/api/wecom/reconnect")
    check("无 bot reconnect = 409", st == 409, str(st))

    app.state.wecom_bot = bot
    st, body = call(app, "POST", "/api/wecom/reconnect")
    check("reconnect 200 且 stop→start", st == 200 and bot.calls[-2:] == ["stop", "start"], str(bot.calls))
    check("reconnect 返回新状态", isinstance(body, dict) and body.get("state") == "online", str(body)[:200])


def test_agents(app, holder, admin_id) -> None:
    print("\n[3] agent 配置")
    holder["user"] = _admin(admin_id)
    prompt = "SMOKE_PROMPT_%s" % SUFFIX

    st, body = call(
        app, "PUT", "/api/wecom/agents/structure", {"system_prompt": prompt}
    )
    check("PUT structure 200", st == 200, str(st))
    check("PUT 返回覆盖提示词", isinstance(body, dict) and body.get("system_prompt") == prompt, str(body)[:200])

    st, body = call(app, "GET", "/api/wecom/agents")
    item = next((a for a in (body or []) if a.get("key") == "structure"), None)
    check("GET agents 反映覆盖", st == 200 and item is not None and item.get("system_prompt") == prompt,
          str(item)[:300])
    check(
        "agent 字段齐全",
        item is not None
        and all(k in item for k in ("key", "name", "system_prompt", "default_prompt", "enabled", "tools", "min_role")),
        str(item)[:300],
    )

    st, body = call(app, "PUT", "/api/wecom/agents/structure", {"enabled": False})
    st2, body2 = call(app, "GET", "/api/wecom/agents")
    item2 = next((a for a in (body2 or []) if a.get("key") == "structure"), None)
    check("enabled=false 生效", st == 200 and item2 is not None and item2.get("enabled") is False, str(item2)[:200])
    call(app, "PUT", "/api/wecom/agents/structure", {"enabled": True})

    st, _ = call(app, "PUT", "/api/wecom/agents/no_such_agent", {"enabled": True})
    check("未知 agent = 404", st == 404, str(st))


def test_settings(app, holder, admin_id) -> None:
    print("\n[4] settings 白名单")
    holder["user"] = _admin(admin_id)

    st, _ = call(app, "PUT", "/api/wecom/settings", {"_unknown_key_": 1})
    check("未知键 = 422", st == 422, str(st))

    st, _ = call(app, "PUT", "/api/wecom/settings", {"limit.viewer": "not-a-dict"})
    check("limit.* 非对象 = 422", st == 422, str(st))

    st, _ = call(app, "PUT", "/api/wecom/settings", {"router_mode": "bogus"})
    check("router_mode 非法 = 422", st == 422, str(st))

    st, _ = call(
        app,
        "PUT",
        "/api/wecom/settings",
        {"router_mode": "json", "max_history_turns": 7},
    )
    check("合法键写入 200", st == 200, str(st))

    st, body = call(app, "GET", "/api/wecom/settings")
    check(
        "设置已持久化",
        st == 200 and body.get("router_mode") == "json" and body.get("max_history_turns") == 7,
        str(body)[:300],
    )


def test_push_tasks(app, holder, admin_id) -> None:
    print("\n[5] 推送任务 CRUD / 手动执行")
    holder["user"] = _admin(admin_id)
    reload_calls: list[int] = []
    executed: list[tuple] = []

    async def fake_reload():
        reload_calls.append(1)

    def fake_execute(task, now=None, detail=None):
        executed.append((task.get("key"), detail))
        return {"status": "sent", "detail": detail or "ok"}

    with Patch(push_scheduler, "reload", fake_reload), Patch(
        push_scheduler, "execute_task", fake_execute
    ):
        st, body = call(
            app,
            "POST",
            "/api/wecom/push-tasks",
            {
                "key": PUSH_KEY,
                "name": "冒烟任务",
                "time": "09:31",
                "trading_day_only": False,
                "params": {"x": 1},
                "enabled": True,
            },
        )
        check("创建任务 200", st == 200 and body.get("key") == PUSH_KEY, str(body)[:200])
        check("创建后 reload", len(reload_calls) == 1, str(reload_calls))
        task_id = body.get("id") if isinstance(body, dict) else None

        # 同 key 再次创建 → 409（不再静默覆盖）
        st, dup = call(
            app,
            "POST",
            "/api/wecom/push-tasks",
            {"key": PUSH_KEY, "name": "覆盖尝试", "time": "09:31"},
        )
        check("重复 key POST = 409", st == 409, str(dup)[:200])

        st, tasks = call(app, "GET", "/api/wecom/push-tasks")
        check(
            "列表含新任务",
            st == 200 and any(t.get("key") == PUSH_KEY for t in (tasks or [])),
            str(tasks)[:300],
        )

        st, body = call(app, "POST", "/api/wecom/push-tasks/%s/run" % task_id)
        check("手动执行 200", st == 200 and body.get("status") == "sent", str(body)[:200])
        check("execute_task detail=manual", executed and executed[-1][1] == "manual", str(executed))

        st, logs = call(app, "GET", "/api/wecom/push-tasks/%s/logs?limit=10" % task_id)
        check("任务日志 200", st == 200 and isinstance(logs, list), str(logs)[:200])

        st, body = call(
            app,
            "PUT",
            "/api/wecom/push-tasks/%s" % task_id,
            {
                "key": PUSH_KEY,
                "name": "冒烟任务改",
                "time": "09:32",
                "trading_day_only": True,
                "params": {},
                "enabled": False,
            },
        )
        check("更新任务 200", st == 200 and body.get("time") == "09:32", str(body)[:200])

        # PUT 改动 key 撞上已有任务 → 409（唯一约束冲突不得 500）
        st, other = call(
            app,
            "POST",
            "/api/wecom/push-tasks",
            {"key": PUSH_KEY_2, "name": "占位任务", "time": "09:35"},
        )
        check("创建占位任务 200", st == 200, str(other)[:200])
        other_id = other.get("id") if isinstance(other, dict) else None
        st, conflict = call(
            app,
            "PUT",
            "/api/wecom/push-tasks/%s" % task_id,
            {
                "key": PUSH_KEY_2,
                "name": "撞 key",
                "time": "09:32",
                "trading_day_only": True,
                "params": {},
                "enabled": False,
            },
        )
        check("PUT 撞 key = 409", st == 409, str(conflict)[:200])
        if other_id is not None:
            call(app, "DELETE", "/api/wecom/push-tasks/%s" % other_id)

        st, _ = call(
            app,
            "POST",
            "/api/wecom/push-tasks",
            {"key": PUSH_KEY + "_bad", "name": "x", "time": "25:99"},
        )
        check("非法时间 = 422", st == 422, str(st))

        st, _ = call(app, "DELETE", "/api/wecom/push-tasks/%s" % task_id)
        check("删除任务 200", st == 200, str(st))
        st, tasks = call(app, "GET", "/api/wecom/push-tasks")
        check("删除后列表不含", all(t.get("key") != PUSH_KEY for t in (tasks or [])), str(tasks)[:300])

        st, _ = call(app, "DELETE", "/api/wecom/push-tasks/%s" % task_id)
        check("重复删除 = 404", st == 404, str(st))

        # reload 失败不得影响请求
        async def boom():
            raise RuntimeError("reload boom")

        with Patch(push_scheduler, "reload", boom):
            st, body = call(
                app,
                "POST",
                "/api/wecom/push-tasks",
                {"key": PUSH_KEY_2, "name": "reload 失败任务", "time": "09:33"},
            )
            check("reload 失败仍 200", st == 200 and body.get("key") == PUSH_KEY_2, str(body)[:200])
            call(app, "DELETE", "/api/wecom/push-tasks/%s" % body.get("id"))


def test_sessions(app, holder, admin_id, viewer_id, session_user_id, session_id) -> None:
    print("\n[6] 会话与消息隔离")
    holder["user"] = _admin(admin_id)

    st, rows = call(app, "GET", "/api/wecom/sessions?user_id=%s" % session_user_id)
    check(
        "admin 列他人会话 200",
        st == 200 and any(r.get("id") == session_id for r in (rows or [])),
        str(rows)[:300],
    )
    check(
        "会话字段齐全",
        bool(rows)
        and all(
            k in rows[0]
            for k in ("id", "user_id", "channel", "status", "created_at", "last_active_at")
        ),
        str(rows[0] if rows else None)[:300],
    )

    st, messages = call(app, "GET", "/api/wecom/sessions/%s/messages" % session_id)
    check("admin 读消息 200", st == 200 and isinstance(messages, list), str(messages)[:200])

    st, _ = call(app, "GET", "/api/wecom/sessions/999999999/messages")
    check("不存在会话 = 404", st == 404, str(st))

    holder["user"] = _viewer(viewer_id)
    st, rows = call(app, "GET", "/api/wecom/sessions")
    check(
        "viewer 只能看自己",
        st == 200 and all(r.get("user_id") == viewer_id for r in (rows or [])),
        str(rows)[:200],
    )


def test_identities(app, holder, admin_id, target_user_id) -> None:
    print("\n[7] 身份绑定 / 会话迁移 / 解绑")
    holder["user"] = _admin(admin_id)

    # 先造一个「自动建档用户」及其会话
    old_username = "wecom_%s" % WECOM_USERID
    old = system_store.create_user(
        username=old_username,
        nickname="旧自动用户",
        password_hash=auth_mod.hash_password("smoke-pass"),
        role_code="viewer",
    )
    old_id = old["id"]
    CREATED_USER_IDS.append(old_id)
    identity.bind_identity(old_id, WECOM_USERID, "旧自动用户")
    old_session = session_store.create_session(old_id, CHANNEL_WEB)
    session_store.append_user_message(
        old_session["id"], old_id, CHANNEL_WEB, "迁移前消息", "text", None, None
    )

    st, body = call(
        app,
        "POST",
        "/api/wecom/identities",
        {
            "wecom_userid": WECOM_USERID,
            "user_id": target_user_id,
            "display_name": "目标用户",
        },
    )
    check("绑定 200", st == 200 and body.get("id") == target_user_id, str(body)[:300])
    check("绑定 userid 正确", isinstance(body, dict) and body.get("wecom_userid") == WECOM_USERID,
          str(body)[:200])

    moved = session_store.get_session(old_session["id"])
    check("会话已迁移到目标用户", moved is not None and moved.get("user_id") == target_user_id,
          str(moved)[:200])

    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM app_user WHERE id = %s", (old_id,))
            check("旧自动用户仍保留", cur.fetchone()[0] == 1)
    finally:
        conn.close()

    st, rows = call(app, "GET", "/api/wecom/identities")
    row = next((r for r in (rows or []) if r.get("user_id") == target_user_id), None)
    check(
        "身份列表字段",
        st == 200
        and row is not None
        and row.get("wecom_userid") == WECOM_USERID
        and "username" in row
        and "nickname" in row
        and "role" in row
        and "enabled" in row
        and "blocked" in row,
        str(row)[:300],
    )

    st, _ = call(app, "POST", "/api/wecom/identities/%s/blocked" % target_user_id, {"blocked": True})
    st2, rows2 = call(app, "GET", "/api/wecom/identities")
    row2 = next((r for r in (rows2 or []) if r.get("user_id") == target_user_id), None)
    check("封禁生效", st == 200 and row2 is not None and row2.get("blocked") is True, str(row2)[:200])

    st, _ = call(app, "DELETE", "/api/wecom/identities/%s" % target_user_id)
    check("解绑 200", st == 200, str(st))
    st, rows3 = call(app, "GET", "/api/wecom/identities")
    check("解绑后列表无该行", all(r.get("user_id") != target_user_id for r in (rows3 or [])), str(rows3)[:200])

    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM app_user WHERE id = %s", (target_user_id,))
            check("解绑保留 app_user", cur.fetchone()[0] == 1)
    finally:
        conn.close()


def test_logs(app, holder, admin_id) -> None:
    print("\n[8] 交互日志过滤")
    holder["user"] = _admin(admin_id)
    path = os.path.join(interaction_log._log_dir(), interaction_log.LOG_FILENAME)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    lines = [
        {"ts": "2030-01-01T09:00:00+08:00", "event": "message", "user_id": 111, "level": "info"},
        {"ts": "2030-01-01T09:05:00+08:00", "event": "message", "user_id": 111, "level": "warn"},
        {"ts": "2030-01-01T09:06:00+08:00", "event": "message", "user_id": 222, "level": "info"},
        {"ts": "2030-01-02T09:00:00+08:00", "event": "message", "user_id": 111, "level": "info"},
    ]
    with open(path, "w", encoding="utf-8") as fh:
        for line in lines:
            fh.write(json.dumps(line, ensure_ascii=False) + "\n")
        fh.write("this is not json\n")
        fh.write("[1,2,3]\n")

    st, body = call(app, "GET", "/api/wecom/logs?user_id=111")
    items = (body or {}).get("items") or []
    check("按用户过滤", st == 200 and len(items) == 3 and all(i.get("user_id") == 111 for i in items),
          str(items)[:300])

    st, body = call(app, "GET", "/api/wecom/logs?user_id=111&date=2030-01-01")
    items = (body or {}).get("items") or []
    check("按日期过滤", st == 200 and len(items) == 2, str(items)[:300])

    st, body = call(app, "GET", "/api/wecom/logs?level=warn")
    items = (body or {}).get("items") or []
    check("按级别过滤", st == 200 and len(items) == 1 and items[0].get("user_id") == 111,
          str(items)[:300])

    st, body = call(app, "GET", "/api/wecom/logs?user_id=111&limit=1")
    items = (body or {}).get("items") or []
    check(
        "limit 取最新",
        st == 200 and len(items) == 1 and items[0].get("ts", "").startswith("2030-01-02"),
        str(items)[:200],
    )


def test_logs_real_event(app, holder, admin_id) -> None:
    print("\n[8b] 真实 log_event 的 level 过滤")
    holder["user"] = _admin(admin_id)
    uid = 1_000_000_000 + (uuid.uuid4().int % 1_000_000_000)

    # 真实写入路径：log_event 显式落 level（默认 info）
    interaction_log.log_event("smoke_failure", level="error", user_id=uid)
    interaction_log.log_event("smoke_success", user_id=uid)
    # 历史行没有 level 字段：读取端按 info 处理
    path = os.path.join(interaction_log._log_dir(), interaction_log.LOG_FILENAME)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "ts": "2031-01-01T00:00:00+08:00",
                    "event": "legacy_missing_level",
                    "user_id": uid,
                },
                ensure_ascii=False,
            )
            + "\n"
        )

    st, body = call(app, "GET", "/api/wecom/logs?user_id=%s&level=error" % uid)
    items = (body or {}).get("items") or []
    check(
        "真实 error 记录可被过滤",
        st == 200
        and len(items) == 1
        and items[0].get("event") == "smoke_failure"
        and items[0].get("level") == "error",
        str(items)[:300],
    )

    st, body = call(app, "GET", "/api/wecom/logs?user_id=%s&level=ERROR" % uid)
    items = (body or {}).get("items") or []
    check("level 大小写不敏感", st == 200 and len(items) == 1, str(items)[:200])

    st, body = call(app, "GET", "/api/wecom/logs?user_id=%s&level=info" % uid)
    items = (body or {}).get("items") or []
    check(
        "缺 level 按 info 处理",
        st == 200
        and len(items) == 2
        and {i.get("event") for i in items} == {"smoke_success", "legacy_missing_level"},
        str(items)[:300],
    )


def test_agent_ask(app, holder, ask_user_id, other_session_id) -> None:
    print("\n[9] POST /api/agent/ask（SSE）")
    holder["user"] = {
        "id": ask_user_id,
        "username": "smoke_ask",
        "role": "viewer",
        "is_admin": False,
        "perms": [],
    }

    captured = {}

    async def fake_pipeline(user, session, text, on_delta):
        captured["user_id"] = user.get("id")
        captured["session_user_id"] = session.get("user_id")
        captured["last_code"] = session.get("last_code")
        captured["text"] = text
        await on_delta("你好，")
        await on_delta("这是增量。")
        return {
            "message": {
                "id": 424242,
                "role": "assistant",
                "content": "你好，这是增量。",
                "agent": "structure",
            },
            "route": None,
        }

    with Patch(agent_router.pipeline, "run", fake_pipeline):
        st, raw = call(
            app,
            "POST",
            "/api/agent/ask",
            {"text": "  分析一下  ", "code": "sz.000001", "session_id": other_session_id},
        )

    check("ask 200", st == 200, str(st))
    events = _sse_events(raw if isinstance(raw, str) else "")
    kinds = [e.get("type") for e in events]
    check("SSE 含 delta", "delta" in kinds, str(events))
    check("delta 顺序正确", kinds[:2] == ["delta", "delta"] and kinds[-1] == "done", str(kinds))

    done = next((e for e in events if e.get("type") == "done"), {})
    check(
        "done 契约字段",
        done.get("message_id") == 424242
        and done.get("agent") == "structure"
        and isinstance(done.get("session_id"), int),
        str(done),
    )
    check("忽略他人 session_id", done.get("session_id") != other_session_id, str(done))
    check("pipeline 收到当前用户", captured.get("user_id") == ask_user_id, str(captured))
    check("显式 code 注入会话", captured.get("last_code") == "sz.000001", str(captured))
    check("text 首尾去空白", captured.get("text") == "分析一下", str(captured))

    conn = _conn()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """SELECT user_id, session_id, role, content, channel
                   FROM qa_message
                   WHERE user_id = %s AND content = %s AND role = 'user'
                   ORDER BY id DESC LIMIT 1""",
                (ask_user_id, "分析一下"),
            )
            row = cur.fetchone()
        check("用户消息已落库", row is not None, str(row))
        if row:
            check("落库 user_id 正确", row[0] == ask_user_id, str(row))
            check("落库 session_id 正确", row[1] == done.get("session_id"), str(row))
            check("落库 channel=web", row[4] == CHANNEL_WEB, str(row))
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def main() -> int:
    print("== 企微管理接口冒烟 ==")
    print("PG_DSN=%s" % os.environ.get("PG_DSN"))
    print("WECOM_LOG_DIR=%s" % os.environ.get("WECOM_LOG_DIR"))

    try:
        # 先确认 PG/表可用（不可用直接失败，不静默跳过）
        conn = _conn()
        conn.close()

        _snapshot_original_data()

        admin_id = _create_user("wecom_api_admin")
        viewer_id = _create_user("wecom_api_viewer")
        session_user_id = _create_user("wecom_api_sess")
        ask_user_id = _create_user("wecom_api_ask")
        target_user_id = _create_user("wecom_api_target")
        other_user_id = _create_user("wecom_api_other")

        # 真实临时会话（他人 / 自己各一个）
        session = session_store.create_session(session_user_id, CHANNEL_WEB)
        session_store.append_user_message(
            session["id"], session_user_id, CHANNEL_WEB, "会话里的问题", "text", None, None
        )
        other_session = session_store.create_session(other_user_id, CHANNEL_WEB)

        app, holder = _make_app()

        test_mounts()
        test_permissions(
            app, holder, admin_id, viewer_id, session_user_id, session["id"]
        )
        test_status(app, holder, admin_id)
        test_agents(app, holder, admin_id)
        test_settings(app, holder, admin_id)
        test_push_tasks(app, holder, admin_id)
        test_sessions(
            app, holder, admin_id, viewer_id, session_user_id, session["id"]
        )
        test_identities(app, holder, admin_id, target_user_id)
        test_logs(app, holder, admin_id)
        test_logs_real_event(app, holder, admin_id)
        test_agent_ask(app, holder, ask_user_id, other_session["id"])
    except Exception as exc:
        import traceback

        traceback.print_exc()
        _FAIL.append("unexpected exception: %s" % exc)
    finally:
        try:
            _restore_original_data()
        except Exception:
            import traceback

            traceback.print_exc()
            _FAIL.append("restore original data failed")
        try:
            _cleanup()
        except Exception:
            import traceback

            traceback.print_exc()
            _FAIL.append("cleanup failed")
        try:
            import shutil

            shutil.rmtree(_TMP_LOG_DIR, ignore_errors=True)
        except Exception:
            pass

    print("\n===== 结果：%s 通过 / %s 失败 =====" % (_PASS, len(_FAIL)))
    for label in _FAIL:
        print("  FAIL:", label)
    if _FAIL:
        return 1
    print("ALL PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
