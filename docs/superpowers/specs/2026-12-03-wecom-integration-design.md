# 企业微信接入设计（智能机器人问答 + 群机器人推送）

- 日期：2026-12-03
- 状态：已过 builder 评审，评审问题已答复（§20），待所有者批准
- 范围：chan.py（`WebAPI/` FastAPI 后端 + `front/` Vue 前端）

## 1. 背景与目标

chan.py 已经是一个带多用户 RBAC、LLM 问答（`/api/qa`）、买卖点索引、形态预测、监控与策略日终扫描的缠论分析终端。现在要把它接到企业微信，让使用者**不离企微**就能：

1. **收**：定时收到系统产出（开盘速览、收盘速览、后续的预警/策略信号）。
2. **问**：在企微里用自然语言提问，由系统内不同 agent 解答（缠论结构、全市场扫描、监控、系统使用）。
3. **隔离与留痕**：每个用户的会话互相隔离；问答有记录；每个用户的交互有日志。

**为什么**：使用者是企业主本人 + 他拉进企业群的朋友。企业主是企微超级管理员、也是系统管理员；朋友是"顺带分享"，不应需要手工开户。目标是"真正可用好用"，不是演示。

## 2. 范围

### 目标（首版）

- 企微**智能机器人**（API 模式 · WebSocket 长连接）接收单聊消息，流式回复。
- 4 个领域 agent + 兜底，主 agent 做意图路由与实体抽取。
- 多轮会话（每用户一个进行中会话），"新话题"重置。
- 首次来信自动建档并绑定企微身份，按角色限流（管理员默认不限）。
- 会话/消息/agent 配置/推送任务与日志落 PG；交互日志落文件。
- 群机器人 Webhook 定时推送：开盘速览、收盘速览（内容渲染器可插拔）。
- Web 后台"企业微信"页：连接状态、agent 配置、推送任务、会话浏览、限流设置。
- 内部接口 `POST /api/agent/ask`（SSE），供企微通道及未来其他渠道调用。

### 非目标（首版不做）

- 群聊内 @ 机器人问答（通道已支持，二期开）。
- 语音/图片/文件类消息的处理（收到后回复"暂只支持文字"）。
- 预警/策略信号的推送（二期，挂在同一个推送骨架上）。
- Web 端 `/api/qa` 单轮记录迁移到新会话表（二期）。
- 自建应用（回调模式）接入。长连接与回调二选一，首版只用长连接。

### 反目标（做成了也算失败）

- 引入一个独立的聊天机器人平台，形成两套用户/会话/后台。
- 朋友能看到别人的会话或个人数据；个人类问题在群内公开回答。
- 推送内容写死在调度代码里，加一种推送要改框架。
- 机器人掉线无人知道；推送失败无人知道。

## 3. 约束

### 3.1 代码库现状（已核实）

| 现状 | 影响 |
|---|---|
| `WebAPI/llm_client.py`：OpenAI 兼容 `/chat/completions`，`complete` / `complete_stream`，**单轮、无 tools** | 需新增 `chat()`：多轮 messages + tools，流式 |
| `WebAPI/routers/qa.py`：SSE 单轮问答，可注入某 code/period 的缠论结构；`qa_record.user_id` 引用遗留的 `chan_user` | 首版不动；agent 层复用其结构注入的裁剪逻辑（抽成函数） |
| 用户体系：`app_user` + `role`（admin / trader / viewer，`role.is_admin`）+ JWT；`system_store.create_user(username, nickname, password_hash, role_code)` | 企微身份绑定到 `app_user.id` |
| **自选（`watchlist_store`）与监控（`monitor_store`）是全局的，没有 `user_id`** | "我的监控"agent 首版读写的是**系统共享**的自选/监控，见 §7.4 |
| 调度：`WebAPI/app.py` 内进程 asyncio 循环（`_seconds_until`、日终 `BSP_EOD_AT`）；交易日历 `ChanAnalyse/DataAPI/IngestUtil.get_calendar()`（不可用返回 None） | 推送调度沿用同一模式 |
| 日终流水线 16:30 补算买卖点；当日 K 线需先灌入 | "当日新买卖点"要到日终之后才有 → 收盘速览默认 17:00 |
| 惰性 DDL 契约：各 store 模块导入时 `_ensure_tables()`；DDL 变更另记 `update-win.sql` / `update-mac.sql`（幂等、带日期注释） | 新表全部走惰性 DDL |
| 无 pytest，`Debug/*_test*.py` 冒烟；无 agent 框架依赖 | 测试用冒烟脚本 |
| DuckDB 只有个股 K 线，**没有指数行情** | 开盘速览的指数部分需另取（akshare 已是依赖），失败降级不阻塞 |

### 3.2 企业微信侧（已查官方文档）

- 智能机器人 API 模式可选**回调地址**或**长连接**，二选一。长连接：`wss://openws.work.weixin.qq.com`，`BotID` + `Secret` 订阅，建议 30 秒心跳，**无需公网 IP、无需加解密**。
- 支持单聊与群聊 @；接收 text / image / mixed / voice / file / video；回复支持流式（stream）、模板卡片、markdown。
- 流式回复：`aibot_respond_msg` + `stream.id`，同 id 刷新，`finish=true` 结束，**10 分钟内**完成；必须用回调中的同一 `req_id`。
- **同一机器人同一时间只能有一条有效长连接**（新连接踢旧连接）。
- 主动推送前提：用户先给机器人发过消息；回复窗口 24 小时。→ 机器人**不用于定时推送**。
- 频率：回复 + 推送合计 30 条/分钟、1000 条/小时（按会话）。
- 创建者为超级管理员时回调直接给明文 `userid`；否则是加密 userid，需"自建应用对接"转换。
- 官方 Python SDK：`wecom-aibot-python-sdk`（WecomTeam，MIT，`WSClient` / `reply_stream` / 心跳 / 指数退避重连 / 串行回复队列，asyncio 原生）。
- 群机器人 Webhook（"消息推送"）：只能推，Markdown 内容 ≤ 4096 字节，约 20 条/分钟。

### 3.3 运行环境

- 服务跑在**本机 Windows**，无公网 IP；`Script/start_backend.bat` 启动 `uvicorn WebAPI.main:app`，端口 8001。
- PG 本地 `chan` 库；DuckDB `Data/kl_store.duckdb`。
- 长连接随 FastAPI 进程存活；开发热重载会导致机器人反复断连重连（可接受，上线不开 reload）。

## 4. 方案比较与选择

| 方案 | 做法 | 取舍 | 结论 |
|---|---|---|---|
| A. 聊天机器人平台（LangBot / AstrBot） | 独立平台接企微，chan.py 能力写成插件经 HTTP 回调 | 多渠道/插件/后台开箱即用；但双系统、双用户表、会话与日志落在对方库里、领域整合靠 HTTP；AstrBot 为 AGPL | 否。只有一个渠道，核心在领域整合，优势用不上 |
| **B. 官方通道 SDK + 自建 agent 层** | `wecom-aibot-python-sdk` 只管收发；路由/工具/会话/日志建在现有 `llm_client`、`app_user`、PG 之上 | 一进程、一套库、一个后台；领域工具直接 Python 调用。代价：路由与工具循环自己写（规模可控） | **选 B** |
| C. Agent 编排框架（LangGraph 等） | 用图编排多 agent | 场景是"一次路由 + 一个工具循环"，用不上 | 否 |

**给未来留门**：agent 层暴露为内部接口 `POST /api/agent/ask`（SSE）。企微通道是它的第一个调用方；将来飞书/钉钉可在前面放 LangBot 当渠道层调它。

## 5. 架构总览

```
企业微信用户 ──单聊──▶ 企微智能机器人 ──wss 长连接──▶ WebAPI/wecom/bot.py
                                                        │ frame
                                                        ▼
                                              wecom/handler.py（管线）
   去重(MsgId) → 身份(identity) → 角色限流 → 命令? → 会话(session) → 路由(agents/router)
                                                        │ agent_key + 实体
                                                        ▼
                                              agents/runner.py（工具循环，线程内调 LLM）
                                                 │ tools ──▶ chan_service / bsp_store / pattern_store /
                                                 │           watchlist_store / monitor_store / 帮助
                                                 ▼ 流式片段（线程 → asyncio 队列）
                                        bot.reply_stream(...)  → 用户看到逐步输出
                                                        │
                                                        ▼ 全部结束后
                                 session_store 落 qa_message + 文件日志 JSON 行

定时：wecom/push_scheduler.py（交易日历 + HH:MM）→ pushers/market_open.py 渲染
      → pushers/webhook.py POST 群机器人 → push_log 落库

后台：front SystemView「企业微信」页 ← routers/wecom.py（状态/agent/推送/会话/设置）
```

### 5.1 模块清单

```
WebAPI/wecom/
  __init__.py
  bot.py              WSClient 封装：启停、连接状态、事件注册、流式回复节流
  handler.py          消息管线（去重/身份/限流/命令/会话/路由/执行/落库）
  identity.py         wecom_identity 绑定 + 首次来信自动建档
  settings.py         wecom_setting 读写（默认角色、按角色限流/超时、开关）
  session_store.py    qa_session / qa_message（惰性 DDL + CRUD）
  agent_store.py      agent_config（惰性 DDL + CRUD）
  push_store.py       push_task / push_log（惰性 DDL + CRUD）
  push_scheduler.py   交易日感知的时点调度
  interaction_log.py  JSON 行文件日志 handler（Log/wecom/）
  pushers/
    __init__.py       渲染器注册表 RENDERERS = {key: render()}
    webhook.py        群机器人 Webhook 发送（Markdown，4096 字节截断）
    market_open.py    开盘速览
    market_close.py   收盘速览
WebAPI/agents/
  __init__.py
  registry.py         AGENTS 注册（key、名称、提示词默认、工具白名单、最低角色）
  router.py           主 agent：意图 + 实体 + 置信度，低置信度反问
  runner.py           工具循环（流式输出、最大步数、超时）
  context.py          会话历史窗口、上下文携带（code/period）
  tools/
    chan_structure.py get_chan_structure(code, period)  搜索股票 search_stock(name)
    market_scan.py    query_recent_bsp(days, min_grade, bsp_type)  query_recent_patterns(...)
    monitor.py        list_watchlist()  list_monitoring()  add_watchlist(code)（写需 trader+）
    helper.py         get_help(topic)  get_push_schedule()
WebAPI/llm_client.py  新增 chat(messages, tools, stream, timeout, config)，保留原函数
WebAPI/routers/agent.py   POST /api/agent/ask（SSE，内部鉴权）
WebAPI/routers/wecom.py   /api/wecom/status | agents | push-tasks | sessions | messages | settings | logs
front/src/views/system/WecomPanel.vue（SystemView 新增 Tab「企业微信」）
front/src/api/wecom.ts
```

## 6. 通道层（`wecom/bot.py`）

- 启动开关 `WECOM_ENABLED`（默认 `1`）；`WECOM_BOT_ID` / `WECOM_BOT_SECRET` 任一为空 → 不启动，状态记 `unconfigured`，日志 warning，不影响其他服务。
- 挂在 `app.py` 的 `_lifespan`：`await bot.start()`（内部 `asyncio.create_task` 跑连接循环），关闭时 `await bot.stop()`。注意 SDK 的 `WSClient.run()` 是阻塞方法（自建事件循环），**不能用**；用其非阻塞的连接/订阅接口，细节以 1.0.2 实际 API 为准，封装在 `bot.py` 一处。
- 使用 SDK 的 `WSClient`，监听 `message.text` / `message.image|voice|file|video|mixed` / `event.enter_chat` / `event.disconnected_event`。
- **连接状态**（内存 + `/api/wecom/status` 可读）：`state`（`unconfigured` / `connecting` / `online` / `offline`）、`last_connected_at`、`last_ping_at`、`last_frame_at`、`reconnect_count`、`last_error`。断线由 SDK 指数退避重连；`disconnected_event` 记 warning（提示"另一个实例抢占了连接"）。
- **发送节流**：流式回复每积累 ≥ 80 字或 ≥ 1.5 秒刷新一次（二者先到），结束时 `finish=true`；一条回复总时长上限取角色配置 `llm_timeout`（默认 90 秒，硬上限 10 分钟）。全程用回调的同一 `req_id`。
- 非 text 消息：统一回复"目前我只看得懂文字，请把问题发文字给我～"，仍落库（`msg_type`）。
- `enter_chat`（当天首次进入会话）：发送欢迎语（5 秒内，静态文案，不走 LLM）：一句话介绍能问什么 + "发 帮助 看全部"。
- 并发：LLM 调用全局信号量 `WECOM_LLM_CONCURRENCY`（默认 4）；**同一用户串行由 handler 自己做**（每用户一把 `asyncio.Lock` + 排队计数，SDK 的回复队列只按 `req_id` 串行）：同一用户后续消息排队，超过 3 条排队则回复"前面的还在算，稍等"。
- 日志：uvicorn 进程内没有给业务 logger 挂 handler，`wecom.*` 与 `agent.*` 的 INFO 日志要在 `bot.start()` 时配置（StreamHandler，格式沿用现有 `%(asctime)s %(name)s %(levelname)s %(message)s`），幂等（重复调用不重复挂）。

## 7. 身份、权限与限流

### 7.1 身份绑定（`wecom/identity.py`）

表 `wecom_identity`（见 §9.1）。收到消息时：

1. `from.userid` 查表；命中 → 取 `app_user`；若 `app_user.enabled=false` 或 `identity.blocked=true` → 回复"账号已停用"，不处理。
2. 未命中 → **自动建档**：`system_store.create_user(username=f"wecom_{userid}", nickname=<回调里的名字，缺省 userid>, password_hash=<随机 bcrypt>, role_code=<settings.default_role，默认 viewer>)`，写 `wecom_identity`；日志 info；给**管理员**（所有 `is_admin` 角色用户中已绑定企微的）发一条通知"xx 已开通问答"（发送失败只记日志）。

> `create_user` 需要密码哈希：随机口令 bcrypt 后写入，本人无法用其登录 Web；要登录由管理员在后台重置密码。

**已有 Web 账号的人如何绑定**（企业主本人就是这样）：自动建档会把他建成一个新的 viewer，与他的 admin 账号是两个用户。本设计采用 **管理员绑定**：`POST /api/wecom/identities {wecom_userid, user_id}` 把企微身份绑到已有 `app_user`（若该 userid 已自动建档，则把 `wecom_identity` 改指向目标用户、原自动建档用户标记停用、其历史会话一并迁到目标用户）；后台「企业微信 → 身份绑定」页提供操作。为避免企业主首次来信被建成 viewer，**上线顺序**：先在后台预绑定其 userid，再启用机器人。用户自助认领（企微里输 Web 校验码）留二期。

### 7.2 userid 明文前提

企业主是超级管理员，回调应为明文 userid。**上线前用真实账号验证一次**；若拿到的是加密 userid，二期再接"自建应用对接"转换，首版不处理（此时自动建档仍可工作，但 username 会是加密串）。

### 7.3 按角色限流与超时（`wecom/settings.py`）

`wecom_setting` 表（key/value JSON）。键：

| 键 | 默认 | 说明 |
|---|---|---|
| `default_role` | `viewer` | 首次来信自动建档的角色 |
| `limit.viewer` | `{"per_minute": 6, "per_day": 200, "llm_timeout": 90}` | 观察者 |
| `limit.trader` | `{"per_minute": 12, "per_day": 500, "llm_timeout": 120}` | 交易员 |
| `limit.admin` | `{"per_minute": null, "per_day": null, "llm_timeout": 180}` | **不限**（null = 不限） |
| `max_history_turns` | `8` | 会话上下文保留轮数 |
| `router_confidence_min` | `0.6` | 低于此值反问 |

限流按 `qa_message` 近 60 秒 / 当天计数（内存计数器也可，但以 DB 为准便于后台核对）。超限回复"问得太快了，歇一会儿再来"，并记日志 `rate_limited`。后台可改。

### 7.4 自选/监控的全局性（我的决定）

现有 `watchlist_store` / `monitor_store` 无用户维度。首版：

- **读**：所有用户都可问"系统在监控哪些票 / 自选里今天怎样"，agent 文案明确说"系统共享的监控列表"。
- **写**（加自选、建监控）：工具标注 `min_role=trader`，低于角色回复"这个操作需要交易员权限，请联系管理员"。
- 不在本次给自选加 `user_id`（那是另一个变更，涉及前端自选页与所有 store 函数）。

## 8. Agent 层

### 8.1 注册表（`agents/registry.py`）

每个 agent 一条记录：`key`、`name`、`default_prompt`、`tools`（白名单）、`min_role`、`enabled`。提示词可被 `agent_config` 覆盖。

| key | 名称 | 默认工具 | 说明 |
|---|---|---|---|
| `structure` | 结构解读 | `search_stock`、`get_chan_structure` | 单只股票的笔/段/中枢/买卖点 + 证据分级 + 形态预测 |
| `market` | 市场扫描 | `query_recent_bsp`、`query_recent_patterns` | 全市场近期新出的买卖点/形态，可按分筛 |
| `monitor` | 监控与自选 | `list_watchlist`、`list_monitoring`、`add_watchlist` | 系统共享的监控/自选（§7.4） |
| `helper` | 系统助手 | `get_help`、`get_push_schedule` | 怎么用、推送时间、命令 |
| `fallback` | 兜底 | 无 | 主 agent 直接回答（用 `llm_prompts.DEFAULT_SYSTEM_PROMPT` 精简版） |

### 8.2 主 agent 路由（`agents/router.py`）

输入：最近几轮历史 + 本句。一次 LLM 调用，`tools` 定义为单个函数 `route(agent_key, code, period, confidence, reply_if_unclear)`，`tool_choice=force`。规则：

- `code` 归一：`000001` / `平安银行` / `sz.000001` → 6 位代码由 `search_stock` 补市场前缀；名称经 `stock_store` 按名称/拼音模糊匹配，多个候选时反问。
- `period` 归一：默认 `1d`；"30 分钟" → `30m`、"周线" → `1w`、"月线" → `1M`。
- 本句没给 code/period 时**继承**会话上下文里的上一组（`context.py` 维护 `last_code` / `last_period`）。
- `confidence < router_confidence_min` 或 agent 不明 → 用 `reply_if_unclear` 反问一句（不转交），落库 `agent=fallback, intent=clarify`。
- 路由 LLM 失败（网络/解析）→ 关键词兜底（"帮助/怎么用"→helper，"监控/自选"→monitor，"今天/新.*买|卖"→market，含代码或"看/分析"→structure，否则 fallback）。
- 目标 agent `enabled=false` → 回复"这个能力暂时关闭了"。

### 8.3 执行（`agents/runner.py`）

- 子 agent 一次 LLM 会话：system = agent 提示词（含当日日期、用户角色、"回答用简洁中文、手机端阅读、≤ 300 字除非要求详细"）；messages = 历史窗口 + 本句；tools = 白名单。
- 工具循环最多 `max_steps=6`；每步工具结果回填；最终文本**流式**输出到企微。
- 工具调用在 `asyncio.to_thread` 中执行（现有 store 均为同步 psycopg2）；LLM 调用在同一线程中跑，流式片段经 `asyncio.Queue` 送回事件循环 → `bot.reply_stream`。
- 超时：取角色 `llm_timeout`；超时则结束流（`finish=true`），追加一句"这个问题我没想完，稍后再试"，`qa_message.status=timeout`。
- 工具异常：回填错误文本让 LLM 决定是否换路；连续两次同类异常 → 直接回复"数据暂时取不到"。
- 结构解读 agent 的上下文注入复用 `routers/qa.py::_build_structure_context`（抽到 `agents/tools/chan_structure.py`，`qa.py` 改为调用它，行为不变）。

### 8.4 会话（`agents/context.py` + `session_store`）

- 每个用户一个 `status=open` 的会话（渠道 wecom）；`max_history_turns` 轮窗口进 prompt；完整记录都在库里。
- "新话题" → 当前会话 `status=closed`，新建；清空 `last_code/last_period`。
- 空闲 24 小时无消息 → 下次来信自动新开会话（旧会话关闭）。

### 8.5 命令（不走 LLM，正则匹配，前缀匹配整句）

| 命令 | 行为 |
|---|---|
| `帮助` / `help` / `？` | 列出能力、示例问法、命令 |
| `新话题` / `重置` | 关闭当前会话，回复"好的，我们重新开始" |
| `自选 加 <代码或名称>` / `自选 删 <代码或名称>` | 调 `add_watchlist` / `remove_watchlist`（默认文件夹，`trader+`），落库 `agent=command` |

## 9. 数据模型（惰性 DDL，全部 `CREATE TABLE IF NOT EXISTS`）

### 9.1 身份与设置

```sql
CREATE TABLE IF NOT EXISTS wecom_identity (
    user_id       INTEGER PRIMARY KEY REFERENCES app_user(id),
    wecom_userid  VARCHAR NOT NULL,
    chat_id       VARCHAR NOT NULL DEFAULT '',
    display_name  VARCHAR NOT NULL DEFAULT '',
    blocked       BOOLEAN NOT NULL DEFAULT FALSE,
    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_wecom_identity_userid UNIQUE (wecom_userid)
);
CREATE TABLE IF NOT EXISTS wecom_setting (
    key    TEXT PRIMARY KEY,
    value  JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
```

### 9.2 会话与消息（渠道无关，Web 问答二期并入）

```sql
CREATE TABLE IF NOT EXISTS qa_session (
    id            SERIAL PRIMARY KEY,
    user_id       INTEGER NOT NULL REFERENCES app_user(id),
    channel       VARCHAR NOT NULL,            -- 'wecom' | 'web'
    status        VARCHAR NOT NULL DEFAULT 'open',   -- open | closed
    last_code     VARCHAR,
    last_period   VARCHAR,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_active_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_qa_session_user_open ON qa_session (user_id, channel, status);

CREATE TABLE IF NOT EXISTS qa_message (
    id            SERIAL PRIMARY KEY,
    session_id    INTEGER NOT NULL REFERENCES qa_session(id),
    user_id       INTEGER NOT NULL REFERENCES app_user(id),  -- 冗余，查询强制过滤
    role          VARCHAR NOT NULL,            -- user | assistant
    channel       VARCHAR NOT NULL,
    msg_type      VARCHAR NOT NULL DEFAULT 'text',
    content       TEXT NOT NULL,               -- 用户原文 / 最终回答
    agent         VARCHAR,                     -- structure/market/monitor/helper/fallback/command
    intent        VARCHAR,                     -- router 原始意图 / clarify / rate_limited / command
    confidence    REAL,
    entities      JSONB,                       -- {code, period}
    tool_calls    JSONB,                       -- [{name, ok, ms}]（不含参数值里的敏感内容）
    tokens_in     INTEGER,
    tokens_out    INTEGER,
    latency_ms    INTEGER,
    status        VARCHAR NOT NULL DEFAULT 'ok',   -- ok | error | timeout | blocked | rate_limited
    error         TEXT,
    wecom_msg_id  VARCHAR,                     -- 企微 MsgId，去重
    req_id        VARCHAR,                     -- 企微 req_id，串联日志
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_qa_message_wecom_msg ON qa_message (wecom_msg_id) WHERE wecom_msg_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_qa_message_user_created ON qa_message (user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_qa_message_session ON qa_message (session_id);
```

去重：插入用户消息时依赖唯一索引，冲突 → 静默忽略（企微会重发回调）。

### 9.3 Agent 配置

```sql
CREATE TABLE IF NOT EXISTS agent_config (
    key           VARCHAR PRIMARY KEY,         -- registry key
    name          VARCHAR NOT NULL,
    system_prompt TEXT NOT NULL,               -- 为空串则用 registry 默认
    enabled       BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
```

`agent_store.load_all()` 与 registry 合并：registry 为骨架，DB 覆盖提示词与开关。

### 9.4 推送

```sql
CREATE TABLE IF NOT EXISTS push_task (
    id          SERIAL PRIMARY KEY,
    key         VARCHAR NOT NULL UNIQUE,       -- 'market_open' / 'market_close'
    name        VARCHAR NOT NULL,
    time        VARCHAR NOT NULL,              -- 'HH:MM' 本地时间
    trading_day_only BOOLEAN NOT NULL DEFAULT TRUE,
    target      VARCHAR NOT NULL DEFAULT 'group_webhook',
    params      JSONB NOT NULL DEFAULT '{}',   -- 渲染器参数
    enabled     BOOLEAN NOT NULL DEFAULT TRUE,
    last_run_at TIMESTAMPTZ,
    last_status VARCHAR
);
CREATE TABLE IF NOT EXISTS push_log (
    id          SERIAL PRIMARY KEY,
    task_id     INTEGER NOT NULL REFERENCES push_task(id),
    task_date   DATE NOT NULL,
    content     TEXT,
    status      VARCHAR NOT NULL,              -- ok | skipped | error
    detail      TEXT,                           -- HTTP 状态 / 跳过原因
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_push_log_task_ok ON push_log (task_id, task_date) WHERE status = 'ok';

-- 「较昨日新增」的信号快照（见 §10.4）：每天收盘速览跑完存当日信号键集合
CREATE TABLE IF NOT EXISTS push_signal_snapshot (
    task_date  DATE NOT NULL,
    kind       VARCHAR NOT NULL,              -- bsp | pattern
    sig_key    VARCHAR NOT NULL,              -- bsp: code|kl_type|bsp_date|type ; pattern: code|kl_type|type|pre_time
    PRIMARY KEY (task_date, kind, sig_key)
);
```

> 部分唯一索引的目的：同一任务同一天**成功只发一次**（`status='ok'`）。skipped/error 可重复记录。实现为：发送前查当日是否已有 `ok`，有则跳过。

## 10. 推送层

### 10.1 调度（`push_scheduler.py`）

- 启动时读 `push_task`，对每个启用的任务起一个循环：`sleep(_seconds_until(time))` → 判定交易日（`get_calendar()`，不可用时**失败开放**照常发并记 warning）→ 当日已成功则跳过 → 渲染 → 发送 → 落 `push_log` → 更新 `last_run_at/last_status`。
- **补发策略**：任务时点已过且当日无 `ok` 记录，启动后若距时点 ≤ 60 分钟则补发，否则记 `skipped: missed`。开盘速览例外：时点后 > 15 分钟不再补发（开盘已过，内容失真）。
- **等日终完成**（`params.wait_for_eod=true`，收盘速览默认开）：到点后若当日 K 线水位未到今日（`chan_service.kline_last_timestamp` 对自选里任一 code 抽样）或 `_bsp_eod_loop` 当日尚未成功，每 5 分钟重查，最晚等到时点 + 2 小时；超时则照常发送并带"日终计算未完成"注记。`incremental_engine` 需暴露一个内存态的"最近一次 EOD 完成时间"（`last_eod_ok_at`），由 `_bsp_eod_loop` 成功后写入。
- 后台改了任务（时间/开关）→ 重启调度循环（简单做法：`push_scheduler.reload()` 取消旧任务重建）。

### 10.2 渲染器契约

```python
def render(params: dict, today: date) -> tuple[str | None, str | None]:
    """返回 (markdown, skip_reason)；skip_reason 非空则不发并记 skipped。"""
```

| 渲染器 | 内容 | 数据来源与降级 |
|---|---|---|
| `market_open` | 指数开盘涨跌（上证/深证/创业板）；自选股涨跌 Top5；今日值得看的买卖点候选 / 形态预测 | 指数：akshare 实时指数（失败则省略该段）；自选涨跌：`watchlist_store` 代码 × DuckDB 最新日线收盘 vs 前收（盘中无实时则用昨日）；买卖点：`bsp_store.query_bsp`（近 3 日、未确认、分数 ≥ 70）；形态：`pattern_store.query_patterns`（predict=pending，取 5 条） |
| `market_close` | 指数收盘；自选涨跌；**较昨日新增的买卖点**（含证据分级与建议）；预测状态发生翻转的形态 | 买卖点/形态：按 §10.4 快照差分得到"新增/翻转"集合；若日终流水线尚未完成（当日 K 线水位 < 今日）→ 文案注明"日终计算未完成，以下为截至上次的数据" |

卡片示例（Markdown）：

```
**📊 开盘速览 · 12-04 09:26**
上证 +0.3%  深证 +0.5%  创业板 -0.1%

**自选异动**
• 平安银行 +3.2%
• 万科A -1.8%

**今日关注**
• sz.000001 日线 三买候选（证据 72 · 待确认）
• sh.600000 圆弧底 30° 预测中
```

### 10.3 发送（`pushers/webhook.py`）

`WECOM_GROUP_WEBHOOK` 环境变量（群机器人 Webhook URL）。POST `{"msgtype":"markdown","markdown":{"content": ...}}`；> 4096 字节按段落截断并追加"…（已截断）"。非 0 `errcode` → `status=error` + `detail`。未配置 URL → `skipped: webhook not configured`。所有状态写 `push_log` 并打日志；连续 3 次 error → 日志 warning（后台状态页红点）。

### 10.4 "新增 / 翻转"的口径：快照差分（我的决定）

**问题**：`bsp_index` 没有 `created_at`，且 `persist_full_set` 每次重算都 DELETE 全部行再 INSERT，加时间戳列也会被重置；`pattern_signal.updated_at` 反映的是"上次重算时间"而非"结果翻转时间"。所以**无法从引擎表直接回答"今天新出了什么"**，除非改引擎写路径（超出本设计范围，且会动买卖点引擎的幂等契约）。

**首版做法**：推送层维护 `push_signal_snapshot`。
1. 收盘速览渲染时，用 `query_bsp`（近 10 个交易日、全部类型）与 `query_patterns`（近 10 日）取当前信号集合，生成稳定键：买卖点 `code|kl_type|bsp_date|types`，形态 `code|kl_type|type|pre_time|outcome`。
2. 与**上一交易日**快照差分：新键 = **新增**；形态键仅 `outcome` 不同的 = **翻转**。
3. 写入当日快照；渲染"较昨日新增"段。无上一日快照（首次运行）→ 该段标注"首次运行，无对比基线"。
4. 文案统一说"**较昨日新增**"，不说"今日新出"——诚实表达口径。

**二期**：给 `bsp_store` 写路径加 `first_seen_at`（按唯一键合并而非 DELETE→INSERT），形态加 `outcome_changed_at`，届时差分可退役。`market` agent 的 `query_recent_bsp(days)` 按 `bsp_date`（K 线日期）筛选并在回答中说明"按信号日期"。

## 11. 内部接口与管理接口

### 11.1 `POST /api/agent/ask`（`routers/agent.py`，JWT）

请求 `{text, code?, period?, session_id?}`；SSE 事件 `delta` / `done{message_id, agent, session_id}` / `error`。与企微通道共用 `handler` 中"会话 → 路由 → 执行"的核心函数（抽成 `agents/pipeline.run(user, session, text, on_delta)`），通道层只负责收发与持久化细节。

### 11.2 `/api/wecom/*`（`routers/wecom.py`，需 `menu:system` 权限；非管理员不能看他人会话）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/status` | 连接状态、最近心跳、重连次数、最近错误、推送任务状态摘要 |
| GET / PUT | `/agents` / `/agents/{key}` | agent 列表 / 修改提示词与开关 |
| GET / POST / PUT / DELETE | `/push-tasks` | 任务 CRUD；PUT 后触发 `push_scheduler.reload()` |
| POST | `/push-tasks/{id}/run` | 手动立即执行一次（写入 `push_log`，detail 标 `manual`） |
| GET | `/sessions?user_id=&limit=` | 会话列表 |
| GET | `/sessions/{id}/messages` | 消息详情 |
| GET / POST / DELETE | `/identities` | 企微身份绑定列表（含绑定用户与角色）；POST 预绑定/改绑（§7.1）；DELETE 解绑 |
| POST | `/reconnect` | 手动重连（取消当前连接任务并重新 start） |
| GET / PUT | `/settings` | 限流/超时/默认角色等（§7.3）；PUT 后热生效（settings 读取不缓存） |
| GET | `/logs?user_id=&date=&level=&limit=` | 读取 `Log/wecom/interaction.log` 按条件过滤 |

**路由模式开关**：`wecom_setting.router_mode` = `tools`（默认，OpenAI function calling）或 `json`（供应商不支持 tools 时的降级：要求模型输出 JSON `{"agent":..., "code":..., "period":..., "confidence":..., "reply":...}`，解析失败走关键词兜底）。两种模式共用同一后续管线，`Debug/test_agent_router.py` 两种都跑。

## 12. 日志与可观测

- 普通运行日志：logger `wecom.bot` / `wecom.handler` / `wecom.push` / `agent.router`，走现有 logging（INFO 级）。
- **交互日志**（每用户）：`wecom/interaction_log.py` 提供独立 logger `wecom.interaction`，`RotatingFileHandler` 写 `Log/wecom/interaction.log`，10 MB × 5 个文件，**JSON 行**：

```json
{"ts":"2026-12-04T09:27:03+08:00","event":"message","user_id":12,"wecom_userid":"zhangsan","req_id":"...","session_id":88,"msg_type":"text","agent":"structure","intent":"structure","confidence":0.91,"entities":{"code":"sz.000001","period":"1d"},"tools":[{"name":"get_chan_structure","ok":true,"ms":812}],"tokens_in":1830,"tokens_out":412,"latency_ms":5320,"status":"ok"}
```

  事件：`connected` / `disconnected` / `message_received` / `identity_created` / `rate_limited` / `blocked` / `message_done` / `message_error` / `push_ok` / `push_error` / `push_skipped`。**不写消息正文**（正文在 PG），只写长度与元数据。
- 文件保留 30 天（滚动文件总量约 50 MB，可接受；不做按天清理，留给运维）。
- `/api/wecom/logs` 直接按行解析过滤返回。

## 13. 后台页面（`front`）

`SystemView.vue` 新增 Tab「企业微信」（`v-if="canManage"`），组件 `WecomPanel.vue`，内部分块：

1. **连接状态**：状态徽标（在线/离线/未配置）、最近心跳、重连次数、最近错误；「重新连接」按钮（调 `POST /api/wecom/reconnect`）。
2. **Agent 配置**：表格（名称 / 启用开关 / 提示词编辑抽屉）。
3. **推送任务**：表格（时点 / 启用 / 上次运行与状态），「立即执行」按钮，最近 10 条 `push_log`（含内容预览）。
4. **会话记录**：左侧用户列表（企微昵称 / 角色 / 最近活跃），右侧该用户会话的消息流（agent 标签、耗时、状态）。管理员可见所有人；非管理员只能看自己（接口层过滤）。
5. **设置**：按角色的限流/超时、默认角色、路由置信度阈值、路由模式。
6. **身份绑定**：企微身份列表（userid / 显示名 / 绑定的 Web 用户 / 角色 / 最近活跃 / 封禁开关）；「绑定到已有用户」下拉选择 `app_user`；「封禁」切换 `identity.blocked`。

API client `front/src/api/wecom.ts`；沿用 `src/styles/design.css` 令牌与 Element Plus 组件。

## 14. 配置项

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `WECOM_ENABLED` | `1` | 总开关 |
| `WECOM_BOT_ID` | 空 | 智能机器人 BotID |
| `WECOM_BOT_SECRET` | 空 | 长连接 Secret（**只放环境变量，不进库**） |
| `WECOM_GROUP_WEBHOOK` | 空 | 群机器人 Webhook URL |
| `WECOM_LLM_CONCURRENCY` | `4` | LLM 并发上限 |
| `WECOM_LOG_DIR` | `Log/wecom` | 交互日志目录 |

非密钥设置全部在 `wecom_setting`。`Script/start_backend.bat` / `.sh` 的注释块补充这些变量说明。

## 15. 依赖

- 新增：`wecom-aibot-python-sdk`（加入 `Script/requirements.txt`）。
- 已有：`requests`、`psycopg2-binary`、`bcrypt`、`akshare`、`exchange_calendars`。
- 不引入 LangChain / LangGraph / LangBot。

## 16. 测试策略（冒烟脚本，无 pytest）

| 脚本 | 验证 |
|---|---|
| `Debug/test_agent_router.py` | 固定若干问句 → 路由结果（agent / code / period / confidence），LLM 用 stub；关键词兜底分支 |
| `Debug/test_agent_pipeline.py` | 假用户 + 假会话 → `pipeline.run`，stub LLM 产出工具调用 → 验证工具白名单、最大步数、超时路径、落库字段 |
| `Debug/test_push_renderer.py` | 两个渲染器 `render()` 输出 Markdown（含无数据降级文案），不发送 |
| `Debug/test_wecom_handler.py` | 构造伪 frame（重复 MsgId / 非文本 / 超限 / 新用户）→ 验证去重、欢迎语、限流、自动建档 |
| 手工 | 真实 BotID 连接：发"帮助"、"看看平安银行"、"新话题"；断网重连；后台页面 |

## 17. 分期

**首版（本设计）**：§5–§16 全部。
**二期**：群聊 @ 问答（个人类 agent 禁用）；预警/策略信号推送；Web `/api/qa` 并入 `qa_session`；自选/监控按用户隔离；必要时 userid 转换（自建应用对接）；更多渠道经 `/api/agent/ask`。

## 18. 留给实现者的决定

- SDK frame 的具体字段名（`from.userid`、`req_id`、`msg_id`、名字字段）以 `wecom-aibot-python-sdk` 1.0.2 实际结构为准，封装在 `bot.py` 一处适配。
- 流式刷新的具体节流参数（§6 给了起点），按真机观感微调。
- 各 agent 的默认提示词文案（§8.1 只定了职责与约束），以 `llm_prompts.DEFAULT_SYSTEM_PROMPT` 为蓝本裁剪，保持"不写推荐买入/满仓"的措辞纪律。
- 开盘速览的指数数据源（akshare 哪个接口）、自选盘中涨跌的取数方式；以"取不到就省略该段"为原则。
- 后台页面的具体布局与组件拆分。
- 日志 JSON 行的字段命名细节。

## 19. 风险与待核实

| 风险 | 应对 |
|---|---|
| 长连接单实例：开发热重载 / 误起两个进程会互相踢 | `disconnected_event` 记 warning 并在后台状态页显示；上线不开 reload；文档注明 |
| 回调 userid 是否明文 | 上线前实测一次；非明文时自动建档仍可用，username 变加密串（§7.2） |
| LLM 响应慢，用户等待体验差 | 先发"正在想…"再流式；超时有明确提示；角色级超时 |
| 群机器人 Markdown 4096 字节 | 截断逻辑 + 渲染器控制条数 |
| 交易日历不可用 | 失败开放照常推送并记 warning（与灌数脚本一致） |
| 日终流水线未完成时收盘速览数据不完整 | 文案注明；`params.after_eod` 可选把时点设到 17:00 之后 |
| 朋友刷问消耗 token | 角色限流 + 每日上限 + 后台可封禁（`identity.blocked`） |

## 20. 评审问题与答复（2026-12-04 系统所有者已确认）

| # | 问题 | 答复 | 对实现的影响 |
|---|---|---|---|
| 1 | LLM 是否支持 function calling？ | **不固定**，但都是主流：DeepSeek / GPT / Gemini 等，均支持 OpenAI function calling | `router_mode` 默认 `tools`，JSON 降级模式保留在代码里（供应商切换不需要改代码，后台 `router_mode` 可切） |
| 2 | 当日 K 线灌数是否自动？ | **后续自动，目前测试阶段人工** | `wait_for_eod` 等待机制保留（§10.1）；测试期收盘速览可能等到截止时间才发或带"日终未完成"注记，属预期；建议自动化后把盘后灌数挂 Windows 任务计划 |
| 3 | 已有 Web 账号者绑定企微身份用什么方式？ | **管理员后台绑定**（§7.1 既有设计） | 不做自助认领；上线顺序：先预绑定企业主 userid，再启用机器人 |
