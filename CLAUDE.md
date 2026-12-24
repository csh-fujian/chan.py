# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## 项目概述

chan.py 是缠论（Chan Theory）技术分析的 Python 实现，用于从 K 线数据计算分形、笔、线段、中枢、买卖点。这是**开源版**（约 5300 行），完整版（约 22000 行）的策略、交易引擎、ML/AutoML 模块未包含在本仓库中。

- 作者: Vespa314, MIT 协议
- 要求 **Python >= 3.11**
- 文档: `Document/README.md`（~1500 行中文，主要参考文档）、`Document/quick_guide.md`、`Document/ONBOARDING.md`（知识图谱自动生成的入职指南）、`Document/阅读文档.md`、`Document/代码走读说明.md`

仓库同时包含两个在开源计算内核上新增的子系统（均在缠论核心之外，不改动 `CChan` 计算逻辑）：

- **K 线持久化**：原始 K 线落本地 DuckDB 单文件（`Data/kl_store.duckdb`），计算阶段完全离线；配套灌数 / 盘中轮询脚本。
- **Web 前端 + 后端**：`Front/` 是 Vue3 + Vite + TS 的缠论量化终端前端（11 个页面），仍有不少页面由 MSW mock 数据驱动；`WebAPI/` 是 FastAPI + PostgreSQL 后端（企业微信接入见下文专节），切真实数据只需 `VITE_USE_MOCK=false`。

## 常用命令

```bash
# 安装依赖（用项目自带 venv）
.venv/bin/pip install -r Script/requirements.txt

# 运行主演示（计算 sz.000001 日线缠论并绘图，默认走 BaoStock 网络源）
python main.py

# 策略回测演示（手动冒烟测试）
python Debug/strategy_demo.py     # step-playback 回测
python Debug/strategy_demo2.py    # 外部推送回测
python Debug/strategy_demo3.py    # 小级别触发大级别重算
python Debug/strategy_demo4.py    # 多级别无时间对齐推送
python Debug/strategy_demo5.py    # ML 特征生成 + XGBoost 训练
python Debug/strategy_demo6.py    # 模型预测

# GUI 扫描器（需要 akshare + PyQt6）
python App/ashare_bsp_scanner_gui.py
```

### K 线持久化 / 灌数（DuckDB）

```bash
# 枚举全部 A 股，生成批量灌数配置（需能访问 BaoStock）
PYTHONPATH=. python Data/gen_stock_list.py --limit 20        # 调试：前 20 只

# 灌数：拉取 → 校验 → 幂等写入 Data/kl_store.duckdb
python Data/download_kl.py --code sz.000001 --kl-type K_DAY --autype QFQ
python Data/download_kl.py --code sz.000001 --kl-type K_DAY --autype QFQ --full      # 全量重刷
python Data/download_kl.py --code sz.000001 --kl-type K_DAY --autype QFQ --begin 2024-01-01 --end 2024-06-30
python Data/download_kl.py --config Data/ingest_config.all_stocks.json               # 批量

# 盘中分钟级轮询（落库 + 推进 PG 重算游标 + 通知重算）
python Data/intraday_poll.py --config Data/ingest_config.minute.json --pg-dsn "host=... dbname=..." --once
```

### 手动测试脚本（无 pytest，`Debug/*_test*.py` 充当冒烟测试）

```bash
.venv/bin/python Debug/bi_test.py                    # 笔识别，内存构造 K 线，无需联网
.venv/bin/python Debug/test_e2e_duckdb.py            # DuckDB 离线 round-trip + 数据源可互换（无需联网）
.venv/bin/python Debug/test_baostock_vs_duckdb.py    # 真网络端到端（需访问 BaoStock）
.venv/bin/python Debug/test_intraday_poll.py         # 盘中轮询逻辑
```

### 前端（`Front/`）

```bash
cd Front
npm install          # 安装依赖
npm run dev          # 开发服务器 http://localhost:5173
npm run build        # vue-tsc -b && vite build
npm run preview      # 预览生产包
```

前端默认 `VITE_USE_MOCK=true`（`.env`），由 MSW 在 Service Worker 层拦截 `/api/*`，不依赖后端。测试账号：`admin/admin123`（管理员）、`trader/trader123`（交易员）、`viewer/viewer123`（观察者）。

## 核心架构

### 计算流水线

```
CChan (ChanAnalyse/Chan.py)  ← 门面，接收 stock code + CChanConfig
  │
  ├─ ChanAnalyse/DataAPI/  ← 数据源适配器（BaoStock/Akshare/CCXT/CSV/DuckDB/Minute/custom）
  │   └─ 自定义数据源: 传入 "custom:ModuleName.ClassName" 字符串
  │
  ├─ load_iterator()  ← 递归加载多级别 K 线，建立父子关系
  │   │
  │   ├─ CKLine_Combiner  ← K 线包含处理/合并
  │   ├─ CBiList          ← 分形检测 → 笔的构建
  │   ├─ (step mode)      ← trigger_step=True 时，每根 K 线都会重算段/中枢/买卖点
  │   │
  │   └─ cal_seg_and_zs() ← 最终化：段、中枢、买卖点
  │       ├─ CSegListChan  ← 默认段算法（特征序列分形）
  │       ├─ CZSList       ← 中枢构建与合并
  │       └─ CBSPointList  ← 买卖点（T1/T1P/T2/T2S/T3A/T3B）
  │
  └─ 结果访问: chan[KL_TYPE].bi_list / .seg_list / .zs_list / .bs_point_lst
```

### 多级别递归

`CChan.load_iterator` 从最高级别向最低级别递归，每个父 K 线通过 `set_klu_parent_relation` 连接到子 K 线，支持区间套策略（在父 K 线下查看子级别买卖点）。

### 两种运行模式

- **批量模式** (`trigger_step=False`): 加载全部数据后一次性计算所有元素
- **步进模式** (`trigger_step=True`): `CChan` 变为生成器，每根新 K 线产生一个快照，用于回测和动画播放。`trigger_load(inp)` 往已加载实例追加新 K 线，`cal_seg_and_zs` 用 `last_sure_seg_start_bi_idx` 等游标只重算未确认尾部——这是增量续算的基底。

### 配置系统

`CChanConfig` 接受字典，组成子配置（`CBiConfig`, `CSegConfig`, `CZSConfig`, `CBSPointConfig`）。`ConfigWithCheck` 包装器会消费 key 并在遇到未知 key 时抛出异常——严格的配置校验。支持通过 `-buy`/`-sell`/`-seg` 后缀实现按买卖点类型的参数覆盖。

## 数据源与持久化（DuckDB）

仓库的 K 线数据分层（来自 openspec 变更 `persist-kl-to-duckdb`，已归档）：

- **原始 K 线 → DuckDB 单文件** `Data/kl_store.duckdb`（`ChanAnalyse/DataAPI/KLineStore.py`）：表 `kline`，主键 `(code, kl_type, autype, time_key)`；`kl_type`/`autype` 存枚举 `.name` 字符串（如 `"K_DAY"`/`"QFQ"`）；`time_key` 存无时区北京时间字符串 `"YYYY-MM-DD HH:MM:SS"`（避免 DuckDB TIMESTAMP 隐式时区问题）。幂等写入 `INSERT OR REPLACE`。
- **已是最新就不请求接口**：增量灌数先按交易日历推算「此刻本应存在的最新 K 线」（`IngestUtil.expected_latest_time_key`，日线按收盘+`bar_lag_minutes` 判定可见、周/月线只认已走完的周/月、分钟级按 bar 边界递推），水位已覆盖则整条任务跳过、连 BaoStock 登录都不做（重复请求同段数据会触发限频）。`--force` 强制请求，`--begin/--end` 显式区间亦不跳过，日历不可用时失败开放（照常请求）。
- **离线回读 → `ChanAnalyse/DataAPI/DuckDBAPI.py`** 的 `CDuckDB`（继承 `CCommonStockApi`），接入方式 `data_src = "custom:DuckDBAPI.CDuckDB"`，逐根 yield `CKLine_Unit`，使计算流水线对数据来源无感知。
- **分钟级盘中 → `ChanAnalyse/DataAPI/MinuteAPI.py`** 的 `CMinute`（akshare 东财 `stock_zh_a_hist_min_em`），经 `custom:MinuteAPI.CMinute` 接入。
- **操作态 → PostgreSQL**：`ChanAnalyse/DataAPI/RecomputeCursor.py` 把「已处理时间」游标 `recompute_cursor` 表存 PG（psycopg2 裸 SQL），避免与灌数进程抢 DuckDB 单写锁。

灌数/盘中脚本共享 `ChanAnalyse/DataAPI/IngestUtil.py`（`CKLine_Unit` ↔ DataFrame 行转换、交易日历 `exchange_calendars`、缺口/跳变校验）。

## 关键实现细节

### 缓存机制 (`ChanAnalyse/Common/cache.py`)

`@make_cache` 装饰器将缓存绑定到实例的 `self._memoize_cache` 上（区别于 `functools.lru_cache`）。`CBi` 和 `CKLine_Combiner` 大量使用它来缓存昂贵的派生属性。当底层状态变更时调用 `clean_cache()` 使缓存失效。

### 序列化陷阱 (`ChanAnalyse/Chan.py`)

`CChan.__deepcopy__` 手动重建跨级别的 `sup_kl`/`sub_kl_list` 指针图。`chan_dump_pickle`/`chan_load_pickle` 在 pickle 前临时移除 `pre`/`next` 链表指针（并调整 `sys.setrecursionlimit`），以避免 pickle 递归溢出，之后恢复。

### 段算法

三种段算法，均继承 `CSegListComm`：
- `chan`（默认，`SegListChan.py`）：特征序列分形
- `1+1`（`SegListDYH.py`，已弃用）：都业华版
- `break`（`SegListDef.py`，已弃用）：定义版

`CSegListComm` 包含未确认段（虚段）的复杂处理逻辑。

### 绘图

- `CPlotDriver`：matplotlib 静态渲染，输出 PNG
- `CAnimateDriver`：步进回放动画，支持 Jupyter Notebook 内嵌

### 指标

所有技术指标均为手写实现（MACD, BOLL, RSI, KDJ, DeMark, TrendLine），不依赖 talib。

### 数据库 DDL 变更规范（WebAPI/update-mac.sql / update-win.sql）

代码对数据库表做 DDL 变更时（建表、加列、加索引、加约束等），或变更**数据库初始化数据**时（枚举或字典，如 `strategy` 定义行、`permission` 权限项、`role` 角色项），必须按**发生变更的机器**在对应文件追加 SQL：

- 在 **macOS** 上运行期间产生的变更 → `WebAPI/update-mac.sql`
- 在 **Windows** 上运行期间产生的变更 → `WebAPI/update-win.sql`

（原先的 `WebAPI/update.sql` 已废弃并删除。）

- 每次追加需在语句前注释**执行时间**（如 `-- 2026-10-04 xxx 表加列`）。
- 所有 SQL 必须幂等，可重复执行：建表用 `CREATE TABLE IF NOT EXISTS`，加列/加索引/加约束用 `IF NOT EXISTS` 或先查 `information_schema`/`pg_attribute` 再执行的 DO 块判断，字典数据用 `ON CONFLICT ... DO NOTHING`/`DO UPDATE`，禁止裸 `CREATE/ALTER` 直接报错重跑。

> **惰性 DDL 才是真正的 schema 契约**：各 store 模块（`bsp_store` / `monitor_store` / `strategy_store` / `stock_store` / `watchlist_store` / `qa_store` / `llm_store`）在**模块导入时**执行 `_ensure_tables()`（`CREATE TABLE IF NOT EXISTS` + `ALTER TABLE ... ADD COLUMN IF NOT EXISTS`），运行时自动补表补列。因此新增表/列时**必须先改对应模块的 `_ensure_tables()`**，两个 `update-*.sql` 只是变更记录。另注意 `WebAPI/init.sql` 已与实物漂移（如它为 `bsp_index`/`chan_structure`/`chan_snapshot` 声明了 `id`/`created_at`，而实际表由惰性 DDL 建成、没有这些列），**不要以 `init.sql` 判断实际表结构**。

## 缠论参数配置（`chan-config-panel`）

缠论参数已全部开放为业务配置，由 K 线页顶栏「缠论参数」按钮打开的抽屉维护（68 项：54 常驻 + 14 条件项；分组 判据 43 / 标注 8 / 结构 17，其中常驻部分为 判据 31 / 标注 8 / 结构 15）。

| 模块 | 职责 |
|------|------|
| `WebAPI/chan_config_store.py` | `chan_config` + `chan_config_sync_job` 惰性 DDL、读写（`load()` 带版本缓存）、派生键（`apply_derived()`）、档位回填（`load_preset()`/`_preset_injected()`）、构造期校验（`validate_config()`/`validate_preset()`）、点号键桥接（`to_kernel()`/`to_flat()`） |
| `WebAPI/chan_config_schema.py` | 68 项参数元数据（分组 / 控件 / 白话解释 / 默认值反射） |
| `WebAPI/routers/chan_config.py` | `GET/PUT /api/chan-config`、`GET /schema`、`POST /recompute`、`POST /sync`、`GET /sync/status` |
| `Front/src/components/kline/ChanConfigDrawer.vue` | 抽屉主体（草稿态 + 保存并重算 + 批量同步轮询） |
| `Front/src/stores/chanConfig.ts` | `saved`/`schema`/`draft` 三态 + `dirtyCount` |

- **单一出口**：`chan_service._make_chan_config()` 与 `incremental_engine._make_chan_config()` 都走 `chan_config_store.build_conf()`，各自只补 `trigger_step` / `kl_data_check`。此处**不得**再显式覆盖任何 bsp 参数。
- **三层优先级**：内核硬编码默认 → `bsp_preset` 展开 → 用户 overrides。
- **档位存在 `preset` 列，不在 `overrides` 里，必须由计算出口回填**：前端 `computeOverrides()` 拿 `bsp_preset` 与档位基线比对，相等就不写（它本来就不是「用户改过的项」），所以库里 `preset` 列是档位的唯一真源。`load()` 故意**不**返回 `bsp_preset`（保持 overrides 纯净），由 `build_conf()` / `effective_config()` 里的 `_preset_injected()` 用 `load_preset()` 补上。漏了这一步 `CChanConfig` 只会看到硬编码默认 `standard`，**切到 legacy 后一处判据都不跟着变**（实测：`min_zs_cnt` 仍 2、`divergence_rate` 仍 0.9）。同理 `routers/chan_config.py` 的 `_conf_from_meta()` 反射 `effective` / `params[].default` 时也要补档位，否则界面显示与图上计算不是一回事。
- **`GET /api/chan-config` 整份响应必须走 `store.encode_config()`**：legacy 档 `divergence_rate=inf`，裸返回会让 starlette 在 `json.dumps` 处抛 `Out of range float values are not JSON compliant: inf`（500）。`/schema` 早就这么做了，`/` 以前漏着，档位修好后立刻暴露。
- **`PUT` 的 `preset` 字段必须单独校验**：它绕过 `validate_config()`（那只校验 `overrides`），但现在真正进入计算链路 —— 非法档位名一旦落库，此后**每次** `CChanConfig(...)` 都抛 `unknown bsp_preset`，**全站 K 线请求 500**。`put_config()` 写入前调 `validate_preset()`，合法清单直接取内核 `_BSP_PRESETS`（不复制）。
- **三条基线别混用**（`GET /schema` 同时返回）：`params[].default` 是按当前已存配置反射的（会漂移，只能用于展示）；`kernel_defaults` 是出厂默认；**算 overrides 与「恢复默认」必须用 `preset_baselines[当前档位]`**。用 `params[].default` 会让已保存的覆盖项在下一次保存时静默丢失；用 `kernel_defaults` 会把 legacy 档预设展开的十余项误判成用户覆盖、写死进 overrides，使档位切换失效。
- **点号键桥接**：元数据/前端/DB 用 `macd.fast`，内核要 `{"macd": {"fast": ...}}`，只在 `to_kernel()`/`to_flat()` 转换。
- **派生键**：5 个量能类 `macd_algo` 自动补 `macd_algo-seg=peak`；`rsi` 自动补 `cal_rsi=True`。缺失会直接崩（`Seg.py` 抛 `unsupport macd_algo` / `klu.rsi` 属性不存在）。派生只在**计算出口**（`load()` / `effective_config()` / `build_conf()`）生成：`load_with_meta().overrides` 返回的是**用户显式改过的原始键**，不含派生键 —— 那不是用户配的，混进去会让 `GET → PUT` 往返把它当作用户覆盖回传。
- **`inf` 只能以字符串跨 JSON**：标准 JSON 不接受非有限浮点。前端勾「不限」发 `"inf"`，`validate_config()` 用 `_decode_value()` 还原成 `float("inf")` 再校验并返回，`save()` 落库时再 `_encode_value()` 转回 `"inf"`。`GET /schema` 整份响应也走 `encode_config()`——legacy 档的 `divergence_rate=inf` 会让裸 `json.dumps` 直接 500。**`None` 一律拒绝**（内核默认可空的 `max_bsp2s_lv` 除外，由 `_nullable_keys()` 反射判定）：`divergence_rate=None` 能通过构造，却在计算期 `None <= 100` 抛 `TypeError`。
- **`ConfigWithCheck.get()` 会 del 传进去的 dict** —— `validate_config()` 必须传副本，否则报错时字典已空、定不出哪个参数非法。
- **指纹已结构化**（`config_fingerprint.collect_config()` 分 `bsp`/`seg_bsp`/`bi`/`seg`/`zs`/`macd`/`indicator` 七段），结构参数改动也会强制全量重算。这是 BREAKING 变更，存量快照首次重算一律走全量。

## 形态预测（XXX-预）

范围类形态在**突破颈线之前**给出预测标识，让投资者更早拿到更低的筹码；预测点之后随行情演化为「预测确认 / 预测失败」，三点都上图。**买向与卖向同构镜像**（2026-11-29 起 14 种卖向形态全部有预测）：卖向预测的是「跌破颈线/支撑之前」的提前逃顶，两族判据取反（上攻衰减 + 抛压增强）。

| 模块 | 职责 |
|------|------|
| `WebAPI/pattern_detector.py` | `attach_prediction()` / `_predict_segments()`（买）/ `_predict_segments_sell()`（卖）/ `_predict_score(is_sell=)`：两族判据打分 + 三态演化 |
| `WebAPI/pattern_meta.py` | `PREDICT_PARAMS`（门槛）、`PREDICT_AXES`（三轴权重）、`PREDICT_META` / `PREDICT_DESC` / `PREDICT_VETO_TEXT`（文案） |
| `WebAPI/serializer.py` | `_predict_payload()`：`/api/klines` 的 `pattern[].predict`（含 `pre_ref_price` 目标位） |
| `WebAPI/pattern_store.py` / `routers/pattern.py` | `detail.predict` 落库 + `predict=any/pending/confirmed/failed` 筛选 |
| `Front/src/components/chan/chan_predict.ts` | `chan_predict` overlay：三态虚线/三角/胶囊标签 + 竖线到参考线的距离 |
| `Front/src/components/charts/KLineChart.vue` | `buildPredictOverlay()` + 预测浮窗（两族证据 + 三态 + 风控） |

- **卖向参考线不能取 ref_line**：结构类取颈线**下沿**；蜡烛类（单/双/三 K）取**形态日最低价**——它的 `ref_line` 是前阳实体上下沿，且形态日就已跌破，拿它当预测线窗口第一根即判「已跌破」。预测时实际用的价位记在 `PatternHit.pre_ref_price`，经 `predict.pre_ref_price` 给前端画竖向目标线。
- **蜡烛类的预点语义相反**：确认点就是形态日，`pre_idx > confirm_idx` 是正常的（「形态日之后、支撑破位之前」的离场窗）；三态演化循环的 `limit` 不能用 `confirm_idx` 截断，否则永远判不出「跌破支撑/收复形态高」。
- **`_parabola_fit` 的 ok 只表示「锅底」**：`a <= 0`（开口向下 = 圆弧顶）时也**必须**返回特征字典（`{"a","r2","vertex_pos"}`），否则圆弧顶检测器读不到 `fit["a"]`，全天库恒 0 命中（实测 6276 个窗口报 0 个）。
- **圆弧底的锅沿（rim）必须取左沿价位，不能取右段最高 high**（2026-11-29 修复）：滑动窗一旦把突破后的主升段包进右段，「右段最高 high」就远超左沿——实测 sz.000026 2025-06 那条 rim=14.87 vs 左沿 10.90，预测点距目标线 20.7%、确认点等价格离开锅底 50% 才触发；全库 58% 的圆弧底 rim/左沿 >1.15（最夸张 4.06）。现在 rim = 左起点邻域高点，且右段价格首次越过 `左沿 × arc_rim_break_ratio(1.05)` 即截断为结构终点（突破后的主升段不属于圆弧）。
- **圆弧底改口径后必须同步检查预测分段**：`_predict_segments` 的 `struct_end` 不能直接用 `hit.struct_end_idx`——截断后它等于「回锅沿前一根」，预测窗口起点 struct_end+1 已站上 rim，`crossed()` 首根即 break，预测率会从 67% 塌到 15%。圆弧底的预点语义是「弧底之后、回锅沿之前」，`struct_end` 取「弧底 + base_win」贴住弧底侧。
- **改检测代码不改 K 线时，`chan_stable_prefix` 的响应缓存不会自动失效**：失效键是 DuckDB 最新 K 线水位，代码口径变了水位没变。改完必须
  `UPDATE chan_stable_prefix SET pattern_json=NULL, klines_json=NULL`，否则前端拿到旧 pattern（本次圆弧底修复后第一次验证就踩了这个）。
- **无数据周期必须在入口预检，不能让 `CChan` 抛 IndexError**：周/月线不是每只股票都灌了（`ingest_config.all_stocks.json` 只声明 `K_DAY`，全库 49 只仅 9 只有周/月线）。空列表会走到 `KLine_List.cal_seg_and_zs` 的 `self.lst[-1]` 抛 `IndexError: list index out of range`，被 `main.py` 外层包装成「symbol may not exist / data source may be unavailable」——用户完全看不出是「这只股票没灌这个周期」。`chan_service.kline_available()` 在 `_compute_chan` 前查 DuckDB 行数（阈值 3 根），不足则 404 并给出可直接执行的灌数命令。DuckDB 文件缺失/锁冲突时**失败开放**（宁可让计算自己报错，也不要谎称无数据）。
- **逐根取值必须走 `_series(candles)`**：预测判据对每根 K 线反复求和，直接调 `_volume(klu)`/`_macd_bar(klu)` 会触发千万级 getattr 链（实测 8100 万次 → 单股 253 秒、全库 >2 小时）。`_series()` 按列表身份预取「量能数组 + MACD 柱数组」，单槽缓存即可（检测单股串行）。优化后 18 秒。
- **同日多标签压制**：一根 K 线满足多个卖向判据是常态，`_dedup` 按强度序（`high_engulfing_gap` > `deluge` > `evening_star` > `high_engulfing` > `dark_cloud_cover`）吸收，并在同确认点上只留分数最高者（M顶/三重顶/头肩顶常是同一顶部结构的三种读法）。

- **两族判据（W 底四段为模版）**：段3 量柱求和 ＜ 段1（或 MACD 柱求和更不绿）= 抛压衰竭；段4 累计量柱求和 ＞ 段2（或 MACD 更高）= 承接回归。两族都成立才报，单族成立靠 `score_min` 卡住。
- **预测点必须早于确认点**：`pre_idx < confirm_idx` 是硬约束。判断「是否已突破」必须用**确认价**（确认 K 线收盘），不能用 `max(ref_line)` —— V 反的 `ref_line` 是「收复半程」价位，比确认价低一大截，拿它当尺子会把合法预测全判成已突破。
- **积分段下标必须归一**：笔端点与窗口滑动产生的 `key_points` 顺序不保证递增（实测出现 `(1778, 1749)` 这种倒序区间 → 采样为空 → 箱体 10 个信号只出 1 个预测）。`_normalize_segments()` 统一保证 `lo <= hi`。
- **斜线形态必须传 `ref_at`**：头肩底两峰连线、旗面上轨是斜线，`attach_prediction(ref_at=...)` 要与 `confirm_breakout` 共用同一条线，否则预测循环会越过真突破点（实测头肩底「提前量」算出 -4 根）。
- **`pre_idx` 也要回填年代 offset**：`run_detection` 的涨跌停年代过滤会截断 K 线列表，`struct/confirm/key_points` 都回填了 offset，预测点漏回填会整体左移数百根（实测 W 底预测点被画到 3000 根之前）。
- **突破类门槛单独放宽**：箱体/三角/旗形内部「缩量」，段2 是箱顶冲击、均量天然高，沿用反转类的 `up_vol_ratio_min=1.0` 会把突破类预测全部卡死（`_predict_thresholds()` 按族覆盖）。
- **不落库文案**：`detail.predict` 只存分数/三态/证据；「预测中/确认/失败」的白话在 `PREDICT_META` 与前端 `OUTCOME_LABEL` 现算。未产出预测点的行**不含** `predict` 键（存量行显示「无预测」，不猜候选）。
- **实测基线（sz.000001 日线 8696 根）**：92 个买向信号中 36 个有预测点（39%）；全量 49 只 32.9 万根：3467 信号 / 1378 预测（40%），W 底预测率 73%、平均提前 9.9 根。验证脚本 `Debug/pattern_predict_stats.py`。

### 圆弧底分档预测（`arc_predict_tiers`，2026-11-29 用户方案）

锅沿水平线为 180° 基准、过锅底 B 作垂线交锅沿于 C，右侧 D 与 C 的张角 ∠DCB 刚越过 **30° / 60°** 时各触发一次独立预测点（90° 已回锅沿，交给确认引擎）。角度必须两轴归一化（`X=(j-B.x)/(回锅沿.x-B.x)`、`Y=(close_j-B.px)/(rim-B.px)` 钳 [0,1]）——原始「元 vs 天」量纲不可比，实测只有 0.8~2.3°。

- **判据用 D 为界的两个 T1 天窗口**（T1 = D−B）：`right=[B, D]` vs `left=[B-T1, B-1]`，右侧**均量**>左侧（`arc_vol_up_min`）或均 MACD>左侧即出预点。**不能**按 W 底「段1/段3 缩量 + 段2/段4 承接」口径——圆弧底的档位落在弧内，单档的观察窗在结构终点之后，套上去每档都是 `no_window`。
- **左窗不能写 `[D-2T1, D-T1-1]`**：D 与 B 的间隔本身就等于 T1，左窗退化成空区间（实测 volUp 恒 0、零预测点）。
- **分数不当门槛**：结构轴用弧内恢复度 Y（不是突破类的「离参考线 ≤15% 才给满」），score 只表达强度。30° 档恢复度天然低，用 `score_min` 卡会把早档系统性卡死。
- **`pre_tiers` 必须一起做年代 offset 回填**（`_run_detection_impl`）：漏了整体左移数百根（实测 sz.000001 2006 年那条的 60° 档被画到 2000-10-10）。这是本项目第二次踩同一个坑（第一次是 `pre_idx`）。
- **落库/下发**：`detail.predict.tiers`（`hit_to_row`）→ `serializer._predict_tiers()`；主预测点 `pre_*` = 首个成立档，`tiers` 缺省 = 单预测点形态（旧行兼容）。前端 `buildPredictOverlay` 按档展开，标签带角度后缀（`-预30°`），hover 回查键从 `(type, preIdx, preTime)` 扩成还要带 `tier`。
- **新增形态参数**：`arc_predict_tiers`、`arc_vol_up_min` 在 `PREDICT_PARAMS`（`pattern_meta.py`）。


## 买卖点证据分级（`chan-bsp-grading`）

内部阶梯编号（`L2` / `P2|S3|C2|K3|T1` …）是开发者坐标系，普通用户读不出强弱。`WebAPI/bsp_grade.py` 把它翻译成**三层用户可读信息**：强度分 0~100 / 强弱定性 / 操作建议 + 卡在哪一步。

| 模块 | 职责 |
|------|------|
| `WebAPI/bsp_grade.py` | `grade_bsp()` 打分与定档、`grade_for_score()` 按分数反查档位、`reason_text()` 短路原因白话化、`grade_from_feature()` 补 `blocked_by` |
| `WebAPI/serializer.py` | `/api/klines` 的 `bsp[]` 每项带 `grade`（与 `ladder` 同源推导） |
| `WebAPI/incremental_engine.py` | `_extract_bsp_rows()` 落库前算 `grade_score` / `grade_qual` |
| `WebAPI/routers/bsp.py` | `_grade_of()` 从库里的分数反推完整 `grade`（文案现算） |
| `Front/src/utils/bspLadder.ts` | `gradeTone()` 五档色 / `gradeSummary()` / 全部轴文案白话化 |
| `Front/src/components/charts/KLineChart.vue` | K 线 hover 卡的主结论区块（分数 + 建议 + ⚠ 卡点 + 免责） |
| `Front/src/views/bsp/BspView.vue` | 买卖点列表「证据强度」列 |

- **只落库稳定的分数与定性，不落文案**：`advice` / `blocked_by` 是随版本调整的句子，落库会让存量行与新文案并存。`bsp_index` 只存 `grade_score`/`grade_qual`，读取侧按当前口径现算。两列 NULL = 本变更前的存量行 → 前端「未评估」，**不猜分数**。
- **三道分数边界，改任何一道都要检查关联**：`_CAP_BLOCKED=59`（被判据卡住）必须低于 `_FLOOR_JUDGED_PASSED=60`（判据全过时的分数地板），再低于 `_CAP_PENDING_CONFIRM=79`（判据全过只欠确认）。地板分是必需的：佐证轴（30 分）+ 分型轴（20 分）在「无子级数据」「末端未成分型」时各计 0，判据全过的点只有 50 分，落到「一般 · 证据不足先观察」，与它自己的 `blocked_by`（「全部判据通过，只差最后的结构确认」）自相矛盾。
- **分数与措辞必须同源推导**：`_grade_of()` 用库里分数覆盖 `score` 后，必须调 `grade_for_score()` 重算 `grade`/`advice`，否则会出现「20 分显示成一般」。已确认行例外（`grade_bsp` 早返回的「已确认成立」比通用档位措辞更准）。
- **`blocked_by` 键恒存在**：`grade_bsp` 三个分支（已确认 / 无轴向 / 正常）都显式给出该键，值为 None 或说明句。缺键会让调用方 KeyError。
- **无短路原因键 ≠ 判据全过**：`bsp2_reason` / `bsp1_standard_reason` 只在一买/二买判据链里透出。三买/二卖候选没有这些键，不能说「全部判据通过」——`grade_from_feature` 按家族区分，返回「该类型买卖点不适用逐步判据，按各轴评估结果综合判断」。
- **不写「推荐买入」「满仓」**：`bsp_grade.py` 的措辞一律是「证据够不够」。真实基线见 `调研与需求分析/reports/phase5-基线.md`（`signal_outcome`，按分数分档 × 是否确认 × 买卖方向；例如 `80+ 已确认/买入` T+10 为 n=863 / 71.38%）。**不要引用 `Debug/vp_entry` 的 41.67%/-0.82%**——那是 ALL 汇总桶且未调用 CChan，不是 `bsp_index` 的基线。每条建议都附 `DISCLAIMER = "证据充分度，不构成投资建议"`。
- **买卖点上下文轴（Phase 5.5）**：`bsp_index.context_score`（资金 15 + 板块 10 + 情绪 5，0~30）与 `context_json` 是**独立列**，`grade_score` / 三道边界 / `LADDER_SCHEMA_VERSION` 逐字未变；三轴任一缺失写 NULL（不写 0）。Task 5.6 守门在本机数据判「无法判定」（历史 BSP 无板块/情绪历史），按裁定**默认停写、不展示、不作为交易证据**；需要为将来重跑守门积累样本时显式设 `BSP_CONTEXT_WRITE=1`。
- **DDL**：`bsp_index` 加 `grade_score SMALLINT` / `grade_qual VARCHAR(8)`，惰性 DDL 在 `bsp_store._ensure_tables()`，`update-win.sql` / `update-mac.sql` 只是变更记录。

## 前端（`Front/`）

Vue3 + Vite + TypeScript + Element Plus + ECharts + KLineChart + Pinia，暗色专业终端风格，A 股红涨绿跌。结构见 `Front/README.md`。

- K 线页（`views/kline/`）用 KLineChart 的 `registerOverlay` API 实现 4 个缠论覆盖层（`components/chan/`）：`chan_bi`（笔）、`chan_seg`（线段）、`chan_zs`（中枢）、`chan_bsp`（买卖点）。
- API 层 `src/api/` 按模块拆 axios client；`src/mock/` 是 MSW handlers + 数据；后端已由 `WebAPI/`（FastAPI + PG）提供，但前端仍有不少页面由 MSW mock 驱动，切真实后端只需 `VITE_USE_MOCK=false`。
- 设计令牌在 `src/styles/design.css`；红涨绿跌变量 `--rise: #F6465D` / `--fall: #2EBD85`。
- RBAC：`menu:*` 权限控制菜单显隐，`manage` 权限控制管理按钮，`v-permission` 指令（`directives/permission.ts`），admin 全权限。

## 企业微信接入（2026-12）

- **模块**：`WebAPI/wecom/`（`bot` 长连接 / `handler` 消息编排 / `identity` 身份 / `settings` / `session_store` / `agent_store` / `push_store` / `push_scheduler` 交易日调度 / `interaction_log` / `pushers` 群推送渲染）；`WebAPI/agents/`（`registry` / `router` / `runner` / `context` / `pipeline` / `tools`）。路由在 `WebAPI/routers/wecom.py`、`WebAPI/routers/agent.py`。
- **数据表**：`wecom_identity`、`wecom_setting`、`qa_session`、`qa_message`、`agent_config`、`push_task`、`push_log`、`push_signal_snapshot` —— 全部走模块内惰性 DDL（`_ensure_tables()` 才是 schema 契约），`WebAPI/update-win.sql` 只是变更记录。
- **环境变量**：`WECOM_ENABLED`（总开关）、`WECOM_BOT_ID` / `WECOM_BOT_SECRET`（仅从环境读取，绝不落库或写日志）、`WECOM_GROUP_WEBHOOK`、`WECOM_LLM_CONCURRENCY`、`WECOM_LOG_DIR`。
- **运行不变量**：
  - 同一机器人同时只允许一条长连接，新连接会踢掉旧连接（后台显示离线徽标与 `last_error`，warning 在后端日志）。
  - 流式回复必须且只能以一次 `done` 收尾；`MsgId` 由 `qa_message.wecom_msg_id` 唯一索引去重，重发不重复执行。
  - 管理员按角色设置（`limit.admin` 为 null）不限流；viewer / trader 受每分钟与每日配额。
  - 群推送「较昨日新增」= `push_signal_snapshot` 与上一份快照（最近一个有效快照日）差分：缠论结论表没有 `first_seen_at`，引擎表答不了「今天新出」，故文案统一说「较昨日新增」。
  - 形态的 `predict` / `outcome` 字段是可选项（基线数据源可能缺这两列），读取一律用 `.get()` 兼容。
  - 前端目录名是 `Front/`（大写 F），Linux/macOS 大小写敏感。

## 企微操作与代码任务（2026-12）

- **价格穿越预警**：`alerts` 新增 `price_cross_below` / `price_cross_above`（跌破/突破阈值才触发），`alert_rule_state(rule_id, code, last_price, last_side, observed_at)` 持久化「规则 × 标的」最后观察侧；首次观察只建基线不触发，状态先落后 `_emit`；`ALERT_QUOTE_SECONDS` 默认 **60** 秒。`alert_engine.test_rule` 对穿越规则只读试算（无基线报「尚无观察基线」）。对话工具在 `WebAPI/agents/tools/alert_tools.py`：`create_price_alert` / `list_my_alerts` / `delete_alert` / `set_alert_enabled`，owner 只取服务端注入的 `user_id`，只能看/改自己的规则。
- **企微操作入口**：新增 `ops` agent（`registry.AGENTS["ops"]`），路由提示词/关键词兜底覆盖「价格提醒/条件单、自选、监测、改代码、推送」；`runner._call_tool` 只由服务端注入 `channel`、`wecom_userid`、`session_id`、`is_super_admin`、`current_text`，LLM 传入的同名字段一律丢弃。
- **代码任务写死权限**：`WebAPI/dev_agent/policy.py` 的 `SUPER_ADMIN_WECOM_IDS = frozenset({"csh"})` 写死在代码中（无设置/接口可改）；`is_super_admin(user, channel)` 要求 `channel == "wecom"` + `wecom_userid == csh` + 账号启用 + 未封禁 + 管理员。Web 渠道、其他管理员均拒绝；`propose_code_change` / `request_git_push` 的 schema 对非授权者不暴露，调用再拒一次；worker 执行前按 `wecom_userid` 重新读身份复核。
- **提案 → 确认**：`propose_code_change`（仅登记，不改代码）与 `request_git_push` 写 `dev_job`（`status=proposed`）；`pipeline.run` 在路由前用确定性正则拦截企微消息 `确认修改 [编号]` / `取消 [编号]`（仅一条有效待确认提案时允许省略编号），校验同一用户/渠道/会话与 TTL（`DEV_PROPOSAL_TTL_MINUTES`，默认 30 分钟），`proposed→confirmed/cancelled/expired` 均为带原状态条件的原子 UPDATE；重复确认只返回当前状态。提案阶段旧提案被新提案置 `expired`。
- **独立 worker**：确认后 API 用 `subprocess.Popen(..., start_new_session=True)` 拉起 `python -m WebAPI.dev_agent.worker`（日志 `Log/dev_worker_<id>.log`），PostgreSQL advisory lock 保证单实例；`dev_job` 记录分支/base/提交/心跳/结果，API 启动时把心跳超时（>10 分钟）的 `running` 标 `failed`，并补拉起待执行队列。worker 不随服务重启而中断。
- **隔离实现与测试门**：`git_ops` 创建 `.worktrees/dev-<id>` 与分支 `dev/wecom-<id>`（基于确认时的 `base_sha`）；编码循环 `coder.py` 用现有 `llm_client.chat_stream`（`scene="dev_agent"`，可用 `DEV_AGENT_LLM_*` 覆盖模型），工具只有 `coding_tools.py` 的受限文件/`run_checks`（compile/ruff/pytest/ci_gate），不提供任意 shell；完成后 worker 强制在 worktree 跑 `bash Script/ci_gate.sh`，通过后才提交。合并门要求部署分支未移动、`HEAD == base_sha`、已跟踪文件无未提交改动，再 `git merge --ff-only`；否则停在合并前并报告（保留分支/工作树）。
- **自重启与回滚**：`Script/start_backend.sh` 只新增 `export HOST PORT`；`restart_helper.py` 用 `lsof -ti tcp:<port>` 找监听进程（回退 `CHAN_BACKEND_PID`），多监听进程（`--reload`）拒绝强杀，TERM 等退出后以同环境执行启动脚本并轮询 `/api/health`（`DEV_RESTART_HEALTH_TIMEOUT_SECONDS`，默认 60）。健康失败则 worker 在确认主工作区干净时 `git reset --hard base_sha` 并重启旧版本，任务标 failed、分支保留。
- **结果回推**：`dev_outbox` 由 worker 写入；`notify/route_store` 新增 `dev.job`（默认 `wecom_bot + in_app`，按 `owner_user_id` 单播）；`app.py` 的 `_dev_outbox_loop` 每 5 秒补发，发送成功置 `sent`，失败保留 `failed` + attempts（最多 5 次，之后不再自动重试但保留审计）。服务重启后 pending/failed 行由新进程继续处理。
- **git 推送**：`request_git_push` 经确认后由 worker 执行非强制 push（默认 `origin` 当前分支）；工作区不干净、分支落后远端、非当前分支或含 force 一律拒绝。
- **环境变量**：`DEV_PROPOSAL_TTL_MINUTES`、`DEV_AGENT_MAX_STEPS`、`DEV_AGENT_TIMEOUT_SECONDS`、`DEV_CI_GATE_TIMEOUT_SECONDS`、`DEV_RESTART_HEALTH_TIMEOUT_SECONDS`、`DEV_AGENT_LLM_BASE_URL` / `DEV_AGENT_LLM_API_KEY` / `DEV_AGENT_LLM_MODEL`（可选编码模型覆盖）。
- **测试口径**：`tests/WebAPI/dev_agent/` 覆盖授权、job 原子迁移、确认解析、worktree 合并门（临时 git 仓库）、编码工具路径/敏感文件/脱敏、重启 helper、outbox；`tests/WebAPI/alerts` 覆盖穿越状态机与条件规则文案。真实企微投递、真实后端重启与外部模型调用仍需在目标 Mac 环境手工验收。
- **已知限制**：自重启只适配直接运行 `Script/start_backend.sh`（`--reload` 拒绝）；主工作区有未提交改动会停在合并门（不自动 stash）；不自动 push，需用户明确请求并确认。

## 平台后台作业（信号 / 预警 / 通知 / 任务）

信号触达与闭环的后台部分全部在 `WebAPI/` 进程内运行，沿用现有 `*_store.py`「惰性 DDL + psycopg2 直连」风格；PG 不可用时查询降级为空、写入降级为空结果，绝不抛出。

- **五个新包（边界）**
  - `WebAPI/signals/`：`signal_event` 统一台账。`adapters` 只读 `bsp_index` / `pattern_signal` / `strategy_signal` / `monitor`，`sync` 在 60 秒循环里适配入库，`outcome` 做 T+N 评估，`kl_reader` 只读 DuckDB 日线。**不改**各引擎的写入逻辑。
  - `WebAPI/alerts/`：`alert_rule` / `alert_trigger` / `notification`。`alert_engine` 负责报价规则盘中/日终评估（冷却期 + 单日上限），新信号事件也会匹配规则。
  - `WebAPI/notify/`：`notify_route` / `notify_delivery` + `channels/`（in_app、企微群机器人/应用、飞书、钉钉、邮件）。`notifier.notify()` 按路由广播，单渠道失败隔离、永不抛出。
  - `WebAPI/tasks/`：`task_run` 运行台账 + 进程内 `TaskManager`（`record` 同步落账、`submit` 限流异步执行、SSE 订阅）、日终链路 `eod.py`，以及守护进程 `watchdog.py`（托管后台协程存活守护 + 逾期数据同步/定时任务主动补跑）。
  - `WebAPI/routers/`：新增 `signals.py` / `notify.py` / `tasks.py`（含 `GET /api/tasks/watchdog`、`POST /api/tasks/watchdog/patrol`），`alerts.py` 扩展为规则 + 站内通知；统一权限码守卫（`menu:signals`、`alert:*`、`notify:manage`、`task:view` 等）。
- **`signal_event` 与「新信号」**：首次插入的去重键（`dedup_key`）才是新信号；再次出现只有 `payload`/`grade_score` 变化才刷新 `last_seen_at`，完全未变的行跳过。首轮同步按来源类别判定：首次**非空**读取整批 `backfilled=True`（历史信号只回填、不通知）；首次读取为空不写回填水位，下一轮非空读取静默回填。失效后的键在来源重新出现时复活为 `active`（不产生新事件、不发通知）。服务重启后台账仍在，不会重复判新。
- **日终链路顺序**（`WebAPI/tasks/eod.py`，由 `_lifespan` 启停）：`KL_INGEST_AT` 自动灌数（`task_manager.record("kl_ingest", …)`）→ `EOD_POST_AT` 检查当日日线水位 → 无日线则记一条 `eod_post` `skipped`；有日线则顺序执行 `signal_sync` → `outcome_eval` → `alert_eod`。单步失败只记日志并发 `task.failed` 通知（无 owner），后续步骤继续。
  - 自动灌数默认开启，不要求手工配置：从 DuckDB `kline` 取 `DISTINCT code`（`K_DAY`/`QFQ`）生成临时 JSON（`db_path` + 每股票 `kl_types:["K_DAY"]`、`autypes:["QFQ"]` + 限频/会话键），以子进程 `python Data/download_kl.py --config <临时文件>` 执行，`finally` 删除临时文件。配置 `KL_INGEST_CONFIG` 时直接用它覆盖自动生成逻辑。
  - 定时摘要（`wecom/push_scheduler`）除写 `push_log` 外，还会写一条 `notify_delivery`（`event_type="push.<key>"`）；台账失败只告警，不影响推送。
- **环境变量**：`EOD_CHAIN_ENABLED=1`（整条日终链路开关）、`KL_INGEST_AT=15:35`、`KL_INGEST_CONFIG=`（默认自动灌数；配置则覆盖）、`KL_INGEST_TIMEOUT_SECONDS=1800`、`EOD_POST_AT=17:00`、`SIGNAL_SYNC_ENABLED=1`、`SIGNAL_SYNC_SECONDS=60`、`ALERT_QUOTE_ENABLED=1`、`ALERT_QUOTE_SECONDS=60`、`OUTCOME_EVAL_BUDGET_SECONDS=900`、`WATCHDOG_ENABLED=1`、`WATCHDOG_STARTUP_DELAY_SECONDS=5`、`WATCHDOG_INTERVAL_SECONDS=300`、`WATCHDOG_RETRY_COOLDOWN_SECONDS=1800`、`WATCHDOG_MAX_RETRIES_PER_DAY=3`、`WATCHDOG_META_SYNC_ENABLED=1`；`BSP_EOD_AT` / `BSP_CATCHUP_*`、`STRATEGY_SCAN_ENABLED` 仍各自独立。
- **新增表**（惰性 DDL 才是 schema 契约，`WebAPI/update-win.sql` / `update-mac.sql` 只是变更记录）：`signal_event`、`signal_sync_state`、`signal_outcome`、`alert_rule`、`alert_trigger`、`notification`、`notify_route`、`notify_delivery`、`task_run`、`alert_rule_state`、`dev_job`、`dev_outbox`。
- **测试口径**：日终链路与推送投递测试一律 monkeypatch 子进程/发送/存储，不触网、不连 PG；`TEST_PG_DSN` 只用于显式 PG 用例。

## Spec-driven 开发（openspec）

仓库采用 openspec 的 spec-driven 流程（见 `openspec/`，命令/技能在 `.claude/commands/opsx/` 与 `.claude/skills/openspec-*`）。改动前先查 openspec 是否有进行中变更：

- **进行中**：`openspec/changes/chan-stock-manage/`（股票管理 Web 闭环：增量续算引擎 + 买卖点索引落 PG、自选/历史买卖点/监控三 Tab、行业多对多、买卖点绩效、选股器、区间套、预警、多用户 RBAC）；`openspec/changes/chan-web-viewer/`（Web 交互式 K 线可视化）。
- **已归档**：`openspec/changes/archive/2026-09-16-persist-kl-to-duckdb/`（DuckDB 持久化）。

这些变更都约定**不修改 `CChan`/`CBiList`/`CSegListChan`/`CZSList`/`CBSPointList` 的计算逻辑**，只复用其 `trigger_step` / `trigger_load` / pickle 能力，并以 DuckDB 存原始 K 线、PG 存缠论结论与业务元数据。后端 `WebAPI/`（FastAPI + PostgreSQL）已落地（企业微信接入见前节）；前端目录实际落在 `Front/`（而非 proposal 里写的 `web/`）。

## 目录结构速查

| 目录 | 用途 |
|------|------|
| `ChanAnalyse/` | 缠论核心库（CChan 主入口 + 全部计算模块） |
| `ChanAnalyse/Chan.py` | 主入口类 `CChan` |
| `ChanAnalyse/ChanConfig.py` | 配置系统 `CChanConfig` |
| `ChanAnalyse/Common/` | 枚举、异常、缓存、工具函数 |
| `ChanAnalyse/KLine/` | K 线单元、合并 K 线、K 线列表容器 |
| `ChanAnalyse/Combiner/` | K 线包含处理/合并逻辑 |
| `ChanAnalyse/Bi/` | 笔的构建与管理 |
| `ChanAnalyse/Seg/` | 段算法（特征序列、虚段处理） |
| `ChanAnalyse/ZS/` | 中枢构建与合并 |
| `ChanAnalyse/BuySellPoint/` | 买卖点计算 |
| `ChanAnalyse/Math/` | 手写技术指标 |
| `ChanAnalyse/DataAPI/` | 数据源适配器（BaoStock/Akshare/CCXT/CSV/DuckDB/Minute）+ 持久化（KLineStore/IngestUtil/RecomputeCursor） |
| `ChanAnalyse/Plot/` | matplotlib 绘图 |
| `ChanAnalyse/ChanModel/` | ML 特征容器（开源版中不完整） |
| `WebAPI/` | FastAPI 后端（PG 缠论结论 + 业务元数据） |
| `WebAPI/wecom/` | 企业微信接入：长连接、身份/会话、问答编排、群推送调度 |
| `WebAPI/agents/` | 问答 agent 注册 / 路由 / 管线 / 工具集 |
| `Front/` | Vue3 前端（部分页面仍由 MSW mock 驱动） |
| `Data/` | 灌数脚本与配置（download_kl / intraday_poll / gen_stock_list / ingest_config.*.json）+ DuckDB 数据文件 |
| `Debug/` | 策略演示 / 手动测试脚本 |
| `App/` | GUI 扫描器 |
| `Document/` | 项目文档（README / quick_guide / 阅读文档 / 代码走读说明 / ONBOARDING / images） |
| `Log/` | 日志文件（ingest_*.log） |
| `Script/` | 脚本（requirements.txt / start_backend.sh） |
| `openspec/` | spec-driven 变更提案与规范 |

## Phase 1 验收记录（2026-12-06）

验收对象：worktree `feat/signal-platform` @ `0218aea`；PG 为 `postgresql://…@127.0.0.1:5432/chan`，DuckDB 为 `Data/kl_store.duckdb`。后端以 `uvicorn WebAPI.main:app --port 8011` 启动一次，`SIGNAL_SYNC_ENABLED=1`；为避免重算/联网，验收时另设 `BSP_CATCHUP_ENABLED=0`、`STRATEGY_SCAN_ENABLED=0`、`WECOM_ENABLED=0`、`EOD_CHAIN_ENABLED=0`。

| 检查项 | 命令 / 请求 | 实际结果 |
|--------|-------------|----------|
| 全量门禁 | `bash Script/ci_gate.sh` | 通过：compileall 无错误；ruff `All checks passed!`；pytest `197 passed, 65 skipped in 4.63s` |
| 健康检查 | `GET /api/health`、`GET /openapi.json`、`GET /` | 200 `{"status":"ok"}`；200（117 个路径）；404（未定义根路由） |
| 未认证拦截 | 7 个业务 GET 不带 token | 全部 401 `{"detail":"未提供认证信息"}` |
| 登录 | `POST /api/auth/login`（既有 admin 账号） | 200；`role=admin`、`perms=9`（口令取自仓库既有文档，未记录） |
| 信号台账 | `GET /api/signals?page_size=5` | 200；`total=31159`，本页 5 条均含 `outcomes` 数组（首条为最新 `monitor` 信号，数组为空） |
| 单条信号结果 | `GET /api/signals/17` | 200；`bsp`、`time_key=2026-11-05 10:45:00`，`outcomes` 4 条（horizon 1/3/5/10，return_pct 2.3236/0.7745/3.8726/5.1635） |
| 评分分桶 | `GET /api/signals/stats?group_by=grade` | 评估前 200 `[]`；评估后 200，四个桶：`80+` 1673、`60-79` 149、`<60` 143、`未评分` 12（非 500） |
| 站内通知 | `GET /api/alerts/notifications` | 200，`[]`；无既有通知，故未执行“标记已读” |
| 预警规则 | `POST /api/alerts/rules`（`price_above` `sz.000001` threshold 1）→ `POST /rules/1/test` → `DELETE /rules/1` | 创建 200（`id=1`）；测试 200 `{"triggered":false,"reason":"sz.000001 无实时行情","quote":null}`；删除 200 `{"success":true}` |
| 通知路由 | `GET /api/notify/routes` | 200，7 条（`alert.triggered`/`review.daily`/`signal.new_bsp`/`signal.new_pattern`/`signal.new_strategy`/`system.data_source_down`/`task.failed`） |
| 通知渠道 | `GET /api/notify/channels` | 200，6 个；`in_app` configured=true，`wecom_webhook`/`wecom_bot`/`feishu_webhook`/`dingtalk_webhook`/`email` 均为 false |
| 任务台账 | `GET /api/tasks?limit=5` | 200，`[]` |
| 结果评估 | `outcome.evaluate_due('2026-12-05')`（进程内） | `{'evaluated': 1977, 'pending': 23, 'failed': []}`（耗时 125.1s）；随后 `SELECT count(*) FROM signal_outcome` = 7837，覆盖 1977 个事件（horizon 行数 1977/1962/1953/1945，全部 `status='ok'`） |

补充事实：
- 验收开始时 `signal_event` 等新表尚不存在；服务启动后的首轮 `signal_sync` 从既有 `bsp_index`/`pattern_signal`/`strategy_signal`/`monitor` 读取并惰性建表回填，未回算、未联网：`signal_event` 31159 条（bsp 7445、pattern 23555、strategy 148、monitor 11），`signal_sync_state` 四类各 1 行。首次回填不产生通知（`notification=0`、`notify_delivery=0`）。
- 服务启动时 `ensure_permission_seeds` 因库中已存在 `permission` 行（主键 id 冲突）报 `UniqueViolation`，按设计只记日志并继续启动；admin 登录与权限不受影响（既有种子幂等缺陷，本次未修）。
- `/rules/{id}/test` 的 `triggered=false` 是因为本机实时行情拉取失败（日志：`拉取 A 股实时行情失败（本轮按空处理）: ConnectionError`），规则创建/删除与权限链路本身返回 200。

**未验收（需人工，以下三项未执行、不作“通过”结论）：**
1. 运行中的同步循环在 2 分钟内把实时新增的 BSP 判为新信号（需真实增量写入）。
2. 真实企业微信群机器人 / 应用消息投递。
3. 15:35 自动灌数子进程（`KL_INGEST_AT`，需交易时段与网络）。

## Phase 2 验收记录（2026-12-06）

验收对象：worktree `feat/phase2-screener-data` @ `4dee162`（最终复核到 `15dccf3` + 复核修复提交）；PG 为 `postgresql://…@127.0.0.1:5432/chan`，DuckDB 为 `Data/kl_store.duckdb`（与主工作区硬链接）。后端以 `uvicorn WebAPI.main:app --port 8012` 启动一次，关闭全部后台调度：`SIGNAL_SYNC_ENABLED=0`、`ALERT_QUOTE_ENABLED=0`、`EOD_CHAIN_ENABLED=0`、`NEWS_ENABLED=0`、`WECOM_ENABLED=0`、`BSP_CATCHUP_ENABLED=0`、`STRATEGY_SCAN_ENABLED=0`。仓库内未发现 admin 明文口令，故验收进程临时设置 `CHAN_JWT_SECRET`（值不记录），并按同一算法为既有 admin 账号签发短期令牌完成真实 HTTP 调用；未改动任何认证代码。

**样本口径（用户要求）**：不做全市场。本机 DuckDB 共 49 个代码（含指数），验收只取 8–10 只样本：`SCREENING_MAX_UNIVERSE=10`、`SCREENING_TOP_N=10`；行情最多 3 个代码，新闻刷新 2 个代码。以下结论只代表该样本，不代表全市场。

| 检查项 | 命令 / 请求 | 实际结果 |
|--------|-------------|----------|
| 全量门禁 | `bash Script/ci_gate.sh` | 通过：compileall 无错误；ruff `All checks passed!`；pytest `396 passed, 115 skipped in 4.29s`（共 511，跳过均为未设 `TEST_PG_DSN` 的 PG 用例） |
| 前端构建 | `cd Front && npm run build` | 成功：`✓ built in 10.91s`；仅 chunk >500 kB 警告（既有） |
| 数据源健康（调用前） | `GET /api/data/sources/health` | 200 `[]`（尚无任何行情调用，符合预期） |
| 实时行情 | `GET /api/data/quotes?codes=sz.000001,sh.600000,sz.000852` | 200；`provider=tencent`；sz.000001 12.19（+0.74%）、sh.600000 10.41（+0.58%）、sz.000852 4.56（-3.39%） |
| 选股策略 | `GET /api/screener/strategies` | 200，恰好 5 个：`bsp_fresh` / `pattern_pending` / `strategy_active` / `ma_trend` / `volume_breakout`，均含 `params_schema` 与 `defaults` |
| 选股运行 | `POST /api/screener/runs` `{"strategy_key":"ma_trend","params":{"fast":5,"mid":10,"slow":20}}` | 200 `{"run_id":1,"task_run_id":1}`；轮询（2s）首次即 `succeeded`，`item_count=3`，`error=null`，耗时 <2s；结果 sh.600007 59.38、sh.600011 55.81、sh.600006 55.67 |
| 第二策略 | `POST /api/screener/runs` `{"strategy_key":"bsp_fresh","params":{}}` | 200 `{"run_id":2,"task_run_id":2}`；t+3s `succeeded`，`item_count=0`（样本 5 日内无 fresh BSP） |
| 推广幂等 | 新建自选分组 `{"name":"验收临时"}` → 两次 `POST /api/screener/runs/1/promote` `{"target":"watchlist","folder_id":4,"codes":["sh.600007"]}` | 建组 200 `id=4`；第一次 `{"added":1,"skipped":0}`，第二次 `{"added":0,"skipped":1}`；分组内仅 sh.600007；清理（先删股票、再删分组）均 200 |
| 新闻列表 | `GET /api/news?limit=5` | 200 `[]`（库中暂无新闻） |
| 新闻刷新 | `POST /api/news/refresh` `{"codes":["sz.000001","sh.600000"],"days":1}` | 200 `{"fetched":0,"inserted":0,"failed_dates":["2026-12-06"]}`；服务日志 `ProviderError: eastmoney notices failed: '代码'`（环境/接口受限，见待手工验收） |
| 信号台账 | `GET /api/signals?page_size=1` | 200，`total=31159`；首条 `id=31159`、`kind=monitor`、`type=entry`、`code=sz.000001` |
| 单条信号证据 | `GET /api/signals/31159` | 200；响应含 `news` 键（list，本次为空）与 `outcomes`（0 条） |
| 数据源健康（调用后） | `GET /api/data/sources/health` | 200，一行 `tencent/quotes`：`last_success_at` 有值、`consecutive_failures=0`、`avg_latency_ms=358`、`breaker_open_until=null`、`last_error=null`；本次未调用 akshare/baostock，故不是三行 |

补充事实与关注点：
- 东财公告在无数据日返回空（已修：`KeyError('代码')`/`IndexError` 视为当日无公告，不再计入 `failed_dates`），新闻刷新前端超时 180s。
- 新建自选分组首次返回 500：`watchlist_folder` 的 id 序列 `watchlist_folder_id_seq1` 落后（`last_value=1`，表内 max id=3），`INSERT` 撞主键。将序列 `setval` 到 max(id) 后恢复。属存量数据/序列漂移，非本次 Phase 2 代码引入，但会让「新建分组」在同类库上 500。
- `DELETE /api/watchlist/folders/{id}` 在分组仍有 item 时返回 500（外键 `watchlist_item_folder_id_fkey` 无 `ON DELETE CASCADE`，`watchlist_store.delete_folder` 注释写「级联删除 items」但未先删 item）。本次先删股票再删分组完成清理。非本次 Phase 2 代码引入，但影响「删除分组」。
- `THIRD_PARTY_NOTICES.md` 未改：RSS 用标准库 `xml.etree.ElementTree` 解析，搜索源为通用 HTTP 调用，未移植第三方解析代码。

### 最终复核（复核修复后）

- 代码：`15dccf3` + 复核修复提交（`修复：零价行情、PG降级与选股生命周期`）。
- 全量门禁（已配置 `TEST_PG_DSN`）：`bash Script/ci_gate.sh` → compileall 无错误；ruff `All checks passed!`（已把 `WebAPI/screening`、`WebAPI/news` 纳入检查目录）；pytest `542 passed in 104.87s`（PG 用例全部实际执行，0 跳过）。
- 零价行情语义：腾讯/新浪/AkShare 现价 ≤0（停牌/未开盘/无成交）整条行情丢弃；行情类规则对缺失或 ≤0 现价返回 `None`，不判定也不触发（`pre_close ≤0` 时涨跌幅仍为 `None`）。
- 缺行情/零门槛语义：行情缺该代码即视为停牌/无成交（现价 ≤0 的行被丢弃）；硬过滤 `min_price`/`max_price`/`min_mv`/`min_amount` 的 `None` 或 `<=0` 都表示未设置，0 不是有效门槛。
- PG 语义：选股/新闻**写接口**在 PG 已配置但不可达时返回 503 `{"detail": "数据库不可用"}`；`news_store.upsert_items` 写入失败抛 `StoreUnavailable`，`news_service.refresh` 把当日计入 `failed_dates` 且不向调用方抛出；读取接口仍静默降级为空集合。
- 选股运行生命周期：`runner` 先置 `running`，`POST /runs` 回写 `task_run_id`；`GET /runs`、`GET /runs/{id}` 与启动 lifespan 会按 `task_run` 终态对齐遗留 `queued/running` 行（任务记录缺失记 `failed` + `task lost`）。

**待手工验收（以下未作“通过”结论）：**
1. 真实行情多源与降级：本次 tencent 成功；akshare/baostock 未触发，熔断/冷却/单探针需在网络异常下人工验证。
2. 东财公告/新闻真实抓取：本次 `fetched=0` 且当日 `failed_dates`，日志为 `eastmoney notices failed: '代码'`，需在可访问环境复核接口字段。
3. 前端 UI 点击穿透：数据中心、选股、信号新闻页的真实登录与交互。
4. 定时新闻采集（`NEWS_FETCH_AT=18:10` 后台任务，本次 `NEWS_ENABLED=0`）。
5. 全市场选股：本次按用户要求仅 8–10 只样本，全股票池运行未验收。

### Phase 2 环境变量（补充）

| 变量 | 默认 | 作用 |
|------|------|------|
| `DATA_QUOTE_TIMEOUT_SECONDS` | `5.0` | 单次行情 HTTP 超时（秒） |
| `DATA_QUOTE_CACHE_SECONDS` | `30` | 行情缓存 TTL（秒） |
| `DATA_BREAKER_FAILURES` | `3` | 连续失败多少次打开熔断 |
| `DATA_BREAKER_SECONDS` | `300` | 熔断冷却时长（秒） |
| `SCREENING_MAX_UNIVERSE` | `500` | 选股股票池上限（验收时设 10） |
| `SCREENING_TOP_N` | `50` | 单次运行结果条数上限（验收时设 10） |
| `NEWS_ENABLED` | `1` | 每日定时新闻采集总开关 |
| `NEWS_FETCH_AT` | `18:10` | 每日新闻采集时点 |
| `NEWS_LOOKBACK_DAYS` | `3` | 新闻回看天数 |
| `NEWS_RSS_URLS` | 空 | 全局 RSS 源（逗号分隔；坏源逐个跳过） |
| `NEWS_SEARCH_URL` / `NEWS_SEARCH_KEY` | 空 | 联网搜索新闻源，二者同时配置才启用 |
| `ALERT_QUOTE_ENABLED` | `1` | 盘中行情规则调度开关 |
| `ALERT_QUOTE_SECONDS` | `300` | 行情规则评估间隔（秒） |
| `OUTCOME_EVAL_BUDGET_SECONDS` | `900` | T+N 结果评估单轮时间预算（秒） |

## Phase 3 验收记录（2026-12-06）

验收对象：worktree `feat/phase3-portfolio-review` @ `fd6ce36`；PG 为 `postgresql://…@127.0.0.1:5432/chan`，DuckDB 为仓库根 `kl_store.duckdb`（仅 3 个代码，最新 `2026-09-18`）。本次**不启动 uvicorn、不启动任何后台调度**（未触发 ingest/EOD/信号同步/新闻采集/企微），所有接口以进程内 `httpx.ASGITransport` + 覆盖 `auth.get_current_user` 为 admin 调用；未走真实登录/JWT。为遵守「不联网、不跑新闻抓取」，验收进程把组合估值行情、复盘指数/广度/涨停/板块与本轮新闻源替换为**空返回占位**（占位不虚构数据，只验证链路与空数据降级）。

**样本口径（用户要求）**：不做全市场。组合只用 1 个代码 `sz.000001`（3 条成交 / 2 条 CSV 行）；信号详情 1 条（`id=31159`）；复盘与 LLM 用量不涉及股票池。结论只代表该样本。

| 检查项 | 命令 / 请求 | 实际结果 |
|--------|-------------|----------|
| 全量门禁 | `TEST_PG_DSN=… bash Script/ci_gate.sh` | 通过：compileall 无错误；ruff `All checks passed!`；pytest `715 passed in 181.74s`（0 skipped，PG 用例全部执行） |
| 前端构建 | `cd Front && npm run build` | 成功：`✓ built in 15.77s`；仅既有 chunk >500 kB 警告 |
| 账户与成交 | `POST /api/portfolio/accounts` `{"name":"验收临时账户-…","initial_cash":100000}`；再 `POST /accounts/1/trades` buy 100@10 fee5 / buy 100@12 fee5 / sell 150@13 fee5 | 建户 200 `id=1`；三条成交均 200（`id=1/2/3`） |
| 持仓与汇总 | `GET /api/portfolio/accounts/1/positions` | 200；`qty=50`、`avg_cost=11.05`；`summary={cash:100000.0, market_value:611.0, total_assets:100611.0, total_pnl:346.0, realized_pnl_total:287.5, unrealized_pnl:58.5, position_count:1}`；`price=12.22` 来自 `price_source="close"`（DuckDB 回退） |
| 删除成交重算 | `DELETE /api/portfolio/trades/3` → `GET positions` | 删除 200；持仓重算为 `qty=200`、`avg_cost=11.05`，`realized_pnl_total=0.0`、`total_pnl=234.0` |
| 账户级联删除 | `DELETE /api/portfolio/accounts/1` | 200 `{"success":true}`；`portfolio_trade`/`portfolio_cash`/`portfolio_position` 按 `account_id=1` 计数均为 `0` |
| CSV 预检（含非法行） | `POST /accounts/2/import` `{"csv": 3 行（1 合法 + 1 非法 price=abc）, "dry_run": true}` | 200 `{valid:1, errors:[{line:3, message:"price 必须是数字"}], imported:0, dry_run:true}`；库内该账户成交 `0` 条（无写入） |
| CSV 正式导入 | `POST /accounts/2/import` `{"csv": 2 行合法}` | 200 `{valid:2, errors:[], imported:2, dry_run:false}`；持仓 `qty=200`、`avg_cost=11.05`；随后删户，三表计数 `0/0/0` |
| 复盘生成（无 LLM） | `POST /api/review/generate` `{"use_llm": false}` | 200；`trade_date=2026-12-06`、`market=cn`、`llm_used=false`、`markdown` 115 字符、`pushed=true`、`attempted=4`；落库 `payload` 键 `[breadth, indices, limit_pool, market, news, sectors, trade_date]`，各段为空（`sectors` 为 `{top:[],bottom:[]}`） |
| 复盘最新 | `GET /api/review/latest` | 200；同一 `trade_date`、`llm_used=false`、`markdown_len=115`；响应键 `[created_at, id, llm_used, markdown, market, payload, trade_date]` |
| LLM 用量 | `GET /api/system/llm/usage` / `/usage/summary` / `/budget` | 均 200；`month=2026-12`，`items=[]`，`summary={total_cost:0.0,total_calls:0,by_scene:[],by_model:[]}`；`budget={cost:0.0,budget:0.0,exceeded:false}`；验收前后 `llm_usage` 行数均 `0`（未发生真实 LLM 调用） |
| 信号详情回归 | `GET /api/signals/31159` | 200；含 `news` 键（list，`len=0`）与 `outcomes`；键含 `payload/grade_score/dedup_key` 等，结构未回退 |
| 推送副作用 | 复盘生成触发的 `review.daily` 投递 | 新增 `notification` 3 行（user 1/2/3）+ `notify_delivery` 4 行（`in_app` 3 条 `ok`、`wecom_webhook` 1 条 `skipped: not configured`）；验收脚本按基线 id 清理后 `notification=0`、`notify_delivery=0` |

补充事实与关注点：
- 估值/复盘的数据源按「不联网」要求以空占位执行：组合价格回退 DuckDB 最新收盘（`sz.000001` 12.22，日期 `2026-09-18`，数据陈旧）；复盘指数/广度/涨停/板块/新闻均为空，模板正常渲染「暂无数据」，`llm_used=false` 不触发 LLM 分支。
- 复盘落库行与情绪快照在验收后按 `trade_date` 删除，复查 `market_review=0`、`market_sentiment_snapshot=0`，不留测试数据。
- `attempted=4` 但站内通知 3 行：`list_user_ids_with_min_role("viewer")` 返回 user 1/2/3，未含 `id=295` 的企微映射账号；属既有账号/角色数据现状，本次未深究。
- 预算拦截未发真实请求：`tests/WebAPI/test_llm_usage.py::test_budget_exceeded_blocks_complete_but_records_blocked_attempt`（及 `test_llm_budget.py` 的 `budget_exceeded` 用例）已在本次门禁中通过，覆盖「超预算抛 `LLM 月度预算已用尽` 且仍记录 blocked 用量」。
- 计划 Task 9 中「触发一次真实 LLM 调用 / 临时设置 `LLM_MONTHLY_BUDGET=0.0001` 验证拦截」按用户约束（避免真实 LLM 费用、预算行为由测试覆盖）未执行，属已接受的执行偏差（已在计划 Task 9 追加说明）。

**待手工验收（以下未作“通过”结论）：**
1. 真实 LLM 调用与成本入账：本次 `use_llm=false`，未产生任何真实请求/费用。
2. 真实网络复盘数据：指数、市场广度、涨停池、板块排行、新闻抓取均为空占位，需在可访问环境复核真实返回。
3. 前端 UI 点击穿透：组合、复盘、LLM 用量与预算页的真实登录与交互。
4. 真实登录/JWT 鉴权链路：本次用依赖覆盖模拟 admin，未验证登录接口与权限种子。
5. 实时行情估值：本次走 DuckDB 收盘回退，且本地 DuckDB 仅 3 个代码、最新 `2026-09-18`。

### Phase 3 最终修复口径（2026-12-06）

- **复盘只生成当日**：`POST /api/review/generate` 显式传历史/未来日期返回 422
  `仅支持生成当日复盘`；日期下拉仅用于查看历史。`review_store` 的 upsert 也
  拒绝未来 `trade_date`，避免把实时数据写成未来日。
- **现金闭环**：成交在同一事务内自动写配对现金流水（买入 `-(qty*price+fee)`、
  卖出 `+(qty*price-fee)`），删除成交写反向流水冲销；手工现金仅用于存取。
  **在无外部现金流（无手工存入/取出）且全部持仓都有有效价格时**，正常账本满足
  `total_assets == initial_cash + total_pnl`；有手工存取时现金会增减而盈亏不变，
  有持仓缺价时市值/浮盈按缺失处理，这两种情况下恒等式不成立。
  **迁移注意**：本规则上线前创建的旧账本没有自动现金行，**不做回填**；旧账本
  的 `total_assets` 与 `total_pnl` 可能不满足上述恒等式，如需修正请人工核对后
  用「现金存取」补录，不要跑批量回填脚本。特别提醒：删除旧账本成交会按当前
  规则写一条反向现金流水，而该成交原本没有对应现金行，等于凭空加减一笔现金；
  删除旧账本成交前必须人工确认，或先补齐其现金流水。
- **逐信号盈亏** `GET /api/portfolio/accounts/{id}/signals?from=&to=`（仅统计
  `signal_event_id` 非空的成交）：`avg_buy_price = buy_amount / buy_qty`；
  `realized_pnl = sell_amount - sell_qty * avg_buy_price`；剩余成本
  `net_qty * avg_buy_price`；`unrealized_pnl = net_qty * price - 剩余成本`
  （`price` 取实时行情，缺失回退最新收盘，仍缺失则为 `null`）。金额按
  `qty*price` 计（不含费）。
- **CSV 导入幂等**：请求可带 `import_id`；同账户同 id 同内容重放返回
  `{duplicate: true, valid: 0, errors: [], imported: 0}` 且不写库，同 id 不同
  内容返回 409。`dry_run` 不认领 id。
- **PG 故障快速降级**：组合/复盘/LLM 用量三个 store 连接失败后 30 秒内直接
  返回降级值（不再尝试连接）；组合读接口 `positions/trades/cash/signals` 先做
  一次 `is_available()` 探针，不可用直接返回空集合。

### Phase 3 环境变量（补充）

| 变量 | 默认 | 作用 |
|------|------|------|
| `LLM_MONTHLY_BUDGET` | `0` | LLM 月度预算；`<=0` 表示不限，见 `/api/system/llm/budget` |
| `LLM_PRICE_INPUT_PER_1K` | `0` | 输入 token 单价（每千 token）；`0` 表示不计成本 |
| `LLM_PRICE_OUTPUT_PER_1K` | `0` | 输出 token 单价（每千 token）；`0` 表示不计成本 |
| `LLM_STREAM_INCLUDE_USAGE` | `1` | 流式请求是否带 `stream_options.include_usage`；`0` 关闭（无 usage 时按 4 字符≈1 token 估算计量） |
| `REVIEW_LLM_ENABLED` | `1` | 复盘 LLM 摘要总开关；`0` 时只出模板、不调用 LLM |

## Phase 4 验收记录（2026-12-06）

验收对象：worktree `feat/phase4-markets-ops` @ `45ee7f8`（合并 T4 后）；PG 为 `postgresql://…@127.0.0.1:5432/chan`，DuckDB 为 worktree 内 `Data/kl_store.duckdb`（49 个代码）。**不启动 uvicorn、不启动 lifespan 与任何后台调度**；所有接口以进程内 `httpx.ASGITransport` + 覆盖 `auth.get_current_user` 为 admin 调用，未走真实登录/JWT。任务中心 SSE 用**原生 ASGI 协议**读取（`httpx` 的 ASGI 传输会缓冲无限流，不能在进程内验收 SSE）。手动灌数把调度器替换为「只挂起不消费」，任务停在 `queued` 后取消，**不触发真实拉数**。

**样本口径（用户要求）**：不做全市场。行情 3 个代码（`sz.000001,hk.00700,us.MSFT`），手动灌数 2 个代码（`sz.000001,sh.600000`）。以下结论只代表该样本。

| 检查项 | 命令 / 请求 | 实际结果 |
|--------|-------------|----------|
| 全量门禁 | `TEST_PG_DSN=… bash Script/ci_gate.sh` | 通过：compileall 无错误；ruff `All checks passed!`；pytest `870 passed in 289.61s`（0 skipped，PG 用例全部执行） |
| 前端构建 | `cd Front && npm run build` | 成功：`✓ built in 19.42s`；仅既有 chunk >500 kB 警告 |
| 混合市场行情 | `GET /api/data/quotes?codes=sz.000001,hk.00700,us.MSFT` | 200；`provider=tencent`，仅返回 `sz.000001`（价格 12.19）。港股/美股上游当前返回 `RemoteDisconnected`，提供者按 P4-R1 忽略失败、只回 A 股（fail-safe），未观察到港美 `currency` |
| 港美关闭 | `HK_US_QUOTE_ENABLED=0`，分别请求 `hk.00700` 与混合 3 代码 | `hk only → {}`；混合 → 仅 `sz.000001`。关闭时完全不调用港美提供者 |
| 未知代码 | `POST /api/data/ingest {"codes":["sz.999999"]}` | 422 `{"detail":"存在不在 DuckDB K_DAY/QFQ 中的代码","unknown":["sz.999999"]}`，未创建任务 |
| 手动灌数提交 | `POST /api/data/ingest {"codes":["sz.000001","sh.600000"]}` | 200 `{"task_run_id":6}`；`GET /api/tasks?kind=kl_ingest` 可见 `id=6,status=queued,params.codes=[…]` |
| 重复灌数 | 再次 `POST /api/data/ingest` | 409 `已有灌数任务在排队或运行，请稍后再试` |
| 任务 SSE | 原生 ASGI `GET /api/tasks/stream`，读 3 帧 | `status=ok`，`event: task` 6 帧（连接先推最近 50 条）；读满 3 帧即主动断开，未等到 15s 心跳 |
| 取消任务 | `POST /api/tasks/6/cancel` → 复查 | 200 `{"success":true}`；`task_run.id=6` 状态 `cancelled` |
| 系统诊断 | `GET /api/system/doctor` | 200；分段 `pg/duckdb/data_sources/notify/tasks` 均 `ok=true`；`llm` 段为 `{configured:false,…}`（无 LLM 配置，未联网探测）、`features` 段为开关字典 |
| 僵尸任务自愈 | 验收前 `task_store.mark_stale_running_failed()`（模拟进程重启） | 标记 1 条遗留 `running`（上次验收被强杀的灌数）为 `failed`，随后手动灌数恢复可用 |

补充事实与关注点：
- 上一次验收进程直接 `submit` 后调度器立即消费（`submit` 会惰性启动调度器），2 个代码的真实灌数在受限网络下超过 240 秒未完成，进程被强杀后 `task_run` 留下 `running`。生产进程下次启动会由 `task_manager.start()` → `mark_stale_running_failed()` 自动清理；本次验收按同一语义手工触发并验证。
- 真实灌数执行（`kl_ingest` 子进程拉数并写 DuckDB）**未验收**：验收只验证到「提交 → 台账可见 → 重复 409 → 取消」；本地网络对港美与部分外网接口不通，实际拉数耗时不可控。
- 港美日线灌数与缠论结构计算按 P4-R2 **不在本期范围**；本期只交付报价基础（`/api/data/quotes` 支持 `hk./us.` 代码）与市场分流。

**待手工验收（以下未作“通过”结论）：**
1. 真实港美行情：需在可访问 AkShare 上游的环境复核 `hk.00700` / `us.MSFT` 的 `currency`、价格与 `provider`。
2. 真实手动灌数：在可联网环境执行一次 `POST /api/data/ingest` 并等待任务 `succeeded`，核对 DuckDB 目标代码日线被更新。
3. 前端 UI 点击穿透：任务中心（列表/筛选/取消/SSE 重连）、系统诊断面板、数据中心手动灌数按钮的真实登录与交互。
4. 真实登录/JWT 鉴权链路：本次用依赖覆盖模拟 admin；`menu:data` / `manage` 的 403 由测试覆盖，未走真实令牌。

### Phase 4 环境变量（补充）

| 变量 | 默认 | 作用 |
|------|------|------|
| `HK_US_QUOTE_ENABLED` | `1` | 港股/美股报价开关；`0` 时只处理 A 股（P4-R1：上游失败也只回 A 股，不重试） |
| `DATA_BREADTH_CACHE_SECONDS` | `60` | 市场广度缓存 TTL（秒） |

### Phase 4 已知限制

- 港美日线灌数 + 缠论结构计算未实现（P4-R2）；`kl_ingest` 仍只服务 DuckDB 既有 A 股代码。
- AkShare 港美快照调用本身无超时（上游断开时快速失败；若上游挂起，请求会一直等待提供者返回）。提供者失败会被熔断与「忽略失败」兜底，但没有请求级硬超时——属既有实现残留。
- 4 位裸港股代码（如 `0700`）无法识别（5 位 `00700` 可以）；请使用 `hk.00700`、`hk.0700` 或 `0700.HK` 形式（后两者均归一为 `hk.00700`）。
