# Tasks

## 1. 价格穿越预警（alerts 后端）

- [x] 1.1 在 `WebAPI/alerts/indicators.py` 增加 `price_cross_below` / `price_cross_above` 规则类型与纯计算判定；在 `alert_store.build_condition` 增加「价格下破/上破 X」文案；在 `routers/alerts.py` 增加必填参数与「阈值必须为正数」校验。验证：新增单测覆盖两种规则、阈值 0/负数返回 422、条件文案，现有 alerts 测试不回归。
- [x] 1.2 在 `alert_store._ensure_tables()` 增加 `alert_rule_state(rule_id, code, last_price, last_side, observed_at, PK(rule_id, code))` 及状态读写/事务更新函数（首观察建基线、条件更新防并发重复）。验证：带 `TEST_PG_DSN` 的测试重复建表不报错、首观察与更新行为正确；无 PG 时降级为跳过不抛异常。
- [x] 1.3 在 `alert_engine._evaluate_quote_rules` 接入穿越分支：无行情跳过且不改状态、首次观察不触发、下破/上破才触发、同侧不重复、状态先落后 `_emit`；`test_rule` 对有基线的穿越规则做只读试算。验证：单测覆盖设计 D1 的五种场景（含重启恢复）。
- [x] 1.4 将 `ALERT_QUOTE_SECONDS` 默认值改为 60，并仅对需要历史日线的规则加载 `_history_bars`；确认非交易时段不评估、`ALERT_QUOTE_ENABLED=0` 可关闭。验证：单测检查默认值/间隔与跳过逻辑，`pytest tests/WebAPI/alerts -q` 通过。
- [x] 1.5 把 `alert_rule_state` 的 DDL 记录追加到 `WebAPI/update-mac.sql` / `update-win.sql`（注释时间、幂等）。验证：重复执行追加 SQL 不报错，与惰性 DDL 列定义一致。

## 2. 预警规则前端

- [x] 2.1 更新 `Front/src/api/types.ts` 的 `AlertRuleType`、`Front/src/views/alerts/RuleDialog.vue` 的类型分组/`QUOTE_RULE_TYPES`/阈值字段/默认值与校验、`Front/src/views/alerts/AlertsView.vue` 的规则类型标签，加入「价格下破」「价格上破」。验证：`cd Front && npm run build` 成功，规则对话框能选择两类新规则并提交正确 `rule_type`/`threshold`。

## 3. 企微操作工具与路由

- [x] 3.1 从 `chan_watch.service` 抽出严格标的解析（指数别名、完整代码、精确名称；多个候选返回候选列表，不再取第一条模糊结果），供预警与监测工具复用。验证：单测覆盖「创业板指→sz.399006」、6 位代码、多候选歧义、未命中。
- [x] 3.2 新增 `WebAPI/agents/tools/alert_tools.py`：`create_price_alert`（阈值正数、owner 强制服务端注入、默认冷却/日上限 0、返回当前价与是否已在阈值一侧）、`list_my_alerts`、`delete_alert`、`set_alert_enabled`；在 `registry.py` 增加工具 schema 并登记到 `runner.TOOL_FUNCS` 与 `SKILL_ACCESSIBLE_TOOLS`。验证：工具单测覆盖创建、仅列自己的、删除/停用他人规则按未找到、无效阈值拒绝、PG 不可用不谎报成功。
- [x] 3.3 扩展 `runner._call_tool` 的服务端注入字段（`channel`、`wecom_userid`、`session_id`、`is_super_admin`、`current_text`），`runner.run_agent` 与 `pipeline.run` 透传；同名 LLM 参数一律丢弃；按 `is_super_admin` 过滤 `SUPER_ADMIN_TOOLS`（schema 不暴露 + 调用再拒绝）。验证：单测断言伪造参数被丢弃、非超级管理员看不到也调不到超级管理员工具、现有工具参数注入不回归。
- [x] 3.4 新增 `ops` agent 与提示词，并在路由提示词、关键词兜底、`_HELPER_PROMPT`/`_MONITOR_PROMPT` 中补上「价格预警/条件单、自选、监测、改代码、推送」等指引。验证：路由单测覆盖新意图且原有路由测试通过。
- [x] 3.5 用模拟企微会话串联操作工具：查最近买点、加自选、加盘中监测、创建价格提醒；并覆盖 viewer 加自选被拒、歧义标的不创建。验证：集成测试（mock LLM/工具返回值）或手工脚本检查回复与数据库写入结果一致。

## 4. 代码改动提案、确认与权限

- [x] 4.1 新增 `WebAPI/dev_agent/policy.py`，写死 `SUPER_ADMIN_WECOM_IDS = frozenset({"csh"})`，实现 `is_super_admin(user, channel)`（企微渠道 + csh + 启用 + 未封禁 + 管理员）。验证：单测覆盖 csh 管理员通过、其他管理员、非管理员、停用/封禁、Web 渠道 `channel=web` 全部拒绝。
- [x] 4.2 新增 `WebAPI/dev_agent/job_store.py` 与 `dev_job`、`dev_outbox` 惰性 DDL，实现提案创建、按用户/渠道列有效提案、`proposed→confirmed/cancelled/expired` 条件更新、心跳、任务查询与待发 outbox 读写；把 DDL 记录追加到 `update-mac.sql`/`update-win.sql`。验证：带 PG 测试原子迁移只成功一次、重复迁移不改变状态；无 PG 时读返回空、写返回明确失败。
- [x] 4.3 新增 `propose_code_change`（`summary`/`plan`/`validation`）与 `request_git_push` 工具 schema 及 handler，仅 csh 可用；用服务端注入的 `current_text` 保存原始请求，返回「确认修改 <id> / 取消 <id>」提示。验证：工具单测覆盖成功登记、旧提案过期、非授权拒绝、伪造 owner/身份无效。
- [x] 4.4 在 `agents/pipeline.py` 路由前增加确定性确认拦截：解析 `确认修改 [id]` / `取消 [id]`（仅一条待确认时可省略 id），校验同用户同渠道与 TTL、按归属拒绝他人、原子迁移后才拉起 worker、立即回执并落 assistant 消息；重复确认只返回当前状态。验证：单测覆盖确认、取消、模糊词不执行、过期、他人代确认、重复确认幂等、拉起 worker 只发生一次。
- [x] 4.5 当一次回答产生新提案但模型未写入确认提示时，由 pipeline 追加固定确认提示行；提案/确认/取消写入审计与 `interaction_log`；worker 执行前重新校验授权。验证：单测检查追加文案与审计行，权限被收回后 worker 拒绝执行。

## 5. 独立 worker、隔离工作树与编码工具

- [x] 5.1 新增 `WebAPI/dev_agent/worker.py`：detached 启动入口、PostgreSQL advisory lock 单实例、取队列循环（`confirmed/queued` 顺序处理）、心跳更新、无任务退出；API 启动时清理心跳超时的 `running` 任务。验证：mock DB/子进程的单测覆盖锁争用、队列顺序、重复任务不双跑、心跳超时转 failed。
- [x] 5.2 新增 worktree/git 控制模块：记录 `base_branch/base_sha`、`git worktree add -b dev/wecom-<id> .worktrees/dev-<id> <base_sha>`、提交、合并门（分支一致、HEAD 未移动、已跟踪文件干净）、`--ff-only` 合并、失败回滚 `reset --hard base_sha`、清理 worktree/保留失败分支。验证：用临时 git 仓库单测覆盖脏主树拒绝合并、主分支移动拒绝、成功 fast-forward、回滚与分支保留。
- [x] 5.3 实现编码工具 `list_files` / `search_code` / `read_file` / `write_file` / `replace_text` / `run_checks` / `finish`：路径 jail 在 worktree 内，拒绝 `.git/`、`.env*`、`env.local.sh`、`wecom_env.local.*`、密钥文件、`Log/`；`run_checks` 只允许固定测试命令列表；输出按秘密环境变量值脱敏。验证：单测覆盖越界路径、敏感文件、任意 shell 字符串、秘密值脱敏、文件大小限制。
- [x] 5.4 实现编码 agent 循环：复用 `llm_client.chat_stream`（`scene="dev_agent"`，支持 `DEV_AGENT_LLM_*` 覆盖），步数/时长/工具输出上限，完成后由 worker 强制运行 `bash Script/ci_gate.sh` 并在通过后提交；失败/超时/无改动不合并。验证：mock LLM 的单测覆盖成功提交、测试失败、步数超限、超时、无改动；`ci_gate` 只在 worktree 内运行。
- [x] 5.5 实现 `git_push` 任务：解析 remote/branch、检查工作区干净、`git fetch` 后检查不落后、非强制 push（默认 `origin` 当前分支）、拒绝 force、回推远端/分支/提交。验证：临时 bare remote 或 mock git 单测覆盖成功推送、干净检查失败、落后拒绝、force 拒绝。
- [x] 5.6 更新 `Script/start_backend.sh` 只新增 `export PORT HOST`（保持默认 8001 与前台行为）；worker 以 `start_new_session=True`、日志落 `Log/dev_worker_<id>.log` 启动并记录审计。验证：`bash -n Script/start_backend.sh` 通过，启动脚本行为不变，worker 子进程在 API 退出后仍存活（模拟）。

## 6. 自重启、健康检查与结果回推

- [x] 6.1 新增 `WebAPI/dev_agent/restart_helper.py`：按端口查监听 PID（`lsof`，回退传入 PID；多 PID 拒绝强杀）、SIGTERM 等待退出、等端口释放、以同环境执行 `Script/start_backend.sh`、轮询 `/api/health`（默认 60 秒）。验证：单测用假进程/假 HTTP 服务覆盖成功、超时、多 PID 拒绝；helper 不继承/打印密钥。
- [x] 6.2 worker 串起重启：合并后调用 helper；健康失败时回滚 `base_sha` 再重启旧版本，任务标记 failed 并写结果；成功标记 done；重启后 worker 继续更新状态与 outbox。验证：mock helper 单测覆盖成功、首次失败回滚成功、回滚也失败三种路径。
- [x] 6.3 `notify` 增加 `dev.job` 事件路由（`wecom_bot + in_app`，按 owner 投递），`app.py` lifespan 注册 outbox 循环（每 5 秒扫描 pending，失败保留重试/attempts，成功置 sent）；服务启动时补发遗留 pending。验证：单测覆盖重启后补发、发送失败重试、成功后不重复、路由种子幂等。
- [x] 6.4 通知正文脱敏与摘要：只含任务编号、状态、分支/提交、测试摘要、重启/回滚结果；不包含文件内容或环境变量值。验证：单测检查正文不出现秘密值，且包含失败原因。
- [x] 6.5 在 `update-mac.sql` / `update-win.sql` 追加 `dev_job`、`dev_outbox`、`notify_route` 种子记录；在 `CLAUDE.md` 补环境变量（`ALERT_QUOTE_SECONDS`、`DEV_*`）与「csh 写死授权」说明。验证：SQL 重复执行幂等，文档与实现的变量名一致。

## 7. 集成验收与门禁

- [x] 7.1 全量门禁：`TEST_PG_DSN=... bash Script/ci_gate.sh` 通过（compileall/ruff/pytest）；`cd Front && npm run build` 通过。验证：命令退出码为 0，记录测试摘要。
- [ ] 7.2 在测试分支/测试环境做一次端到端验收：企微里创建「创业板指跌破 2260 提醒」→ 触发并收到企微通知；查询买点并把股票加自选/加监测；csh 提出一个小的代码改动提案 → 确认前仓库无变化 → 确认后 worker 隔离实现、测试、合并、重启并回推结果 → 重启后条件预警仍生效；非 csh 管理员无法提案/改代码；git push 只做非强制测试分支推送。验证：核对 `dev_job`、`dev_outbox`、`alert_trigger`、`notification`/投递日志与企微收到内容。
  - 本机（Windows 开发环境）没有可用的企业微信长连接与真实后端重启条件，此项留待目标 Mac + 真实企微环境执行；其余 30 项已通过自动化测试与全量门禁。
- [x] 7.3 安全复核：企微提示词注入无法暴露超级管理员工具、Web 渠道无法执行代码任务、敏感文件内容/密钥不出现在模型上下文与通知中、并发重复确认不产生第二个任务。验证：针对这些场景的自动化测试或手工攻击用例记录。
- [x] 7.4 更新 `CLAUDE.md` 的企微/平台后台作业章节，记录 `ops` agent、条件预警工具、代码任务流程与风险边界。验证：文档描述的变量/文件/流程与代码一致。

## Workflow follow-up

- 全部任务完成并通过验收后，按项目 openspec 流程归档本变更并同步主规格。
- 上线后观察首批代码任务的测试、重启与通知记录，再决定是否把编码模型切换到专用模型或外部编码 CLI。
