# Phase 5 独立代码审查（2026-12-13）

> 范围：Phase 5 已提交实现（5.0–5.6），审查基线 `HEAD=767d596`；本报告记录
> 发现与处置。审查为 fresh-context 只读审查，**不是** EB-MiniMax-M4 会话。

## 审查结论

初版结论：**不能直接判为可交付**，阻断项为 C1（`multi_axis.min_score` 串用为
BSP 评级门槛）与 C2（5.5 每 code 重复读全市场数据）。两项已修复并补回归测试；
M1 共线剔除默认闭环也已收口。修复后全量门禁 **1505 passed / 244 skipped**。

## Critical

| 编号 | 问题 | 处置 |
|---|---|---|
| C1 | `multi_axis.min_score`（总分门槛）被 `_load_bsp_signals` 当成 `grade_score` 下推 SQL，结构轴计算前就静默删掉低评级买点 | ✅ `_load_signals` 对 `multi_axis` 只传 `bsp_days`，不再传 `min_score`；`test_multi_axis_min_score_is_not_pushed_as_bsp_grade` 钉住 |
| C2 | 5.5 每只 code 重复读全市场 `sector_daily`/台账，回填把所有 code 缓存常驻内存 | ✅ 新增进程级 `_MarketSnapshot`（板块/主线/情绪/结构一次加载、TTL 复用）；`backfill` 按 code 处理并释放个股缓存；结构改为快照内一次批量读 |

## Major

| 编号 | 问题 | 处置 |
|---|---|---|
| M1 | 共线剔除默认路径未闭环；3~4 样本也会进剔除清单 | ✅ 增加默认文件 `Data/factor_collinear.json`（存在即生效）；`collinear` 要求 `samples >= MIN_SAMPLES`；payload 再过滤；补小样本测试 |
| M2 | 因子轴 85 个因子等权，未用 `category/tier` | ✅ 默认只取 `momentum/signal/sentiment` 三类（`FACTOR_CATEGORIES` 可覆盖）；显式传入 `factor_ids` 时尊重调用方；补类别过滤测试 |
| M3 | 守门「无法判定」但默认仍写 `context_score` | ✅ 改为**默认停写**；需要积累样本时显式 `BSP_CONTEXT_WRITE=1`；CLAUDE.md/计划同步 |
| M4 | `_rank` 把净流入/涨幅都空的板块按 0 参与排名 | ✅ `_rank_rows` 与选股侧同口径：两者都空不参与排名 |
| M5 | 情绪轴只认 BSP 当日，其余轴有 10 日回看 | ✅ 情绪也按 `<= day` 取最近一条并受 `STALE_DAYS` 限制（不引入未来） |
| M6 | 守门样本量用 `samples` 而非 `dir_known` | ✅ 高/低组 `dir_known` 也必须 ≥30；报告新增「方向已知」列；补测试 |
| M7 | 5.0 基线用 `signal_event.grade_score` 快照而非 `bsp_index` 当前值 | ✅ 在基线报告口径说明中明确：分档固定为信号当时快照，避免重算漂移；确认状态仍取 `bsp_index.is_sure` |
| M8 | `multi_axis` 的 BSP 回看窗口固定 5 天 | ✅ 新增 `bsp_days` 参数（1~60），runner 透传 |

## Minor（已修）

- runner 模块 docstring 改为流动性排序。
- `stock_pick` 落账前补最新收盘价（`evidence_json.price` 不再恒 None）。
- `stock_pick` 改用 `upsert_many`，首次写入不再被标 `backfilled=True`。
- `_context_inputs` 校验 `data.code`，跨 code 误用自动重建。
- 情绪炸板率兼容 `broken_rate` / `broken_ratio` / `evidence.broken_rate`。
- `ci_gate.sh` 的 compileall/ruff 纳入 `Script/`（Phase 5 四个脚本已过 lint）。
- `_missing_fields` 只统计契约键，避免 `context_json` 被额外键污染。
- 非法 `SCREENING_UNIVERSE_ORDER` 首次告警。
- 补边界常量、`multi_axis` 参数串用、`dir_known` 不足、小样本共线等测试。

## 未修/残留

1. **5.6 正式结论仍无法判定**：本机 `sector_daily` 只有 2026-12-11 一天，历史
   BSP（≤2026-12-10）没有板块轴；需等 `sector_daily` 与情绪/主线日推积累后再跑
   `backfill_bsp_context.py` + `gate_bsp_context.py`。
   **已做功能验证**：在 DuckDB 副本上用 200 只成分股等权收益派生 77 个板块的
   `sector_daily`，回填 `bsp_index_verify` 并跑守门（min_samples=10）→ 通过
   （21/13 组，T+10 +15.38pp）；仅证明链路可用，**不是统计结论**。
2. **`list_structures` 读路径仍会执行 `_ensure_tables` 的 DDL**：现在每个
   市场快照只调一次，影响已收敛；如后续仍嫌重，可把 ensure 提前到 run 启动。
3. **5.4 形式化消融回测**（关掉任一轴看胜率变化）未做；需 `stock_pick`
   T+N 样本积累后补。

## 验证

- `bash Script/ci_gate.sh`：**1505 passed / 244 skipped**（含 `Script/` lint）。
- 真 PG：`test_bsp_context.py` / `stock_pick` / `screening` / `gate` 切片通过。
- 真数据：`_context_inputs("sz.000001", "2026-12-11")` 三轴齐备（context 2 分）；
  `2026-12-10` 板块轴按无前视规则保持 None。
