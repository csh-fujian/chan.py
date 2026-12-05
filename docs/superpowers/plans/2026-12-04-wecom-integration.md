# 企业微信接入实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 按已批准的设计文档，为 chan.py 接入企业微信：智能机器人长连接问答（多 agent 路由 + 会话隔离 + 记录日志）与群机器人定时推送。

**Architecture:** 通道层用官方 `wecom-aibot-python-sdk`（WebSocket 长连接，随 FastAPI `_lifespan` 启停）；agent 层（路由 + 工具循环）建在现有 `llm_client` / `app_user` / PG 之上，暴露内部接口 `POST /api/agent/ask`；推送层为"交易日时点调度 + 可插拔渲染器 + 快照差分"。全部新表走惰性 DDL。

**Tech Stack:** Python 3.11+ / FastAPI / psycopg2（裸 SQL，与现有 store 一致）/ `wecom-aibot-python-sdk` / Vue3 + Element Plus（前端）。

**Spec:** `docs/superpowers/specs/2026-12-03-wecom-integration-design.md`（含 DDL、模块清单、约束；实现时必读）

## Global Constraints

- 本机 Windows + Git Bash；Python 用 `.venv/Scripts/python.exe`；运行仓库脚本一律 `PYTHONPATH=. .venv/Scripts/python.exe Debug/xxx.py`。
- **无 pytest**：测试 = `Debug/*_test*.py` 冒烟脚本（`if __name__ == "__main__"` + assert + 末尾打印 `ALL PASS`），失败时非零退出。
- 需要 PG 的冒烟脚本顶部统一：`os.environ.setdefault("PG_DSN", "host=127.0.0.1 port=5432 dbname=chan user=postgres password=postgres")`。
- **惰性 DDL 契约**：新表/索引在对应 store 模块 `_ensure_tables()`（`CREATE TABLE IF NOT EXISTS`）；每次 DDL 变更同时在 `WebAPI/update-win.sql` 追加幂等 SQL + `-- 2026-12-0N xxx` 注释。
- **不修改缠论计算内核**（`CChan`/`CBiList`/`CSegListChan`/`CZSList`/`CBSPointList`）；不改 `incremental_engine` 写路径。
- 措辞纪律：agent 提示词与推送文案**不出现"推荐买入/满仓/胜率承诺"**，建议附"证据充分度，不构成投资建议"。
- 密钥（`WECOM_BOT_SECRET`）只放环境变量，不落库、不进日志。
- 注释与 commit message 用中文；commit message 格式 `企微接入：<一句话>`（不带任何 attribution 尾注）。
- 每个任务结束必须 commit；冒烟脚本不过不得 commit。
- 前端文件在 `Front/`（大写 F，仓库按此跟踪）；改前端后验证命令是 `cd Front && npm run build`。

## Review Focus

实现后最可能咬人的五类输入（每条已钉到所属任务的测试）：

1. **企微回调重发**（同一 `MsgId` 到达两次）→ 必须只处理一次，第二次静默忽略（Task 2 测）。
2. **admin 角色限流为 null** → 任何配置下 admin 都不被拒，且 `count_*` 计数不受影响（Task 7 测）。
3. **LLM 流中途断/超时** → 流必须以 `finish=true` 收尾（不能挂着半截流），`qa_message.status=timeout`，用户收到收尾提示（Task 6 测）。
4. **服务重启跨推送时点** → 当日已 `ok` 不重发；未发且在补发窗口内补发；开盘超 15 分钟不补（Task 10 测）。
5. **Markdown 超 4096 字节** → 按段落截断追加"…（已截断）"，webhook 不报错（Task 9 测）。

---

### Task 1: `llm_client` 支持多轮 + tools

**Files:**
- Modify: `WebAPI/llm_client.py`
- Test: `Debug/test_llm_chat.py`

**Interfaces:**
- Produces（后续任务依赖，签名钉死）:
  - `chat(messages: list[dict], tools: Optional[list[dict]] = None, timeout: float = 60, config: Optional[dict] = None, tool_choice: Optional[dict | str] = None) -> dict`：非流式；返回 `{"content": str, "tool_calls": [{"id": str, "name": str, "arguments": str}], "finish_reason": str, "usage": {"prompt_tokens": int|None, "completion_tokens": int|None}}`（无工具调用时 `tool_calls=[]`）。
  - `chat_stream(messages, tools=None, timeout=60, config=None, tool_choice=None) -> Iterator[dict]`：流式；yield `{"type": "text", "text": str}` 增量；流末**恰好一个** `{"type": "done", "finish_reason": str, "tool_calls": [...同上], "usage": {...}}` 事件。
  - 既有 `complete` / `complete_stream` / `LLMError` 不动。
- 解析规则：OpenAI 兼容 delta 里 `tool_calls[].function.name/arguments` 按 index 累积拼接；`usage` 取最终 chunk 的 `usage`（无则 `None`）。HTTP 非 200 / 网络失败抛 `LLMError`（复用 `_post`）。

- [ ] **Step 1: 写失败测试** `Debug/test_llm_chat.py`：monkeypatch `llm_client._post` 与 `requests.post` 返回两种假 SSE 流（纯文本流；带 tool_calls 分片的流），断言 `chat_stream` 的事件序列与累积后的 `tool_calls`、`done` 恰好一个；断言非流式 `chat` 的返回结构；断言既有 `complete_stream` 行为不变（回归）。
- [ ] **Step 2: 跑测试确认失败**：`PYTHONPATH=. .venv/Scripts/python.exe Debug/test_llm_chat.py` → 期望 `AttributeError: chat`。
- [ ] **Step 3: 实现**：在 `llm_client.py` 加 `chat` / `chat_stream`（payload 增加 `tools`/`tool_choice` 字段仅在有值时携带；复用 `_post`、`_messages` 不再用——messages 由调用方构造）。文档字符串写清 events 契约。
- [ ] **Step 4: 跑测试通过**（同命令，期望 `ALL PASS`）。
- [ ] **Step 5: Commit**：`git add WebAPI/llm_client.py Debug/test_llm_chat.py && git commit -m "企微接入：llm_client 支持多轮与工具调用"`

### Task 2: 会话与消息存储（`qa_session` / `qa_message`）

**Files:**
- Create: `WebAPI/wecom/__init__.py`（空包）、`WebAPI/wecom/session_store.py`
- Modify: `WebAPI/update-win.sql`（追加 §9.2 DDL，注释 `-- 2026-12-04 企微问答会话与消息表`）
- Test: `Debug/test_wecom_session_store.py`

**Interfaces:**
- Produces:
  - `get_open_session(user_id: int, channel: str) -> dict | None`（`status='open'` 最近一个；超 24h 未活跃的返回前先置 `closed`）
  - `create_session(user_id: int, channel: str) -> dict`（`{"id","user_id","channel","status","last_code","last_period","created_at","last_active_at"}`，`created_at` 毫秒 epoch，与 `qa_store` 风格一致）
  - `close_session(session_id: int) -> None`
  - `touch_session(session_id: int, last_code: str | None = None, last_period: str | None = None) -> None`（None 字段不更新）
  - `list_messages(session_id: int) -> list[dict]`（时间正序）
  - `append_user_message(session_id, user_id, channel, content: str, msg_type: str, wecom_msg_id: str | None, req_id: str | None) -> dict | None`（**MsgId 撞唯一索引 → 返回 None**，即去重）
  - `append_assistant_message(session_id, user_id, channel, content, agent, intent, confidence, entities: dict | None, tool_calls: list[dict] | None, tokens_in, tokens_out, latency_ms, status: str, error: str | None, req_id: str | None) -> dict`
  - `count_recent(user_id: int, seconds: int) -> int`、`count_today(user_id: int) -> int`（按 `role='user'` 行数）
- 表结构用设计 §9.2 的 DDL 原文（含部分唯一索引 `uq_qa_message_wecom_msg`、`idx_qa_message_user_created`）。

- [ ] **Step 1: 写失败测试**（顶部 `os.environ.setdefault("PG_DSN", ...)`；用 `system_store.create_user` 建临时用户 `wecom_smoke_user`，测完删：先删 message/session 再删 user）：建会话 → 追加用户消息（同 MsgId 二次追加返回 None）→ 追加 assistant 消息 → `list_messages` 顺序与字段 → `touch_session` 更新 code/period → `count_recent/count_today` → 关闭后再 `get_open_session` 为 None。
- [ ] **Step 2: 跑测试确认失败**（模块不存在 ImportError）。
- [ ] **Step 3: 实现 `session_store.py`**：`_get_pg_conn` / `_ensure_tables` 抄 `qa_store.py` 的模式（503、无内存回退）。
- [ ] **Step 4: 跑测试通过**。
- [ ] **Step 5: update-win.sql 追加 DDL + Commit**：`git commit -m "企微接入：qa_session/qa_message 存储与 MsgId 去重"`

### Task 3: 设置、身份绑定与 agent 配置存储

**Files:**
- Create: `WebAPI/wecom/settings.py`、`WebAPI/wecom/identity.py`、`WebAPI/wecom/agent_store.py`
- Modify: `WebAPI/update-win.sql`（§9.1 `wecom_setting`/`wecom_identity` + §9.3 `agent_config`）
- Test: `Debug/test_wecom_identity.py`

**Interfaces:**
- `settings.py` Produces:
  - `get_setting(key: str, default=None) -> Any`（JSONB 解码；缺省回退内置 `DEFAULTS` 字典——内容 = 设计 §7.3 表）
  - `set_setting(key: str, value: Any) -> None`、`all_settings() -> dict`（含默认合并）
  - `role_limit(role_code: str, is_admin: bool) -> dict`（admin → `limit.admin`；找不到 → 用 `limit.viewer`；`per_minute`/`per_day`/`llm_timeout` 键恒存在，不限为 `None`）
- `identity.py` Produces:
  - `find_user_by_wecom_userid(wecom_userid: str) -> dict | None`（join `app_user`：`id,username,nickname,role,enabled,blocked,wecom_userid`；`enabled=false` 或 `blocked=true` 也在返回里标记，由调用方拒答）
  - `auto_provision(wecom_userid: str, display_name: str) -> dict`（`system_store.create_user(username=f"wecom_{userid}", nickname, password_hash=hash_password(随机 16 位), role_code=get_setting('default_role'))` + 绑定；返回新 user 同上结构）
  - `bind_identity(user_id: int, wecom_userid: str, display_name: str = "") -> None`（若该 userid 已绑别的用户：改指向目标 user、旧绑定若为 `wecom_` 前缀自动建档用户则置 `enabled=false`；不改指向时 upsert）
  - `set_blocked(user_id: int, blocked: bool) -> None`、`list_identities() -> list[dict]`
- `agent_store.py` Produces:
  - `load_agent_overrides() -> dict[str, dict]`（`{key: {"name","system_prompt","enabled"}}`；`_ensure_tables` 时按注册表 key 补种子行——见 Task 4，本任务先用固定 5 key 清单占位，Task 4 改为从 registry 导入）
  - `upsert_agent(key: str, name: str, system_prompt: str, enabled: bool) -> None`

- [ ] **Step 1: 写失败测试**：settings 默认值合并与 `role_limit('admin', is_admin=True)` 无限流；`set_setting` 覆盖后 `get_setting` 生效；auto_provision 建出 viewer 用户且 `find_user_by_wecom_userid` 命中；`bind_identity` 改绑（旧 `wecom_` 用户被停用）；`set_blocked`；结束后清理所有测试用户与 identity 行。
- [ ] **Step 2: 确认失败** → **Step 3: 实现三个模块**（连接模式抄 Task 2）→ **Step 4: 通过 + update-win.sql + Commit**：`企微接入：设置/身份绑定/agent 配置存储`。

### Task 4: agent 注册表与工具集

**Files:**
- Create: `WebAPI/agents/__init__.py`、`WebAPI/agents/registry.py`、`WebAPI/agents/tools/__init__.py`、`WebAPI/agents/tools/chan_structure.py`、`WebAPI/agents/tools/market_scan.py`、`WebAPI/agents/tools/monitor.py`、`WebAPI/agents/tools/helper.py`
- Modify: `WebAPI/routers/qa.py`（把 `_build_structure_context` 及其裁剪常量抽到 tools 模块，qa.py 改为 import——行为不变）
- Test: `Debug/test_agent_tools.py`

**Interfaces:**
- `registry.py` Produces:
  - `@dataclass AgentSpec: key, name, default_prompt, tools: list[str], min_role: str`（`min_role` 取值 `viewer`/`trader`；`fallback` 无工具、`min_role='viewer'`）
  - `AGENTS: dict[str, AgentSpec]`，5 键 `structure/market/monitor/helper/fallback`；`default_prompt` 以 `llm_prompts.DEFAULT_SYSTEM_PROMPT` 为蓝本裁剪（各 ≤ 60 行；保留"不写推荐买入/满仓"纪律；helper 的提示词含命令清单与推送时点说明）
  - `effective_agents() -> dict[str, AgentSpec]`（registry 为骨架 + `agent_store.load_agent_overrides()` 覆盖 `system_prompt`（空串用默认）与 `enabled`；禁用的 agent 从结果剔除）
  - `TOOL_SPECS: dict[str, dict]`：每个工具的 OpenAI function 定义（`name`/`description`/`parameters` JSON Schema）
- 工具实现（**全部返回 str，供直接回填给 LLM；内部异常捕获后返回错误文案**，不抛出）：
  - `chan_structure.search_stock(query: str) -> str`：`stock_store.list_stocks(q=query, page_size=5)`；0 个 → "未找到"；多个 → 列候选要求用户明确；1 个 → "sz.000001 平安银行"
  - `chan_structure.get_chan_structure(code: str, period: str = "1d") -> str`：复用从 qa.py 抽出的 `build_structure_context(code, period)`（保留原裁剪常量 CTX_*）
  - `market_scan.query_recent_bsp(days: int = 5, min_grade: int = 0, bsp_type: str = "", is_buy: bool | None = None) -> str`：`bsp_store.query_bsp(date_from=..., bsp_types=..., is_buy=..., page_size=50)`，输出前 20 条摘要行（code/名称/日期/类型/分数/确认态）
  - `market_scan.query_recent_patterns(days: int = 5, predict: str = "any") -> str`：`pattern_store.query_patterns(predict=predict, ...)`，输出前 20 条
  - `monitor.list_watchlist() -> str`：全部文件夹与股票（`list_folders` + `get_folder_stocks`）
  - `monitor.list_monitoring(keyword: str = "") -> str`：`monitor_store.list_monitoring(keyword)` 摘要
  - `monitor.add_watchlist(code: str) -> str`（trader+：调用方校验角色，工具内也校验传入的 `user_role` 参数不满足时返回权限提示）——签名 `add_watchlist(code: str, user_role: str) -> str`
  - `helper.get_help() -> str`：静态帮助文案（能力/示例问法/命令）
- 工具元数据表：`TOOL_MIN_ROLE = {"monitor.add_watchlist": "trader"}`（其余 viewer）。

- [ ] **Step 1: 写失败测试**：`AGENTS` 5 键齐全且 `effective_agents()` 覆盖逻辑（stub `agent_store.load_agent_overrides`）；`search_stock` 用假数据（monkeypatch `list_stocks`）测 0/1/多候选三分支；`get_chan_structure` monkeypatch `chan_service.get_serialized_chan` 断言与 qa.py 现输出等价；`add_watchlist` 角色 viewer 时返回权限提示、trader 时调用真函数（monkeypatch 断言被调用）。
- [ ] **Step 2: 确认失败** → **Step 3: 实现**（qa.py 同步改造：`_build_structure_context` 移为 `build_structure_context`，qa.py `from ..agents.tools.chan_structure import build_structure_context`，其余不动）→ **Step 4: 通过 + Commit**：`企微接入：agent 注册表与领域工具集`。

### Task 5: 主 agent 路由器

**Files:**
- Create: `WebAPI/agents/router.py`
- Test: `Debug/test_agent_router.py`

**Interfaces:**
- Produces:
  - `@dataclass RouteResult: agent_key: str, code: str | None, period: str | None, confidence: float, clarify: str | None`（clarify 非空 = 反问，不转交）
  - `route(question: str, history: list[dict], last_code: str | None, last_period: str | None) -> RouteResult`
- 逻辑（设计 §8.2）：tools 模式 = 一次 `chat()`，tools 为单函数 `route(agent_key, code, period, confidence, reply_if_unclear)`，`tool_choice={"type":"function","function":{"name":"route"}}`；json 模式（`get_setting('router_mode')`，默认 `'tools'`）= prompt 要求输出 JSON；两种模式解析失败 → `_keyword_fallback(question)`（正则：帮助→helper；监控/自选→monitor；今天|新.*(买|卖)→market；含 6 位数字或"看/分析"→structure；否则 fallback）。
- 归一：`period` 词表（日/日线→1d，周→1w，月→1M，30 分钟→30m，60 分钟→60m，5 分钟→5m，15 分钟→15m）；无 code/period 继承 `last_code/last_period`。
- `confidence < get_setting('router_confidence_min', 0.6)` → `clarify` 取模型给的 `reply_if_unclear`（无则固定句"您想问的是单只股票的结构、全市场的信号，还是您监控的票？"）。
- LLMError（配置缺失/网络）→ 直接关键词兜底。

- [ ] **Step 1: 写失败测试**：stub `llm_client.chat`（tools 模式返回固定 tool_calls）；断言：正常路由、code 6 位补前缀（`000001`→`sz.000001` 由 `search_stock` 或前缀表 `{"6":"sh","0/3":"sz"}`——用前缀表，写死 `6→sh、0/3→sz`）、无 code 继承 last_code、低置信度返回 clarify、chat 抛 LLMError 走关键词兜底、json 模式解析、json 解析失败兜底。
- [ ] **Step 2: 确认失败** → **Step 3: 实现** → **Step 4: 通过 + Commit**：`企微接入：主 agent 路由与实体归一`。

### Task 6: 工具循环 runner、上下文与异步管线

**Files:**
- Create: `WebAPI/agents/runner.py`、`WebAPI/agents/context.py`、`WebAPI/agents/pipeline.py`
- Test: `Debug/test_agent_pipeline.py`

**Interfaces:**
- `runner.py` Produces:
  - `@dataclass AgentRunResult: content: str, tool_calls: list[dict], tokens_in: int, tokens_out: int, status: str, error: str | None`
  - `run_agent(spec: AgentSpec, messages: list[dict], user_role: str, on_delta, timeout: float) -> AgentRunResult`（`on_delta: Callable[[str], None]`，**同步**，由上层桥接；内部循环 `chat_stream`：text 事件→`on_delta`；done 有 tool_calls→执行工具（TOOL_SPECS 白名单 ∩ spec.tools、`TOOL_MIN_ROLE` 校验）→append `{"role":"tool",...}`→继续，最多 6 步；**连续两次同类工具异常 → 放弃该工具，content 追加"数据暂时取不到"**；最终文本结束后返回。超时/断流：捕获，`status='timeout'/'error'`，content = 已累积文本 + 固定收尾句）
- `context.py` Produces:
  - `build_messages(session: dict, history: list[dict], question: str, spec: AgentSpec, today: str, user_role: str) -> list[dict]`（system = spec 提示词 + 日期/角色/输出风格约束"≤300 字、简洁中文、手机端阅读"；历史窗口 = 最近 `max_history_turns` 轮 user/assistant 对；末尾 user）
- `pipeline.py` Produces（企微通道与 `/api/agent/ask` 共用）:
  - `async def run(user: dict, session: dict, text: str, on_delta: AsyncOnDelta) -> dict`：内部 `asyncio.to_thread` 跑 `route` + `run_agent`，用 `threading` 线程→`loop.call_soon_threadsafe` 把 delta 投给 `on_delta`；返回 `{"message": assistant_message_dict, "route": RouteResult}` 并落库（`session_store.append_assistant_message`、`touch_session` 更新 last_code/last_period）。
  - LLM 并发闸：模块级 `asyncio.Semaphore(int(os.environ.get("WECOM_LLM_CONCURRENCY", "4")))`，包住 `run_agent` 的线程提交。
  - 路由目标被禁用（不在 `effective_agents()`）→ 不进 runner，直接落 `intent='disabled'` 的 assistant 行并返回固定文案"这个能力暂时关闭了"。

- [ ] **Step 1: 写失败测试**：stub `chat_stream`（第一次 done 带 tool_calls，第二次纯文本流）→ 断言工具被执行且回填、最终 content、tokens 累计；max_steps 到顶强制收尾；timeout 路径 status；管道异步跑通并落库（真 PG，临时用户）；on_delta 收到增量序列。
- [ ] **Step 2: 确认失败** → **Step 3: 实现** → **Step 4: 通过 + Commit**：`企微接入：工具循环 runner 与异步管线`。

### Task 7: 消息处理 handler（去重/限流/命令/欢迎/串行）

**Files:**
- Create: `WebAPI/wecom/handler.py`、`WebAPI/wecom/interaction_log.py`
- Test: `Debug/test_wecom_handler.py`

**Interfaces:**
- `interaction_log.py` Produces: `log_event(event: str, **fields)`——logger `wecom.interaction`，`RotatingFileHandler` 写 `os.environ.get("WECOM_LOG_DIR", os.path.join("Log", "wecom"))` 下 `interaction.log`，`maxBytes=10_485_760, backupCount=5`，JSON 行（`ensure_ascii=False`），首次调用挂 handler（幂等）。
- `handler.py` Produces:
  - `@dataclass Frame: userid: str, display_name: str, msg_type: str, text: str, msg_id: str, req_id: str`（SDK frame → Frame 的适配层也在这里：`frame_from_sdk(raw) -> Frame`，字段名以 SDK 1.0.2 实测为准）
  - `async def handle_message(frame: Frame, reply: ReplyFn) -> None`，`ReplyFn = async (text: str, stream: bool, req_id: str) -> None`：
    1. `find_user_by_wecom_userid` → 未命中 `auto_provision`，并调用注入的 `notify_admins("xx 已开通问答")`（找不到管理员企微身份或发送失败 → 只记日志，不阻断）；停用/封禁 → 拒答一句返回
    2. 限流：`role_limit` 的 `per_minute/per_day` 非 None 且 `count_recent/count_today` 超限 → "问得太快了…"，`log_event('rate_limited')`，落 `status='rate_limited'` 的 assistant 行
    3. **每用户 `asyncio.Lock` + 排队深度 3**：排队超 3 → "前面的还在算，稍等"
    4. 会话：`get_open_session(user_id,'wecom')`（无则建）；命令处理（正则：`帮助|help|？`；`新话题|重置`→`close_session`+回复；`自选 加/删 <q>`→ trader 校验 + watchlist 操作）——命令也落 `agent='command'`
    5. 非文本（`msg_type != 'text'`）→ 固定回复，落库
    6. `append_user_message`（返回 None = 重复 MsgId，静默 return）
    7. 调 `pipeline.run(user, session, text, on_delta=reply 流式)`；结束后 `log_event('message', …)`
  - `async def handle_enter_chat(frame, reply)`：静态欢迎语（5 秒内，不走 LLM）。

- [ ] **Step 1: 写失败测试**（asyncio.run 驱动，stub pipeline/identity/PG）：重复 MsgId 只处理一次；viewer 限流触发；admin（`role_limit` stub 为 null）不限；命令三分支；非文本回复；新用户 auto_provision 被调用；排队满回复；所有事件写进 interaction.log 且能按行读回。
- [ ] **Step 2: 确认失败** → **Step 3: 实现** → **Step 4: 通过 + Commit**：`企微接入：消息管线（去重/限流/命令/日志）`。

### Task 8: SDK 通道封装与 lifespan 接入

**Files:**
- Create: `WebAPI/wecom/bot.py`
- Modify: `WebAPI/app.py`（`_lifespan` 增加 bot 启停，模式照抄现有 loop：`WECOM_ENABLED=0` 不启动）、`Script/requirements.txt`（`wecom-aibot-python-sdk>=1.0.2`）、`Script/start_backend.bat` / `.sh`（注释块补 `WECOM_*` 变量说明）
- Test: `Debug/test_wecom_bot.py`

**Interfaces:**
- `bot.py` Produces:
  - `@dataclass BotStatus: state, last_connected_at, last_ping_at, last_frame_at, reconnect_count, last_error`（毫秒 epoch 或 None）
  - `class WeComBot`：`start()`（读取 `WECOM_BOT_ID/SECRET`，缺 → state=`unconfigured` 并返回）、`stop()`；注册 `message.*` → `handler.handle_message`（通过**节流流式 reply 闭包**：缓冲 ≥80 字或 ≥1.5 秒刷新，`finish` 在结束时）、`event.enter_chat` → `handle_enter_chat`；SDK 实际 API 与阻塞行为在实现时**实测**（`run()` 阻塞不能用，找非阻塞 connect/订阅接口；封装只在这一处，允许实现时按 SDK 真实面调整调用方式，但 handler/bot 边界不变）
  - `async def notify_admins(text: str) -> None`：查 `wecom_identity` 里绑定的 `is_admin` 用户，逐个发主动消息（用 identity 的 `chat_id`）；任何失败只记日志
  - `get_status() -> dict`（/api/wecom/status 用）
  - `configure_logging()`（wecom.*/agent.* 挂 StreamHandler，幂等）
- 测试不打真连接：monkeypatch SDK 客户端类，断言事件注册、节流刷新（FakeClock）、状态字段流转、secret 不出现在日志/状态里。

- [ ] **Step 1: 写失败测试** → **Step 2: 确认失败** → **Step 3: 实现**（`pip install wecom-aibot-python-sdk` 后实测其 API 面）→ **Step 4: 通过；手工冒烟：设 `WECOM_ENABLED=1` 但 BOT_ID 空，起服务断言 `/api/health` 正常、日志出现 unconfigured warning** → **Step 5: Commit**：`企微接入：长连接通道封装与生命周期接入`。

### Task 9: 推送存储、Webhook 发送与两个渲染器

**Files:**
- Create: `WebAPI/wecom/push_store.py`、`WebAPI/wecom/pushers/__init__.py`、`WebAPI/wecom/pushers/webhook.py`、`WebAPI/wecom/pushers/market_open.py`、`WebAPI/wecom/pushers/market_close.py`
- Modify: `WebAPI/update-win.sql`（§9.4 `push_task`/`push_log`/`push_signal_snapshot` + 两任务种子行 `market_open 09:26` / `market_close 17:00`，`ON CONFLICT DO NOTHING`）
- Test: `Debug/test_push_renderer.py`

**Interfaces:**
- `push_store.py` Produces：
  - `list_tasks() / get_task(id) / upsert_task(...) / delete_task(id) / set_task_enabled(id, bool)`
  - `already_ok_today(task_id) -> bool`；`append_log(task_id, task_date, content, status, detail) -> dict`
  - 快照差分（§10.4）：`collect_signal_keys(days=10) -> dict[str, set[str]]`（bsp 键 `code|kl_type|bsp_date|types`，pattern 键 `code|kl_type|type|pre_time|outcome`）；`diff_signals(today_keys) -> dict`（返回 `{"new_bsp": [...], "flipped_patterns": [...], "has_baseline": bool}` 并写当日快照；昨快照无 → `has_baseline=False`）
- `pushers/webhook.py` Produces：`send_markdown(webhook_url: str, content: str) -> dict`（`{"ok": bool, "detail": str}`；按 `\n\n` 段落截到 ≤4096 字节，追加 `"\n…（已截断）"`；`requests.post` 超时 `(5, 15)`；未配 URL → `ok=False, detail='webhook not configured'`）
- 渲染器（`RENDERERS = {"market_open": render_market_open, "market_close": render_market_close}`）：
  - `render_market_open(params: dict, today: date) -> tuple[str | None, str | None]`、`render_market_close(...)` 同签名（设计 §10.2 表 + 卡片示例；指数/自选涨跌/关注段每段独立 try——数据源失败省略该段不阻塞；收盘含差分结果与"日终未完成"注记，注记判定 = 自选任一 code 的 `kline_last_timestamp` < 今日 15:00）
- 种子行入 `push_task`（惰性 DDL 时 `ON CONFLICT (key) DO NOTHING`）。

- [ ] **Step 1: 写失败测试**：`send_markdown` 构造 > 4096 字节内容断言截断与 ok；未配 URL；渲染器 monkeypatch 数据源测：正常输出含各段、某段异常仍产出其余段、无数据日返回 skip 原因；差分：造两天假 keys，断言 new/flipped/has_baseline；首日 `has_baseline=False`。
- [ ] **Step 2: 确认失败** → **Step 3: 实现** → **Step 4: 通过 + update-win.sql + Commit**：`企微接入：推送存储/快照差分/渲染器与 webhook 发送`。

### Task 10: 推送调度器

**Files:**
- Create: `WebAPI/wecom/push_scheduler.py`
- Modify: `WebAPI/app.py`（`_lifespan` 增加 `start_push_scheduler()`，`WECOM_ENABLED=0` 时不启动——推送与问答共用总开关）
- Test: `Debug/test_push_scheduler.py`

**Interfaces:**
- `push_scheduler.py` Produces:
  - `is_trading_day(d: date) -> bool`（`IngestUtil.get_calendar()`，`None` → True 并记 warning——失败开放）
  - `run_due_task(task: dict, now: datetime) -> dict`：非交易日/当日已 ok/时点未到 → 对应 skip；错峰补发（距时点 ≤60 分钟，`market_open` ≤15 分钟）；`wait_for_eod`（收盘默认开）→ 水位不足时返回 `{"status": "waiting"}`，由循环 5 分钟后再试，截止时点 +2 小时
  - `start() / stop() / reload()`：每任务一个循环（`_seconds_until` 照抄 app.py 模式），执行后 `append_log` + 更新 `last_run_at/last_status`
  - 执行体 `execute_task(task) -> dict`：渲染 → `send_markdown(WECOM_GROUP_WEBHOOK)` → 落库，全程 try/except 不抛出
- `incremental_engine` 需暴露 `last_eod_ok_at`（模块级变量 + getter；`app.py::_bsp_eod_loop` 成功后 set）——修改 `WebAPI/app.py` 与 `WebAPI/incremental_engine.py` 各一处（只加变量，不改流程）。

- [ ] **Step 1: 写失败测试**：注入 `now` 与假任务（不真发，monkeypatch `execute_task` 的渲染/发送层）：非交易日 skip；当日已 ok skip；错峰补发边界（59 分钟补、61 分钟 skip；market_open 16 分钟 skip）；`already_ok_today` 用 Task 9 真表；`is_trading_day` 日历为 None 时 True。
- [ ] **Step 2: 确认失败** → **Step 3: 实现** → **Step 4: 通过 + Commit**：`企微接入：交易日感知的推送调度与补发`。

### Task 11: 管理接口与内部 agent 接口

**Files:**
- Create: `WebAPI/routers/wecom.py`、`WebAPI/routers/agent.py`
- Modify: `WebAPI/app.py`（include_router 两行）、`WebAPI/routers/wecom.py` 挂载
- Test: `Debug/test_wecom_api.py`

**Interfaces:**
- `routers/agent.py`：`POST /api/agent/ask`（JWT，`get_current_user`）：body `{text, code?, period?, session_id?}`；SSE `delta/done/error`（照抄 `qa.py` 的 `_sse`/断连监听模式），调 `pipeline.run`。
- `routers/wecom.py`（`require_menu_system` 读 / `require_manage` 写，照抄 `system.py` 模式）：
  - `GET /status`（bot.get_status + 推送任务摘要）、`POST /reconnect`
  - `GET /agents`、`PUT /agents/{key}`（name/system_prompt/enabled；PUT 后无需重启——`effective_agents` 每次现取）
  - `GET /push-tasks`、`POST /push-tasks`、`PUT /push-tasks/{id}`、`DELETE /push-tasks/{id}`、`POST /push-tasks/{id}/run`（手动执行，detail 标 `manual`）、`GET /push-tasks/{id}/logs?limit=10`
  - `GET /sessions?user_id=&limit=`、`GET /sessions/{id}/messages`
  - `GET /identities`、`POST /identities`（绑定/改绑）、`DELETE /identities/{user_id}`、`POST /identities/{user_id}/blocked`
  - `GET /settings`、`PUT /settings`（键值白名单校验：未知键 422）
  - `GET /logs?user_id=&date=&level=&limit=`（按行过滤 interaction.log）
  - 会话读取权限：非 `is_admin` 用户只能查 `user_id=自己`（他人 → 403）。
- 测试用 `fastapi.testclient.TestClient` + `app.dependency_overrides[get_current_user]`（stub admin/viewer 两种），断言：权限 403、agent PUT 生效、sessions 隔离、settings 未知键 422、/status 返回结构。

- [ ] **Step 1: 写失败测试** → **Step 2: 确认失败** → **Step 3: 实现** → **Step 4: 通过 + Commit**：`企微接入：企微管理接口与 /api/agent/ask`。

### Task 12: 前端「企业微信」页

**Files:**
- Create: `Front/src/api/modules/wecom.ts`、`Front/src/views/system/WecomPanel.vue`
- Modify: `Front/src/views/system/SystemView.vue`（新增 `<el-tab-pane v-if="canManage" label="企业微信" name="wecom">`，照抄 llm Tab 的接入方式）
- Test: `cd Front && npm run build`（vue-tsc 通过即测试）

**Interfaces:**
- `wecom.ts`：`getStatus/getAgents/updateAgent/getPushTasks/upsertPushTask/runPushTask/getPushTaskLogs/getSessions/getSessionMessages/getIdentities/bindIdentity/setBlocked/getSettings/updateSettings/getLogs`，全部走 `client`（照抄 `system.ts` 风格）。
- `WecomPanel.vue` 分块：连接状态卡（state 徽标/最近心跳/重连次数/最近错误/「重新连接」）、Agent 表（启用开关 + 提示词编辑抽屉）、推送任务表（时点编辑/启停/立即执行/最近日志抽屉）、会话浏览（用户下拉 + 消息流，消息带 agent 标签/耗时/状态徽标）、设置表单（角色限流/超时/默认角色/置信度/router_mode）、身份绑定表（绑定/解绑/封禁）。样式沿用 `design.css` 令牌。

- [ ] **Step 1: 实现 api 模块与组件** → **Step 2: `npm run build` 通过** → **Step 3: Commit**：`企微接入：后台企业微信管理页`。

### Task 13: 收尾——全量冒烟、手工验收与文档勾选

**Files:**
- Modify: `CLAUDE.md`（目录速查表补 `WebAPI/wecom/`、`WebAPI/agents/` 两行；新增一节「企业微信接入」摘要：模块表 + 关键约定，≤ 20 行）
- Test: 全部 `Debug/test_llm_chat.py`、`test_wecom_session_store.py`、`test_wecom_identity.py`、`test_agent_tools.py`、`test_agent_router.py`、`test_agent_pipeline.py`、`test_wecom_handler.py`、`test_wecom_bot.py`、`test_push_renderer.py`、`test_push_scheduler.py`、`test_wecom_api.py`

- [ ] **Step 1: 依次跑全部冒烟脚本，全 PASS**
- [ ] **Step 2: 手工验收**（真机，按设计 §16）：后台配好 `WECOM_BOT_ID/SECRET`（先预绑定本人 userid 到 admin 账号）+ `WECOM_GROUP_WEBHOOK`；**先发一条消息实测回调给的是明文 userid**（若为加密串，记录现象、实现照常但记入后续对接自建应用的事项）；企微发「帮助」「看看平安银行」「那 30 分钟呢」「新话题」「自选 加 000001」；验证流式输出、会话隔离（朋友账号提问，后台只见其自己的会话）、限流提示；手动 `POST /api/wecom/push-tasks/{id}/run` 看群里收到卡片；断网 30 秒验证自动重连。
- [ ] **Step 3: CLAUDE.md 更新 + Commit**：`企微接入：收尾与文档`。
