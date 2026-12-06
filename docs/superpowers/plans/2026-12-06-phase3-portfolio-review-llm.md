# 组合持仓、大盘复盘与 LLM 用量（Phase 3）实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [x]`) syntax for tracking.

**Goal:** 在 Phase 2 之上交付手工组合账本与实时估值、每日大盘复盘（含情绪广度与推送）、LLM 用量/成本/预算可视化。

**Architecture:** 新增 `WebAPI/portfolio`（账户/成交/现金/持仓推导 + 估值）、`WebAPI/review`（复盘生成/存储/推送），扩展 `WebAPI/llm_client` 做用量记录与预算闸门，新增 `WebAPI/llm_usage_store`。复盘数据来自 Phase 2 的 `DataSourceManager`（指数/板块/涨停池）与 `news_store`；LLM 只写摘要，不参与任何结构或信号计算。

**Tech Stack:** Python ≥ 3.11、FastAPI、psycopg2、DuckDB（只读）、pandas、requests、pytest；Vue 3 + TypeScript。

**Spec:** `docs/superpowers/specs/2026-12-05-stock-analysis-platform-design.md`（D9、D10、D12、§9 Phase 3）
**上一阶段:** `docs/superpowers/plans/2026-12-06-phase2-screener-data-news.md`（已合并 `e9063e4`）

## Global Constraints

- 惰性 DDL + 两份 `update-*.sql` 同步；不改 `init.sql`。
- PG 不可用：读空、写 503（沿用 `is_available()` 探针模式），连接 `connect_timeout=2`。
- 时间戳对外毫秒整数；股票代码 `sz.000001`；金额单位元，数量股，成本移动加权平均。
- 新闻/LLM 只作解释证据；复盘不得回写结构/信号/形态表。
- 开发与验收使用 8–10 只股票样本，不跑全库。
- 新环境变量：`LLM_MONTHLY_BUDGET=0`（0=不限）、`LLM_PRICE_INPUT_PER_1K=0`、`LLM_PRICE_OUTPUT_PER_1K=0`、`LLM_STREAM_INCLUDE_USAGE=1`、`REVIEW_LLM_ENABLED=1`、`REVIEW_AT`（可选，默认沿用 EOD 链）。
- 权限：读 `menu:portfolio` / `menu:review`；写 `portfolio:manage`；LLM 用量 `/system/llm/usage` 需 `manage`。
- Phase 3 在 worktree `E:/CodingWork/01csh/chan.py-phase3`（分支 `feat/phase3-portfolio-review`）进行，从 `e9063e4` 起；不推送。
- 测试 `TEST_PG_DSN=postgresql://postgres:postgres@127.0.0.1:5432/chan`，解释器 `./.venv/Scripts/python.exe`；提交信息中文 `主题：描述`。

## Review Focus

1. 卖出数量超过持仓：必须 422 且不写入任何成交/持仓（Task 2 测试 `test_sell_exceeding_position_rejected`）。
2. 成本计算：多次买入后卖出，剩余成本与已实现盈亏必须与手算一致（Task 2 测试 `test_weighted_average_and_realized_pnl`）。
3. CSV 导入全有或全无：任一行非法则整批不写，逐行报告错误（Task 3 测试 `test_import_is_all_or_nothing_when_any_row_invalid`）。
4. 复盘无 LLM/无网络：仍生成模板复盘并推送失败可降级，不得抛 500（Task 6 测试 `test_review_without_llm_still_generates`）。
5. LLM 预算用尽：调用被拒绝、不产生供应商请求，并记录一条 blocked 用量（tokens/cost=None、latency=0），供预算看板审计（Task 7 测试 `test_budget_exceeded_blocks_complete_but_records_blocked_attempt`）。

---

### Task 1: 组合存储与持仓推导

**Files:**
- Create: `WebAPI/portfolio/__init__.py`、`portfolio_store.py`、`positions.py`
- Modify: `WebAPI/update-win.sql`、`update-mac.sql`
- Test: `tests/WebAPI/portfolio/test_portfolio_store.py`、`test_positions.py`

**Interfaces:**
- `portfolio_store`：`ensure_tables()`；`is_available()`；账户 `create_account(name, market="cn", base_currency="CNY", initial_cash=0.0) -> dict`、`list_accounts()`、`get_account(id)`、`update_account(id, patch)`、`delete_account(id) -> bool`；现金 `add_cash(account_id, amount, occurred_at, note="") -> dict`、`list_cash(account_id)`、`cash_balance(account_id) -> float`（初始资金 + Σ现金）；成交 `add_trade(account_id, code, side, qty, price, fee, traded_at, signal_event_id=None, note="") -> dict`、`list_trades(account_id, limit=500)`、`delete_trade(trade_id)`；持仓 `replace_positions(account_id, rows)`、`list_positions(account_id)`
  - 表：`portfolio_account(id SERIAL PK, name VARCHAR UNIQUE NOT NULL, market VARCHAR DEFAULT 'cn', base_currency VARCHAR DEFAULT 'CNY', initial_cash DOUBLE DEFAULT 0, created_at TIMESTAMPTZ DEFAULT NOW())`
  - `portfolio_cash(id SERIAL PK, account_id INT REFERENCES portfolio_account(id) ON DELETE CASCADE, amount DOUBLE NOT NULL, occurred_at DATE NOT NULL, note TEXT DEFAULT '', created_at TIMESTAMPTZ DEFAULT NOW())`
  - `portfolio_trade(id SERIAL PK, account_id INT REFERENCES ... CASCADE, code VARCHAR NOT NULL, side VARCHAR NOT NULL CHECK(side IN ('buy','sell')), qty DOUBLE NOT NULL, price DOUBLE NOT NULL, fee DOUBLE DEFAULT 0, traded_at DATE NOT NULL, signal_event_id INT, note TEXT DEFAULT '', created_at TIMESTAMPTZ DEFAULT NOW())`
  - `portfolio_position(id SERIAL PK, account_id INT REFERENCES ... CASCADE, code VARCHAR NOT NULL, qty DOUBLE NOT NULL, avg_cost DOUBLE NOT NULL, realized_pnl DOUBLE DEFAULT 0, updated_at TIMESTAMPTZ DEFAULT NOW(), UNIQUE(account_id, code))`
- `positions.rebuild(account_id, trades: list[dict]) -> list[dict]`：按 `(traded_at, id)` 升序；买入 `avg=(avg*qty+price*q+fee)/(qty+q)`；卖出 `realized+=(price-avg)*q-fee`，`qty-=q`；任一卖出 `q>qty` 抛 `ValueError("卖出数量超过持仓")`；结果行 `{code, qty, avg_cost, realized_pnl}`，qty≤1e-9 的代码删除。
- 精度：数量/价格保留 4 位，金额 2 位；比较用 `1e-9` 容差。

- [x] **Step 1: 写失败测试**：手工序列（买 100@10 费 5，买 100@12 费 5 → avg 11.05；卖 150@13 费 5 → realized≈287.5，剩 50@11.05）；卖出超量抛错；空仓清理。
- [x] **Step 2: 运行确认失败**。
- [x] **Step 3: 实现** store + positions；`is_available` 与 Phase 2 同形。
- [x] **Step 4: 运行确认通过** + 全量门禁。
- [x] **Step 5: 追加 SQL 并提交**：`git commit -m "组合：账户、成交与持仓推导"`。

### Task 2: 组合服务与接口

**Files:**
- Create: `WebAPI/portfolio/service.py`、`WebAPI/routers/portfolio.py`
- Modify: `WebAPI/app.py`（注册）、`WebAPI/update-*.sql`（如需）
- Test: `tests/WebAPI/portfolio/test_service.py`、`tests/WebAPI/routers/test_portfolio_api.py`

**Interfaces:**
- `service.rebuild_positions(account_id) -> list[dict]`：读 trades → `positions.rebuild` → `replace_positions`；卖出超量 → `ValueError`（路由 422）。
- `service.valuations(account_id) -> dict`：持仓 + 行情（`data.get_manager().get_quotes(codes)`，缺失回退 `stock_store._get_latest_close_from_duckdb`），每行 `{code,name,qty,avg_cost,price,cost_value,market_value,unrealized_pnl,pnl_pct,day_change_pct,weight,price_source}`；账户 `{cash, market_value, total_assets, total_pnl, realized_pnl, position_count}`。
- 路由（前缀 `/api/portfolio`，读 `menu:portfolio`，写 `portfolio:manage`）：
  - `GET/POST /accounts`、`PUT/DELETE /accounts/{id}`
  - `GET /accounts/{id}/trades`、`POST /accounts/{id}/trades`、`DELETE /trades/{id}`
  - `GET /accounts/{id}/positions` → `{positions, summary}`
  - `POST /accounts/{id}/cash`；`GET /accounts/{id}/cash`
  - 所有 store/行情调用 `asyncio.to_thread`；无 PG 读空、写 503。
- 成交创建校验：`side∈{buy,sell}`、`qty>0`、`price>0`、`fee>=0`、`traded_at` 合法、`code` 归一（`data.providers._batch` 或本地映射）；卖出超量 → 422 且无写入（先模拟再插入）。

- [x] **Step 1: 写失败测试**：卖出超量 422 且 trade 未插入；估值在位（fake manager）与回退（无行情）两种；summary 汇总正确；无 PG 写 503。
- [x] **Step 2: 运行确认失败**。
- [x] **Step 3: 实现** service + router + app 注册。
- [x] **Step 4: 运行确认通过** + 门禁。
- [x] **Step 5: 提交**：`git commit -m "组合：估值、接口与校验"`。

### Task 3: 组合 CSV 导入与前端页

**Files:**
- Create: `WebAPI/portfolio/import_csv.py`、`Front/src/api/modules/portfolio.ts`、`Front/src/views/portfolio/PortfolioView.vue`、`TradeDialog.vue`、`ImportDialog.vue`
- Modify: `WebAPI/routers/portfolio.py`（import 端点）、`Front/src/api/types.ts`、`Front/src/router/routes.ts`、`Topnav.vue`
- Test: `tests/WebAPI/portfolio/test_import_csv.py`

**Interfaces:**
- `import_csv.parse(text: str) -> {rows: list[dict], errors: list[{line, message}]}`：支持逗号/制表符；表头 `date,code,side,qty,price,fee,note`（顺序固定，大小写不敏感）；日期 `YYYY-MM-DD`/`YYYY/MM/DD`；side 中文“买/卖”或 buy/sell；跳过空行；编码由调用方处理。
- `POST /api/portfolio/accounts/{id}/import` body `{csv: str, dry_run?: bool, import_id?: str}` → `{valid, errors, imported, dry_run}`；`dry_run` 只校验；任一行非法（含卖出超量）则整批不写（全有或全无），逐行报告错误；单次上限 1000 行；`import_id` 幂等（同 id 同内容重放返回 `duplicate`，不同内容 409）。
- 前端：账户选择/新建；summary 卡片（总资产/市值/现金/总盈亏）；持仓表（代码/名称/数量/成本/现价/市值/浮盈/权重）；成交表 + 新增成交对话框；导入对话框（粘贴 CSV 或选择文件读文本，预校验展示错误，再导入）；现金存取对话框。
- 路由 `/portfolio`（`menu:portfolio`, navKey `portfolio`）+ 菜单。

- [x] **Step 1: 写失败测试**：合法/非法行、中文 side、部分失败、dry_run 不写。
- [x] **Step 2: 实现 import + 端点**；前端 API/类型/页面/路由。
- [x] **Step 3: `cd Front && npm run build` 通过**；后端聚焦 + 门禁。
- [x] **Step 4: 提交**：`git commit -m "组合：CSV 导入与持仓页面"`。

### Task 4: 复盘存储与市场广度

**Files:**
- Create: `WebAPI/review/__init__.py`、`review_store.py`、`breadth.py`
- Modify: `WebAPI/data/base.py`、`manager.py`、`providers/akshare_ext.py`（广度能力）、`WebAPI/update-*.sql`
- Test: `tests/WebAPI/review/test_review_store.py`、`test_breadth.py`、`tests/WebAPI/data/test_breadth.py`

**Interfaces:**
- `review_store`：`ensure_tables()`；`upsert_review(trade_date, market, payload, markdown, llm_used) -> dict`（唯一 `(trade_date,market)` 覆盖）；`get_review(trade_date, market="cn")`；`list_reviews(from="", to="", market="cn", limit=60)`；`upsert_sentiment(trade_date, market, breadth) -> dict`；`get_sentiment(trade_date, market="cn")`。
  - `market_review(id SERIAL PK, trade_date DATE, market VARCHAR DEFAULT 'cn', payload JSONB, markdown TEXT, llm_used BOOL DEFAULT FALSE, created_at TIMESTAMPTZ, UNIQUE(trade_date,market))`
  - `market_sentiment_snapshot(trade_date DATE, market VARCHAR DEFAULT 'cn', breadth JSONB, updated_at TIMESTAMPTZ, PRIMARY KEY(trade_date,market))`
- `breadth.compute(spot_rows: list[dict]) -> dict`：`up, down, flat, limit_up, limit_down, total, up_ratio, median_change_pct, total_amount`；涨停阈值 `change_pct >= 9.8`，跌停 `<= -9.8`；空输入返回全 0/None。
- `DataSourceManager.get_breadth() -> dict`：仅 AkShare 支持（`ak.stock_zh_a_spot_em()` 全市场），其它 unsupported；失败返回 `{}`，不抛；结果可缓存 60s。
- `AkshareProvider.get_breadth()`：取全市场快照，挑 `最新价/涨跌幅/成交额` 列，过滤无效行，调用 `breadth.compute`。

- [x] **Step 1: 写失败测试**：广度计算固定样本（含涨停跌停/空表）；store upsert 覆盖与查询；manager 不支持/失败降级。
- [x] **Step 2: 实现**；SQL 两处。
- [x] **Step 3: 聚焦 + 门禁**；提交 `复盘：存储与市场广度`。

### Task 5: 复盘生成、LLM 摘要与推送

**Files:**
- Create: `WebAPI/review/service.py`、`WebAPI/routers/review.py`
- Modify: `WebAPI/tasks/eod.py`（POST_STEPS 追加）、`WebAPI/app.py`（路由注册）、`WebAPI/llm_prompts.py`（复盘提示）
- Test: `tests/WebAPI/review/test_service.py`、`tests/WebAPI/routers/test_review_api.py`、`tests/WebAPI/tasks/test_eod_review.py`

**Interfaces:**
- `service.generate(trade_date=None, market="cn", use_llm=None) -> dict`：
  - 指数：`manager.get_index_quotes()`，挑上证/深成/创业板/科创50/沪深300（按名称包含匹配），保留 `{name,price,change_pct}`；
  - 广度：`manager.get_breadth()`；涨停池：`manager.get_limit_pool(trade_date)` 取前 10；板块：`manager.get_sector_ranking(limit=20)` 取涨幅前 5/后 5；新闻：`news_store.list_news(limit=10)`（全局）；
  - `payload` 存上述结构；`markdown` 先由模板生成（标题/指数行/广度/涨停/板块/新闻）；
  - LLM：`REVIEW_LLM_ENABLED` 且 `use_llm is not False` 时调用 `llm_client.complete(..., scene="review")`，把摘要追加到 markdown；LLM 不可用/预算不足 → 保持模板并 `llm_used=False`；
  - `upsert_review` + `upsert_sentiment`；`notifier.notify(Message("review.daily", ...))`，正文为 markdown 前 2000 字符；推送失败不影响返回；
  - 返回 `{trade_date, market, markdown, llm_used, pushed}`。
- EOD：`POST_STEPS` 追加 `("market_review", lambda today: service.generate(today))`（在 `alert_eod` 之后）。
- 路由（`/api/review`，读 `menu:review`，生成 `menu:review`）：`GET /latest?market=cn`、`GET /?from=&to=&market=&limit=`、`POST /generate {date?, use_llm?}`（同步 `task_manager.record("market_review", ...)`）。
- LLM 提示：`build_review_prompt(payload) -> (system, prompt)`，要求“只解释数据、不给买卖建议、200 字以内”。

- [x] **Step 1: 写失败测试**：无 LLM 仍生成/推送（fake notifier）；LLM 失败降级；payload 字段齐全；EOD 步骤调用一次；API 404/200。
- [x] **Step 2: 实现** service/router/EOD 追加/提示。
- [x] **Step 3: 聚焦 + 门禁**；提交 `复盘：生成、LLM 摘要与每日推送`。

### Task 6: 前端复盘页

**Files:**
- Create: `Front/src/api/modules/review.ts`、`Front/src/views/review/ReviewView.vue`
- Modify: `Front/src/api/types.ts`、`Front/src/router/routes.ts`、`Topnav.vue`
- Test: 构建验证

**Interfaces:**
- `review.ts`：`getLatest(market)`、`listReviews(params)`、`generateReview(body)`。
- 页面：日期选择（默认最新）；指数卡片；广度条（涨/跌/平、涨停/跌停、成交额）；涨停池表（代码/名称/涨幅/封单/连板）；板块前 5/后 5；新闻列表；复盘正文（`white-space: pre-wrap`，不渲染 HTML）；“生成复盘”按钮（确认后调用并刷新）；历史日期下拉。
- 路由 `/review`（`menu:review`, navKey `review`）+ 菜单。

- [x] **Step 1: 类型/API**；`Step 2: 页面/路由`；`Step 3: 构建`；`Step 4: 提交` `前端：大盘复盘页`。

### Task 7: LLM 用量存储与客户端计量

**Files:**
- Create: `WebAPI/llm_usage_store.py`
- Modify: `WebAPI/llm_client.py`（scene/usage/budget）、`WebAPI/llm_store.py`（如需暴露 provider name）、`WebAPI/config.py`、`WebAPI/update-*.sql`
- Test: `tests/WebAPI/test_llm_usage.py`、`tests/WebAPI/test_llm_budget.py`

**Interfaces:**
- 表 `llm_usage(id BIGSERIAL PK, scene VARCHAR, provider VARCHAR, model VARCHAR, prompt_tokens INT, completion_tokens INT, latency_ms INT, cost DOUBLE, created_at TIMESTAMPTZ DEFAULT NOW())`；索引 `(created_at DESC)`、`(scene, created_at DESC)`。
- `llm_usage_store.record(scene, provider, model, prompt_tokens, completion_tokens, latency_ms, cost) -> dict`（PG 不可用静默）；`month_summary(month: str) -> {total_cost, total_calls, by_scene: [...], by_model: [...]}`；`list_usage(month="", scene="", limit=200)`；`month_cost(month) -> float`；`budget_exceeded() -> bool`（`LLM_MONTHLY_BUDGET<=0` → False）。
- `llm_client.complete(..., scene: str | None = None)` 与 `complete_stream(..., scene=None)`：请求前检查预算（超限抛 `LLMError("LLM 月度预算已用尽")` 并记录 blocked 用量）；响应 `usage` 存在时计算 cost（按 `LLM_PRICE_*`），`finally` 记录 latency；流式默认带 `stream_options={"include_usage": true}`（`LLM_STREAM_INCLUDE_USAGE=0` 关闭，供应商 400 不支持时自动去掉重试一次），无 usage 时按 4 字符≈1 token 估算，保证流式成本可计入预算。`llm_client.chat/chat_stream` 同样透传 scene（agent 路径 scene="agent"）。
- 调用点补 scene：`qa`、`attribution`、`review`、`test`（system 测试记为 `test`）、`agent`。
- 配置：`config.py` 增加 `LLM_MONTHLY_BUDGET`、`LLM_PRICE_INPUT_PER_1K`、`LLM_PRICE_OUTPUT_PER_1K` 的容错读取。

- [x] **Step 1: 写失败测试**：预算超限不发请求；usage 缺失也记一条（tokens None）；cost 计算；月汇总按 scene/model。
- [x] **Step 2: 实现**；SQL 两处。
- [x] **Step 3: 聚焦 + 门禁**；提交 `LLM：用量记录、成本与预算闸门`。

### Task 8: 系统页 LLM 用量与预算展示

**Files:**
- Modify: `WebAPI/routers/system.py`、`Front/src/api/modules/system.ts`、`Front/src/api/types.ts`、`Front/src/views/system/SystemView.vue`（新增标签/面板）
- Test: `tests/WebAPI/routers/test_llm_usage_api.py`

**Interfaces:**
- `GET /api/system/llm/usage?month=YYYY-MM&scene=&limit=100`（`manage`）→ `{month, items, summary}`；`GET /api/system/llm/usage/summary?month=` → `{month, total_cost,total_calls,by_scene,by_model}`；`GET /api/system/llm/budget` → `{month, cost, budget, exceeded}`。
- 前端：系统页新增「LLM 用量」标签（`manage`）：卡片（本月费用/调用数/预算/是否超限）、按场景与按模型表、最近调用表（时间/场景/模型/tokens/耗时/费用）。

- [x] **Step 1: 路由 + 测试**；`Step 2: 前端面板/类型/构建`；`Step 3: 提交` `前端：LLM 用量与预算`。

### Task 9: 验收与收尾

**Files:**
- Modify: `CLAUDE.md`（Phase 3 验收、环境变量表）、`docs/superpowers/plans/2026-12-06-phase3-portfolio-review-llm.md`（如接受偏差）

- [x] **Step 1: 全量门禁 + 前端构建**。
- [x] **Step 2: 10 只样本验收**：
  - 创建临时账户（初始资金 100000），导入 3–5 条成交（含一次卖出），查持仓/估值/汇总，删除成交后重算，最后删除账户；
  - `POST /api/review/generate` 生成当日复盘（行情/新闻网络可能失败，记录实际），查 `GET /latest`；
  - 触发一次 LLM 调用（QA 或复盘），查用量记录与月度汇总；设 `LLM_MONTHLY_BUDGET=0.0001` 验证预算拦截（在独立进程/临时环境中，避免污染真实配置）；
  - 记录所有输出，不虚构。
- [x] **Step 3: 写 `CLAUDE.md` 验收记录，提交 `文档：Phase 3 验收记录`**。

**Task 9 执行偏差（已接受）**：按用户约束「避免真实 LLM 费用」，Step 2 的「触发一次真实 LLM 调用」与「临时 `LLM_MONTHLY_BUDGET=0.0001` 验证拦截」未执行；复盘以 `use_llm=false` 生成，预算拦截改由已通过的 `tests/WebAPI/test_llm_usage.py::test_budget_exceeded_blocks_complete_but_records_blocked_attempt` / `test_llm_budget.py` 覆盖。复盘指数/广度/涨停/板块/新闻按要求以空返回占位（不联网、不跑新闻抓取），真实网络数据留待手工验收。

## Self-Review

- 覆盖 spec D9/D10/D12：账户/成交/持仓/估值、复盘（指数/广度/涨停/板块/新闻/LLM）、LLM 用量/成本/预算。
- 接口命名跨任务一致：`portfolio_*`、`market_review`、`llm_usage`、`review.generate`。
- Review Focus 五项均有对应任务测试。
- 所有外部调用可离线测试（fake manager/llm/notifier）；无真实网络依赖。
