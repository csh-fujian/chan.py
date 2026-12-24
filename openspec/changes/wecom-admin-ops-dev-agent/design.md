# Design

## Context

- **企微问答管线**：`WebAPI/wecom/handler.py` 落用户消息后调用 `WebAPI/agents/pipeline.py::run`；`router.py` 选 agent，`registry.py` 提供 OpenAI function 工具定义与 `AGENTS`，`runner.run_agent` 做工具循环。`enable_skills=True` 会把 `SKILL_ACCESSIBLE_TOOLS` 全量暴露给每个 agent；`runner._call_tool` 目前只由服务端注入 `user_role` / `user_id`。`user` 字典来自 `wecom_identity`，带 `wecom_userid`、`role`、`is_admin`、`enabled`、`blocked`；会话带 `channel`（`wecom` / `web`）。
- **预警**：`WebAPI/alerts/alert_store.py` 用惰性 DDL 维护 `alert_rule` / `alert_trigger` / `notification`；`alert_engine.run_quote_rules` 由 `app._alert_quote_loop` 在交易时段按 `ALERT_QUOTE_SECONDS`（默认 300）评估；`indicators.evaluate_quote_rule` 是纯函数，`price_below` 等是「价格在阈值一侧即成立」的持续判定。触发经 `_emit` 写 `alert_trigger` 后调用 `notify(Message(event_type="alert.triggered", owner_user_id=规则所有者))`，默认路由 `in_app + wecom_bot`，其中 `wecom_bot` 按用户 id 查 `wecom_identity.chat_id`。
- **监测**：`chan_watch.service.resolve_target` 已有常见指数别名（创业板指 = sz.399006）与名称/代码解析；`bind_chan_monitor` 等工具已存在；`alerts` 的行情来自 `data.get_manager().get_quotes`，支持 A 股指数/个股。
- **部署**：`Script/start_backend.sh` 在前台 `exec uvicorn`，默认端口 8001；用户确认按「直接跑 start_backend.sh」场景设计自重启，代码落地用隔离分支/worktree。仓库当前有若干未提交的已跟踪改动，合并门必须对此有明确行为。`.gitignore` 已忽略 `.worktrees/`。

## Goals / Non-Goals

**Goals:**

- 用最小改动给 `alerts` 增加真正的「穿越阈值」条件规则，对话工具与 Web 规则表单共用同一套规则存储和通知。
- 让企微智能体稳定地调用已有操作工具，并在能力缺失时只对 csh 提供「提案 → 确认 → 异步实现」的链路。
- 代码任务不阻塞 WeCom 会话、不随服务重启丢失、不直接污染正在服务的工作区；失败可回滚、可审计。
- 权限判断完全在服务端，`csh` 写死，模型无法绕过。

**Non-Goals:**

- 不做真实券商条件单/自动下单，只做通知提醒。
- 不把编码 agent 开放给 Web 或非 csh 管理员，不提供在设置页配置授权名单。
- 不引入新的外部编码 CLI 或新的 LLM SDK；复用现有 OpenAI 兼容 `llm_client`，只增加可选的模型环境变量覆盖。
- 不做多任务并行改代码；同一时刻只运行一个代码任务。
- 不自动 push；push 只在用户明确请求并确认后执行。

## Decisions

### D1 价格条件预警：新规则类型 + 规则×代码状态表

- 新增 `price_cross_below` / `price_cross_above` 到 `indicators.RULE_TYPES` 与 `QUOTE_RULES`，阈值要求为正数；不改变现有 `price_above` / `price_below` 语义。
- 新增表 `alert_rule_state(rule_id, code, last_price, last_side, observed_at, PRIMARY KEY(rule_id, code))`，在 `alert_store._ensure_tables()` 惰性建表；`last_side` 取 `above` / `below`。
- 判定在 `alert_engine._evaluate_quote_rules` 中对穿越规则走独立分支（纯计算仍放在 `indicators` 的 `evaluate_crossing`）：
  1. 无行情（停牌/未开盘/源返回价格≤0 已被数据层丢弃）→ 跳过，不更新状态。
  2. 事务内按 `(rule_id, code)` 读状态；无行 → 以当前价建立基线，**不触发**。
  3. 有行 → 下破：上次 `above` 且本次 `price <= threshold`；上破：上次 `below` 且本次 `price >= threshold`。成立则更新状态并标记 crossing；不成立只更新 `last_price` / 观察时间。
  4. crossing 仍走 `_emit`，即受启用状态、冷却、单日上限约束；`dedup_key` 沿用 `rule_id:code:分钟`，同分钟不会重复。状态先落、通知后发：宁可漏一次也不重复轰炸；失败只记日志。
  5. 状态持久化在 PG，服务重启后继续以最后观察侧比较。
- 使用行级锁/条件更新（`SELECT ... FOR UPDATE` 或带 `WHERE last_side=...` 的 UPDATE）保证同一规则×代码不会被两个评估者同时判穿越。单进程循环下也保持该约束。
- `run_quote_rules` 将 `ALERT_QUOTE_SECONDS` 默认值从 300 调整为 60（env 仍可覆盖）；非交易时段仍不评估。穿越规则不需要历史日线，只为需要历史的规则懒加载 `_history_bars`，减少无谓 IO。
- `alert_store.build_condition` 增加中文文案：`价格下破 2260.00` / `价格上破 2260.00`；`routers/alerts.py` 的 `_REQUIRED_PARAMS` 增加两项，并对穿越规则校验阈值 `> 0`。`alert_engine.test_rule` 对穿越规则只读取既有状态做「假设本次行情会否穿越」的只读试算，没有基线时明确回复「尚无观察基线」，绝不写状态。
- 通知复用既有 `alert.triggered` 路由与 `owner_user_id`：不新增通知表；规则所有者未绑定企微时仍写站内通知，企微渠道记为 `skipped`。
- **备选方案**：给 `price_below` 加 `once` 参数（无法表达「先回到上方再跌破」，也不易处理重启）→ 否决；只在对话工具里做一次性触发（状态在进程内，重启即丢、Web 规则与对话规则分裂）→ 否决。
- 前端同步：`Front/src/api/types.ts` 的 `AlertRuleType`、`RuleDialog.vue` 的类型分组/`QUOTE_RULE_TYPES`/`hasThreshold`/默认值与校验、`AlertsView.vue` 的 `ruleTypeLabel` 增加两项。

### D2 企微操作工具、路由与服务端上下文

- 新增 `WebAPI/agents/tools/alert_tools.py`：`create_price_alert` / `list_my_alerts` / `delete_alert` / `set_alert_enabled`。`create_price_alert(code, direction, threshold, name?, cooldown_minutes?, max_triggers_per_day?)` 创建 `price_cross_below/above`，`owner_user_id` 由服务端注入的 `user_id` 强制指定，默认冷却 0、单日上限 0（工具参数可覆盖）；返回规则编号、条件、当前价/是否已在阈值另一侧、以及「仅提醒不下单」。`list_my_alerts` 只返回 `owner_user_id == 当前用户` 的规则（不是管理员全量视角，避免通过对话看到他人规则）。
- 标的解析：抽取 `chan_watch.service` 的指数别名/代码规则为严格解析器——代码与别名精确命中、名称精确命中；模糊命中多个候选时返回候选列表并要求用户确认，**不沿用**「取第一条」的回退。供预警工具和既有监测工具共用。
- 新增 `ops` agent（`AGENTS["ops"]`，提示词写清「设价格提醒/条件单、管理提醒、自选、盘中监测、改代码/推送请求」），路由提示词与关键词兜底补上对应词；`AGENTS` 的 enum 由现有 `list(AGENTS.keys())` 自动生成。工具可用性不依赖路由选对：`SKILL_ACCESSIBLE_TOOLS` 增加预警工具与两个超级管理员工具，模型在任何 agent 下都能看到并调用（超级管理员工具会被过滤）。
- 服务端注入：`pipeline.run` 计算 `is_super_admin = dev_agent.policy.is_super_admin(user, channel)`，把 `channel`、`wecom_userid`、`session_id`、`is_super_admin`、`current_text` 传给 `run_agent`；`_call_tool` 的 `_server_only` 集合扩展这些键，同名 LLM 参数一律丢弃；仅当工具函数签名声明对应参数时才注入。
- 工具双层门：`_allowed_tool_names` 在 `is_super_admin=False` 时排除 `SUPER_ADMIN_TOOLS`（工具 schema 根本不进上下文），`_call_tool` 再拒绝一次；工具 handler 内再检查注入的 `is_super_admin`。编码文件/命令工具只在独立 worker 进程中注册，不进入问答工具表。
- 现有 `add_watchlist` 仍要求 trader；`bind_chan_monitor` 仍按个人绑定；对话侧都不新增绕过路径。
- **备选方案**：新增独立的 MCP/agent 框架 → 对当前规模过重，且现有 `ToolRegistry` 已支持 MCP 扩展，本变更直接复用；把超级管理员工具放进 `AGENTS["ops"].tools` 而不做服务端过滤 → 仍会被 skills 全量暴露，否决。

### D3 提案、确认与幂等

- 新表 `dev_job`（惰性 DDL 在 `WebAPI/dev_agent/job_store.py`）：`id, kind('code_change'|'git_push'), status('proposed'|'cancelled'|'expired'|'confirmed'|'queued'|'running'|'done'|'failed'), stage, user_id, wecom_userid, session_id, channel, title, request_text, plan, validation, base_branch, base_sha, branch, worktree, commit_sha, result_summary, error, heartbeat_at, created_at, confirmed_at, started_at, finished_at, updated_at`；`dev_outbox` 见 D6。更新 `WebAPI/update-mac.sql` / `update-win.sql` 记录 DDL（幂等）。
- `propose_code_change` 工具（仅 csh、仅企微）：schema 为 `summary`、`plan`、`validation`；handler 以服务端注入的 `current_text` 作为原始请求（同时保存 LLM 给的摘要/计划），校验 `is_super_admin`，把同一用户/渠道的旧 `proposed` 置为 `expired`，插入新的 `proposed` 行，返回「已登记提案 #id；请回复『确认修改 id』或『取消 id』」。`request_git_push(remote?, branch?)` 同理插入 `kind=git_push` 的提案。
- **确认解析在 pipeline 进入路由之前**，使用确定性规则：
  - 正则 `^\s*(确认修改|取消)\s*#?(\d+)\s*$`；若只有一条有效待确认提案，也接受不带编号的 `确认修改` / `取消`。
  - 必须同一 `user_id`、同一 `channel=wecom`、同一会话有效；按 id 查到但归属不符 → 回复无权限/不存在，不改状态。
  - 有效期 `DEV_PROPOSAL_TTL_MINUTES`（默认 30）；过期回复「已过期，请重新提出」并置 `expired`。
  - 命中后 `UPDATE dev_job SET status='confirmed' ... WHERE id=%s AND status='proposed' RETURNING` 原子迁移；迁移成功才拉起 worker，失败按当前状态回复（已确认/已完成/已取消），**不重复入队**。企微消息本身的 `wecom_msg_id` 去重仍在 handler 层生效。
- 普通回复（「好的」「可以」）不触发执行。为避免模型漏写确认格式，pipeline 在一次问答产生了新提案且最终回答未包含该 id 的确认提示时，追加一行固定的「回复『确认修改 <id>』或『取消 <id>』」。
- 确认后 pipeline 立即回执「已受理，任务编号 id，完成后会通过企微通知你」，落 assistant 消息，不等 worker 完成。
- **备选方案**：让 LLM 自行判断用户是否确认 → 容易被「好的」或提示词注入触发，否决。

### D4 独立 worker 与隔离工作树

- 确认后从 API 进程用 `subprocess.Popen([sys.executable, "-m", "WebAPI.dev_agent.worker"], cwd=项目根, start_new_session=True, stdout/err=Log/dev_worker_<id>.log)` 拉起 detached worker；worker 不依赖 FastAPI 生命周期。拉起时在子进程环境中写入 `CHAN_BACKEND_PID=os.getpid()` 与实际 `PORT`（`start_backend.sh` 会 `export PORT`），供后续重启 helper 使用。
- worker 用 PostgreSQL advisory lock 保证全局单实例；拿不到锁就退出（正在运行的 worker 在每轮任务结束时会重新查队列）；每轮取最早的 `confirmed/queued` 任务，队列为空则释放锁退出。确认时总是尝试拉起一个 worker，竞态下由锁兜底。
- worker 全程更新 `heartbeat_at`；API 启动时把心跳超时的 `running` 任务标为 `failed`（类似 `task_manager` 的遗留 running 清理），避免永久占用。任务状态迁移均为带原状态条件的 UPDATE。
- 任务流程：
  1. 重新校验授权（读 `wecom_identity` 取当前角色/启用/封禁 + 硬编码白名单）。
  2. 在项目根执行 `git worktree add -b dev/wecom-<id> .worktrees/dev-<id> <base_sha>`（`.worktrees/` 已在 `.gitignore`）；`base_branch` / `base_sha` 在确认时记录。
  3. 在 worktree 内跑编码 agent 循环（见下），完成后由 worker（不是 agent）执行 `bash Script/ci_gate.sh`；失败/超时/无改动 → 不提交合并，任务 failed，分支保留。
  4. 通过后在 worktree `git add -A && git commit`；合并门：主工作区当前分支 == `base_branch`、`git rev-parse HEAD` == `base_sha`、已跟踪文件无未提交改动（`git status --porcelain --untracked-files=no` 为空）；任一不满足则停止，报告文件/分支/提交，不动主工作区。
  5. `git merge --ff-only dev/wecom-<id>` 到主工作区分支，然后进入 D5 重启。
- 编码 agent 循环复用 `llm_client.chat_stream`（`scene="dev_agent"`），默认模型走 `resolve_llm_config()`；支持 `DEV_AGENT_LLM_BASE_URL/API_KEY/MODEL` 覆盖，便于换更强的编码模型。`DEV_AGENT_MAX_STEPS`（默认 40）、`DEV_AGENT_TIMEOUT_SECONDS`（默认 1800）、工具结果截断。预算仍受现有 `llm_usage_store` / `LLM_MONTHLY_BUDGET` 约束。
- 编码工具（只在 worker 注册）：`list_files`、`search_code`、`read_file`、`write_file`、`replace_text`、`run_checks`（映射到工作树内的 `.venv/bin/python -m compileall` / `ruff` / `pytest` 或 `bash Script/ci_gate.sh`，不接受任意 shell 字符串）、`finish`。路径解析后必须仍在 worktree 内；拒绝 `.git/`、`.env*`、`Script/env.local.sh`、`Script/wecom_env.local.sh`、`Script/wecom_env.local.bat`、`*.pem`、`*.key`、`*.p12`、`Log/` 等；写文件限制大小与文本编码；工具输出对已知秘密环境变量的值做脱敏。git commit/merge/restart 由 worker 代码执行，模型不能直接指定 git 命令。
- **备选方案**：在 API 进程内起线程跑编码 agent → 重启时必死，且阻塞/竞态不可控，否决；调用外部 Claude Code/Codex CLI → 需要额外安装与凭证、用户环境未知，本变更先用内置循环，接口保留可替换的 runner 边界。

### D5 自重启、健康检查与回滚

- `Script/start_backend.sh` 仅新增 `export PORT HOST`（保持默认 8001 与原行为），让 worker/helper 能读到实际端口；不改成后台运行。
- worker 合并成功后启动 `WebAPI/dev_agent/restart_helper.py`（同样 detached，继承 worker 环境）：
  1. 等约 2 秒让当前回执发完；按端口找当前监听进程（macOS `lsof -ti tcp:<port>`，回退传入的 `CHAN_BACKEND_PID`），SIGTERM 并等退出（超时 SIGKILL）。
  2. 等端口释放，执行 `bash Script/start_backend.sh`（`cwd=项目根`，输出追加 `Log/backend_<时间>.log`，`start_new_session=True`），继承环境变量（`PG_DSN`、WeCom/LLM 配置等）。
  3. 轮询 `http://127.0.0.1:<port>/api/health`，默认 60 秒；成功返回 0，失败返回非 0。
- worker 收到失败后：在确认合并门仍满足的前提下 `git reset --hard <base_sha>` 回滚部署分支，再调用一次 helper 启动旧版本；把「已回滚/回滚也失败」写入任务结果与 outbox。回滚只作用于部署分支，任务分支 `dev/wecom-<id>` 保留供人工检查。用 `--reload` 启动时可能有多个监听进程，helper 检测到多个 PID 时拒绝强杀并返回明确错误，避免误杀。
- 重启期间 worker 与 job 状态仍在 PG；新 API 启动后 outbox 循环补发结果。若回滚后的服务也起不来，worker 只落库与日志，并尝试通过已配置的 `WECOM_GROUP_WEBHOOK` 发一条尽力而为的告警。
- **备选方案**：launchd/pm2 托管 → 用户确认当前直接跑脚本，按自重启设计；代码中保留 `restart_adapter` 边界，后续可换守护进程实现。

### D6 结果回推（outbox）

- `dev_outbox(id, job_id, user_id, event, title, body, status pending/sent/failed, attempts, error, created_at, sent_at)`；worker 在每个关键状态（受理后的实现/合并/重启/结果）写行，worker 或 helper 不直接发企微消息。
- `notify/route_store.DEFAULT_ROUTES` 增加 `dev.job` 事件路由，默认 `["wecom_bot", "in_app"]`、min_role `viewer`；`owner_user_id` 由 outbox 行给出，因此只投给发起人。DDL 种子与 `update-*.sql` 同步。
- `WebAPI/app.py` 在 lifespan 注册 `_dev_outbox_loop`（由 watchdog 托管，失败自动重启），每 5 秒取 `pending` 行调用 `notifier.notify`；按 `notify_delivery`/渠道结果把行置 `sent` 或 `failed`（保留原因、增加 attempts，失败可继续重试，达到上限仍有审计记录）；服务重启后 pending 行自然被新进程补发。
- 通知正文含任务编号、状态、分支/提交（若有）、测试摘要、重启/回滚结果与失败原因；不包含敏感文件内容或环境变量。

### D7 权限与审计

- 新增 `WebAPI/dev_agent/policy.py`：`SUPER_ADMIN_WECOM_IDS = frozenset({"csh"})` 写死；`is_super_admin(user, channel)` 要求 `channel == "wecom"`、`user["wecom_userid"] in ...`、`enabled is True`、未 blocked、`role == "admin"` 或 `is_admin`。不读数据库设置、不暴露设置接口。
- 校验点：pipeline 计算上下文；tool 白名单过滤；tool handler；worker 开始前与每次 git push/restart 前按 `wecom_userid` 重新从 `wecom_identity` 读取并校验，防止入队后权限被收回。
- 审计：`dev_job` 行保留发起人、wecom_userid、原始请求、计划、基础提交、分支、提交、结果与各阶段时间；`wecom/interaction_log` 记录提案/确认/入队；worker 日志落到 `Log/dev_worker_<id>.log`。不记录 LLM 密钥或文件敏感内容。

### D8 风险与安全边界

- 路径与秘密：所有文件工具做 `Path.resolve()` 后必须位于 worktree 内；拒绝敏感路径；`run_checks` 不接受任意命令；工具输出按环境变量里的秘密值做替换脱敏。模型可以读业务源码，这是改代码所必需的。
- 破坏性操作：禁止 force push、删除 worktree 外路径、读写 `.git` 对象、`DROP/TRUNCATE` 数据库命令（worker 本身不执行 SQL 写入）；仓库写操作只有 worktree 内文件写入与最终 merge，git 命令由 worker 生成固定参数。
- LLM 可靠性：提交前由 worker 独立运行 `Script/ci_gate.sh`，不以模型声称的测试结果为准；失败保留分支。
- 预算：编码模型消耗计入 `llm_usage_store`（scene `dev_agent`），仍受月度预算闸门限制；超预算任务直接失败并通知。

## Risks / Trade-offs

- **重启短暂中断 / 启动失败** → 先合并后重启，健康检查失败自动回滚并再启动一次；worker 在独立进程，outbox 持久化；仍存在短暂不可用窗口。
- **主工作区不干净导致任务无法合并** → 明确报告脏文件与保留分支；不做自动 stash/reset，避免吞掉用户改动。当前仓库已有未提交文件，首个代码任务会因此停在合并门。
- **LLM 改错或测试不充分** → 强制 `Script/ci_gate.sh`、保留分支与审计；不自动 push，人工可 review 后再推。
- **自重启只适配直接运行 start_backend.sh** → 用户已确认该运行方式；helper 用端口找进程并拒绝多监听进程，`--reload` 场景显式报错而非误杀。
- **穿越状态与通知的原子性** → 状态先落库、通知后发，极端情况下漏一次但不会重复轰炸；冷却/单日上限可能吞掉合法穿越（按要求仍生效，对话工具默认 0/0）。
- **行情延迟** → 默认 60 秒评估一次、行情缓存 30 秒；这不是实盘条件单，通知有不超过约一个周期的延迟。
- **工具权限写死 csh** → 用户明确要求；改人需改代码并重启，这是有意为之的约束。

## Migration Plan

1. 后端落 DDL：`alert_rule_state`、`dev_job`、`dev_outbox`（惰性 DDL + `update-mac.sql`/`update-win.sql` 记录）；补 `dev.job` 通知路由种子。
2. 发布后重启一次后端（普通方式）；新的工具与路由在企微对话里可用，旧预警规则行为不变。
3. 配置环境变量（可选）：`ALERT_QUOTE_SECONDS=60`、`DEV_PROPOSAL_TTL_MINUTES=30`、`DEV_AGENT_*`、`DEV_RESTART_HEALTH_TIMEOUT_SECONDS=60`。
4. 前端重新构建（预警规则表单新增两项）。
5. 回滚：关闭/下线新工具与 `ops` 路由，移除 outbox 循环；代码 revert 即可；新增表可保留不影响旧逻辑；`price_cross_*` 规则若已创建，回滚后不再被旧代码评估（先停用/删除这些规则）。
6. 验证：单元测试覆盖穿越状态机（首见不触发/穿越触发/同侧不触发/重启恢复/无行情跳过）、规则校验与文案、预警工具所有者隔离与权限、确认解析与幂等、超级管理员判定（Web/非 csh/非管理员）、worker 的 worktree 门与合并门（mock git/agent）、outbox 补发、重启 helper（假 uvicorn + 健康检查超时→回滚）。真实改代码与重启链路在测试环境用一次小改动（如新增工具说明）做验收，并保留结果审计。
