# 选股、数据韧性与新闻（Phase 2）实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在 Phase 1 的信号闭环之上，交付多源实时行情、基于已计算股票池的选股器、公告/新闻证据与数据中心页面。

**Architecture:** 新增 `WebAPI/data`（提供者 + 熔断 + 健康表 + 行情门面）、`WebAPI/screening`（策略注册 + 因子 + 运行记录）、`WebAPI/news`（采集 + 去重 + 上下文注入）三个包。行情由 `DataSourceManager` 统一供给，`alerts/quotes.fetch_quotes` 改为其薄封装；选股只读既有信号/形态/策略产出与 DuckDB 日线，不触碰内核写入路径；新闻只作为解释证据，不参与结构计算或信号生成。

**Tech Stack:** Python ≥ 3.11、FastAPI、psycopg2、DuckDB（只读）、pandas、requests、akshare、pytest；Vue 3 + TypeScript。

**Spec:** `docs/superpowers/specs/2026-12-05-stock-analysis-platform-design.md`（D6–D9、§9 Phase 2）
**上一阶段:** `docs/superpowers/plans/2026-12-05-signal-platform-phase0-1.md`（已合并 `5e7a6d0`）

## Global Constraints

- 遵守 `CLAUDE.md`：惰性 DDL（`CREATE TABLE IF NOT EXISTS` + 幂等加列），等价 SQL 同时追加到 `WebAPI/update-win.sql` 与 `WebAPI/update-mac.sql`；不改 `init.sql`。
- 确定性边界不变：结构/信号只由既有内核与 Phase 1 台账产出；LLM 与新闻只做解释；选股策略只读不写引擎表。
- PG 不可用：读接口返回空、写接口 503；不得阻断看盘。
- 时间戳对外统一毫秒整数；股票代码 `sz.000001` 形式；百分比一律以“百分数”表示（非 0–1）。
- 新环境变量：`DATA_QUOTE_TIMEOUT_SECONDS=5`、`DATA_BREAKER_FAILURES=3`、`DATA_BREAKER_SECONDS=300`、`DATA_QUOTE_CACHE_SECONDS=30`、`SCREENING_MAX_UNIVERSE=500`、`SCREENING_TOP_N=50`、`NEWS_FETCH_AT=18:10`、`NEWS_LOOKBACK_DAYS=3`、`NEWS_SEARCH_URL=`、`NEWS_SEARCH_KEY=`、`NEWS_RSS_URLS=`。
- 不新增依赖：HTTP 用 `requests`，RSS 用标准库 `xml.etree.ElementTree`。
- 行情提供者顺序：腾讯 → 新浪 → AkShare；任一接口连续失败 `DATA_BREAKER_FAILURES` 次即熔断 `DATA_BREAKER_SECONDS` 秒，成功后清零。
- 选股股票池固定 `computed`：DuckDB 中已有 `K_DAY/QFQ` 的股票（当前约 49 只）；不做全 A 回填。
- Python 解释器 `./.venv/Scripts/python.exe`；测试 `TEST_PG_DSN=postgresql://postgres:postgres@127.0.0.1:5432/chan`，使用 `pg_conn`/`use_pg` 夹具。
- Phase 2 在 worktree `E:/CodingWork/01csh/chan.py-phase2`（分支 `feat/phase2-screener-data`）进行，从 `5e7a6d0` 起；不推送远端。
- 提交信息用简体中文；沿用 `主题：描述` 格式。

## Review Focus

1. 行情源返回空/超时/字段缺失：预警不得抛异常、不得把缺失字段当 0（Task 2 测试 `test_manager_degrades_when_all_providers_fail`）。
2. 熔断打开后：不得持续打外部接口，冷却到期后只做一次探测并恢复（Task 2 测试 `test_breaker_opens_and_recovers`）。
3. 选股遇到停牌/新股/无日线的股票：跳过并计入 skipped，不得中断整批（Task 4 测试 `test_run_skips_codes_without_bars`）。
4. 选股结果重复推广：同一代码加入同一自选/监控组不得产生重复行或重复监控（Task 5 测试 `test_promote_is_idempotent`）。
5. 新闻去重与编码：同一条公告重复采集只保留一条；GBK/UTF-8 混合不得乱码（Task 6 测试 `test_news_dedup_and_encoding`）。

---

### Task 1: 行情健康表与 DataSourceManager 骨架（腾讯主源）

**Files:**
- Create: `WebAPI/data/__init__.py`、`health_store.py`、`base.py`、`manager.py`、`providers/__init__.py`、`providers/tencent.py`
- Modify: `WebAPI/update-win.sql`、`WebAPI/update-mac.sql`
- Test: `tests/WebAPI/data/test_health_store.py`、`test_manager.py`、`test_tencent.py`

**Interfaces:**
- `health_store`：`ensure_tables()`；`record_success(provider, api_name, latency_ms)`；`record_failure(provider, api_name, error, latency_ms)`；`list_health() -> list[dict]`；`get_health(provider, api_name) -> dict | None`；`reset_breaker(provider, api_name) -> bool`
  - 表 `data_source_health(provider VARCHAR, api_name VARCHAR, last_success_at TIMESTAMPTZ, last_failure_at TIMESTAMPTZ, consecutive_failures INT DEFAULT 0, avg_latency_ms INT, breaker_open_until TIMESTAMPTZ, last_error TEXT, PRIMARY KEY(provider, api_name))`
  - 行字典：`{provider, api_name, last_success_at, last_failure_at, consecutive_failures, avg_latency_ms, breaker_open_until, last_error}`（时间为毫秒或 None）
- `base`：`class ProviderError(Exception)`；`class Provider` 协议/基类，`name: str`，方法 `get_quotes(codes) -> dict[str, dict]`、`get_index_quotes() -> list[dict]`；不实现的能力抛 `ProviderError("unsupported")`
- 行情字典：`{code, name, price, pre_close, open, high, low, volume, amount, change_pct, provider, as_of}`（缺失字段 None；`as_of` 毫秒）
- `manager`：`DataSourceManager(providers: list[Provider] | None = None)`；`get_quotes(codes: list[str]) -> dict[str, dict]`；`get_index_quotes() -> list[dict]`；`health() -> list[dict]`；`reset(provider, api_name) -> bool`
  - 内部：按顺序尝试，成功即返回并 `record_success`；异常/空结果记失败；熔断中的提供者跳过；`get_quotes` 结果缓存 `DATA_QUOTE_CACHE_SECONDS`
  - 模块级单例 `get_manager()` 惰性构造（腾讯优先；后续任务追加新浪/AkShare）
- `providers/tencent`：`TencentProvider`，批量请求 `https://qt.gtimg.cn/q=sz000001,sh600000`（代码去掉点），`requests.get(timeout=...)`，按 GBK 解码，解析 `~` 分隔字段：名称[1]、现价[3]、昨收[4]、今开[5]、成交量[6]（手）、最高[33]、最低[34]、成交额[37]（万元）；`change_pct = (price/pre_close-1)*100`；解析失败的代码从结果中省略；网络/解析异常抛 `ProviderError`

- [ ] **Step 1: 写失败测试**

```python
# tests/WebAPI/data/test_tencent.py
def test_parse_two_codes(monkeypatch):
    body = 'v_sz000001="51~平安银行~000001~11.20~11.00~11.05~123456~...~11.50~10.90~...~~...";'
    monkeypatch.setattr(tencent.requests, "get", lambda *a, **kw: FakeResp(body.encode("gbk")))
    out = TencentProvider().get_quotes(["sz.000001"])
    assert out["sz.000001"]["name"] == "平安银行"
    assert out["sz.000001"]["price"] == 11.20
    assert out["sz.000001"]["change_pct"] == pytest.approx(1.8181, rel=1e-3)
    assert out["sz.000001"]["provider"] == "tencent"
```

（字段位置以真实响应为准：先用 `tests` 里的固定样本串，测试中按 `~` 切分后断言索引；样本串要含至少 38 个字段。）

`test_manager.py`：两个假提供者 A（抛错）、B（返回一条）→ `get_quotes` 返回 B 的结果且 health 中 A 失败、B 成功；两者都失败 → 返回 `{}` 且不抛；缓存生效（第二次不再调用提供者）。

- [ ] **Step 2: 运行确认失败**：`./.venv/Scripts/python.exe -m pytest -q tests/WebAPI/data` → FAIL（ModuleNotFoundError）。
- [ ] **Step 3: 实现** 上述四个模块；`health_store` 用 `_get_pg_conn`（PG 不可用时所有函数静默降级）。
- [ ] **Step 4: 运行确认通过**：`./.venv/Scripts/python.exe -m pytest -q tests/WebAPI/data` → PASS。
- [ ] **Step 5: 追加增量 SQL 并提交**：`git add WebAPI/data WebAPI/update-win.sql WebAPI/update-mac.sql tests/WebAPI/data`；`git commit -m "行情：健康表与多源管理器骨架"`。

### Task 2: 新浪与 AkShare 提供者、熔断与行情门面接入

**Files:**
- Create: `WebAPI/data/providers/sina.py`、`providers/akshare_ext.py`、`WebAPI/routers/data.py`
- Modify: `WebAPI/data/manager.py`（注册顺序与能力）、`WebAPI/alerts/quotes.py`（改为 manager 薄封装）、`WebAPI/app.py`（注册 data 路由）
- Test: `tests/WebAPI/data/test_sina.py`、`test_akshare_ext.py`、`test_breaker.py`、`tests/WebAPI/routers/test_data_api.py`

**Interfaces:**
- `SinaProvider`：`https://hq.sinajs.cn/list=sz000001,sh600000`，请求头 `Referer: https://finance.sina.com.cn`，GBK 解码；字段：名称[0]、今开[1]、昨收[2]、现价[3]、最高[4]、最低[5]、成交量[8]（股）、成交额[9]（元）
- `AkshareProvider`：`get_quotes` 用 `ak.stock_zh_a_spot_em()`（列名以实际为准：代码/名称/最新价/昨收/今开/最高/最低/成交量/成交额），一次性建映射；`get_index_quotes` 用 `ak.stock_zh_index_spot_em(symbol="沪深重要指数")`；`get_sector_ranking` 用 `ak.stock_board_industry_name_em()`（按涨跌幅排序取前 N）；`get_limit_pool(date)` 用 `ak.stock_zt_pool_em(date=YYYYMMDD)`
- `manager.get_quotes` 提供者顺序：`tencent, sina, akshare`；`get_index_quotes`：`akshare, tencent`（腾讯指数代码 `sh000001` 等，若解析复杂可仅 AkShare）
- 熔断：`_is_open(provider, api_name)` 读取健康行 `breaker_open_until`；失败达到阈值时写 `breaker_open_until = now + DATA_BREAKER_SECONDS`；成功清零；冷却后允许一次探测（成功恢复，失败重新打开）
- `alerts/quotes.fetch_quotes(codes)`：保留签名，内部委托 `data.get_manager().get_quotes(codes)`；异常返回 `{}`
- `routers/data.py`（前缀 `/api/data`，`menu:data` 读、管理员写）：`GET /sources/health`；`POST /sources/{provider}/{api_name}/reset-breaker`；`GET /quotes?codes=sz.000001,sh.600000`（返回行情字典与 `provider`）

- [ ] **Step 1: 写失败测试**：新浪解析、AkShare 映射（monkeypatch `akshare` 模块返回固定 DataFrame）、熔断打开/跳过/恢复、`fetch_quotes` 委托（monkeypatch manager）。
- [ ] **Step 2: 运行确认失败**。
- [ ] **Step 3: 实现**；AkShare 调用全部包在 `try/except`，失败抛 `ProviderError`。
- [ ] **Step 4: 运行确认通过**，并跑 `TEST_PG_DSN=... bash Script/ci_gate.sh`。
- [ ] **Step 5: 提交**：`git add WebAPI/data WebAPI/alerts/quotes.py WebAPI/routers/data.py WebAPI/app.py tests/WebAPI/data tests/WebAPI/routers/test_data_api.py`；`git commit -m "行情：新浪与 AkShare 提供者、熔断与数据接口"`。

### Task 3: 选股存储与因子计算

**Files:**
- Create: `WebAPI/screening/__init__.py`、`screener_store.py`、`factors.py`、`strategies.py`
- Modify: `WebAPI/update-win.sql`、`WebAPI/update-mac.sql`
- Test: `tests/WebAPI/screening/test_screener_store.py`、`test_factors.py`、`test_strategies.py`

**Interfaces:**
- `screener_store`：`ensure_tables()`；`create_run(strategy_key, params, universe, as_of, task_run_id=None) -> int | None`；`finish_run(run_id, status, item_count, error=None)`；`get_run(run_id) -> dict | None`；`list_runs(limit=50) -> list[dict]`；`replace_items(run_id, items: list[dict]) -> int`；`list_items(run_id) -> list[dict]`
  - 表 `screening_run(id SERIAL PK, strategy_key VARCHAR, params JSONB, universe VARCHAR, as_of DATE, status VARCHAR, task_run_id INT, item_count INT DEFAULT 0, error TEXT, created_at TIMESTAMPTZ, finished_at TIMESTAMPTZ)`
  - 表 `screening_item(id BIGSERIAL PK, run_id INT REFERENCES screening_run(id) ON DELETE CASCADE, code VARCHAR, name VARCHAR, industries JSONB, price DOUBLE PRECISION, change_pct DOUBLE PRECISION, score DOUBLE PRECISION, reasons JSONB, signal_event_id INT, UNIQUE(run_id, code))`
- `factors`：`load_bars(codes: list[str], days: int = 60) -> dict[str, list[dict]]`：**一次** DuckDB 查询 `WHERE code IN (...) AND kl_type='K_DAY' AND autype='QFQ' AND time_key >= ?`，按 code 分组升序；`compute_ma(closes, n)`；`compute_volume_ratio(volumes, n=5)`；`breakout_flags(bars) -> dict`（20 日最高、5 日均量、最新涨跌幅）
- `strategies`：`STRATEGIES: dict[str, StrategySpec]`，每个 `StrategySpec = {key, name, description, params_schema, evaluate(ctx) -> list[dict]}`；`ctx` 含 `codes, bars, signals`（按需读取）
  - `bsp_fresh`：参数 `{days:int=5, min_score:int=0, types:list[str]|None}`；从 `signal_store.list_events(kind="bsp", date_from=..., min_score=..., page_size=5000)` 取，按 `grade_score` 降序，`score=grade_score`
  - `pattern_pending`：参数 `{min_score:int=60, direction:"buy"|"sell"|"any"}`；取 `pattern_signal` 中 `detail.predict.outcome='pending'` 且 `invalid=false` 的行，`score=score`
  - `strategy_active`：参数 `{states:list[str]|None, is_buy:bool|None}`；取 `strategy_signal` 最新每个 `(task_id, code)` 一行，`score=100`（或 payload 中的评分，若有）
  - `ma_trend`：参数 `{fast=5, mid=10, slow=20}`；条件 `MA_fast > MA_mid > MA_slow` 且 `close > MA_slow`；`score = min(100, 50 + 斜率分)`（斜率 = `(MA_slow[-1]/MA_slow[-6]-1)*100` 映射到 0–50）
  - `volume_breakout`：参数 `{lookback=20, vol_ratio=1.5}`；条件 `close > max(high[-lookback-1:-1])` 且 `volume > vol_ratio * mean(volume[-6:-1])`；`score = 50 + min(50, vol_ratio_actual*10)`
  - 所有策略返回 `[{code, score, reasons: list[str], signal_event_id: int | None}]`
- 硬过滤（在策略外、运行器内）：剔除 ST（`stock_store.exclude_st_codes`）、`price` 不在 `[min_price, max_price]`、`total_mv < min_mv`（亿元）、最近一日 `turnover < min_amount`（万元，DuckDB `kline.turnover`）

- [ ] **Step 1: 写失败测试**：`load_bars` 用临时 DuckDB（`tmp_path`）建 `kline` 表写入两代码各 30 根，断言一次查询返回两组且升序；MA/量比/突破的数值用固定序列手算；每个策略用构造的 `signals`/`bars` 断言命中与评分；ST/价格/市值/成交额过滤各一例。
- [ ] **Step 2: 运行确认失败**。
- [ ] **Step 3: 实现** `screener_store`、`factors`、`strategies`；策略只读，不写任何表。
- [ ] **Step 4: 运行确认通过** + 全量门禁。
- [ ] **Step 5: 追加增量 SQL 并提交**：`git commit -m "选股：运行记录、因子与五个内置策略"`。

### Task 4: 选股运行器与接口

**Files:**
- Create: `WebAPI/screening/runner.py`、`WebAPI/routers/screener.py`（替换 stub）
- Test: `tests/WebAPI/screening/test_runner.py`、`tests/WebAPI/routers/test_screener_api.py`

**Interfaces:**
- `runner.run_run(run_id: int) -> dict`（在 `task_manager.record("screening", ...)` 中执行）：
  1. `codes = stock_store.list_pool_codes(enabled=True, exclude_st=True, exclude_index=True)` 与 DuckDB 已有 `K_DAY/QFQ` 代码取交集，截断 `SCREENING_MAX_UNIVERSE`；
  2. `bars = factors.load_bars(codes)`；无 bars 的代码计入 `skipped`；
  3. 读取策略所需信号（`bsp_fresh` 用 `signal_store.list_events`；`pattern_pending`/`strategy_active` 用各自 store 的分页查询）；
  4. 策略 `evaluate` → 硬过滤 → 按 score 降序 → 取 `SCREENING_TOP_N`；
  5. `replace_items(run_id, items)`、`finish_run(run_id, "succeeded", len(items))`；异常时 `finish_run(..., "failed", str(e))` 并上抛
- 路由（前缀 `/api/screener`，读写均用 `menu:screener`；本期不新增权限码）：
  - `GET /strategies` → `[{key, name, description, params_schema, defaults}]`
  - `POST /runs` 体 `{strategy_key, params?, universe="computed"}` → 建 run，`task_manager.submit("screening", lambda rid: runner.run_run(run_id))`，返回 `{run_id, task_run_id}`；未知策略 → 422
  - `GET /runs?limit=20`；`GET /runs/{id}` → run + items（不存在 404）
  - `POST /runs/{id}/promote` 体 `{target:"watchlist"|"monitor", folder_id?, group_id?, codes?}`：
    - watchlist：`watchlist_store.add_stock(folder_id, code)`，返回 `{added, skipped}`
    - monitor：对每个 code 取最新收盘价为 `entry_price`（无价跳过），`monitor_store.create_monitor(code, "K_DAY", price, today, group_id)`；已存在同 code 同日监控则跳过（`list_monitoring` 检查），返回 `{added, skipped}`
- `app.py` 已注册 screener 路由（Phase 0 已有），无需改注册，只替换文件内容。

- [ ] **Step 1: 写失败测试**：run 跳过无 bars 代码；未知策略 422；promote 幂等（重复调用第二次 `added=0`）；监控重复跳过；无 PG 写 503。
- [ ] **Step 2: 运行确认失败**。
- [ ] **Step 3: 实现**；路由全部 `await asyncio.to_thread(...)` 包装 store 调用；`submit` 前先建 run（PG 不可用 → 503）。
- [ ] **Step 4: 运行确认通过** + 全量门禁。
- [ ] **Step 5: 提交**：`git commit -m "选股：运行器、接口与一键推广"`。

### Task 5: 新闻存储与东财公告采集

**Files:**
- Create: `WebAPI/news/__init__.py`、`news_store.py`、`providers/__init__.py`、`providers/eastmoney.py`、`news_service.py`
- Modify: `WebAPI/update-win.sql`、`WebAPI/update-mac.sql`
- Test: `tests/WebAPI/news/test_news_store.py`、`test_eastmoney.py`、`test_news_service.py`

**Interfaces:**
- `news_store`：`ensure_tables()`；`upsert_items(items: list[dict]) -> int`（`ON CONFLICT (content_hash) DO NOTHING`）；`list_news(code="", source="", date_from="", date_to="", limit=100) -> list[dict]`；`latest_for_codes(codes: list[str], limit=5) -> dict[str, list[dict]]`
  - 表 `news_item(id BIGSERIAL PK, source VARCHAR, market VARCHAR DEFAULT 'cn', code VARCHAR, title VARCHAR, url VARCHAR, published_at TIMESTAMPTZ, summary TEXT, content_hash VARCHAR UNIQUE, raw JSONB DEFAULT '{}', created_at TIMESTAMPTZ DEFAULT NOW())`；索引 `(code, published_at DESC)`、`(published_at DESC)`
  - 行字典时间对外毫秒
- `providers/eastmoney`：`fetch_announcements(date: str, codes: list[str] | None = None) -> list[dict]`，用 `ak.stock_notice_report(symbol="全部", date=YYYYMMDD)`；列名以实际为准（代码/名称/公告标题/公告类型/公告日期/网址），映射到 `{source:"eastmoney", code, title, url, published_at, summary, raw}`；`codes` 非空时过滤；异常抛 `ProviderError`
- `news_service.refresh(codes: list[str] | None = None, days: int = NEWS_LOOKBACK_DAYS) -> dict`：按天抓取公告（默认最近 `days` 天），`content_hash = sha1(f"{source}|{code}|{title}|{url}")`，`upsert_items`，返回 `{fetched, inserted, failed_dates}`；空 DuckDB/PG 不抛
- 采集任务：`WebAPI/tasks/news.py` 的 `run_news_fetch(run_id)`（抓取自选 ∪ 监控 ∪ 近 7 日信号代码）与 `news_loop()`（每日 `NEWS_FETCH_AT`，`NEWS_ENABLED` 默认 "1"）；接入 `app.py` lifespan，取消时清理

- [ ] **Step 1: 写失败测试**：同一 `content_hash` 二次 upsert 不增行；GBK `title` 不崩（monkeypatch akshare 返回含中文的 DataFrame）；`refresh` 对单日失败隔离（`failed_dates` 记录且其他天继续）；`latest_for_codes` 按代码分组、每代码 ≤limit、时间倒序。
- [ ] **Step 2: 运行确认失败**。
- [ ] **Step 3: 实现**；所有 akshare 调用在 try/except，网络异常转 `ProviderError`。
- [ ] **Step 4: 运行确认通过** + 全量门禁。
- [ ] **Step 5: 提交**：`git commit -m "新闻：公告存储、东财采集与每日任务"`。

### Task 6: 可选搜索/RSS、新闻接口与证据注入

**Files:**
- Create: `WebAPI/news/providers/search.py`、`providers/rss.py`、`WebAPI/news/context.py`、`WebAPI/routers/news.py`
- Modify: `WebAPI/news/news_service.py`（合并三类来源）、`WebAPI/routers/qa.py`（追加新闻上下文）、`WebAPI/llm_prompts.py`（归因提示接受新闻）、`WebAPI/routers/monitor.py`（归因传入新闻）、`WebAPI/routers/signals.py`（详情附新闻）、`WebAPI/app.py`（注册 news 路由）
- Test: `tests/WebAPI/news/test_search_rss.py`、`test_context.py`、`tests/WebAPI/routers/test_news_api.py`

**Interfaces:**
- `search.fetch(query: str, limit=10)`：`NEWS_SEARCH_URL`/`NEWS_SEARCH_KEY` 未配置返回 `[]`；POST `{query, count}` + `Authorization: Bearer <key>`，响应取 `results[].{title,url,snippet,published_at}`（兼容 `web.results`），映射为新闻项；异常 → `[]`
- `rss.fetch(url: str, limit=20)`：`requests.get` + `xml.etree.ElementTree.fromstring`，解析 `item/title/link/pubDate/description`；`NEWS_RSS_URLS` 逗号分隔，逐个抓取；异常跳过该源
- `news_service.refresh` 同时调用公告、搜索（仅对有近期信号的代码，查询 `"{name} 公告 新闻"`，每日每代码至多一次）、RSS（全局源）；任何一类失败不影响其他类
- `news/context.build_news_context(code: str, limit: int = 5) -> str`：读取 `latest_for_codes([code], limit)`，输出 `【近期公告与新闻】` + `- YYYY-MM-DD 标题（来源）`；无数据返回空串
- `qa.py`：`prompt = f"{context}\n\n{news_context}\n\n【用户问题】\n{question}"`（news 为空时保持原格式）
- `llm_prompts.build_attribution_prompt(monitor, news=None)`：news 非空时在末尾追加“近期公告与新闻（仅作解释证据，不改变结构判断）”
- `routers/monitor.py` 的 `/analyze` 读取 `latest_for_codes([monitor.code])` 传入
- `GET /api/signals/{id}` 响应增加 `news: list[dict]`（按代码取最近 5 条）
- `routers/news.py`（登录可读）：`GET /api/news?code=&source=&date_from=&date_to=&limit=100`；`POST /api/news/refresh`（`menu:data`）→ 同步调用 `news_service.refresh` 或 `task_manager.record("news_fetch", ...)`，返回汇总

- [ ] **Step 1: 写失败测试**：搜索未配置返回 `[]`；RSS 解析固定 XML；`build_news_context` 有/无数据的两种输出；QA prompt 含新闻标题（构造一条 news）；归因 prompt 追加段；signal 详情带 news。
- [ ] **Step 2: 运行确认失败**。
- [ ] **Step 3: 实现**；所有外部调用有超时（5s）与异常隔离；不得把新闻写进结构上下文。
- [ ] **Step 4: 运行确认通过** + 全量门禁。
- [ ] **Step 5: 提交**：`git commit -m "新闻：搜索/RSS、接口与问答归因证据"`。

### Task 7: 前端选股页（替换 mock）

**Files:**
- Modify: `Front/src/api/modules/screener.ts`、`Front/src/api/types.ts`、`Front/src/views/screener/ScreenerView.vue`、`StrategyDialog.vue`（可改名为 `RunDialog.vue`）、`Front/src/router/routes.ts`（保持 `/screener`，权限 `menu:screener`）
- Test: 构建验证（无前端单测框架）

**Interfaces:**
- `types.ts`：`ScreenerStrategy {key,name,description,params_schema,defaults}`、`ScreenerRun {id,strategy_key,params,universe,as_of,status,task_run_id,item_count,created_at,finished_at}`、`ScreenerItem {code,name,industries,price,change_pct,score,reasons,signal_event_id}`
- `screener.ts`：`getStrategies()`、`createRun(body)`、`getRuns(limit)`、`getRun(id)`、`promoteRun(id, body)`
- 页面：策略下拉（来自后端）+ 参数表单（按 `params_schema` 渲染 number/select/multi-select）+ “运行”按钮；运行后轮询 `GET /runs/{id}`（每 2s，直到 status 非 running/queued，最多 60 次）；结果表（代码/名称/行业/价格/涨跌幅/评分/理由）；“加入自选”（选文件夹）与“加入监控”（选分组）对话框；历史运行列表。
- 删除 mock-only 字段与客户端假进度。

- [ ] **Step 1: 改类型与 API 模块**；`grep` 清理 `Strategy` 旧引用。
- [ ] **Step 2: 重写页面与对话框**。
- [ ] **Step 3: `cd Front && npm run build`** → 通过。
- [ ] **Step 4: 提交**：`git commit -m "前端：选股页对接真实策略与运行结果"`。

### Task 8: 前端数据中心页与信号详情新闻

**Files:**
- Create: `Front/src/api/modules/data.ts`、`Front/src/api/modules/news.ts`、`Front/src/views/data/DataCenterView.vue`
- Modify: `Front/src/api/types.ts`、`Front/src/router/routes.ts`（`/data`，`menu:data`）、`Front/src/components/layout/Topnav.vue`（菜单项）、`Front/src/views/signals/SignalDetailDrawer.vue`（新闻区块）
- Test: 构建验证

**Interfaces:**
- `data.ts`：`getHealth()`、`resetBreaker(provider, api)`、`getQuotes(codes)`
- `news.ts`：`getNews(params)`、`refreshNews()`
- 数据中心：健康表（提供者/接口/连续失败/平均耗时/熔断至/最后错误/复位按钮）；行情预览（输入代码 → 价格/涨跌幅/提供者）；新闻刷新按钮与结果提示。
- 信号详情：抽屉底部“近期公告与新闻”，取 `news` 字段（后端已附）。

- [ ] **Step 1: 类型与 API 模块**。
- [ ] **Step 2: 页面与路由/菜单**。
- [ ] **Step 3: 信号抽屉新闻区块**。
- [ ] **Step 4: 构建**。
- [ ] **Step 5: 提交**：`git commit -m "前端：数据中心与信号新闻"`。

### Task 9: 验收与收尾

**Files:**
- Modify: `CLAUDE.md`（Phase 2 验收记录、环境变量表）、`THIRD_PARTY_NOTICES.md`（如移植了 RSS/搜索解析代码则补声明）

- [ ] **Step 1: 全量门禁** `TEST_PG_DSN=... bash Script/ci_gate.sh` 与前端构建。
- [ ] **Step 2: 只读验收**：启动服务，`GET /api/data/sources/health` 返回三提供者；`GET /api/data/quotes?codes=sz.000001`（若外网可用，记录提供者；不可用则记录失败并标明环境限制）；`GET /api/screener/strategies` 返回五个策略；创建一次 `ma_trend` 运行并等待完成，记录 items 数与耗时；`GET /api/news?limit=5`（可为空）。
- [ ] **Step 3: 幂等验收**：对同一运行执行两次 promote（自选），第二次 `added=0`。
- [ ] **Step 4: 把真实输出写入 `CLAUDE.md`，未执行项如实标注；提交 `文档：Phase 2 验收记录`。

## Self-Review（写完后自查）

- 覆盖 spec §9 Phase 2 的每一项：数据源健康/降级、选股五策略与硬过滤、新闻公告、问答/归因注入、数据中心页。
- 接口命名在任务间一致：`screening_run/item`、`news_item`、`data_source_health`、`ScreenerRun/Item`、`DataSourceManager.get_quotes`。
- 每个 Review Focus 都有对应任务测试。
- 所有外部调用可离线测试（monkeypatch requests/akshare），无真实网络依赖。
