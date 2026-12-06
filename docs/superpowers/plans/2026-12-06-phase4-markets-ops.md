# 多市场行情、任务中心与系统诊断（Phase 4）实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 补齐多市场行情基础（港股/美股报价）、手动灌数、任务中心（SSE）与系统诊断，完成平台化收尾。

**Architecture:** 新增 `WebAPI/markets.py`（市场识别与代码归一），扩展 AkShare 提供者支持港股/美股现价；`/api/data/ingest` 复用 EOD 灌数任务；新增任务中心页与 `/api/system/doctor` 聚合诊断。港股/美股的日线入库与缠论结构计算**不在本期**（见 §13 Q2 与本次裁定 P4-R2），仅打通报价与市场标识。

**Tech Stack:** Python ≥ 3.11、FastAPI、psycopg2、DuckDB、pandas、akshare、pytest；Vue 3 + TypeScript。

**Spec:** `docs/superpowers/specs/2026-12-05-stock-analysis-platform-design.md`（D11、D13、§9 Phase 4）
**上一阶段:** `docs/superpowers/plans/2026-12-06-phase3-portfolio-review-llm.md`（已合并 `e662016`）

## Global Constraints

- 惰性 DDL + 两份 `update-*.sql` 同步；不改 `init.sql`。
- PG 不可用：读空、写 503（`is_available` 探针 + 30s 熔断）；时间戳毫秒。
- 不新增依赖；港股/美股报价只用 AkShare 现有函数。
- 开发/验收样本 8–10 只；不跑全库；不新增真实 LLM 调用。
- 新 env：`HK_US_QUOTE_ENABLED=1`（关闭时港股/美股报价返回空）。
- 权限：任务中心登录可读、取消需 `manage`；诊断 `/system/doctor` 需 `manage`；手动灌数 `menu:data`。
- Phase 4 在 worktree `E:/CodingWork/01csh/chan.py-phase4`（分支 `feat/phase4-markets-ops`）进行，从 `e662016` 起；不推送。
- 测试 `TEST_PG_DSN=postgresql://postgres:postgres@127.0.0.1:5432/chan`；解释器 `./.venv/Scripts/python.exe`；提交信息中文。

## Review Focus

1. 混合市场代码：`sz.000001,hk.00700,us.MSFT` 一次请求，A 股走原路径、港美走 AkShare，互不污染；未知代码被忽略而不是报错（Task 1 测试 `test_mixed_market_quotes`）。
2. 港股/美股报价关闭或源失败：返回空且不影响 A 股结果（Task 1 测试 `test_hk_us_disabled_does_not_affect_cn`）。
3. 手动灌数只允许 DuckDB 已有代码；未知代码 422 且不创建任务（Task 2 测试 `test_manual_ingest_rejects_unknown_code`）。
4. 任务 SSE 断线：页面关闭后取消订阅、不泄漏连接；取消只对 queued 生效（Task 3 测试 `test_task_stream_cleanup`）。
5. 诊断接口任一依赖故障不得 500：每项独立 try/except，返回 `ok=false` 与原因（Task 4 测试 `test_doctor_survives_each_failure`）。

---

### Task 1: 市场识别与港股/美股报价

**Files:**
- Create: `WebAPI/markets.py`
- Modify: `WebAPI/data/providers/akshare_ext.py`、`WebAPI/routers/data.py`（代码上限/市场校验）、`WebAPI/data/base.py`（quote 增 `currency`）
- Test: `tests/WebAPI/test_markets.py`、`tests/WebAPI/data/test_hk_us_quotes.py`

**Interfaces:**
- `markets`：`MARKETS = ("cn","hk","us")`；`detect_market(code) -> str`（`sh./sz./bj.` → cn；`hk.` 或 5 位数字 → hk；`us.` 或纯字母 → us；其它 → cn 兜底）；`normalize_code(code, market=None) -> str`（`00700`→`hk.00700`、`AAPL`→`us.AAPL`、`000001.SZ`→`sz.000001`；非法返回 `""`）；`provider_code(code) -> str`（cn 去前缀，hk 5 位，us 纯字母）；`currency(market) -> "CNY"|"HKD"|"USD"`。
- `AkshareProvider.get_quotes(codes)`：
  - 按市场分组；cn 走现有 `stock_zh_a_spot_em`；hk 走 `stock_hk_spot_em()`（`代码` 5 位 → `hk.` + 5 位）；us 走 `stock_us_spot_em()`（`代码` 形如 `105.MSFT` → `us.MSFT`，取最后一个点后的简称）；
  - 输出与现有行情字典一致，并新增 `currency`；`change_pct` 直接用源列；单位：港美 `volume` 股、`amount` 源币种元；
  - `HK_US_QUOTE_ENABLED` 关闭时港美分组直接返回空；
  - 任一市场源异常不抛给上层：该市场记失败，其他市场照常返回（在 provider 内 try/except + log）。
- `routers/data.py` `/quotes`：`codes` 上限仍 200；非法代码忽略；响应仍为 `{quotes, provider}`（保持不变）。

- [ ] **Step 1: 写失败测试**：detect/normalize 全表（含 `00700`、`AAPL`、`000001.SZ`、`hk.00700`、非法）；混合市场一次调用（fake DataFrames）返回 3 条且 currency 正确；港美关闭只返回 A 股；港美源异常不影响 A 股。
- [ ] **Step 2: 运行确认失败**。
- [ ] **Step 3: 实现** `markets.py` + provider 扩展；不新增 SQL。
- [ ] **Step 4: 聚焦 + 全量门禁**；提交 `行情：市场识别与港股美股报价`。

### Task 2: 手动灌数接口与数据中心按钮

**Files:**
- Modify: `WebAPI/tasks/eod.py`（`_build_ingest_config` 支持指定 codes）、`WebAPI/routers/data.py`、`WebAPI/app.py`（如需）
- Test: `tests/WebAPI/tasks/test_manual_ingest.py`、`tests/WebAPI/routers/test_data_ingest_api.py`
- Frontend: `Front/src/api/modules/data.ts`、`Front/src/views/data/DataCenterView.vue`

**Interfaces:**
- `eod.build_ingest_config(codes: list[str] | None = None) -> str`：`codes` 为空时沿用现有 DuckDB 全量代码；非空时写只含这些代码的临时 JSON（`K_DAY/QFQ`），返回路径；调用方负责删除。
- `POST /api/data/ingest`（`menu:data`，body `{codes?: list[str]}`）：无 PG 或 DuckDB 不可用 → 503；`codes` 与 DuckDB 已有 `K_DAY/QFQ` 代码取交集，未知 → 422 列出；创建 TaskManager 任务 `kl_ingest`（`run_kl_ingest` 带 `params={"codes": [...]}`），返回 `{task_run_id}`；并发时 409（同 kind 已有 running/queued）。
- 前端数据中心健康区增加“手动灌数”按钮：确认框（提示只灌已有股票）、调用、显示 task id 并提示去任务中心查看。

- [ ] **Step 1: 写失败测试**：未知代码 422 且无任务；空 codes 使用全量；任务参数透传；无 PG 503。
- [ ] **Step 2: 实现**；前端 API + 按钮。
- [ ] **Step 3: 聚焦 + 门禁 + 构建**；提交 `数据：手动灌数接口与按钮`。

### Task 3: 任务中心页（SSE）

**Files:**
- Create: `Front/src/views/tasks/TasksView.vue`
- Modify: `Front/src/api/modules/tasks.ts`（如需类型/取消）、`Front/src/api/types.ts`、`Front/src/router/routes.ts`、`Topnav.vue`
- Test: 构建验证

**Interfaces:**
- 路由 `/tasks`（`title:'任务中心'`, `navKey:'tasks'`，登录可见，不设 menu 权限）。
- 页面：状态/类型筛选；表格（id、类型、状态、进度、开始/结束、错误摘要）；SSE 实时更新（`openTaskStream`，页面卸载关闭）；“取消”按钮（仅 queued，`manage`）；刷新。
- 空态/断线提示。

- [ ] **Step 1: 类型/API**；`Step 2: 页面/路由/菜单`；`Step 3: 构建`；`Step 4: 提交` `前端：任务中心`。

### Task 4: 系统诊断接口与面板

**Files:**
- Modify: `WebAPI/routers/system.py`、`Front/src/api/modules/system.ts`、`types.ts`、`SystemView.vue`
- Test: `tests/WebAPI/routers/test_doctor.py`

**Interfaces:**
- `GET /api/system/doctor`（`manage`）→
  ```
  {checked_at(ms), pg:{ok,detail}, duckdb:{ok,latest_bar,detail}, llm:{configured,provider,model},
   data_sources:{ok,detail,items:[{provider,api_name,consecutive_failures,breaker_open_until,last_error}]},
   notify:{ok,channels:[{name,configured}], routes_enabled:int, recent_failed:int},
   tasks:{ok,running:int, recent_failed:int},
   features:{...开关}}
  ```
  每项独立 try/except；失败项 `ok=false` + `detail` 字符串；接口本身始终 200。**实施偏差（已复审确认）**：`data_sources` 最终为 `{ok,detail,items}`，并新增 `features` 段；前端类型与之一致。
- 前端系统页新增“系统诊断”标签（manage）：状态卡 + 各数据源表 + 通知/任务摘要 + 刷新；红/绿标识。

- [ ] **Step 1: 写失败测试**：正常聚合；逐项故障（PG/DuckDB/LLM/data/notify 各 mock 抛错）仍 200 且该项 false；权限 403。
- [ ] **Step 2: 实现 + 前端面板**；`Step 3: 门禁/构建`；`Step 4: 提交` `系统：诊断接口与面板`。

### Task 5（可选，默认不做）: 港股/美股日线与结构计算

**Decision P4-R2:** 本期不实现。原因：`download_kl.py` 仅 BaoStock；港美需新采集器、DuckDB 代码规范、CChan 计算入口与复权口径适配，属独立项目。Task 1 已提供报价基础；后续若需要，单独开阶段。

- [ ] 不在本期创建任务；在 `CLAUDE.md` 与设计文档记一条“港美结构计算未做”。

### Task 6: 验收与收尾

**Files:**
- Modify: `CLAUDE.md`（Phase 4 验收、env 表）、`docs/superpowers/specs/2026-12-05-stock-analysis-platform-design.md`（§13 补 P4 裁定）

- [ ] **Step 1: 全量门禁 + 前端构建**。
- [ ] **Step 2: 10 只样本验收**：
  - `GET /api/data/quotes?codes=sz.000001,hk.00700,us.MSFT`（网络可用则记录 currency/provider；不可用记录失败）；
  - `POST /api/data/ingest {"codes":["sz.000001","sh.600000"]}` → task id；`GET /api/tasks` 可见；不等待其完成（避免长任务），取消或记录状态；
  - `GET /api/tasks/stream` 用脚本读 3 个事件后关闭；
  - `GET /api/system/doctor` 记录各项 ok；
  - 未知代码 422、HK/US 关闭时只返回 A 股。
- [ ] **Step 3: 写 `CLAUDE.md` 验收记录，提交 `文档：Phase 4 验收记录`**；如实记录未执行项。

## Self-Review

- 覆盖 spec D11（报价基础）、D13（任务/诊断）、Phase 4 清单；港美结构计算显式排除（P4-R2）。
- 接口命名一致：`markets.*`、`/api/data/ingest`、`/api/system/doctor`、`TasksView`。
- Review Focus 五项均有任务测试。
- 外部调用可离线测试（fake DataFrames / fake stores）。
