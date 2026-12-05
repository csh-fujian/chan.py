# 信号触达与闭环（Phase 0 + Phase 1）实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在 chan.py 主干上落地统一信号台账、预警引擎、通知层与信号 T+N 评估，并固化基线（提交在途改动、合并企微分支、建立测试与门禁）。

**Architecture:** 新增五个包 `WebAPI/signals`、`WebAPI/alerts`、`WebAPI/notify`、`WebAPI/tasks`，全部沿用现有 `*_store.py` 惰性 DDL + psycopg2 直连风格。信号不改各引擎的写入路径，由 WebAPI 进程内的 60 秒同步循环把买卖点/形态/策略/监控产出只读适配进 `signal_event` 台账。企微分支的推送器保留为定时摘要，事件类通知走新的 `Notifier`。

**Tech Stack:** Python ≥ 3.11、FastAPI、psycopg2、DuckDB（只读 `kline` 表）、pandas、akshare、pytest、ruff；前端 Vue 3 + TypeScript。

**Spec:** `docs/superpowers/specs/2026-12-05-stock-analysis-platform-design.md`（§5–§9、D2–D5、D13–D15、§13）

## Global Constraints

- 遵守 `CLAUDE.md` 全部约定：新表一律惰性 DDL（`CREATE TABLE IF NOT EXISTS` + 幂等 `ADD COLUMN IF NOT EXISTS`），并同时把等价 SQL 追加到 `WebAPI/update-win.sql` 与 `WebAPI/update-mac.sql`；**不改** `init.sql`。
- PG 不可用（`_get_pg_conn()` 返回 `None`）时：查询类接口返回空/提示、不抛 500；写入类接口返回 503。不得影响现有看盘功能。
- 结构数据（分型/笔/线段/中枢/买卖点）只能由 CChan 产出；新模块只读 `bsp_index`、`pattern_signal`、`strategy_signal`、`monitor`、`chan_structure`，**不改这些表的写入逻辑与结构**。
- 密钥只走环境变量，不入库、不回显：`FEISHU_WEBHOOK_URL`、`DINGTALK_WEBHOOK_URL`、`DINGTALK_SECRET`、`SMTP_HOST`、`SMTP_PORT`、`SMTP_USER`、`SMTP_PASSWORD`、`SMTP_TO`。企微相关沿用 `WECOM_BOT_SECRET`。
- 新增环境变量及默认值：`KL_INGEST_AT=15:35`、`KL_INGEST_CONFIG=`（默认自动灌数；配置则覆盖）、`KL_INGEST_TIMEOUT_SECONDS=1800`、`EOD_POST_AT=17:00`、`SIGNAL_SYNC_ENABLED=1`、`SIGNAL_SYNC_SECONDS=60`。
- 时间戳字段对外统一为毫秒整数（与现有 `_ms_epoch` 口径一致）；股票代码保持 `sz.000001` / `sh.600000` 格式。
- 界面与提交信息用简体中文；提交信息格式沿用仓库现状（如 `信号中心：统一信号台账与适配器`）。
- git 2.9：不要用 `git branch --show-current`、`git switch`；用 `git rev-parse --abbrev-ref HEAD`、`git checkout`。访问远端只用 SSH。
- Phase 0 在 `main` 上完成；Phase 1 的全部任务在分支 `feat/signal-platform` 的独立 worktree 中进行（执行时用 `superpowers:using-git-worktrees` 创建）。

## Review Focus

1. 首次启动时 `bsp_index` 有几千条历史买卖点：必须全部标记为回填，**不得**产生任何站内通知或外部推送（Task 6 测试 `test_first_sync_backfills_without_events`）。
2. 服务重启后台账仍在：重启后的第一次同步不得把已有信号再次判为新信号（Task 6 测试 `test_sync_after_restart_emits_nothing_new`）。
3. 预警规则在价格来回穿越阈值时：必须受冷却期与单日上限约束，不能每次轮询都触发（Task 8 测试 `test_cooldown_and_daily_cap_suppress_repeats`）。
4. 某只股票停牌多日或 DuckDB 无该股数据：结果评估必须跳过并保持 `open`，不得抛异常中断整批（Task 7 测试 `test_evaluate_due_skips_stock_without_bars`）。
5. 通知渠道未配置密钥或返回错误：`notify()` 不得抛出，投递记录为失败且其余渠道照常发送（Task 5 测试 `test_notify_channel_failure_is_isolated`）。

---

## Phase 0：基线固化

### Task 1: 提交主干在途改动

**Files:**
- Modify（仅提交，不改内容）：`git status` 列出的 20 多个文件

- [ ] **Step 1: 查看完整改动清单并分组**

运行：`git status --short`

按主题分三组：(a) 缠论配置与形态检测后端：`ChanAnalyse/*`、`Debug/*`、`App/*`、`CLAUDE.md`；(b) 前端：`Front/*`；(c) 已删除的图片及其他无法归类的文件。无法判断归属的文件放入 (c)，不要猜。

- [ ] **Step 2: 提交前编译检查**

运行：`python -m compileall -q App ChanAnalyse Debug WebAPI`
预期：无输出（退出码 0）

- [ ] **Step 3: 按组提交**

每组一次提交，`git add` 只加该组文件。提交信息：(a) `缠论配置与形态检测：在途改动`；(b) `前端：买卖点与 K 线图在途改动`；(c) `杂项：清理图片与零散改动`。

- [ ] **Step 4: 确认工作区干净**

运行：`git status --short`
预期：无输出

### Task 2: 合并企微分支并补第三方声明

**Files:**
- Modify: `WebAPI/app.py`、`WebAPI/update-win.sql`、`WebAPI/update-mac.sql`、`CLAUDE.md`、`Front/src/router/routes.ts`、`Front/src/api/client.ts`、`Front/src/api/types.ts`（仅在冲突时）
- Create: `THIRD_PARTY_NOTICES.md`

背景：分支 `feat/wecom-integration` 基于 `f1be78b`，工作区干净，Task 1–13 已完成并评审通过。

- [ ] **Step 1: 合并**

运行：`git merge --no-ff feat/wecom-integration -m "合并企微接入分支"`
若冲突：逐文件保留双方改动（企微新增的路由/接口/类型与主干改动都要保留），解决后 `git add` 并 `git commit --no-edit`。**不要**用 `-X theirs` 或 `-X ours`。

- [ ] **Step 2: 后端可导入**

运行：`python -c "import WebAPI.app; print(len(WebAPI.app.app.routes))"`
预期：打印路由数量，无 ImportError

- [ ] **Step 3: 前端可构建**

运行：`cd Front && npm run build`
预期：构建成功，无 TypeScript 类型错误

- [ ] **Step 4: 新增 `THIRD_PARTY_NOTICES.md`**

内容：声明本项目部分通知渠道协议实现参考自 `daily_stock_analysis`（MIT License, Copyright (c) 2026 ZhuLinsen），并保留其版权与许可声明；本文件在 Task 9 移植具体渠道代码时补全。

- [ ] **Step 5: 提交**

```bash
git add THIRD_PARTY_NOTICES.md
git commit -m "工程：新增第三方许可声明"
```

### Task 3: 测试骨架、PG 测试夹具与门禁脚本

**Files:**
- Create: `pytest.ini`、`tests/__init__.py`、`tests/conftest.py`、`tests/WebAPI/test_import_smoke.py`、`Script/requirements-dev.txt`、`Script/ci_gate.sh`
- Test: `tests/WebAPI/test_import_smoke.py`

**Interfaces:**
- Produces（供后续所有任务的测试使用）：
  - 夹具 `pg_conn`：需要环境变量 `TEST_PG_DSN`，未设置时自动跳过。它连接 PG，创建随机 schema 并 `SET search_path`，yield 一个 psycopg2 连接，结束时 `DROP SCHEMA ... CASCADE`。
  - 辅助函数 `use_pg(monkeypatch, module, conn)`（定义在 `tests/conftest.py`，通过 `from tests.conftest import use_pg` 导入）：把 `module._get_pg_conn` 替换为返回 `conn` 的函数，使被测 store 的惰性 DDL 建在测试 schema 里。

- [ ] **Step 1: 写导入冒烟测试**

```python
# tests/WebAPI/test_import_smoke.py
import importlib

MODULES = [
    "WebAPI.app", "WebAPI.bsp_store", "WebAPI.pattern_store", "WebAPI.strategy_store",
    "WebAPI.monitor_store", "WebAPI.system_store", "WebAPI.wecom.push_store",
]

def test_key_modules_import():
    for name in MODULES:
        assert importlib.import_module(name) is not None
```

- [ ] **Step 2: 写夹具**

`pytest.ini`：`testpaths = tests`、`pythonpath = .`。`tests/conftest.py` 实现上述 `pg_conn` 与 `use_pg`（schema 名 `test_<uuid4 hex>`；夹具用 `pytest.skip("需要 TEST_PG_DSN")` 跳过）。

- [ ] **Step 3: 安装开发依赖并运行**

```bash
python -m pip install -r Script/requirements-dev.txt
python -m pytest -q
```
预期：`1 passed`

- [ ] **Step 4: 写门禁脚本**

`Script/ci_gate.sh` 依次执行并在任一步失败时退出：`python -m compileall -q App ChanAnalyse Data WebAPI` → `python -m ruff check WebAPI/signals WebAPI/alerts WebAPI/notify WebAPI/tasks tests`（目录不存在时跳过）→ `python -m pytest -q`。

运行：`bash Script/ci_gate.sh`
预期：通过

- [ ] **Step 5: 提交**

```bash
git add pytest.ini tests Script/requirements-dev.txt Script/ci_gate.sh
git commit -m "工程：测试骨架与本地门禁脚本"
```

---

## Phase 1：信号触达与闭环

> 从此处开始，在 worktree 分支 `feat/signal-platform` 上工作。

### Task 4: 任务管理器 `TaskManager`

**Files:**
- Create: `WebAPI/tasks/__init__.py`、`WebAPI/tasks/task_store.py`、`WebAPI/tasks/task_manager.py`
- Test: `tests/WebAPI/tasks/test_task_manager.py`、`tests/WebAPI/tasks/test_task_store.py`

**Interfaces:**
- `task_store`：
  - `ensure_tables() -> None`
  - `create_run(kind: str, params: dict | None = None) -> Optional[int]`（无 PG 返回 `None`）
  - `set_progress(run_id: int, progress: int) -> None`
  - `finish_run(run_id: int, status: str, error: str | None = None) -> None`
  - `mark_stale_running_failed() -> int`
  - `list_runs(kind: str = "", status: str = "", limit: int = 50) -> list[dict]`
  - `get_run(run_id: int) -> dict | None`
  - `cancel_run(run_id: int) -> bool`（仅 `queued` 可取消；返回是否成功）
  - 行字典：`{id, kind, status, progress, params, error, started_at, ended_at}`，时间为毫秒整数或 `None`
  - 表 `task_run`：`id SERIAL PK, kind VARCHAR, status VARCHAR, progress INT DEFAULT 0, params JSONB DEFAULT '{}', error TEXT, started_at TIMESTAMPTZ, ended_at TIMESTAMPTZ`，索引 `(kind, started_at DESC)`
- `task_manager`：
  - `PER_KIND_CONCURRENCY: dict[str, int]`，默认 1；键：`kl_ingest`、`signal_sync`、`outcome_eval`、`alert_eod`
  - `record(kind: str, fn, params: dict | None = None) -> dict`（同步）：建 run → 调 `fn(run_id)` → 成功标 `succeeded`，异常标 `failed` 并把 `repr(e)` 写入 `error`，**不吞异常**；`fn` 抛出后原样再抛出。
  - `async submit(kind: str, fn, params: dict | None = None) -> Optional[int]`：入队后立即返回 run id；在线程中按同类型并发上限执行 `record`。
  - `subscribe() -> asyncio.Queue`、`unsubscribe(q)`：状态变化时向所有队列 `put_nowait(run_dict)`。
  - `async start()`、`async stop()`：`start` 调用 `mark_stale_running_failed()`。

- [ ] **Step 1: 写失败测试**

```python
# tests/WebAPI/tasks/test_task_manager.py
import asyncio
import pytest
from WebAPI.tasks import task_manager as tm

def test_record_marks_failed_and_reraises(monkeypatch):
    runs = {}
    monkeypatch.setattr(tm.task_store, "create_run", lambda kind, params=None: 1)
    monkeypatch.setattr(tm.task_store, "finish_run",
                        lambda rid, status, error=None: runs.update(status=status, error=error))
    def boom(run_id):
        raise RuntimeError("x")
    with pytest.raises(RuntimeError):
        tm.record("signal_sync", boom)
    assert runs["status"] == "failed" and "x" in runs["error"]

def test_submit_respects_per_kind_concurrency(monkeypatch):
    # 两个同类型任务：第二个开始时第一个必须已结束
    ...
```

`test_task_store.py`：用 `pg_conn` + `use_pg`，断言 `create_run` 返回递增 id、`finish_run` 后 `get_run()["status"] == "succeeded"`、`cancel_run` 对 `running` 的任务返回 `False`。

- [ ] **Step 2: 运行确认失败**

运行：`python -m pytest -q tests/WebAPI/tasks`
预期：FAIL（`ModuleNotFoundError`）

- [ ] **Step 3: 实现 `task_store.py` 与 `task_manager.py`**

`submit` 用 `asyncio.Queue` + 每类型 `asyncio.Semaphore`，工作协程通过 `asyncio.to_thread(record, ...)` 执行。无 PG 时 `record` 仍然执行 `fn(0)`。

- [ ] **Step 4: 运行确认通过**

运行：`python -m pytest -q tests/WebAPI/tasks`
预期：PASS

- [ ] **Step 5: 提交**

```bash
git add WebAPI/tasks tests/WebAPI/tasks
git commit -m "任务管理：任务表与进程内队列"
```

### Task 5: 通知层 `Notifier`

**Files:**
- Create: `WebAPI/notify/__init__.py`、`WebAPI/notify/notifier.py`、`WebAPI/notify/route_store.py`、`WebAPI/notify/channels/__init__.py`、`base.py`、`in_app.py`、`wecom_webhook.py`、`wecom_bot.py`、`feishu_webhook.py`、`dingtalk_webhook.py`、`email.py`
- Modify: `WebAPI/system_store.py`（新增 `list_user_ids_with_min_role`）、`WebAPI/update-win.sql`、`WebAPI/update-mac.sql`
- Test: `tests/WebAPI/notify/test_notifier.py`、`tests/WebAPI/notify/test_channels.py`、`tests/WebAPI/notify/test_route_store.py`

**Interfaces:**
- `Message`（dataclass）：`event_type: str, title: str, body: str, ref_type: str | None = None, ref_id: int | str | None = None, owner_user_id: int | None = None, context: dict = field(default_factory=dict)`
- `DeliveryResult`（dataclass）：`ok: bool, error: str | None = None, latency_ms: int = 0`
- `Channel`（基类）：`name: str`；`send(target: str, title: str, body: str, fmt: str) -> DeliveryResult`
- `CHANNELS: dict[str, Channel]`，键：`in_app`、`wecom_webhook`、`wecom_bot`、`feishu_webhook`、`dingtalk_webhook`、`email`
- `EVENT_TYPES = ("signal.new_bsp", "signal.new_pattern", "signal.new_strategy", "alert.triggered", "task.failed", "review.daily", "system.data_source_down")`
- `route_store`：`ensure_tables()`、`list_routes() -> list[dict]`、`get_route(event_type) -> dict`、`upsert_route(event_type, channels: list[str], min_role: str, enabled: bool) -> dict`、`list_deliveries(channel="", status="", limit=100) -> list[dict]`
  - 路由字典：`{event_type, channels, min_role, enabled, created_at}`；`min_role` 取值 `"viewer" | "trader" | "admin"`，仅对广播事件（无 `owner_user_id`）生效
  - 默认种子（`ensure_tables` 内 `INSERT ... WHERE NOT EXISTS`）：`signal.new_*` → `["in_app"]`/viewer；`alert.triggered` → `["in_app", "wecom_bot"]`/viewer；`task.failed` → `["in_app"]`/trader；`review.daily`、`system.data_source_down` → `["in_app", "wecom_webhook"]`/viewer
- `notifier.notify(msg: Message) -> list[dict]`：同步、**永不抛出**；返回投递记录字典列表 `{id, event_type, channel, target, status, error, latency_ms, created_at}`，`status ∈ {"ok", "failed", "skipped"}`
- `system_store.list_user_ids_with_min_role(min_role: str) -> list[int]`：角色等级 `viewer < trader < admin`，管理员始终包含

- [ ] **Step 1: 写失败测试**

```python
# tests/WebAPI/notify/test_notifier.py
def test_notify_channel_failure_is_isolated(monkeypatch):
    calls = []
    class Ok:
        name = "ok"
        def send(self, target, title, body, fmt):
            calls.append(("ok", target)); return DeliveryResult(ok=True)
    class Bad:
        name = "bad"
        def send(self, target, title, body, fmt):
            calls.append(("bad", target)); return DeliveryResult(ok=False, error="401")
    monkeypatch.setattr(notifier, "CHANNELS", {"ok": Ok(), "bad": Bad()})
    monkeypatch.setattr(notifier.route_store, "get_route",
                        lambda et: {"event_type": et, "channels": ["bad", "ok"], "min_role": "viewer", "enabled": True})
    monkeypatch.setattr(notifier.route_store, "record_delivery", lambda **kw: {"id": 1, **kw})
    monkeypatch.setattr(notifier.system_store, "list_user_ids_with_min_role", lambda r: [7])
    out = notifier.notify(Message("task.failed", "t", "b"))
    assert [c[0] for c in calls] == ["bad", "ok"]      # bad 失败不影响 ok
    assert {d["status"] for d in out} == {"ok", "failed"}
```

`test_channels.py`：
- `test_wecom_webhook_truncates_to_4096_bytes`：对 `wecom_webhook` 注入假发送函数，传入 5000 字节正文，断言实际发送的字节数 ≤ 4096（复用 `WebAPI/wecom/pushers/webhook.py` 的 `_truncate_markdown`）。
- `test_feishu_and_dingtalk_sign_payload`：用 `requests` 的 monkeypatch 截获请求体，断言飞书包含 `sign`（带密钥时）与时间戳，钉钉包含按 `HMAC-SHA256(timestamp + "\n" + secret)` 计算的 `sign`，且 timestamp 与签名输入一致。
- `test_email_uses_smtp_env`：monkeypatch `smtplib.SMTP`，断言使用 `SMTP_HOST/SMTP_PORT` 并以 `SMTP_TO` 为收件人。
- `test_in_app_inserts_notification`（`pg_conn`）：向用户 5 投递后 `alert_store.list_notifications(5)` 返回一条未读。
  依赖 Task 8 的 `alert_store`；本任务先只写前三条，此条在 Task 8 加入。

- [ ] **Step 2: 运行确认失败**

运行：`python -m pytest -q tests/WebAPI/notify`
预期：FAIL（`ModuleNotFoundError`）

- [ ] **Step 3: 实现 `route_store.py` 与 `system_store.list_user_ids_with_min_role`**

表：`notify_route(event_type VARCHAR PK, channels JSONB, min_role VARCHAR, enabled BOOLEAN, created_at TIMESTAMPTZ)`；`notify_delivery(id SERIAL PK, event_type VARCHAR, event_key VARCHAR, task_id INT, channel VARCHAR, target VARCHAR, status VARCHAR, attempts INT DEFAULT 1, error TEXT, latency_ms INT, created_at TIMESTAMPTZ)`。`record_delivery(**fields) -> dict` 无 PG 时返回 `{"id": None, **fields}`。

- [ ] **Step 4: 实现渠道**

- `in_app.py`：`target` 为用户 id 字符串；调用 Task 8 的 `alert_store.create_notification`。**在 Task 8 完成前**，先在本文件内写一个临时函数 `_insert_notification(user_id, title, body, ref_type, ref_id)`，并在 `notify/channels/in_app.py` 顶部用 `TODO(Task 8)` 标注；Task 8 把它替换为对 `alert_store.create_notification` 的调用。
- `wecom_webhook.py`：`target` 为空时按 `WebAPI/wecom/push_scheduler.py` 取群 Webhook 地址的同一方式取地址；发送走 `pushers.webhook.send_markdown`。
- `wecom_bot.py`：`target` 为用户 id；通过企微分支的 `WebAPI/wecom/identity.py` 解析该用户的 `chat_id` 后用 `app.state.wecom_bot` 发送；无绑定或机器人未启用时返回 `DeliveryResult(ok=False, error="unbound")`，由 `notifier` 记为 `skipped`。
- `feishu_webhook.py`、`dingtalk_webhook.py`、`email.py`：按 Review Focus 与测试中的协议实现；前两者的 `target` 为空时读对应环境变量，未配置返回 `ok=False, error="not configured"`。

- [ ] **Step 5: 实现 `notifier.py`**

接收者解析：`owner_user_id` 非空 → 仅该用户；否则取 `list_user_ids_with_min_role(min_role)`。`in_app` 与 `wecom_bot` 按接收者逐个投递；`wecom_webhook`、`feishu_webhook`、`dingtalk_webhook`、`email` 每次事件只投递一次（`target=""`）。路由 `enabled=False` 或渠道列表为空 → 返回空列表。单渠道异常捕获后记为 `failed`。

- [ ] **Step 6: 运行确认通过**

运行：`python -m pytest -q tests/WebAPI/notify`
预期：PASS

- [ ] **Step 7: 追加增量 SQL 并提交**

在 `update-win.sql` 与 `update-mac.sql` 末尾各追加一段幂等块（`CREATE TABLE IF NOT EXISTS` 两张表 + 种子路由的 `INSERT ... WHERE NOT EXISTS`），与 `route_store.ensure_tables` 的 SQL 完全一致。

```bash
git add WebAPI/notify WebAPI/system_store.py WebAPI/update-win.sql WebAPI/update-mac.sql tests/WebAPI/notify
git commit -m "通知层：路由、投递日志与渠道"
```

### Task 6: 统一信号台账与同步

**Files:**
- Create: `WebAPI/signals/__init__.py`、`signal_store.py`、`adapters.py`、`sync.py`、`kl_reader.py`
- Modify: `WebAPI/update-win.sql`、`WebAPI/update-mac.sql`
- Test: `tests/WebAPI/signals/test_adapters.py`、`test_signal_store.py`、`test_sync.py`

**Interfaces:**
- `kl_reader`：
  - `daily_bars(code: str, autype: str = "QFQ", start: str = "", end: str = "") -> list[dict]`：升序，`{date: str("YYYY-MM-DD"), open, high, low, close: float}`；DuckDB 不可用返回 `[]`
  - `latest_daily_bar_date() -> str | None`（`"YYYY-MM-DD"`）
- `SignalRow`（TypedDict）：`kind, market, code, kl_type, type, direction, time_key, dedup_key, grade_score: float | None, payload: dict, source_ref: str`
- `adapters`：
  - `bsp_dedup_key(code, kl_type, bsp_type, time_key) -> str`，格式 `bsp:{code}:{kl_type}:{bsp_type}:{time_key}`
  - `pattern_dedup_key(code, kl_type, pattern_type, confirm_time_key) -> str`，格式 `pattern:{code}:{kl_type}:{pattern_type}:{confirm_time_key}`
  - `bsp_rows() -> list[SignalRow]`、`pattern_rows()`、`strategy_rows()`、`monitor_rows()`：各自只读来源表（`bsp_store.query_bsp`、`pattern_store.query_patterns` 需分页取全；`strategy_signal`、`monitor` 直接 SQL）；`market="cn"`；`direction` 买/卖形态与策略信号为 `buy`/`sell`，监控为 `neutral`
  - `bsp_stop_target(code, kl_type, bsp_date, is_buy, _structure: dict | None = None) -> tuple[float | None, float | None]`（`_structure` 供测试注入；为 `None` 时读 `chan_structure[code, kl_type, "QFQ"]`）：取其 `bi`（`begin.t/begin.v/end.t/end.v`，时间为毫秒）与 `zs`（`begin_t, low, high`）。取区间 `[begin.t, end.t]` 包含 `bsp_date` 当日 15:00（毫秒）的笔；没有则取 `end.t` 最接近且早于该时刻的笔；再没有 → `(None, None)`。买点：止损 = 该笔两端价格的较小者，目标 = `begin_t` 不晚于该时刻的最后一个中枢的 `high`；卖点反之（较大者 / `low`）。
- `signal_store`：
  - `ensure_tables()`；表 `signal_event`（§7，`dedup_key` 唯一，索引 `(kind, status, first_seen_at DESC)`、`(code, kl_type)`）
  - `is_empty() -> bool`
  - `upsert_many(rows: list[SignalRow], backfilled: bool) -> dict`：`{"added": list[dict], "updated": int}`；冲突时只更新 `last_seen_at`、`payload`、`grade_score`
  - `active_keys(kind: str) -> set[str]`
  - `invalidate_missing(kind: str, keep: set[str]) -> int`
  - `list_events(kind="", type_="", code="", kl_type="", status="", date_from="", date_to="", min_score=None, page=1, page_size=20) -> dict`
  - `get_event(event_id: int) -> dict | None`、`get_event_by_key(dedup_key: str) -> dict | None`、`close_event(event_id) -> bool`
  - `stats(group_by="type", kind="", date_from="", date_to="") -> list[dict]`：每行 `{key, total, with_outcome, avg_return_pct(1日), win_rate(1日), avg_excess_pct}`，仅统计已有 `signal_outcome` 的信号
- `sync.sync_once(now=None) -> dict`：`{"new": list[dict], "updated": int, "invalidated": int, "backfilled: bool, "failed": list[str]}`；四类适配器逐一 try/except，失败类名记入 `failed`，其余照常
- `sync.sync_loop() -> None`（async，供 `app.py` 用 `asyncio.create_task` 启动）：每 `SIGNAL_SYNC_SECONDS` 秒调一次 `asyncio.to_thread(sync_once)`，对新事件调用 `dispatch_new_events`
- `sync.dispatch_new_events(events: list[dict]) -> list[dict]`：同步；对每个事件按 `kind` 发 `Message(event_type="signal.new_{kind}")`，并调用 Task 9 的 `alert_engine.on_new_events`（Task 9 完成前此调用不存在）

- [ ] **Step 1: 写失败测试**

```python
# tests/WebAPI/signals/test_adapters.py
def test_bsp_stop_target_buy_uses_bi_low_and_zs_high():
    structure = {"bi": [{"begin": {"t": T0, "v": 11.0}, "end": {"t": T1, "v": 9.5}, "dir": "down"}],
                 "zs": [{"begin_t": T0 - 86400000, "end_t": T1, "low": 9.0, "high": 10.5}]}
    assert adapters.bsp_stop_target("sz.000001", "K_DAY", "2026-12-01", True, _structure=structure) == (9.5, 10.5)
    assert adapters.bsp_stop_target("sz.000001", "K_DAY", "2026-12-01", False, _structure=structure) == (11.0, 9.0)
    assert adapters.bsp_stop_target("sz.000001", "K_DAY", "2026-12-01", True, _structure={"bi": [], "zs": []}) == (None, None)

def test_bsp_dedup_key_is_stable():
    assert adapters.bsp_dedup_key("sz.000001", "K_DAY", "1", "2026-12-01 15:00") == "bsp:sz.000001:K_DAY:1:2026-12-01 15:00"
```

```python
# tests/WebAPI/signals/test_sync.py
def test_first_sync_backfills_without_events(monkeypatch):
    monkeypatch.setattr(sync, "adapters", _fake_adapters(bsp=[ROW_A, ROW_B]))
    result = sync.sync_once()
    assert result["backfilled"] is True and result["new"] == []
    assert sync.signal_store.get_event_by_key(ROW_A["dedup_key"])["backfilled"] is True

def test_sync_after_restart_emits_nothing_new(monkeypatch):
    sync.sync_once()                                   # 首次回填
    result = sync.sync_once()                          # 重启后再同步，来源不变
    assert result["new"] == [] and result["backfilled"] is False

def test_truly_new_signal_is_emitted_once(monkeypatch):
    sync.sync_once()
    monkeypatch.setattr(sync, "adapters", _fake_adapters(bsp=[ROW_A, ROW_B, ROW_C]))
    assert [e["dedup_key"] for e in sync.sync_once()["new"]] == [ROW_C["dedup_key"]]
    assert sync.sync_once()["new"] == []

def test_disappeared_signal_is_invalidated(monkeypatch):
    sync.sync_once()
    monkeypatch.setattr(sync, "adapters", _fake_adapters(bsp=[ROW_A]))
    assert sync.sync_once()["invalidated"] == 1
    assert sync.signal_store.get_event_by_key(ROW_B["dedup_key"])["status"] == "invalidated"

def test_one_failing_adapter_does_not_block_others(monkeypatch):
    ...
```

`test_signal_store.py`（`pg_conn`）：`upsert_many` 两次同键只产生一行、`added` 只在第一次出现；`close_event` 后 `status == "closed"`。

- [ ] **Step 2: 运行确认失败**

运行：`python -m pytest -q tests/WebAPI/signals`
预期：FAIL

- [ ] **Step 3: 实现 `kl_reader.py` 与 `signal_store.py`**

`kl_reader` 用 `duckdb.connect(DUCKDB_PATH, read_only=True)` 读 `kline` 表（写法参照 `monitor_store._latest_daily_close`），任何异常返回空并 `log.warning` 一次。`upsert_many` 在同一事务内：`INSERT ... ON CONFLICT (dedup_key) DO UPDATE`，`backfilled` 由调用方传入（`sync_once` 在插入前用 `is_empty()` 判定）。

- [ ] **Step 4: 实现 `adapters.py`**

`bsp_rows` 的 `payload`：`{"bsp_date", "price", "is_sure", "ladder", "entry_point", "stop", "target"}`，`stop/target` 由 `bsp_stop_target` 得出（为减少重复读取，按 `(code, kl_type)` 缓存 `chan_structure`）。`grade_score` 取买卖点分级评分；取不到为 `None`（实现者在 `bsp_grade.py` 中确认读取函数名）。`pattern_rows` 的 `payload`：`{"price", "score", "qual", "predict", "stop", "target"}`，`stop/target` 取 `detail.predict` 中的参考价，无则为 `None`。`strategy_rows` 的 `payload`：`{"task_id", "state", "entry_ref_price", "stop_ref_price"}`。`monitor_rows`：每条监控产生入场事件 `monitor:{id}:entry`（`time_key = monitor_start_time`，`payload.price = entry_price`）；已结算的监控另产生 `monitor:{id}:settle`（`time_key = sold_at` 的日期，`payload.price = sold_price`）。

- [ ] **Step 5: 实现 `sync.py`**

每类适配器执行完 `upsert_many` 后调用 `invalidate_missing(kind, {r["dedup_key"] for r in rows})`；该类适配失败时跳过对应的失效标记（避免因读取失败把整类标为失效）。

- [ ] **Step 6: 运行确认通过**

运行：`python -m pytest -q tests/WebAPI/signals`
预期：PASS

- [ ] **Step 7: 追加增量 SQL 并提交**

```bash
git add WebAPI/signals WebAPI/update-win.sql WebAPI/update-mac.sql tests/WebAPI/signals
git commit -m "信号中心：统一信号台账、适配器与同步循环"
```

### Task 7: 日线读取辅助与结果评估

**Files:**
- Modify: `WebAPI/signals/signal_store.py`（新增结果表与写入/查询函数）
- Create: `WebAPI/signals/outcome.py`
- Modify: `WebAPI/update-win.sql`、`WebAPI/update-mac.sql`
- Test: `tests/WebAPI/signals/test_outcome.py`

**Interfaces:**
- `signal_store`：`ensure_tables` 增加表 `signal_outcome`（§7，`UNIQUE (signal_event_id, horizon)`）；`upsert_outcomes(rows: list[dict]) -> int`；`list_outcomes(event_id) -> list[dict]`；`events_due_for_eval(kind="") -> list[dict]`（`status="active"` 且尚有未写入的 `horizon`，`limit 2000`）
- `outcome`：
  - `HORIZONS = (1, 3, 5, 10)`、`DEFAULT_BENCHMARK = "sh.000001"`
  - `evaluate_signal(event: dict, bars: list[dict], index_bars: list[dict]) -> list[dict]`：返回每个可评估周期的结果行；不可评估的周期不返回。结果行：`{signal_event_id, horizon, entry_date, entry_price, eval_date, return_pct, benchmark_code, benchmark_return_pct, excess_pct, direction_correct, max_favorable_pct, max_adverse_pct, hit_stop, hit_target, first_hit, status}`
  - `evaluate_due(today: str) -> dict`：`{"evaluated": int, "pending": int, "failed": list[int]}`
- 口径（Spec D5，数值必须一致）：
  - 入场日 = `bars` 中 `date` 严格大于信号 `time_key` 日期的第一根；入场价 = 该根 `open`
  - 第 N 期评估日 = 入场日之后的第 N 根 `bars`（不含入场日）；不存在则该期不返回
  - `return_pct = (close[eval] / entry_price - 1) * 100`；基准同日用 `index_bars` 的 `open`（入场日）与 `close`（评估日）
  - `direction_correct`：买 → `return_pct > 0`；卖 → `return_pct < 0`；`neutral` → `None`
  - 多头信号 `max_favorable_pct = (max(high) / entry - 1) * 100`、`max_adverse_pct = (min(low) / entry - 1) * 100`，区间为入场日到评估日（含两端）；空头信号把 high/low 对调
  - `hit_stop`/`hit_target`：止损/目标为 `None` 时为 `None`；否则窗口内 `low <= stop`（空头 `high >= stop`）即为 `True`。`first_hit`：两者都有值时取窗口内最先命中的一根（同一根都命中记 `"stop"`），否则 `None`
  - 入场日 `open == high == low` 且相对前一日收盘涨跌绝对值 ≥ 9.5% → 该信号全部周期 `status = "unfillable"`，收益字段为 `None`；其余 `status = "ok"`

- [ ] **Step 1: 写失败测试**

```python
# tests/WebAPI/signals/test_outcome.py
def _bars(closes):  # 2026-12-01 起连续 12 个交易日，open=close，high=+0.5，low=-0.5
    ...
def test_buy_signal_enters_next_day_open_and_evals_closes():
    ev = {"id": 1, "kind": "bsp", "direction": "buy", "time_key": "2026-12-01 15:00", "payload": {}}
    rows = outcome.evaluate_signal(ev, _bars([10, 11, 12, 13, 14, 15]), _bars([100] * 6))
    assert rows[0] == {"signal_event_id": 1, "horizon": 1, "entry_date": "2026-12-02",
                       "entry_price": 11.0, "eval_date": "2026-12-03", "return_pct": pytest.approx(9.0909, rel=1e-3),
                       "benchmark_code": "sh.000001", "benchmark_return_pct": 0.0,
                       "excess_pct": pytest.approx(9.0909, rel=1e-3), "direction_correct": True,
                       "max_favorable_pct": pytest.approx(13.6363, rel=1e-3), "max_adverse_pct": pytest.approx(-4.5454, rel=1e-3),
                       "hit_stop": None, "hit_target": None, "first_hit": None, "status": "ok"}
    assert [r["horizon"] for r in rows] == [1, 3]        # 只有 6 根，评不出 5/10 期
```

> 更正（OHLC 口径）：`max_favorable_pct` 应为 `13.6363`（入场价 11，窗口最高价 12.5，`12.5/11-1`），旧稿的 `6.8181` 有误；实现与测试均以 OHLC 正确值 `13.6363` 为准。

另加：`test_stop_hit_before_target`（payload `stop=10.5, target=12.5`，第 2 根 low 跌破、第 4 根 high 突破 → `first_hit == "stop"`）；`test_limit_up_entry_is_unfillable`；`test_evaluate_due_skips_stock_without_bars`（monkeypatch `kl_reader.daily_bars` 对个股返回 `[]`，断言 `failed` 含该事件 id 且不抛异常，另一只正常股票仍写入结果）。

- [ ] **Step 2: 运行确认失败**

运行：`python -m pytest -q tests/WebAPI/signals/test_outcome.py`
预期：FAIL

- [ ] **Step 3: 实现结果表与 `outcome.py`**

`evaluate_due` 对每个到期事件读 `daily_bars(code)`（最近 60 个自然日起）与基准日线（整批只读一次）；每评估完一批（200 条）调用一次 `upsert_outcomes`。

- [ ] **Step 4: 运行确认通过**

运行：`python -m pytest -q tests/WebAPI/signals`
预期：PASS

- [ ] **Step 5: 追加增量 SQL 并提交**

```bash
git add WebAPI/signals WebAPI/update-win.sql WebAPI/update-mac.sql tests/WebAPI/signals
git commit -m "信号闭环：T+1/3/5/10 结果评估"
```

### Task 8: 预警规则、触发与站内通知

**Files:**
- Create: `WebAPI/alerts/__init__.py`、`alert_store.py`、`indicators.py`、`quotes.py`
- Modify: `WebAPI/notify/channels/in_app.py`、`WebAPI/update-win.sql`、`WebAPI/update-mac.sql`
- Test: `tests/WebAPI/alerts/test_indicators.py`、`test_alert_store.py`、`test_quotes.py`

**Interfaces:**
- `RULE_TYPES = ("price_above", "price_below", "pct_change", "volume_ratio", "ma_cross", "macd_cross", "rsi_threshold", "bsp_new", "pattern_new", "strategy_new", "monitor_pnl")`
- `QUOTE_RULES`（前 7 项）与 `SIGNAL_RULES`（`bsp_new`、`pattern_new`、`strategy_new`）；`monitor_pnl` 由 Task 9 的日终评估处理
- `alert_store`：
  - `ensure_tables()`；表 `alert_rule`、`alert_trigger`、`notification`（§7；`alert_trigger.dedup_key` 唯一）
  - 规则字典：`{id, name, owner_user_id, market, code, codes: list[str], stock_name, kl_type, rule_type, params, condition, enabled, cooldown_minutes, max_triggers_per_day, trigger_count, last_triggered_at, created_at}`
  - `create_rule(data: dict) -> dict`、`update_rule(rule_id, patch: dict) -> dict | None`、`delete_rule(rule_id) -> bool`、`get_rule(rule_id) -> dict | None`
  - `list_rules(owner_user_id: int | None = None, is_admin: bool = False) -> list[dict]`（非管理员只返回自己的规则）
  - `list_enabled_rules(rule_types: tuple[str, ...]) -> list[dict]`
  - `count_triggers_since(rule_id, since) -> int`
  - `record_trigger(rule: dict, code: str, snapshot: dict, message: str, dedup_key: str) -> dict | None`（键已存在返回 `None`；成功时 `trigger_count + 1`、更新 `last_triggered_at`）
  - `list_triggers(rule_id, limit=50) -> list[dict]`
  - `create_notification(user_id, title, body, ref_type, ref_id) -> dict`；`list_notifications(user_id, unread_only=False, limit=100) -> list[dict]`；`mark_read(notification_id, user_id) -> bool`；`mark_all_read(user_id) -> int`
- `indicators`：
  - `ma(closes: list[float], n: int) -> list[float]`（不足 n 根为 `nan`）、`macd(closes, fast=12, slow=26, signal=9) -> tuple[list, list]`、`rsi(closes, period=14) -> list[float]`
  - `evaluate_quote_rule(rule_type: str, params: dict, quote: dict, history: list[dict]) -> tuple[bool, str] | None`：返回 `(是否触发, 人读原因)`；数据不足返回 `None`。`quote`：`{code, price, pre_close, open, high, low, volume}`；`history` 为升序日线（**不含当日**），均线/指标计算时把当日收盘追加到末尾
  - 规则参数：`price_above/price_below: {"threshold": float}`；`pct_change: {"threshold": float}`（`price/pre_close - 1` 的百分比 ≥ 阈值，阈值可为负）；`volume_ratio: {"threshold": float}`（当日成交量 / 前 5 日均量）；`ma_cross: {"fast": int, "slow": int}`（当日金叉：昨快 ≤ 昨慢 且 今快 > 今慢）；`macd_cross: {}`（DIF 上穿 DEA）；`rsi_threshold: {"period": int, "threshold": float, "above": bool}`
- `quotes`：
  - `normalize(code: str) -> str`（`sz.000001` → `000001`）
  - `fetch_quotes(codes: list[str]) -> dict[str, dict]`：键为原格式代码；失败返回 `{}`。Phase 1 用 akshare A 股实时行情（与 `pushers/common.fetch_index_quotes` 同库），Phase 2 的 `DataSourceManager` 替换内部实现，**函数签名不变**

- [ ] **Step 1: 写失败测试**

```python
# tests/WebAPI/alerts/test_indicators.py
def test_ma_cross_requires_prior_below():
    hist = _hist([1, 2, 3, 4, 5, 6, 7, 8, 9, 10])        # 10 根
    assert indicators.evaluate_quote_rule("ma_cross", {"fast": 2, "slow": 5}, _quote(price=11), hist)
    # 构造昨日快线已在慢线上方 → 不触发
def test_pct_change_negative_threshold():
    ok, reason = indicators.evaluate_quote_rule("pct_change", {"threshold": -3}, _quote(price=9.5, pre_close=10), [])
    assert ok is True and "-5.00%" in reason
def test_insufficient_history_returns_none():
    assert indicators.evaluate_quote_rule("rsi_threshold", {"period": 14, "threshold": 70, "above": True}, _quote(), []) is None
```

`test_alert_store.py`（`pg_conn`）：`record_trigger` 同键第二次返回 `None` 且 `trigger_count` 仍为 1；`list_rules(owner_user_id=2)` 不含用户 1 的规则，`is_admin=True` 时全部返回；`mark_all_read` 返回受影响条数。

- [ ] **Step 2: 运行确认失败**

运行：`python -m pytest -q tests/WebAPI/alerts`
预期：FAIL

- [ ] **Step 3: 实现 `indicators.py`**

pandas 实现 EMA/RSI；金叉判断用追加当日收盘后的最后两个值。

- [ ] **Step 4: 实现 `alert_store.py`**

`condition` 字段由 `rule_type` 与 `params` 生成中文说明（如 `价格上穿 12.50`、`MA(5) 上穿 MA(20)`）。`codes` 为空时用 `[code]`。`stock_name` 查询方式参照 `monitor_store._row_to_dict`。

- [ ] **Step 5: 实现 `quotes.py`，并加入 Task 5 留下的 `test_in_app_inserts_notification` 与 `test_quotes.py`**

`test_quotes.py`：monkeypatch akshare 的行情函数返回两行数据，断言键为 `sz.000001`/`sh.600000` 且 `price` 为 float；函数抛错时返回 `{}`。

- [ ] **Step 6: 把 `in_app.py` 的临时函数替换为 `alert_store.create_notification`**

- [ ] **Step 7: 运行确认通过**

运行：`python -m pytest -q tests/WebAPI/alerts tests/WebAPI/notify`
预期：PASS

- [ ] **Step 8: 追加增量 SQL 并提交**

```bash
git add WebAPI/alerts WebAPI/notify/channels/in_app.py WebAPI/update-win.sql WebAPI/update-mac.sql tests/WebAPI/alerts tests/WebAPI/notify
git commit -m "预警中心：规则表、技术指标与实时行情"
```

### Task 9: 预警引擎（事件驱动 + 定时 + 日终）

**Files:**
- Create: `WebAPI/alerts/alert_engine.py`
- Modify: `WebAPI/signals/sync.py`（`dispatch_new_events` 接入引擎）
- Test: `tests/WebAPI/alerts/test_alert_engine.py`

**Interfaces:**
- `alert_engine`：
  - `on_new_events(events: list[dict]) -> list[dict]`：对启用的 `bsp_new`/`pattern_new`/`strategy_new` 规则逐条匹配。规则 `params`：`{"types": list[str] | None, "min_score": float | None}`；`codes` 为空表示不限股票。匹配的事件 `kind` 与规则后缀一致（`bsp_new` ↔ `kind == "bsp"`）、`code` 在 `codes` 内（或 `codes` 为空）、`type` 在 `types` 内（或 `types` 为空）、`grade_score >= min_score`（或未设）→ 触发。触发 `dedup_key = f"{rule_id}:{event_id}"`。返回本次产生的触发记录
  - `run_quote_rules(now: datetime | None = None) -> dict`：`{"evaluated": int, "triggered": list[dict], "skipped": int, "failed": int}`；对启用的行情类规则按代码去重后调用 `fetch_quotes`，历史取 `kl_reader.daily_bars(code)[-60:]` 去掉当日
  - `run_eod(now=None) -> dict`：同 `run_quote_rules`，但用 DuckDB 当日日线作为 `quote`（`price = close`，`pre_close` = 前一日收盘，`volume` = 当日量），并对 `monitor_pnl` 规则评估：`params = {"threshold": float}`，对 `monitor.status = "monitoring"` 的记录用最新收盘计算 `(close / entry_price - 1) * 100`，多头 `<= -abs(threshold)` 触发、空头 `>= abs(threshold)` 触发
  - `test_rule(rule_id, now=None) -> dict`：`{"triggered": bool, reason: str | None, quote: dict | None}`，不写触发记录
- 抑制规则（`_should_fire(rule, code, now)`）：距 `last_triggered_at` 不足 `cooldown_minutes` → 不触发；当日该规则触发次数 ≥ `max_triggers_per_day` → 不触发
- 触发后：`record_trigger(...)` → `notifier.notify(Message("alert.triggered", title, body, ref_type="alert_rule", ref_id=rule_id, owner_user_id=rule["owner_user_id"]))`

- [ ] **Step 1: 写失败测试**

```python
# tests/WebAPI/alerts/test_alert_engine.py
def test_cooldown_and_daily_cap_suppress_repeats(monkeypatch):
    rule = {"id": 1, "owner_user_id": 5, "code": "sz.000001", "codes": [], "rule_type": "price_above",
            "params": {"threshold": 10}, "cooldown_minutes": 240, "max_triggers_per_day": 3,
            "last_triggered_at": _minutes_ago(10), "trigger_count": 0}
    assert alert_engine._should_fire(rule, "sz.000001", datetime.now()) is False    # 冷却中
    rule["last_triggered_at"] = None
    monkeypatch.setattr(alert_engine.alert_store, "count_triggers_since", lambda rid, since: 3)
    assert alert_engine._should_fire(rule, "sz.000001", datetime.now()) is False    # 当日已满

def test_on_new_events_matches_type_score_and_codes(monkeypatch):
    ...

def test_run_quote_rules_handles_empty_quotes(monkeypatch):
    monkeypatch.setattr(alert_engine, "fetch_quotes", lambda codes: {})
    assert alert_engine.run_quote_rules()["failed"] == 0 and alert_engine.run_quote_rules()["triggered"] == []
```

- [ ] **Step 2: 运行确认失败**

运行：`python -m pytest -q tests/WebAPI/alerts/test_alert_engine.py`
预期：FAIL

- [ ] **Step 3: 实现 `alert_engine.py` 并接入 `sync.dispatch_new_events`**

- [ ] **Step 4: 运行确认通过**

运行：`python -m pytest -q tests/WebAPI/alerts tests/WebAPI/signals`
预期：PASS

- [ ] **Step 5: 提交**

```bash
git add WebAPI/alerts WebAPI/signals/sync.py tests/WebAPI/alerts
git commit -m "预警引擎：事件驱动、盘中轮询与日终评估"
```

### Task 10: 权限码种子与路由守卫

**Files:**
- Modify: `WebAPI/auth.py`、`WebAPI/system_store.py`
- Test: `tests/WebAPI/test_permission_seeds.py`

**Interfaces:**
- `auth.require_perm(code: str)`：返回 FastAPI 依赖函数，语义与 `require_menu_system` 一致（管理员全放行，否则检查 `perms`）
- `system_store.ensure_permission_seeds() -> None`：写入 `SEED_PERMISSIONS`（下表）与默认角色授权，幂等；无 PG 直接返回
  - 权限行 `(code, name, type)`：`menu:signals` 信号中心 menu、`menu:alerts` 预警中心 menu、`menu:screener` 选股 menu、`menu:portfolio` 持仓 menu、`menu:review` 大盘复盘 menu、`menu:data` 数据中心 menu、`notify:manage` 通知路由管理 button、`alert:manage` 预警管理 button、`portfolio:manage` 持仓管理 button
  - 角色授权（按角色 code，`viewer` / `trader`；角色 code 以 `init.sql` 中现有取值为准）：viewer ← `menu:signals`、`menu:review`、`menu:data`；trader ← 六个 `menu:*` + `alert:manage` + `portfolio:manage`。只对**已存在**的角色生效；已存在的授权不删除

- [ ] **Step 1: 写失败测试**（`pg_conn`；夹具内先插入 `permission`/`role`/`role_permission` 所需最小行——列名以 `init.sql` 为准）

```python
def test_seeds_are_idempotent_and_grant_trader_only(pg_conn, monkeypatch):
    use_pg(monkeypatch, system_store, pg_conn)
    system_store.ensure_permission_seeds()
    system_store.ensure_permission_seeds()
    codes = {p["code"] for p in system_store.list_permissions()}
    assert {"menu:signals", "notify:manage"} <= codes
    viewer_perms = _perms_of(pg_conn, "viewer"); trader_perms = _perms_of(pg_conn, "trader")
    assert "menu:signals" in viewer_perms and "menu:alerts" not in viewer_perms
    assert {"menu:alerts", "alert:manage", "portfolio:manage"} <= trader_perms
    assert "notify:manage" not in trader_perms and "notify:manage" not in viewer_perms
```

另加 `test_require_perm_denies_without_code`：构造 `{"is_admin": False, "perms": []}` 调用 `require_perm("menu:signals")` 抛 403，`perms=["menu:signals"]` 通过。

- [ ] **Step 2: 运行确认失败**

运行：`python -m pytest -q tests/WebAPI/test_permission_seeds.py`
预期：FAIL

- [ ] **Step 3: 实现并在应用启动时调用**

在 `app.py` 的 `_lifespan` 开头通过 `asyncio.to_thread(system_store.ensure_permission_seeds)` 调用，异常只记日志。

- [ ] **Step 4: 运行确认通过并提交**

```bash
python -m pytest -q tests/WebAPI/test_permission_seeds.py
git add WebAPI/auth.py WebAPI/system_store.py WebAPI/app.py tests/WebAPI/test_permission_seeds.py
git commit -m "权限：信号/预警/选股等新权限码种子与守卫"
```

### Task 11: 接口层（信号、预警、通知路由、任务）

**Files:**
- Create: `WebAPI/routers/signals.py`、`WebAPI/routers/notify.py`、`WebAPI/routers/tasks.py`
- Modify: `WebAPI/routers/alerts.py`（替换空壳）、`WebAPI/app.py`（注册路由）
- Test: `tests/WebAPI/routers/test_signals_api.py`、`test_alerts_api.py`

**Interfaces:**
- 所有接口需登录（`Depends(get_current_user)`）；写操作另需对应权限
- `signals.py`（权限 `menu:signals`）：
  - `GET /api/signals`：查询参数 `kind, type, code, kl_type, status, date_from, date_to, min_score, page, page_size` → `{items, total, page, page_size}`，每项附带 `outcomes: list[dict]`
  - `GET /api/signals/stats?group_by=type&kind=&date_from=&date_to=` → `list[dict]`
  - `GET /api/signals/{event_id}` → 事件字典 + `outcomes`
  - `POST /api/signals/{event_id}/close` → `{success: true}`；不存在 → 404
- `alerts.py`（读 `menu:alerts`；写 `alert:manage`）：
  - `GET/POST /api/alerts/rules`、`PUT/DELETE /api/alerts/rules/{rule_id}`（非管理员只能改自己的规则 → 否则 404）
  - `POST /api/alerts/rules/{rule_id}/enable`、`/disable`、`/test`
  - `GET /api/alerts/rules/{rule_id}/triggers?limit=50`
  - `GET /api/alerts/notifications?unread_only=false&limit=100`、`POST /api/alerts/notifications/{id}/read`、`POST /api/alerts/notifications/read-all` → `{success: true, updated: n}`
  - 创建/更新校验：`rule_type` 不在 `RULE_TYPES` → 422；`params` 缺必填键 → 422；行情类规则 `code` 与 `codes` 同时为空 → 422
- `notify.py`（全部需 `notify:manage`，通过 `require_perm`）：`GET /api/notify/routes`、`PUT /api/notify/routes/{event_type}`（体 `{channels, min_role, enabled}`；`event_type` 不在 `EVENT_TYPES` 或 `channels` 含未知渠道 → 422）、`GET /api/notify/channels` → `[{name, configured: bool}]`、`POST /api/notify/channels/{channel}/test` → 投递结果字典（向该渠道发送测试消息）、`GET /api/notify/deliveries?channel=&status=&limit=100`
- `tasks.py`：`GET /api/tasks?kind=&status=&limit=50`；`GET /api/tasks/stream`（SSE，`event: task`，数据为 run 字典 JSON，连接时先推送最近 50 条）；`POST /api/tasks/{id}/cancel` → `{success: bool}`
- `app.py`：`include_router` 四个路由；在 `_lifespan` 中 `await task_manager.start()`，按 `SIGNAL_SYNC_ENABLED` 启动 `sync_loop()`，并在 `app.state.task_manager = task_manager`

- [ ] **Step 1: 写失败测试**

```python
# tests/WebAPI/routers/test_signals_api.py
def test_close_unknown_signal_returns_404(client, user_header):
    assert client.post("/api/signals/999999/close", headers=user_header).status_code == 404

def test_signals_requires_menu_permission(client, viewer_without_perm_header):
    assert client.get("/api/signals", headers=viewer_without_perm_header).status_code == 403
```

夹具（写在 `tests/WebAPI/routers/conftest.py`）：`client` 用 `httpx.AsyncClient` + `ASGITransport`（企微分支 Task 11 的测试已有同类写法，沿用）；`user_header` 通过 monkeypatch `auth.get_current_user` 返回 `{"id": 1, "is_admin": True, "perms": []}` 之类的用户字典来绕过登录。

`test_alerts_api.py`：创建规则缺 `threshold` → 422；`GET /api/alerts/notifications` 返回当前用户的未读列表；`test_rule` 接口不写触发记录。

- [ ] **Step 2: 运行确认失败**

运行：`python -m pytest -q tests/WebAPI/routers`
预期：FAIL

- [ ] **Step 3: 实现四个路由并注册**

SSE 写法参照 `WebAPI/routers/qa.py`。无 PG 时：查询返回空集合、写操作返回 503 `{"detail": "数据库未配置"}`。

- [ ] **Step 4: 运行确认通过并提交**

运行：`python -m pytest -q tests/WebAPI/routers`
预期：PASS

```bash
git add WebAPI/routers/signals.py WebAPI/routers/notify.py WebAPI/routers/tasks.py WebAPI/routers/alerts.py WebAPI/app.py tests/WebAPI/routers
git commit -m "接口：信号中心、预警中心、通知路由与任务"
```

### Task 12: 日终链路（自动灌数 → 同步 → 评估 → 日终预警）

**Files:**
- Create: `WebAPI/tasks/eod.py`
- Modify: `WebAPI/app.py`、`WebAPI/wecom/push_scheduler.py`、`CLAUDE.md`（新增“平台后台作业”一节）
- Test: `tests/WebAPI/tasks/test_eod.py`、`tests/WebAPI/notify/test_push_delivery.py`

**Interfaces:**
- `eod`：
  - `has_today_daily_bar(today: str) -> bool`：`kl_reader.latest_daily_bar_date() == today`
  - `run_kl_ingest(run_id: int) -> dict`：`KL_INGEST_CONFIG` 为空 → 返回 `{"skipped": "KL_INGEST_CONFIG 未配置"}`；否则以 `subprocess.run([sys.executable, "Data/download_kl.py", "--config", <path>], cwd=<仓库根>, capture_output=True, text=True, timeout=KL_INGEST_TIMEOUT_SECONDS)` 执行，返回 `{"returncode", "stdout_tail": 末 2000 字符, "stderr_tail": 末 2000 字符}`；非零退出码抛 `RuntimeError`
  - `run_signal_sync(run_id) -> dict` → `sync.sync_once()`
  - `run_outcome_eval(run_id) -> dict` → `outcome.evaluate_due(today)`
  - `run_alert_eod(run_id) -> dict` → `alert_engine.run_eod()`
  - `async eod_loop() -> None`：循环执行两段——
    1. 等到 `KL_INGEST_AT`：交易日判断不在此处做（脚本自带“已最新则跳过”）；`task_manager.record("kl_ingest", run_kl_ingest)`
    2. 等到 `EOD_POST_AT`：若 `has_today_daily_bar(today)` 为假 → `task_store.create_run("eod_post", {"skipped": "当日无日线"})` 后 `finish_run(..., "skipped")` 并跳过本轮；否则依次 `record("signal_sync", ...)`、`record("outcome_eval", ...)`、`record("alert_eod", ...)`；某一步失败记日志并继续后续步骤
  - **定时摘要的投递也入统一日志**：在 `push_scheduler._write_push_log` 写完 `push_log` 后，调用 `route_store.record_delivery(event_type="push." + task["key"], task_id=task_id, channel=task["target"], target="", status=<与 push_log 相同的 status>, error=detail 或 None)`；`record_delivery` 的任何异常只记日志，不影响推送本身
- 新增测试（`tests/WebAPI/notify/test_push_delivery.py`）：monkeypatch `route_store.record_delivery` 与 `push_store.append_log`，调用 `_write_push_log`，断言 `record_delivery` 收到 `task_id` 与 `channel="group_webhook"`，且它在 `record_delivery` 抛错时不抛出。
  - 失败通知：`record` 抛出时由 `eod_loop` 捕获并发 `Message("task.failed", ...)`（无 `owner_user_id`，`context={"kind", "error"}`）

- [ ] **Step 1: 写失败测试**

```python
# tests/WebAPI/tasks/test_eod.py
def test_run_kl_ingest_skips_when_unconfigured(monkeypatch):
    monkeypatch.setattr(eod, "KL_INGEST_CONFIG", "")
    assert eod.run_kl_ingest(0) == {"skipped": "KL_INGEST_CONFIG 未配置"}

def test_run_kl_ingest_invokes_script(monkeypatch):
    calls = []
    monkeypatch.setattr(eod, "KL_INGEST_CONFIG", "Data/ingest_config.example.json")
    monkeypatch.setattr(eod.subprocess, "run", lambda *a, **kw: calls.append((a, kw)) or subprocess.CompletedProcess(a[0], 0, "ok", ""))
    assert eod.run_kl_ingest(0)["returncode"] == 0
    assert calls[0][0][0][1:] == ["Data/download_kl.py", "--config", "Data/ingest_config.example.json"]

def test_post_chain_skips_when_no_today_bar(monkeypatch):
    monkeypatch.setattr(eod, "has_today_daily_bar", lambda today: False)
    ...
```

- [ ] **Step 2: 运行确认失败**

运行：`python -m pytest -q tests/WebAPI/tasks/test_eod.py`
预期：FAIL

- [ ] **Step 3: 实现 `eod.py`，在 `_lifespan` 中启动 `eod_loop()`**

`_seconds_until` 已在 `app.py` 中，移到 `WebAPI/tasks/eod.py` 并在 `app.py` 改为导入（两处调用方同步修改），避免复制。

- [ ] **Step 4: 运行确认通过**

运行：`python -m pytest -q tests/WebAPI`
预期：PASS

- [ ] **Step 5: 在 `CLAUDE.md` 增补一节并提交**

内容：五个新包的职责边界、`signal_event` 台账与“新信号”判定规则、日终链路顺序、环境变量表、新增表清单。

```bash
git add WebAPI/tasks/eod.py WebAPI/app.py WebAPI/wecom/push_scheduler.py CLAUDE.md tests/WebAPI/tasks/test_eod.py tests/WebAPI/notify/test_push_delivery.py
git commit -m "日终链路：自动灌数、信号同步、结果评估与日终预警"
```

### Task 13: 前端——信号中心、预警中心、通知路由、信号口径

**Files:**
- Create: `Front/src/api/modules/signals.ts`、`notify.ts`、`tasks.ts`、`Front/src/views/signals/SignalsView.vue`、`SignalDetailDrawer.vue`、`Front/src/views/system/NotifyRoutesPanel.vue`、`Front/src/views/performance/SignalStatsPanel.vue`
- Modify: `Front/src/api/types.ts`、`Front/src/api/modules/alerts.ts`、`Front/src/views/alerts/AlertsView.vue`、`RuleDialog.vue`、`Front/src/router/routes.ts`、布局侧边栏菜单（现有 `menu:performance` 菜单项所在文件）、`Front/src/views/system`（系统页，增加“通知路由”标签）、`Front/src/views/performance`（增加“信号口径”标签）

- [ ] **Step 1: API 模块与类型**

`types.ts` 新增 `SignalEvent`、`SignalOutcome`、`SignalStatsRow`、`NotifyRoute`、`NotifyDelivery`、`TaskRun`，字段与 Task 11 接口返回一致；`alerts.ts` 的 `AlertRule` 替换为 Task 8 的规则字典（删除 mock 专用字段，保留 `id/name/code/stock_name/condition/kl_type/enabled/trigger_count/created_at`），并新增 `testRule`、`enableRule`、`disableRule`、`getTriggers`。`signals.ts`：`getSignals(params)`、`getSignalStats(params)`、`getSignal(id)`、`closeSignal(id)`。`notify.ts`：`getRoutes`、`updateRoute`、`getChannels`、`testChannel`、`getDeliveries`。`tasks.ts`：`getTasks`、`cancelTask`，以及 `openTaskStream(onEvent): () => void`（`EventSource('/api/tasks/stream')`，带现有 token 的处理方式与 `qa` 的 SSE 一致，返回关闭函数）。

- [ ] **Step 2: 信号中心页 `SignalsView.vue` + 路由 `/signals`（名称 `signals`，权限码 `menu:signals`）**

筛选：类型、买卖点类型、代码、周期、状态、日期范围、最低评分。表格列：首次出现、代码/名称、类型、方向、周期、评分、状态、1 日/5 日收益与超额（来自 `outcomes`）。行点击打开 `SignalDetailDrawer`：显示完整 `payload`（含止损/目标）、全部周期结果、“关闭信号”按钮（需确认）。

- [ ] **Step 3: 预警中心页改造 `AlertsView.vue`**

两个标签：**规则**（表格：名称、股票、条件、类型、启用开关、触发次数、最近触发；操作：编辑、删除、测试、触发记录）与 **站内通知**（列表、单条已读、全部已读）。`RuleDialog.vue`：选择 `rule_type` → 按 `params` 动态渲染输入（阈值、快慢线周期、RSI 周期与上下、买卖点类型多选与最低评分）；股票输入支持单代码或逗号分隔多代码；冷却分钟与单日上限有默认值 240 / 3。

- [ ] **Step 4: 系统页“通知路由”标签 `NotifyRoutesPanel.vue`（仅 `notify:manage` 可见）**

路由表：事件类型（中文）、渠道多选、最低角色下拉、启用开关、保存。渠道状态条：每个渠道名称与“已配置/未配置”，带“发送测试”按钮并显示结果。投递记录表：时间、事件、渠道、目标、状态、错误（最近 100 条，可按状态筛选）。

- [ ] **Step 5: 绩效页“信号口径”标签 `SignalStatsPanel.vue`**

分组维度下拉（类型/周期/评分区间）；表格列：分组、信号数、已评估数、1 日胜率、平均收益、平均超额。

- [ ] **Step 6: 构建验证**

运行：`cd Front && npm run build`
预期：构建成功，无类型错误

- [ ] **Step 7: 提交**

```bash
git add Front/src
git commit -m "前端：信号中心、预警中心、通知路由与信号口径"
```

### Task 14: 联调验收与收尾

**Files:**
- Modify: `CLAUDE.md`（验收记录）、`THIRD_PARTY_NOTICES.md`（补全渠道来源）

- [ ] **Step 1: 全量门禁**

运行：`bash Script/ci_gate.sh`
预期：全部通过

- [ ] **Step 2: 启动服务并做首次回填验收**

启动后端与前端，登录后：打开信号中心 → 信号数量 > 0 且全部为历史信号；站内通知列表为空；系统页“通知路由”的投递记录为空（首次回填不产生任何投递）。

- [ ] **Step 3: 新信号验收**

在 Debug 中对任一股票重算并使其产生新的买卖点（或临时把一条已有买卖点的 `time_key` 改动后重算）；等待不超过 2 分钟，信号中心出现该信号，状态为有效，且“通知路由 → 投递记录”出现一条 `signal.new_bsp` 的 `in_app` 记录。

- [ ] **Step 4: 预警验收**

创建规则“价格上穿 <当前价 × 0.9>”，冷却 0 分钟；点击“测试”显示触发；连续两次执行“测试”不产生触发记录；等待一次盘中轮询后产生 1 条触发记录与 1 条站内通知。再创建“新买卖点（最低评分 80）”，重算一只股票，验证匹配/不匹配时的触发行为。

- [ ] **Step 5: 结果评估验收（用历史数据）**

运行：`python -c "from WebAPI.signals import outcome; print(outcome.evaluate_due('2026-12-05'))"`
预期：`evaluated > 0`；信号中心对应信号的 1/3/5/10 期结果出现，绩效页“信号口径”出现统计行。

- [ ] **Step 6: 记录验收结果并提交**

把 Step 2–5 的实际输出（数量、状态）写入 `CLAUDE.md` 新增小节“Phase 1 验收记录”；任何未通过项如实记录，不写“通过”。

```bash
git add CLAUDE.md THIRD_PARTY_NOTICES.md
git commit -m "文档：Phase 1 验收记录"
```

- [ ] **Step 7: 用 `superpowers:finishing-a-development-branch` 收尾分支**
