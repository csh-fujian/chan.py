# Phase 2：新数据落库 + 直连 Provider 实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 把情绪、资金、板块、因子四类新数据落成**可回测的日频底座表**（`market_daily` / `sector_daily` / `money_flow_daily` / `factor_daily` 落 DuckDB，`sector_map` 落 PG），让实时快照/股池/板块排行走麦蕊主源、免费源兜底，并把剩余 4 处裸 DuckDB 连接收敛到统一 reader。

**Architecture:** 新增一个**通用 DuckDB store**（`DuckStore`）承载非 `kline` 的日频表——项目目前 DuckDB 只有 `kline` 一张表，`KLineStore` 是 kline 专用（只读模式不建表不迁移），不能套用；新表**绝不塞进 `kline`**（反模式：污染 K 线语义）。采集侧沿用 `Data/` 脚本 + `WebAPI/tasks/eod.py` 子进程范式（DuckDB 单写锁，不在 API 进程内写）；读取侧统一走 `WebAPI/signals/kl_reader.py` 扩出的 reader；实时侧新增 `MairuiProvider` 接入既有 `WebAPI/data/manager.py` 的缓存/熔断门面。

**Tech Stack:** Python 3.11+、requests、DuckDB、psycopg2、pandas、pytest

**Spec:** `调研与需求分析/02-数据接入与落库边界.md`（§5 改造清单）、`调研与需求分析/03-新数据价值与AI策略.md`（§1 新数据清单、§2 分析主题）、`调研与需求分析/04-架构优化.md`（P0-3 统一 reader、§4 表归属、§6 反模式）、`调研与需求分析/05-增强包选型.md`（因子档位）、`调研与需求分析/_raw/实测记录-正式证书.md`

## Global Constraints

- **不得修改** `CChan`/`CBiList`/`CSegListChan`/`CZSList`/`CBSPointList` 计算逻辑。
- **不得把新数据塞进 `kline` 表**（`04-架构优化.md` §6 反模式 1）；新表一律走 `DuckStore`。
- 证书**只从环境变量读取**（`MAIRUI_LICENCE`），**绝不写入代码、日志、测试断言或任何受 git 跟踪的文件**。
- **不高并发**：麦蕊 FAQ 原文「当单 IP 发出多个线程的请求时……服务器返回该异常（503）」（`_raw/faq.txt:115`）；同一证书 60 秒滑动窗口内最多 2 个来源 IP，超出 429/103（`_raw/faq.txt:153`）。所有采集走 `MairuiClient`（内部已串行锁 + `min_interval`）。
- **限频预算**：钻石版标准限流 1 分钟 6000 次（`_raw/hsdata.txt:2591`）；**全市场批量 `/hsrl/ssjy/all/` 文档限 1 次/分钟**（`_raw/hsdata.txt:9477`，packs 页写约 3 次/分钟、实测 ≥2 次/分钟 → **按 1 次/分钟保守设计**）。
- **缺失一律 `None`，不写 `0`**（全项目约定）；取数失败失败开放，不抛到调用方。
- DDL 变更**必须先改对应模块的 `_ensure_tables()` / `ensure_tables()`**，`WebAPI/update-win.sql` 只是变更记录（`CLAUDE.md:153-165`）；`WebAPI/init.sql` 已与实物漂移，**不要据它判断表结构**。
- DuckDB **单写锁**：写只在采集子进程；WebAPI 侧一律 `read_only=True` + 锁自旋。
- 测试**不触网、不连 PG**：麦蕊 HTTP 一律 monkeypatch；只有显式设置 `MAIRUI_LICENCE` / `TEST_PG_DSN` 的用例才允许联网/连库（默认跳过）。
- 每个 Task 结束必须能独立运行测试并提交；全量门禁 `bash Script/ci_gate.sh`（compileall → ruff → pytest）。

## 前置核对（Pre-flight，执行前逐条确认）

Phase 1 只完成了 Task 1–3，以下产物是本阶段的前提，**执行前必须打开文件核对实际签名，不得照抄本计划**：

| 依赖 | 期望形态（Phase 1 计划） | 核对方式 |
|---|---|---|
| `kline.source` 列 | `KLineStore` 惰性 DDL + 只读 `CAST(NULL AS VARCHAR)` 兜底 | 读 `ChanAnalyse/DataAPI/KLineStore.py` 的 `_COLUMNS` / `_LAZY_DDL` / `_select_columns` |
| `autype_for(kl_type)` | `ChanAnalyse/Common/CEnum.py`，分钟级返回 `AUTYPE.NONE` | grep `autype_for` |
| `MairuiClient` | `__init__(licence, base_url="https://api.mairui.club", pro_base_url="https://pro.mairui.club", min_interval=0.05)`、`get(path, params=None, *, pro=False) -> list \| dict`、`MairuiError(message, code=None, retryable=False)` | 读 `ChanAnalyse/DataAPI/mairui_client.py` |
| 交易日历 | Phase 1 Task 9 落 PG；失败开放回退 `exchange_calendars` | 读 `ChanAnalyse/DataAPI/IngestUtil.py` 的 `get_calendar` |
| 灌数 `--source` | Phase 1 Task 7；**若未落地，本阶段采集脚本仍可独立运行**（不依赖 `download_kl`） | 读 `Data/download_kl.py` 参数表 |

> Phase 1 的 `MairuiAPI` 适配器（`CMairui`）**不是本阶段前提**：Phase 2 采集的是日频快照/截面/因子，不走 `CCommonStockApi` 契约。

## Review Focus

1. **板块码口径（✅ 2.0 已裁定）**：`/hibk/gnbk/` 文档示例 `dm=gn_*`（`_raw/hanalyse.txt:10793`），正式证书实测 `BK0812`（`_raw/实测记录-正式证书.md:89`）。**2.0 用东财反查确认 `BK0812` 两边同为「贬值受益」→ 麦蕊 BK 码与东财同源同码**；`sector_daily.sector_code` 直接用 `BK####`，Phase 7 无需映射表（见 `_raw/实测记录-phase2接口.md` §2.4）。
2. **`t` 不是交易日（✅ 2.0 已裁定）**：`/hibk/*`、`/hizj/*` 的 `t` 是「服务器更新时间」，且**两种格式并存**——`2026-12-1115:39:57`（无空格，18 位）与 `2026-12-11 15:00:00`（有空格，19 位）；`/hsstock/history/transaction/` 为纯日期 `2026-12-11`。统一用 `^(\d{4}-\d{2}-\d{2})` 取前缀（见 `_raw/实测记录-phase2接口.md` §2.5）。
3. **市场级字段几乎都不存在**：涨停/跌停/炸板家数要自己 count 股池行；**全市场涨跌家数无现成字段**（唯一带 `up/ping/down` 的 `/ht/nbzj/lxgl/` 是沪深股通分板块口径，`_raw/hanalyse.txt:13935`）→ **2.0 裁定用 `/hsrl/ssjy/all/` 的 `p` vs `yc` 自算，并剔除 `dm` 首位 ∈ {5,1} 的 ETF/LOF/可转债**（7891 条里 2232 条是这类品种，不剔除会失真）；**封成比只有个股级 `vr`**，且 `vr`/`fr` 均为**百分数原值**（不除 100）。任何「字段直接取」的写法都是错的。
4. **历史深度（✅ 2.0 已实测定量）**：
   - 5 个股池**≥ 1500 自然日**（`ztgc/2022-11-02/` 仍 200）→ `market_daily` **可回补数年**（旧稿「约 30 天」被实测推翻）；注意 2024 前 `dm` 带 `sh/sz` 前缀且缺 `fbt/lbt/zbc/tj/lbc`；
   - 板块资金三接口**只有当日快照**（实测 `t` 全为同一时间戳）→ `sector_daily` **不能回补，只能从今天起积累**（**优先级最高，越早开跑越好**）；
   - `/higg/*` 资金排名**只有当日截面** → 主力/散户净流入的历史必须用 `/hsstock/history/transaction/` 自算（实测 **105 字段**，非 73），`st`/`et` 必须成对（单侧 422），单次 ≤365 自然日；主力净额 = **`(zmbddcjzl+zmbtdcjzl) − (zmsddcjzl+zmstdcjzl)`**（`bdm*` 与 `zm*` 是同一笔两侧，不能相加；`jlr*` 系列实测不可用）。
5. **因子计次与历史**：`/factor/batch`（≤50 股 × ≤20 因子，可指定 `trade_date`，**计 10 次**，`_raw/factordata.txt:3956-3959`）是唯一可行的落库路径；`/factor/history` 单股单因子 ≤365 点、计 5 次（`_raw/factordata.txt:4636`）→ 回补 200×85 不可行。**2.0 实测 `/factor/list` = 85 个、11 分类、tier ∈ {free,plus,pro}，pro 档实测可用**；仍须动态拉清单，不硬编码。`/factor/screen` **只认 `>` `<`**，且 `pe_ttm>5` 返回空 items → 5.x 前必须再验。
6. **调用量**：封成比均值要逐股调 `lup/limit`（单股接口）→ 200 只股池可控，全市场不可；板块内涨停聚集要用涨停池 `hy` 或 `sector_map` 聚合，不能逐股取。
7. **`stock_industry` 写入语义冲突**：现有 `upsert_industries(code, industries)` 先 `DELETE FROM stock_industry WHERE code=%s` 再逐条插入（`WebAPI/stock_store.py:741-766`），主键是 `(code, industry_name)`——**多类型（申万/概念/证监会）写入会互相删除**，必须先改语义。
8. **统一 reader 的口径保持**：`screening/factors.py:68-81` 的批量 SQL 用 `TRY_CAST(time_key AS TIMESTAMP)` + 「全库 max(time_key) 减 N 天」作窗口基准，迁移到 reader 时**口径必须逐字保持**（用回归测试钉住），否则选股结果会变。
9. **索引的副作用**：DuckDB 索引会拖慢 `INSERT OR REPLACE`（灌数）。加索引必须实测写入耗时，不能只看查询变快。

---

### Task 2.0: Phase 2 接口实测与口径裁定（🔴 前置阻塞）

> **执行状态（2026-12-13）**：✅ **Step 1–4 全部完成**。
> - Step 1：脚本 `Script/probe_mairui_phase2.py`（37 端点，licence 脱敏），已合入 main（`3f9a4d2` / `6dc29ad`）。
> - Step 2：正式证书实测两轮 —— `--date 2026-12-11`（交易日）**36/37 成功**、`--date 2026-12-13`（周日）31/37（5 个股池 404，验证「非交易日 → 404」语义）。
> - Step 3–4：裁定写入 `_raw/实测记录-phase2接口.md`（8 条口径 + 404/503 语义三分 + 对旧文档的 4 处修正）。
> - **Task 2.2–2.6 解除阻塞**，可按裁定开工。原始输出：`_raw/phase2_probe.json`、`_raw/phase2_probe_20261211.json`（均无证书泄露，已校验）。

**Files:**
- Create: `Script/probe_mairui_phase2.py`（一次性实测脚本，**不进入生产链路**）
- Create: `调研与需求分析/_raw/实测记录-phase2接口.md`（实测记录 + 口径裁定表）
- Reference: `调研与需求分析/_raw/实测记录-正式证书.md`（现有实测只覆盖 instrument / tcalendar / today / 多股 / 全市场批量）

**Interfaces:**
- Consumes: `MairuiClient`（Phase 1 Task 3）
- Produces: 「口径裁定表」（每项：端点 / 实际字段名 / 实际取值样例 / 历史深度 / 限频表现 / 结论），后续 Task 2.2–2.6 的 schema 与采集逻辑**必须以它为准**

**为什么必须先做**：Phase 2 五张表的数据源（5 个股池、`lup/limit`、`lup/auction`、`/hibk/*`、`/hizj/*`、`/higg/*`、`/hszg/*`、`/hslt/sectors*`、`/factor/*`）在两份实测记录里**全部没有实测过**，只有文档依据。下面每一条都可能是文档与实际不符（Phase 1 已遇到 Pro/非 Pro 字段语义相反的先例）。

- [ ] **Step 1: 写实测脚本（只读、串行、脱敏）**

`Script/probe_mairui_phase2.py`：用 `MairuiClient`（`min_interval` 保持默认，**单线程**），逐个端点打一次，把「HTTP 状态 / 返回类型 / 前 2 条记录（**licence 脱敏**）/ 记录数 / 耗时」写进结果 JSON。任一端点异常只记错误不中断。**脚本不得把 `MAIRUI_LICENCE` 写进任何输出文件**（复用 `MairuiClient` 已有的 `_sanitize`）。

必须覆盖的端点清单（分组，逐组限频）：

| 组 | 端点 | 要回答的问题 |
|---|---|---|
| 股池 | `/hslt/ztgc/{date}`、`/hslt/dtgc/{date}`、`/hslt/zbgc/{date}`、`/hslt/qsgc/{date}`、`/hslt/cxgc/{date}` | 字段名是否与文档一致（`lbc`/`zbc`/`zj`/`cje`/`hy`/`tj`）；`hy` 是否真重复 6 次；**回溯深度**（逐日往前试到失败，记录最早可用日期）；盘中/盘后取值差异 |
| 涨跌停表现 | `/hsstock/lup/limit/{code}?st=&et=` | `vr` 封成比 / `fr` 封流比 / `bu` 炸板次数 / `sc` 几板 / `dy` 几天 的**实际字段名与量纲**；`st/et` 历史起点；单股调用耗时 |
| 集合竞价 | `/hsstock/lup/auction/{code}?st=&et=` | `bp` 竞昨比等字段是否存在 |
| 板块资金 | `/hibk/gnbk/`、`/hibk/zjhhy/`、`/hizj/bk/`、`/hizj/zjh/` | **🔴 `dm` 实际取值是 `gn_*` 还是 `BK*`**；记录数（文档 576/496）；`t` 实际格式；`ac3/net3/ra3/ac5/net5/ra5/ac10/net10/ra10` 是否齐全；领涨股三字段名 |
| 个股资金 | `/higg/jlr/`、`/higg/jlrl/`、`/higg/zljlr/`、`/higg/zljlrl/`、`/higg/shzlr/`、`/higg/shjlrl/`、`/hizj/lxlr/`、`/hizj/ggjd/{3\|5\|10\|20}/`、`/hizj/ggzl/` | 排名接口是否含全市场；`zljlr`/`zljlrl`/`shjlr` 字段名；**`/hizj/lxlr/` 的 `ts` 是否可用**（文档演示 URL 为空）；`ggjd` 路径参数到底是不是 3/5/10/20 |
| 资金历史 | `/hsstock/history/transaction/{code}?st=&et=` | 73 字段实际名称；**单侧 `st`/`et` 是否真的 422**；≤365 天是否成立；主力净流入口径 `zmbtdcje+zmbddcje−zmstdcje−zmsddcje` 是否能算 |
| 板块归属 | `/hszg/list/`、`/hszg/gg/{leaf_code}/`、`/hszg/zg/{stock}/`、`/hslt/sectorslist/`、`/hslt/primarylist/`、`/hslt/sectors/{name}/` | 树节点数与 `gn_*` 计数；`isleaf` 语义；`/hslt/sectors/` 的参数是否必须是「一级市场板块名称」；返回是数组还是含 `stocks` 的对象 |
| 因子 | `/factor/list/`、`/factor/categories/`、`/factor/batch/`（POST）、`/factor/screen/`（POST）、`/factor/history/{fid}/{code}/`、`/factor/percentile/{fid}/{code}/` | **实际因子数与 tier 分布**（实测 free 19 / plus 40 / pro 26）；`trade_date` 历史截面是否真可用；batch 的 50×20 上限；「计 N 次」的扣减口径（分钟还是日） |
| 全市场 | `/hsrl/ssjy/all/` | 实际频率上限（连打 3 次看是否 429/503）；响应体积；`pc`/`cje` 字段名 |

- [x] **Step 2: 跑实测（需要证书）** ✅ 2026-12-13

Run: `MAIRUI_LICENCE=<证书> PYTHONPATH=. .venv/Scripts/python.exe Script/probe_mairui_phase2.py --out 调研与需求分析/_raw/phase2_probe.json`
Expected: 每组都有结果或明确错误；**无 503/429 风暴**（若出现立即停手并把 `min_interval` 调大后重跑）
实际：交易日 36/37、周日 31/37，**无 429**；唯一 503 是 `/hsstock/lup/limit/{licence}`（短路由）upstream 不可用。

- [x] **Step 3: 写实测记录 + 口径裁定表** ✅ 见 `_raw/实测记录-phase2接口.md`

`调研与需求分析/_raw/实测记录-phase2接口.md`，每项一行裁定。**必须明确回答的 8 个问题**：

1. `/hibk/gnbk/` 的 `dm` 到底是 `gn_*` 还是 `BK*`？→ **`BK####`，与东财同码（BK0812 双向验证）**；`/hibk/zjhhy/` 实测同样 `BK####`（文档 `hangye_ZC39` 不成立）。§2.4
2. 板块三接口的 `t` 能否映射到交易日？→ **能**，但格式缺空格（`2026-12-1115:39:57`），取前 10 位；数据在 15:40 后为当日最终值。§2.5
3. 5 个股池的实际回溯天数？→ **≥1500 自然日**（2022-11 仍 200）；**非交易日返回 404（确定性，不重试）**；2024 前 `dm` 带 `sh/sz` 前缀需归一化。§2.2/§2.3
4. `lup/limit` 的 `vr` 量纲？→ **百分数原值**；不能用涨停池 `zj/cje` 近似（`zj` 是封单额但无成交额分母的可靠对账），单股重试后稳定。§2.7
5. 全市场涨跌家数？→ **用 `/hsrl/ssjy/all/` 的 `p` vs `yc` 自算**，剔除 `dm` 首位 5/1（ETF/转债，占 28%）。§2.9
6. `/hizj/lxlr/` 的 `ts`？→ **可用，= 连续净流入天数**，但有脏值（max 5562），>1000 置 NULL。§2.11
7. `transaction` 主力净流入口径？→ **`(zmbdd+zmbtd)−(zmsdd+zmstd)`（cjzl）**；`bdm*≡zm*` 两侧不可相加，`jlr*` 不可用。§2.8
8. 因子：实际数与 tier？→ **85 个 / 11 分类 / tier free+plus+pro 全可用**；`trade_date` 历史截面可用；`batch`/`screen` 计 10 次；**`screen` 只认 `>` `<` 且返回可疑**。§2.10

- [x] **Step 4: 提交** ✅ 2026-12-13

```bash
git add 调研与需求分析/_raw/实测记录-phase2接口.md 调研与需求分析/_raw/phase2_probe.json 调研与需求分析/_raw/phase2_probe_20261211.json
git commit -m "调研：Phase 2 麦蕊接口实测与口径裁定（板块码/历史深度/封成比/因子计次）"
# 探针脚本 Script/probe_mairui_phase2.py 已在 main（3f9a4d2）
```

> **门禁**：本任务未完成前，Task 2.2–2.6 的 schema **不得开工**。若裁定结果与本计划假设冲突（尤其板块码、涨跌家数、`lxlr`），先改本计划再继续。

---

### Task 2.1: 通用 DuckDB store（`DuckStore`）

> **执行状态（2026-12-12）**：✅ **已实现**。`tests/DataAPI` 133 passed（基线 124 + 新增 9），`ruff` 通过。代码在 worktree `.worktrees/lane-base`（分支 `lane-base`），**已提交 `3f9a4d2` 并合入 main（合并提交 `6dc29ad`）**。
> 已确认的关键约束：复用 `KLineStore._connect`（含锁自旋）、`read_only` 不建库不建表、表名/`where`/`order_by` 列名白名单、只读写入抛 `RuntimeError`。
> **偏离**：`_TABLES` 按要求留空（真实表由 2.2/2.3/2.4/2.6 注册）；测试用 `monkeypatch.setitem` 注册演示表。

**Files:**
- Create: `ChanAnalyse/DataAPI/DuckStore.py`
- Test: `tests/DataAPI/test_duck_store.py`（新建）

**Interfaces:**
- Consumes: `ChanAnalyse/DataAPI/KLineStore.py` 的 `_connect`（含 30×0.2s 锁自旋）与 `_is_lock_conflict`
- Produces:
  - `class DuckStore`：`__init__(db_path: str, read_only: bool = False)`；context manager
  - `ensure_tables()`——**仅写模式**执行，幂等 `CREATE TABLE IF NOT EXISTS`
  - `upsert(table: str, df: pd.DataFrame) -> int`
  - `query(table: str, where: dict | None = None, order_by: str | None = None) -> pd.DataFrame`
  - `execute(sql: str, params=None) -> list`
  - `_TABLES: dict[str, str]`——**表名白名单**（schema 字符串），`upsert`/`query` 的 `table` 必须在白名单内，否则抛 `ValueError`

**背景**：DuckDB 目前只有 `kline` 一张表；`KLineStore` 是 kline 专用（`_COLUMNS` 写死 12 列、只读模式不建表不迁移）。四张日频表需要各自的列与主键，必须有独立 store。

- [ ] **Step 1: 写失败测试**

```python
def test_ensure_tables_is_idempotent(tmp_db_path): ...
def test_upsert_then_query_roundtrip(tmp_db_path): ...
def test_upsert_is_idempotent_on_primary_key(tmp_db_path): ...
def test_read_only_does_not_create_tables(tmp_db_path): ...
def test_read_only_missing_table_returns_empty_dataframe(tmp_db_path): ...
def test_unknown_table_name_rejected(tmp_db_path): ...
def test_lock_conflict_retries(monkeypatch, tmp_db_path): ...
```

第 4 个：先用**写模式**建一个不含目标表的库，再 `DuckStore(path, read_only=True)` 打开，断言 `SHOW TABLES` 里没有新表且 `query()` 返回空 DataFrame（不抛）。
第 6 个：`upsert("kline; DROP TABLE x", df)` 必须抛 `ValueError`（白名单防注入）。
第 7 个：monkeypatch `KLineStore.duckdb.connect` 第一次抛锁冲突（复用 `tests/WebAPI/test_kline_readonly_lock.py:71-87` 的 `_fail_first_connect` 写法），断言第二次成功。

- [ ] **Step 2: 运行确认失败**

Run: `.venv/Scripts/python.exe -m pytest tests/DataAPI/test_duck_store.py -v`
Expected: FAIL

- [ ] **Step 3: 实现 `DuckStore`**

- 连接：**复用 `KLineStore._connect(db_path, read_only)`**（已含锁自旋与 Windows 中文错误文案匹配），不要复制一份重试逻辑
- `read_only=True` 且文件不存在 → **不建库**，返回空结果（与 `kl_reader._store()` 的处理一致，避免只读路径意外建库）
- `ensure_tables()`：遍历 `_TABLES` 执行 `CREATE TABLE IF NOT EXISTS`；**只读模式直接 return**（不迁移）
- `upsert`：`df.reindex(columns=<该表列>)` + `INSERT OR REPLACE INTO <table> (cols) SELECT cols FROM _upsert_df`（与 `KLineStore.upsert` 同范式）
- `query`：表名白名单校验；`where` 走参数化（`col = ?`），**列名同样白名单校验**；`order_by` 只接受白名单列
- 缺表（只读模式）→ 返回空 DataFrame，列名按 schema 给出

- [ ] **Step 4: 运行确认通过**

Run: `.venv/Scripts/python.exe -m pytest tests/DataAPI/ -v`
Expected: 全部 passed（含 Phase 0/1 已有用例）

- [ ] **Step 5: 提交**

```bash
git add ChanAnalyse/DataAPI/DuckStore.py tests/DataAPI/test_duck_store.py
git commit -m "feat: 新增通用 DuckDB store（表名白名单/幂等建表/只读不迁移/锁自旋复用）"
```

---

### Task 2.2: `market_daily` 表 + 收盘后采集

**Files:**
- Modify: `ChanAnalyse/DataAPI/DuckStore.py`（`_TABLES` 加 `market_daily`）
- Create: `Data/snapshot_market.py`
- Modify: `WebAPI/tasks/eod.py`（`POST_STEPS` 插一步）、`WebAPI/tasks/task_manager.py:24-29`（`PER_KIND_CONCURRENCY` 加键）
- Test: `tests/DataAPI/test_snapshot_market.py`（新建）

**Interfaces:**
- Consumes: `MairuiClient`、`DuckStore`、Task 2.0 裁定
- Produces:
  - `market_daily` 表，主键 `trade_date`
  - `Data/snapshot_market.py --date YYYY-MM-DD [--db-path ...] [--dry-run]`
  - `collect_market_daily(client, trade_date) -> dict`（**纯函数式**：入参 client 与日期，返回一行 dict；取不到的键为 `None`）

**Schema（列语义以 Task 2.0 裁定为准）**：

| 列 | 语义 | 来源 | 缺失时 |
|---|---|---|---|
| `trade_date` | 交易日（PK） | 交易日历映射 | 不写行 |
| `limit_up_count` / `limit_down_count` | 涨停/跌停家数 | **count 股池行** | `None` |
| `broken_count` | 炸板家数 | count 炸板池 | `None` |
| `broken_rate` | 炸板率 = 炸板/(涨停+炸板) | 计算 | 上游缺失则 `None` |
| `max_streak` | 连板高度 | 涨停池 `lbc` 取 max | `None` |
| `seal_ratio_mean` | 封成比均值 | `lup/limit` 逐股 `vr` 聚合（**见下方调用量约束**） | `None` |
| `turnover_total` | 全市场成交额 | 全市场批量 `cje` 求和 | `None` |
| `up_count` / `down_count` / `flat_count` | 涨跌家数 | **Task 2.0 裁定**（无全市场现成字段） | `None` |
| `source` | 数据来源（`mairui`） | 常量 | — |
| `collected_at` | 采集时刻（北京时间字符串） | — | — |

**🔴 调用量约束**：`seal_ratio_mean` 需要逐股调 `/hsstock/lup/limit/{code}`。**本阶段只对「当日涨停池 ∩ 200 只股池」取 `vr`**（上限 200 次/日），并在列语义上写明「股池内涨停股封成比均值」；**不做全市场**。若 Task 2.0 证明 `zj`/`cje` 近似可用，则改用近似并把口径写进 `collected_at` 旁的说明列（避免把近似值当精确值）。

- [ ] **Step 1: 写失败测试**

```python
def test_counts_come_from_pool_rows_not_fields(monkeypatch): ...
def test_max_streak_is_max_of_lbc(monkeypatch): ...
def test_seal_ratio_mean_only_for_pool_stocks(monkeypatch): ...
def test_missing_source_leaves_none_not_zero(monkeypatch): ...
def test_non_trading_day_writes_nothing(monkeypatch): ...
def test_upsert_is_idempotent_for_same_date(monkeypatch, tmp_db_path): ...
```

第 1 个：monkeypatch `MairuiClient.get` 返回 3 行涨停池，断言 `limit_up_count == 3`（证明是 count，不是读字段）。
第 4 个：让全市场批量抛 `MairuiError`，断言 `turnover_total is None` 且**行仍写入**（其他列有值）。
第 5 个：日期为非交易日 → 不写行、不发请求。

- [ ] **Step 2: 运行确认失败**

Run: `.venv/Scripts/python.exe -m pytest tests/DataAPI/test_snapshot_market.py -v`
Expected: FAIL

- [ ] **Step 3: 实现采集与落库**

- `collect_market_daily` 逐子项取数，**每项独立 try/except**（某项失败只丢该项 → `None`），整体不抛
- 涨停/跌停/炸板家数 = `len(池子返回行)`；`max_streak` = `max(行["lbc"])`（字段名以 Task 2.0 为准）
- `trade_date`：股池接口路径带日期，直接用入参；`collected_at` 记实际采集时刻
- 非交易日（`IngestUtil.get_calendar` 判定）→ 直接返回，不发请求
- 落库：`DuckStore(db_path).upsert("market_daily", df)`；**写模式**（采集子进程）
- 脚本参数：`--date`（默认最近交易日）、`--db-path`、`--dry-run`（只打印不落库）

- [ ] **Step 4: 挂进日终链路**

`WebAPI/tasks/eod.py` 的 `POST_STEPS`（`:73-79`，当前顺序 `signal_sync → outcome_eval → alert_eod → market_review`）**在 `market_review` 之前**插入 `("market_snapshot", ...)`，以子进程调 `Data/snapshot_market.py`（复用 `_run_ingest_script` 的 `subprocess.run` 范式，`:220-234`）；`task_manager.PER_KIND_CONCURRENCY`（`:24-29`）加 `"market_snapshot": 1`。单步失败只记日志 + `task.failed`，后续步骤继续（保持现有语义）。

> 时点：股池盘中每 10 分钟更新、板块资金 15:40 更新、因子 16:30 后更新；`EOD_POST_AT` 默认 17:00，满足全部前置。

- [ ] **Step 5: 运行确认通过**

Run: `.venv/Scripts/python.exe -m pytest tests/DataAPI/ tests/WebAPI/tasks -v`
Expected: 全部 passed

- [ ] **Step 6: 小批量真机验证（需要证书）**

Run: `MAIRUI_LICENCE=<证书> PYTHONPATH=. .venv/Scripts/python.exe Data/snapshot_market.py --date <最近交易日> --dry-run`
Expected: 打印一行，涨停家数与公开数据量级一致；再去掉 `--dry-run` 落库并用只读查询核对。

- [ ] **Step 7: 提交**

```bash
git add ChanAnalyse/DataAPI/DuckStore.py Data/snapshot_market.py WebAPI/tasks/eod.py WebAPI/tasks/task_manager.py tests/DataAPI/test_snapshot_market.py
git commit -m "feat: market_daily 每日市场快照落库（股池计数/连板高度/封成比均值）并挂入日终链路"
```

---

### Task 2.3: `sector_daily` 表 + 收盘后采集

**Files:**
- Modify: `ChanAnalyse/DataAPI/DuckStore.py`（`_TABLES` 加 `sector_daily`）
- Create: `Data/snapshot_sector.py`
- Modify: `WebAPI/tasks/eod.py`、`WebAPI/tasks/task_manager.py`
- Test: `tests/DataAPI/test_snapshot_sector.py`（新建）

**Interfaces:**
- Consumes: `MairuiClient`、`DuckStore`、Task 2.0 的**板块码裁定**
- Produces: `sector_daily` 表，主键 `(trade_date, sector_type, sector_code)`；`Data/snapshot_sector.py --date YYYY-MM-DD`

**Schema**：

| 列 | 语义 | 来源 |
|---|---|---|
| `trade_date` | 交易日（**由 `t` + 交易日历映射，不是 `t` 本身**） | `/hibk/*`、`/hizj/*` |
| `sector_type` | `concept` / `csrc_industry` | 接口区分 |
| `sector_code` | **Task 2.0 裁定**（`gn_*` 或 `BK*` / `hangye_*`） | `dm` |
| `sector_name` | 板块名 | `mc` |
| `change_pct` | 当日涨跌幅 | `zdf` |
| `net_inflow` / `net_inflow_rate` | 净流入额/率 | `jlr` / `jlrl` |
| `leader_code` / `leader_name` / `leader_rate` | 领涨股 | `lzgdm` / `lzgmc` / `lzgjlrl` |
| `ac3`/`net3`/`ra3`/`ac5`/`net5`/`ra5`/`ac10`/`net10`/`ra10` | 3/5/10 日涨跌幅与净流入 | `/hizj/bk/`（`/hizj/zjh/`） |
| `source` / `collected_at` | — | — |

**🔴 硬约束**：
- **历史无法回补**：三接口只有当日快照（实测 `t` 全为同一时间戳）→ 脚本**不提供 `--backfill`**，只写当日；阈值类分析必须等积累（骨架已写「先落 1~3 个月再定阈值」）。
- `t` 是服务器更新时间 → `trade_date` 用交易日历把 `t` 的日期部分映射到交易日；若 `t` 落在非交易日，记 warning 并按「最近的前一交易日」落（或跳过，**二选一并写进测试**）。
- 板块内涨停家数**本任务不做**（需 `sector_map` 或涨停池 `hy` 聚合，放到 Phase 4 的涨停聚集轴）。

- [ ] **Step 1: 写失败测试**

```python
def test_trade_date_mapped_from_server_time_not_raw_t(monkeypatch): ...
def test_three_endpoints_merged_into_one_row_per_sector(monkeypatch): ...
def test_non_trading_server_time_maps_to_previous_session(monkeypatch): ...
def test_missing_route_endpoint_leaves_3_5_10_columns_none(monkeypatch): ...
def test_sector_code_kept_verbatim(monkeypatch): ...
def test_no_backfill_flag_exists(): ...
```

第 1 个：让 `t = "2026-12-12 15:39:57"`（周六）→ 断言落库 `trade_date` 是周五而非周六。
第 5 个：断言 `sector_code` 原样保存（不把 `BK0995` 改写成 `gn_*` 或反之）。

- [ ] **Step 2: 运行确认失败**

Run: `.venv/Scripts/python.exe -m pytest tests/DataAPI/test_snapshot_sector.py -v`
Expected: FAIL

- [ ] **Step 3: 实现**

- 依次取 `/hibk/gnbk/`（概念）、`/hibk/zjhhy/`（证监会行业）、`/hizj/bk/`（概念路线图）、`/hizj/zjh/`（行业路线图）；**每接口一次请求**，失败只丢该接口的列
- 以 `(sector_type, sector_code)` 合并两个来源的列（`/hibk/*` 给当日 + 领涨股，`/hizj/*` 给 3/5/10 日）
- `trade_date` 映射逻辑单独成函数并单测
- 落 `DuckStore`（写模式）；挂进 `POST_STEPS`（`sector_snapshot`，在 `market_snapshot` 之后、`market_review` 之前）

- [ ] **Step 4: 运行确认通过**

Run: `.venv/Scripts/python.exe -m pytest tests/DataAPI/ tests/WebAPI/tasks -v`
Expected: 全部 passed

- [ ] **Step 5: 真机验证（需要证书）**

Run: `MAIRUI_LICENCE=<证书> PYTHONPATH=. .venv/Scripts/python.exe Data/snapshot_sector.py --date <最近交易日> --dry-run`
Expected: 概念 576 行 + 行业 496 行量级；`sector_code` 与 Task 2.0 裁定一致；3/5/10 日列有值。

- [ ] **Step 6: 提交**

```bash
git add ChanAnalyse/DataAPI/DuckStore.py Data/snapshot_sector.py WebAPI/tasks/eod.py WebAPI/tasks/task_manager.py tests/DataAPI/test_snapshot_sector.py
git commit -m "feat: sector_daily 每日板块快照落库（当日+3/5/10日涨跌与净流入，trade_date 由服务器时间映射）"
```

---

### Task 2.4: `money_flow_daily` 表 + 采集（含历史回补）

**Files:**
- Modify: `ChanAnalyse/DataAPI/DuckStore.py`（`_TABLES` 加 `money_flow_daily`）
- Create: `Data/snapshot_money_flow.py`
- Modify: `WebAPI/tasks/eod.py`、`WebAPI/tasks/task_manager.py`
- Test: `tests/DataAPI/test_snapshot_money_flow.py`（新建）

**Interfaces:**
- Consumes: `MairuiClient`、`DuckStore`、Task 2.0 裁定（`transaction` 字段名与主力口径、`lxlr` 可用性）
- Produces: `money_flow_daily` 表，主键 `(trade_date, code)`；`Data/snapshot_money_flow.py --date YYYY-MM-DD [--backfill-days N] [--codes-file ...]`

**Schema**：

| 列 | 语义 | 当日来源 | 历史来源 |
|---|---|---|---|
| `trade_date` / `code` | PK | — | — |
| `main_net_inflow` / `main_net_inflow_rate` | 主力净流入额/率 | `/higg/zljlr/`、`/higg/zljlrl/`（全市场截面，1 次/天/接口） | `transaction` 自算（`zmbtdcje+zmbddcje−zmstdcje−zmsddcje`） |
| `retail_net_inflow` / `retail_net_inflow_rate` | 散户净流入额/率 | `/higg/shzlr/`、`/higg/shjlrl/` | `transaction` 自算 |
| `main_streak_days` | 主力连续净流入天数（正=流入，负=流出） | `/hizj/lxlr/` 的 `ts`（**待 Task 2.0 确认**） | 由 `transaction` 序列自算 |
| `raw_main_buy` / `raw_main_sell` | 主力买/卖原始额（便于重算口径） | — | `transaction` |
| `source` / `collected_at` | — | — | — |

**🔴 硬约束**：
- `transaction` 的 `st`/`et` **必须成对**，单侧 422；单次 ≤365 自然日；缺日跳过（`_raw/hsdata.txt:10640-10676`）
- 资金流约 **30 分钟滞后** → 只做日频，**不得用于分钟级择时**（Phase 3/4 的判定也继承这条）
- 历史回补**只对股池**（200 只 × 1 次/区间），不做全市场
- 若 `/hizj/lxlr/` 不可用 → `main_streak_days` 一律由 `transaction` 序列自算（连续同号天数），并在列注释写明口径

- [ ] **Step 1: 写失败测试**

```python
def test_daily_cross_section_uses_ranking_endpoints(monkeypatch): ...
def test_streak_computed_from_series_when_lxlr_unavailable(monkeypatch): ...
def test_backfill_requires_both_st_and_et(monkeypatch): ...
def test_backfill_chunks_by_365_days(monkeypatch): ...
def test_backfill_skips_missing_days(monkeypatch): ...
def test_main_net_formula_matches_manual_calc(monkeypatch): ...
def test_missing_fields_are_none(monkeypatch): ...
```

第 3 个：只传 `st` → 断言不发请求（或发请求后把 422 视为不可回补并记 warning），**不重试**。
第 6 个：构造一行 `transaction`，手算 `zmbtdcje+zmbddcje−zmstdcje−zmsddcje`，断言与实现一致。

- [ ] **Step 2: 运行确认失败**

Run: `.venv/Scripts/python.exe -m pytest tests/DataAPI/test_snapshot_money_flow.py -v`
Expected: FAIL

- [ ] **Step 3: 实现**

- 当日路径：4 个排名接口各 1 次 → 按 `dm` 归一代码（`000001.SZ` → `sz.000001`，**复用 Phase 1 的代码转换**，不要另写一份）
- 历史路径：`--backfill-days N` 对股池逐只调 `transaction`，按 365 天分片，`st`/`et` 成对
- `main_streak_days`：优先 `lxlr`；不可用则由已落库的 `money_flow_daily` 序列或本次回填序列计算
- 落 `DuckStore`；挂进 `POST_STEPS`（`money_flow_snapshot`）

- [ ] **Step 4: 运行确认通过**

Run: `.venv/Scripts/python.exe -m pytest tests/DataAPI/ tests/WebAPI/tasks -v`
Expected: 全部 passed

- [ ] **Step 5: 真机验证（需要证书）**

Run: `MAIRUI_LICENCE=<证书> PYTHONPATH=. .venv/Scripts/python.exe Data/snapshot_money_flow.py --date <最近交易日> --dry-run`
Expected: 截面行数与全市场量级一致；再对 2 只票跑 `--backfill-days 30` 核对主力净流入手算值。

- [ ] **Step 6: 提交**

```bash
git add ChanAnalyse/DataAPI/DuckStore.py Data/snapshot_money_flow.py WebAPI/tasks/eod.py WebAPI/tasks/task_manager.py tests/DataAPI/test_snapshot_money_flow.py
git commit -m "feat: money_flow_daily 个股资金日序列落库（当日截面 + transaction 历史回补）"
```

---

### Task 2.5: `sector_map`（PG，扩展 `stock_industry`）

**Files:**
- Modify: `WebAPI/stock_store.py`（`_ensure_tables()` 加列；`upsert_industries` 改语义）
- Create: `Data/sync_sector_map.py`
- Modify: `WebAPI/update-win.sql`（变更记录）
- Test: `tests/WebAPI/test_sector_map.py`（新建，需 `TEST_PG_DSN`）

**Interfaces:**
- Consumes: `MairuiClient`、现有 `stock_store`（`_get_pg_conn`、`_ensure_tables`、`upsert_industries`）
- Produces:
  - `stock_industry` 扩展列：`sector_type VARCHAR`（`sw1`/`sw2`/`gn`/`csrc`/`region`）、`sector_code VARCHAR`、`source VARCHAR`、`updated_at TIMESTAMPTZ`
  - `upsert_sector_map(rows: list[dict]) -> int`——**按 `(code, sector_type, sector_name)` 幂等**，不再整 code 删除
  - `Data/sync_sector_map.py --kind {tree,constituents,reverse,sw1} [--dry-run]`

**🔴 语义冲突必须先解决**：现有 `upsert_industries(code, industries)`（`WebAPI/stock_store.py:741-766`）先 `DELETE FROM stock_industry WHERE code=%s` 再逐条 `INSERT ... ON CONFLICT (code, industry_name) DO UPDATE`。主键 `(code, industry_name)` 不含类型 → 申万/概念/证监会三类写入会**互相删除**。本任务必须：

1. 惰性 DDL 把主键扩成 `(code, sector_type, industry_name)`（`ALTER TABLE ... DROP CONSTRAINT pk_stock_industry` + 新增唯一约束，**用 `information_schema` 判断的 DO 块保证幂等**）；
2. 保留 `upsert_industries` 的**现有行为**（akshare 行业同步路径 `WebAPI/routers/stocks.py:316` 依赖它），新增 `upsert_sector_map` 走新语义；两者不得互相破坏；
3. `stock_industry` 有 `REFERENCES stock(code) ON DELETE CASCADE`（`WebAPI/init.sql:160`）→ **板块成分股必须先在 `stock` 表存在**，脚本遇到未知 code 记 warning 跳过，不报错。

**采集来源**（每周六更新：树 03:05、成分 11:00）：

| 用途 | 端点 | 产出 |
|---|---|---|
| 树 | `/hszg/list/` | 1464 节点（实测），含 214 个 `gn_*`；`isleaf=1` 才是可查成分的节点 |
| 概念成分 | `/hszg/gg/{leaf_code}/` | `dm/mc/jys` |
| 反向映射 | `/hszg/zg/{stock_code}/` | 该股所属板块 |
| 申万一级成分 | `/hslt/primarylist/` + `/hslt/sectors/{一级市场板块名称}/` | ⚠️ 参数**必须是「一级市场板块名称」**（如 `1000SW1交通运输`），不能传「概念指数」等分类词；返回是含 `stocks` 的对象而非纯数组 |

**已知限制（写进脚本 docstring 与验收）**：`gn_*` 只有 214 个概念，**昇腾等 `.BKZS`-only 概念拿不到成分股**；`.BKZS`（2257 个）与 `gn_*` **两套代码体系不互通**（`_raw/实测记录-正式证书.md:109`）；申万一级**分类与成分可得、K 线 404**。

- [ ] **Step 1: 写失败测试**

```python
def test_ensure_tables_adds_new_columns_idempotently(pg_conn, monkeypatch): ...
def test_upsert_sector_map_keeps_multiple_types_for_same_code(pg_conn, monkeypatch): ...
def test_upsert_sector_map_is_idempotent(pg_conn, monkeypatch): ...
def test_legacy_upsert_industries_behavior_unchanged(pg_conn, monkeypatch): ...
def test_unknown_code_is_skipped_with_warning(monkeypatch, caplog): ...
def test_sectors_endpoint_uses_primary_market_name(monkeypatch): ...
```

第 2 个：同一 `code` 写 `sw1` 与 `gn` 各一条 → 断言两行都在（证明不再互相删除）。
第 4 个：老函数对同一 code 仍表现为「整体替换」（保护 `routers/stocks.py:316` 的既有行为）。

- [ ] **Step 2: 运行确认失败**

Run: `TEST_PG_DSN=<dsn> .venv/Scripts/python.exe -m pytest tests/WebAPI/test_sector_map.py -v`
Expected: FAIL（无 `TEST_PG_DSN` 时 SKIPPED——**此时必须显式设置 DSN 跑一次**）

- [ ] **Step 3: 实现 DDL 与写入**

- `stock_store._ensure_tables()`：加 4 列（`ADD COLUMN IF NOT EXISTS`）+ 主键迁移 DO 块（先查 `information_schema.table_constraints` 判断旧主键是否存在，再 `DROP CONSTRAINT` + `ADD CONSTRAINT ... UNIQUE`）
- 新增 `upsert_sector_map(rows)`：`INSERT ... ON CONFLICT (code, sector_type, industry_name) DO UPDATE SET sector_code/source/updated_at/rank/is_primary`
- **不改** `upsert_industries` 的既有语义
- `Data/sync_sector_map.py`：树 → 成分（按 `isleaf` 逐节点）→ 写 PG；`--dry-run` 打印统计；遇到 `stock` 表里没有的 code 记 warning 跳过

- [ ] **Step 4: 运行确认通过**

Run: `TEST_PG_DSN=<dsn> .venv/Scripts/python.exe -m pytest tests/WebAPI/test_sector_map.py tests/WebAPI/ -q`
Expected: 无新增失败

- [ ] **Step 5: 记录 DDL 变更**

`WebAPI/update-win.sql` 追加（幂等、带执行时间注释）：新列 + 主键迁移 + `CREATE INDEX IF NOT EXISTS idx_si_type ON stock_industry (sector_type, sector_code)`。

- [ ] **Step 6: 真机验证（需要证书 + PG）**

Run: `MAIRUI_LICENCE=<证书> PG_DSN=<dsn> PYTHONPATH=. .venv/Scripts/python.exe Data/sync_sector_map.py --kind tree --dry-run`
Expected: 节点数与 `gn_*` 计数与实测一致（1464 / 214）；再跑 `--kind constituents` 落库并抽查一只票的板块归属。

- [ ] **Step 7: 提交**

```bash
git add WebAPI/stock_store.py Data/sync_sector_map.py WebAPI/update-win.sql tests/WebAPI/test_sector_map.py
git commit -m "feat: sector_map 扩展 stock_industry（多类型归属不再互相覆盖）+ 麦蕊树/成分同步脚本"
```

---

### Task 2.6: `factor_daily` 表 + 收盘后采集

**Files:**
- Modify: `ChanAnalyse/DataAPI/DuckStore.py`（`_TABLES` 加 `factor_daily`）
- Create: `Data/snapshot_factor.py`
- Modify: `WebAPI/tasks/eod.py`、`WebAPI/tasks/task_manager.py`
- Test: `tests/DataAPI/test_snapshot_factor.py`（新建）

**Interfaces:**
- Consumes: `MairuiClient`（`pro=True` 走 `pro.mairui.club`？**以 Task 2.0 实测域名为准**）、`DuckStore`
- Produces: `factor_daily` 表，主键 `(trade_date, code, factor_id)`；`Data/snapshot_factor.py --date YYYY-MM-DD [--codes-file ...] [--backfill-days N] [--factor-ids ...]`

**Schema（长表，不做宽表——因子数会变）**：

| 列 | 语义 |
|---|---|
| `trade_date` / `code` / `factor_id` | PK |
| `value` | 因子值（**缺失存 `None`，不存 0**） |
| `category` | 11 主题之一（`/factor/list` 的 `category`） |
| `tier` | `free` / `plus` / `pro`（`/factor/list` 的 `tier`） |
| `source` / `collected_at` | — |

**🔴 硬约束**：
- **不硬编码因子数量**（文档三处冲突：85 / 77 / 64）→ 每次运行先拉 `/factor/list`（或 `/factor/categories`）拿当前 `factor_id` 与 `tier`
- 落库走 **`/factor/batch`（POST）**：单次 ≤50 股 × ≤20 因子、**计 10 次**、支持 `trade_date` 指定历史截面（`_raw/factordata.txt:3956-3959`）。200 只 × 85 因子 = 17000 值 → **17 次请求/日（计 170 次）**，可接受
- **`/factor/history`（单股单因子 ≤365 点、计 5 次）不用于批量回补**（200×85 需 17000 次）；历史回补只用 `batch` + `trade_date`，且**只回补股池**
- 未加购返回 **403**（`_raw/factordata.txt:102`）→ **整任务跳过 + 记 warning，不重试**（`MairuiClient` 已把 403 映射为 `retryable=False`）
- `north_5d_net` / `north_20d_net` / `north_holding_ratio` **按设计返回空** → 照实存 `None`，不要当 bug 修

- [ ] **Step 1: 写失败测试**

```python
def test_factor_ids_come_from_list_endpoint_not_hardcoded(monkeypatch): ...
def test_batch_chunks_respect_50_codes_x_20_factors(monkeypatch): ...
def test_batch_uses_trade_date_for_backfill(monkeypatch): ...
def test_403_skips_whole_run_without_retry(monkeypatch, caplog): ...
def test_null_factor_value_stored_as_none(monkeypatch, tmp_db_path): ...
def test_north_fields_stay_none(monkeypatch): ...
def test_tier_and_category_persisted(monkeypatch, tmp_db_path): ...
```

第 1 个：让 `/factor/list` 返回 3 个因子 → 断言只请求这 3 个（证明没有写死 85）。
第 2 个：60 只 × 25 因子 → 断言切成 2×2 = 4 次 batch 请求（不超上限）。

- [ ] **Step 2: 运行确认失败**

Run: `.venv/Scripts/python.exe -m pytest tests/DataAPI/test_snapshot_factor.py -v`
Expected: FAIL

- [ ] **Step 3: 实现**

- 步骤：拉 `/factor/list` → 按 `factor_ids` 20 个一组、`codes` 50 个一组切块 → POST `/factor/batch`（带 `trade_date`）→ 展平成 `(trade_date, code, factor_id, value)` → 落 `DuckStore`
- `value` 为 `null` 的因子**仍写行**（`value=None`），便于区分「取到了但为空」与「没请求」
- 403 → 跳过整轮、记 warning、退出码 0（失败开放）
- 挂进 `POST_STEPS`（`factor_snapshot`，在 `market_review` 之前；因子 16:30 后更新，17:00 满足）

- [ ] **Step 4: 运行确认通过**

Run: `.venv/Scripts/python.exe -m pytest tests/DataAPI/ tests/WebAPI/tasks -v`
Expected: 全部 passed

- [ ] **Step 5: 真机验证（需要证书）**

Run: `MAIRUI_LICENCE=<证书> PYTHONPATH=. .venv/Scripts/python.exe Data/snapshot_factor.py --date <最近交易日> --codes-file <股池文件> --dry-run`
Expected: 打印请求次数（应 ≈17）与取值覆盖率；确认 tier 分布与实测（free 19 / plus 40 / pro 26）一致。

- [ ] **Step 6: 提交**

```bash
git add ChanAnalyse/DataAPI/DuckStore.py Data/snapshot_factor.py WebAPI/tasks/eod.py WebAPI/tasks/task_manager.py tests/DataAPI/test_snapshot_factor.py
git commit -m "feat: factor_daily 因子日快照落库（动态因子清单 + batch 50x20 分块 + 403 失败开放）"
```

---

### Task 2.7: `MairuiProvider` 直连 + 回退顺序可配置

**Files:**
- Create: `WebAPI/data/providers/mairui.py`
- Modify: `WebAPI/data/providers/__init__.py`（导出）、`WebAPI/data/manager.py:44-52`（`_API_ORDER` 配置化）、`WebAPI/data/manager.py:127-137`（默认 provider 列表）
- Test: `tests/WebAPI/data/test_mairui_provider.py`（新建）、`tests/WebAPI/data/test_api_order_config.py`（新建）

**Interfaces:**
- Consumes: `WebAPI/data/base.py` 的 `Provider` 协议（`get_quotes` / `get_index_quotes` / `get_sector_ranking` / `get_limit_pool` / `get_breadth`，不支持抛 `ProviderError("unsupported")`）、`MairuiClient`、`providers/_batch.py`（`chunked`）
- Produces:
  - `class MairuiProvider(Provider)`：`name = "mairui"`、`markets = {"cn"}`
  - `_API_ORDER` 改为「默认值 + 环境变量覆盖」（`DATA_API_ORDER` 为 JSON）
  - 建议默认顺序：`quotes: mairui → tencent → sina → akshare`；`sector_ranking: mairui → akshare → tencent`；`limit_pool: mairui → akshare → tencent`；`breadth: mairui → akshare`（**breadth 取决于 Task 2.0 对全市场涨跌家数的裁定**）

**🔴 硬约束**：
- **不得改变 `manager` 的缓存/熔断语义**（30s 行情缓存、60s 广度缓存、连续 3 次故障熔断 300s，`manager.py:36-42`）；所有 `get_*` 仍永不抛异常
- **模块级单例 `MairuiClient`**（licence 从 `MAIRUI_LICENCE` 读；缺失时该 provider 的所有方法抛 `ProviderError("unsupported")`，让门面静默跳过——**不要在构造时抛**）
- `get_quotes` 用 `/hsrl/ssjy_more`（**≤20 只/次**，用 `providers/_batch.py:chunked` 分批）；**不要默认用 `/hsrl/ssjy/all/`**（1 次/分钟、约 1.9 MB）
- 权限类错误（403/101/102，`retryable=False`）→ 抛 `ProviderError(..., counts_for_breaker=True)` 让熔断生效，避免持续打无效请求
- 字段映射必须与免费源**对齐到同一套键**（`code`/`price`/`pct`/`amount`…以 `base.py` 与现有 provider 的返回约定为准），否则上层会拿到不同结构

- [ ] **Step 1: 写失败测试**

```python
def test_provider_implements_protocol_methods(): ...
def test_quotes_chunked_by_20(monkeypatch): ...
def test_missing_licence_makes_all_methods_unsupported(monkeypatch): ...
def test_unsupported_capability_raises_provider_error(monkeypatch): ...
def test_non_retryable_error_counts_for_breaker(monkeypatch): ...
def test_field_keys_match_other_providers(monkeypatch): ...
def test_api_order_reads_env_override(monkeypatch): ...
def test_api_order_defaults_unchanged_when_env_absent(monkeypatch): ...
def test_manager_falls_back_when_mairui_fails(monkeypatch): ...
```

第 6 个：把 `MairuiProvider.get_quotes` 的返回键集合与 `TencentProvider.get_quotes` 对比，断言一致。
第 9 个：让 mairui 抛 `ProviderError` → 断言 `manager.get_quotes` 仍返回腾讯/新浪的结果且不抛。

- [ ] **Step 2: 运行确认失败**

Run: `.venv/Scripts/python.exe -m pytest tests/WebAPI/data/ -v`
Expected: FAIL

- [ ] **Step 3: 实现 provider**

- `MairuiProvider` 五个方法逐一映射（**以 Task 2.0 实测字段为准**）：
  - `get_quotes(codes)` → `/hsrl/ssjy_more`（≤20 分批）
  - `get_index_quotes()` → 麦蕊指数实时接口**待实测**；不可用则 `ProviderError("unsupported")`
  - `get_sector_ranking(limit)` → `/hibk/gnbk/` + `/hibk/zjhhy/`（按涨跌幅排序取前 N）
  - `get_limit_pool(date)` → `/hslt/ztgc/{date}`（字段与 `akshare_ext.py:437-450` 的键对齐：`seal_amount`/`first_seal_time`/`last_seal_time`/`break_count`/`limit_up_stat`/`streak`/`turnover_rate`）
  - `get_breadth()` → **取决于 Task 2.0**；不可用则 `unsupported`
- `_API_ORDER` 配置化：保留模块级默认值；启动时读 `DATA_API_ORDER`（JSON，键同 `_API_ORDER`），解析失败记 warning 并用默认值

- [ ] **Step 4: 运行确认通过**

Run: `.venv/Scripts/python.exe -m pytest tests/WebAPI/data/ tests/WebAPI/ -q`
Expected: 无新增失败（现有 provider 行为不变）

- [ ] **Step 5: 真机验证（需要证书）**

Run: 启动后端（`WECOM_ENABLED=0 EOD_CHAIN_ENABLED=0`），调 `GET /api/...` 中走 `data.manager` 的行情接口，确认走 mairui；再临时 unset `MAIRUI_LICENCE` 确认自动回退免费源且不抛。

- [ ] **Step 6: 提交**

```bash
git add WebAPI/data/providers/mairui.py WebAPI/data/providers/__init__.py WebAPI/data/manager.py tests/WebAPI/data/
git commit -m "feat: MairuiProvider 直连（quotes/板块排行/涨停池）+ 回退顺序配置化"
```

---

### Task 2.8: 统一 DuckDB reader（收敛剩余 4 处裸连接 + 新表读取）

**Files:**
- Modify: `WebAPI/signals/kl_reader.py`（扩成统一 reader）
- Modify: `WebAPI/screening/factors.py:25-34`（`_connect`）、`:48-117`（`load_bars` 改调 reader）
- Modify: `WebAPI/wecom/pushers/market_close.py:36-82`（`_kline_last_timestamp`）
- Modify: `WebAPI/wecom/push_scheduler.py:142-167`（`_duckdb_max_bar_date`）
- Modify: `WebAPI/tasks/eod.py:109-144`（`_list_daily_codes`）
- Test: `tests/WebAPI/signals/test_kl_reader.py`（扩）、`tests/WebAPI/screening/test_factors.py`（保口径）、`tests/WebAPI/test_duckdb_no_bare_connect.py`（新建）

**Interfaces:**
- Consumes: `KLineStore(read_only=True)`、`DuckStore(read_only=True)`
- Produces（`kl_reader` 公开 API，**现有两个函数签名与返回值不变**）：
  - 现有：`daily_bars(code, autype="QFQ", start="", end="") -> list[dict]`、`latest_daily_bar_date() -> str | None`
  - 新增：`load_bars(codes, days=60) -> dict[str, list[dict]]`（批量版，供 `factors`）、`latest_close(codes) -> dict`、`watermark(code=None) -> str | None`
  - 新增（新表读取，Phase 3/4/5 消费）：
    - `market_daily(trade_date) -> dict | None`、`market_daily_series(start, end) -> list[dict]`（**Phase 3.3 的滚动分位窗口要用序列版**）
    - `sector_daily(trade_date, sector_type=None) -> list[dict]`、`sector_daily_series(sector_code, start, end) -> list[dict]`（**Phase 3.4 的连续净流入天数要回溯序列**）
    - `money_flow(code, days) -> list[dict]`
    - `factor_snapshot(codes, factor_ids, trade_date) -> dict`
  - 全部**失败开放**：异常返回空（`[]`/`{}`/`None`），不抛

**现状（已核实）**：`chan_service` / `stock_store` / `kl_reader` 已在 Phase 0 改为只读 `KLineStore`；**仍是裸 `duckdb.connect` 的只有 4 处**：`screening/factors.py:34`、`wecom/pushers/market_close.py:64`、`wecom/push_scheduler.py:151`、`tasks/eod.py:126`。

- [ ] **Step 1: 写失败测试**

```python
def test_no_bare_duckdb_connect_in_app_code(): ...          # grep 断言
def test_load_bars_matches_legacy_factors_output(monkeypatch, tmp_db_path): ...
def test_load_bars_window_uses_global_max_time_key(monkeypatch, tmp_db_path): ...
def test_market_close_watermark_unchanged(monkeypatch, tmp_db_path): ...
def test_push_scheduler_max_bar_date_unchanged(monkeypatch, tmp_db_path): ...
def test_eod_list_daily_codes_unchanged(monkeypatch, tmp_db_path): ...
def test_reader_returns_empty_when_db_missing(monkeypatch): ...
def test_new_table_readers_return_empty_when_table_absent(monkeypatch, tmp_db_path): ...
```

第 1 个：读 `WebAPI/` 下所有 `.py`，断言 `duckdb.connect` 只出现在 `ChanAnalyse/DataAPI/KLineStore.py`（`KLineStore._connect`）与 `DuckStore` 内。
第 2/3 个：**口径保护**——同一批测试数据下，`factors.load_bars` 改造前后输出逐字一致（含 `TRY_CAST` 窗口语义与 `_CALENDAR_BUFFER=2`）。

- [ ] **Step 2: 运行确认失败**

Run: `.venv/Scripts/python.exe -m pytest tests/WebAPI/signals/test_kl_reader.py tests/WebAPI/screening/ tests/WebAPI/test_duckdb_no_bare_connect.py -v`
Expected: FAIL

- [ ] **Step 3: 扩展 reader 并逐处替换**

- `kl_reader` 新增函数**全部走 `KLineStore(DUCKDB_PATH, read_only=True)` / `DuckStore(..., read_only=True)`**，沿用 `_store()` 的「DB 不存在返回 None」守卫
- 4 处调用方**保持函数签名与返回值不变**（Phase 0 教训：改签名会连带 `portfolio/service.py` 等调用方）
- `market_close.py` 保留「优先 `chan_service.kline_last_timestamp`」的现有分支顺序
- 新表 reader 在表不存在时返回空（只读模式不建表）

- [ ] **Step 4: 运行确认通过**

Run: `.venv/Scripts/python.exe -m pytest tests/WebAPI/ -q`
Expected: 无新增失败

- [ ] **Step 5: 跑全量门禁**

Run: `bash Script/ci_gate.sh`
Expected: compileall / ruff / pytest 全绿

- [ ] **Step 6: 提交**

```bash
git add WebAPI/signals/kl_reader.py WebAPI/screening/factors.py WebAPI/wecom/pushers/market_close.py WebAPI/wecom/push_scheduler.py WebAPI/tasks/eod.py tests/WebAPI/
git commit -m "重构：DuckDB 读取收敛到统一 reader（清零剩余 4 处裸连接，口径回归保护）"
```

---

### Task 2.9: `kline` 索引

> **执行状态（2026-12-13）**：✅ **已实测并裁定「建索引」**（`KLineStore._LAZY_INDEXES`，提交 `2a1f1da`）。
>
> **结论经过一次推翻**：先在小库（10 万行）测得「零收益 + 写入退化 14%」，另一轮据此回滚；随后在**生产规模**复现并区分「索引本身」与「ANALYZE 统计信息」：
>
> | 场景 | 无索引 | 有索引 | 有索引+ANALYZE |
> |---|---|---|---|
> | **1205 万行**（200 只 × 250 天日线+分钟）水位 | 2.10 ms | 1.34 ms | 1.48 ms |
> | 　200 只 × 90 天取数 | 25.6 ms | 10.8 ms | 10.3 ms |
> | 　upsert 1 万行 | 102.4 ms | 36.1 ms | 31.4 ms |
> | **1375 万行**（7000 只）水位 | 7.66 ms | 7.02 ms | 7.01 ms |
>
> **裁定**：两种规模下都不劣化，生产规模收益最大 → **保留索引**；「写入退化」只在 10 万行小库出现（毫秒级差异，生产无意义）。完整数据见 `_raw/实测记录-phase2接口.md` §2.13/§2.13.1。小库实测的 `EXPLAIN` 结论不能外推到生产规模。

**Files:**
- Modify: `ChanAnalyse/DataAPI/KLineStore.py`（惰性 DDL 加索引）
- Test: `tests/DataAPI/test_kline_index.py`（新建）

**Interfaces:**
- Consumes: 现有 `_LAZY_DDL` 机制（worktree 版 `KLineStore.py:73-77`）
- Produces: `kline` 上的 `(kl_type, autype, time_key)` 索引（**主键 `(code, kl_type, autype, time_key)` 已由 PRIMARY KEY 覆盖，不重复建**）

**背景**：全库水位查询（`SELECT max(time_key) FROM kline WHERE kl_type='K_DAY' AND autype='QFQ'`）与 `factors.load_bars` 的窗口子查询都不带 `code`，走全表扫。200 只规模（日线约 174 万行 + 分钟约 410 万行）下仍可接受，但索引成本低、收益明确——**前提是实测写入代价**。

- [ ] **Step 1: 写失败测试**

```python
def test_index_created_in_write_mode(tmp_db_path): ...
def test_read_only_does_not_create_index(tmp_db_path): ...
def test_duplicate_index_creation_is_idempotent(tmp_db_path): ...
```

- [ ] **Step 2: 运行确认失败**

Run: `.venv/Scripts/python.exe -m pytest tests/DataAPI/test_kline_index.py -v`
Expected: FAIL

- [ ] **Step 3: 加索引（写模式惰性 DDL）**

在 `KLineStore` 的惰性 DDL 里追加 `CREATE INDEX IF NOT EXISTS idx_kline_type_autype_time ON kline (kl_type, autype, time_key)`；**只读模式不执行**（与 `source` 列的只读兜底一致）。

- [ ] **Step 4: 实测收益与代价（必须记录，不达标就回滚）**

在**测试库**（不是生产库）上分别测：

| 场景 | 指标 |
|---|---|
| 水位查询 | `max(time_key)` 耗时 before/after |
| 批量取 bars | `factors.load_bars(200 codes, days=60)` 耗时 before/after |
| 灌数写入 | `upsert` 1 万行耗时 before/after（**索引会拖慢 `INSERT OR REPLACE`**） |

**判据**：查询收益明显且写入退化 < 30% → 保留；否则**不加索引**，改为在 reader 层加「水位缓存」（TTL 60s）。结论写进测试 docstring 与本步骤的提交信息。

- [ ] **Step 5: 运行确认通过 + 门禁**

Run: `.venv/Scripts/python.exe -m pytest tests/DataAPI/ -v && bash Script/ci_gate.sh`
Expected: 全绿

- [ ] **Step 6: 提交**

```bash
git add ChanAnalyse/DataAPI/KLineStore.py tests/DataAPI/test_kline_index.py
git commit -m "性能：kline 加 (kl_type,autype,time_key) 索引（实测查询/写入耗时对比）"
```

---

## 任务依赖与建议顺序

```
Task 2.0（实测裁定，🔴 阻塞）
   └──→ Task 2.1（DuckStore）
           ├──→ Task 2.2 market_daily ─┐
           ├──→ Task 2.3 sector_daily ─┤
           ├──→ Task 2.4 money_flow   ─┼→ Task 2.8（统一 reader）
           └──→ Task 2.6 factor_daily ─┘        ↑
Task 2.5 sector_map（PG，独立，可与 2.1 并行） ───┘
Task 2.7 MairuiProvider（依赖 2.0 裁定，与落库并行）
Task 2.9 kline 索引（独立，最后做）
```

- Task 2.2/2.3/2.4/2.6 改**不同文件**，可并行；但都改 `DuckStore._TABLES` 与 `tasks/eod.py` 的 `POST_STEPS` → **合并提交前需人工核对这两处**（建议按 2.2 → 2.3 → 2.4 → 2.6 顺序串行，避免 `POST_STEPS` 冲突）。
- Task 2.7 只依赖 2.0 的字段裁定，不依赖落库表。

## 验收标准（Phase 2 整体）

- [ ] `bash Script/ci_gate.sh` 全绿
- [ ] **五张底座表有连续日频数据**：`market_daily`/`sector_daily`/`money_flow_daily`/`factor_daily`（DuckDB）+ `sector_map`（PG，`stock_industry` 扩展列）；连续跑 5 个交易日无空洞（`sector_daily` 只能从上线日起积累，不要求历史）
- [ ] **无口径混写**：新表不进 `kline`；`sector_daily.trade_date` 是交易日而非服务器时间；`money_flow_daily` 只日频
- [ ] **缺失一律 `None`**：任一子项取数失败时该列为 `NULL`，行仍写入；无 `0` 冒充缺失
- [ ] 实时快照/股池/板块排行走麦蕊主源、免费源兜底；**熔断与缓存行为不变**（30s/60s TTL、3 次故障熔断 300s）；unset `MAIRUI_LICENCE` 时自动回退且不抛
- [ ] 全仓 app 代码 `duckdb.connect` 只剩 `KLineStore._connect` / `DuckStore`（grep 断言有用例守）
- [ ] 索引收益与写入代价有实测记录；不达标则已回滚为水位缓存方案
- [ ] 日志、测试、提交信息中**不出现证书字符串**
- [ ] `WebAPI/update-win.sql` 记录了 `stock_industry` 的 DDL 变更（幂等、带时间注释）
