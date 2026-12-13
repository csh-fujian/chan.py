# 并行执行通知：Phase 6 Task 6.2（2026-12-13，已收工）

> 目的：主树有并行会话正在推进 Phase 3–7；本泳道与它们的文件面只在三处**追加**
> 相交。本文件记录开工/收工状态，收工后保留备查。

## 泳道状态（已收工）

| 泳道 | 任务 | worktree | 分支 | 状态 |
|---|---|---|---|---|
| `lane-p6-institution` | Phase 6 Task 6.2 机构席位落库 + 机构行为代理 | 已删除 | 已删除（`79309c2`，已并入） | ✅ **合并 `674495e` + review 修复 `821755c`**；worktree/分支已清理 |

## 本泳道只改了这些文件

- `ChanAnalyse/DataAPI/DuckStore.py`（仅 `_TABLES` 加 `institution_seat_daily`）
- `Data/snapshot_institution.py`（新）
- `WebAPI/predictions/institution.py`（新）
- `WebAPI/signals/kl_reader.py`（仅加 `institution_seats`）
- `WebAPI/tasks/eod.py`（`POST_STEPS` 加 `institution_snapshot` / `institution_judge`；另修 `_run_snapshot_script` 字符串日期，见下）
- `tests/DataAPI/test_snapshot_institution.py`、`tests/WebAPI/predictions/test_institution.py`（新）
- `tests/WebAPI/tasks/test_eod.py`、`tests/WebAPI/tasks/test_eod_review.py`（期望序列/短路同步）
- 文档：`_raw/实测记录-龙虎榜.md`、`_raw/lhb_probe.json`、Phase 6 计划、并行台账

## 与并行会话的交集（均已按并集解）

| 文件 | 本泳道追加 | 并行会话追加 |
|---|---|---|
| `ChanAnalyse/DataAPI/DuckStore.py` | `institution_seat_daily` 表 | `limit_pool_daily` 等 Phase 4 表 |
| `WebAPI/tasks/eod.py` | 2 个步骤 + 字符串日期修复 | `sentiment_judge` / `sector_flow_judge` 等 |
| `WebAPI/signals/kl_reader.py` | `institution_seats()` | 3.3/3.4 的序列 reader |

## 验证结果

- 新增 **34 用例**；合并后 main 全量 **1320 passed / 242 skipped**，`ci_gate` 通过；
- `Debug/test_agent_tools.py` / `Debug/test_push_renderer.py` 均 `ALL PASS`；
- 真机实测：5 个确定端点 200，7 个按日期/按代码候选 422（无回补通道）；
- 真机 E2E：99 原始行 → **91 行**（8 组多标签重复折叠）；`judge` 当日 16 只全
  `样本不足` → 无突增、任务 skipped；本机 PG 写路径已单独验证并清理。

## ⚠️ 顺带修复的 Phase 2 遗留（影响所有快照步骤）

`eod._run_snapshot_script` 直接对 `trade_date.isoformat()`，而调度器传入的是
**字符串**（`run_post_chain(today: str)`）→ 真实日终链路里 `market/sector/
money_flow/factor/institution` **5 个快照步骤全部 AttributeError**。已在
`821755c` 用 `_iso_date()` 兼容并补链路级测试。**Phase 2 的“快照已验证”结论
只覆盖脚本本身，不覆盖日终接线**；其它依赖快照的复盘/判定此前在自动链路中
实际拿不到当日表。

## Phase 6 其余任务（暂停中）

截至 2026-12-13 15:10 的依赖现状：

| 任务 | 依赖 | 现状 |
|---|---|---|
| 6.1 市场风格 | Phase 3.3 ✅、**Phase 4.1 主线 ❌（正在 `lane-p4-mainline` 开发）** | 等 4.1 |
| 6.3 单股综合分析 | Phase 3.5 ✅、3.6 ✅、5.3 因子 ✅ | 依赖已就绪，按用户指示等整轮完成 |
| 6.4 复盘升级 | 3.3 ✅、3.4 ✅、**4.1 ❌**、6.1 ❌ | 等 4.1 |
| 6.5 归因升级 | Phase 3.3/3.4 台账 ✅、Phase 2 四表 ✅ | 依赖基本就绪，同样等整轮完成 |

按用户 2026-12-13 指示：依赖 Phase 3–5 的任务等其完成后再继续。

---

## 恢复执行（2026-12-13，Phase 2/3/4/5 已完成，4.1 已合入）

三条泳道并行开工，均在**独立 worktree**，不改主树、不 `git add -A`：

| 泳道 | 任务 | 触碰文件 | 与主树并行会话的交集 |
|---|---|---|---|
| `lane-p6-style` | 6.1 市场风格 | `WebAPI/predictions/style.py`（新）、`predictions/kinds.py`、`tasks/eod.py`、`tasks/task_manager.py`、`tests/WebAPI/predictions/test_style.py`（新） | `predictions/` 目录不同文件；`eod.py` 追加 `style_judge`（与 6.2 已合入的 `institution_*`、并行会话的快照/判定步骤按并集排） |
| `lane-p6-analysis` | 6.3 单股综合分析 | `agents/registry.py`、`agents/tools/chan_structure.py`、`agents/runner.py`（最小）、`Debug/test_agent_tools.py`、`tests/WebAPI/test_analysis_*.py`（新） | 无（主树并行会话在 `signals/kl_reader.py`、`screening/runner.py`） |
| `lane-p6-attribution` | 6.5 归因升级 | `WebAPI/attribution_evidence.py`（新）、`llm_prompts.py`、`routers/monitor.py`、`tests/WebAPI/test_attribution_prompt.py`（新） | 无 |

6.4 复盘升级在 6.1 落地后单独做（与 6.5 共享 `llm_prompts.py`，串行避免冲突）。

> 当前主树有另一会话的未提交改动（`Data/snapshot_*.py`、`predictions/sentiment.py`、`screening/runner.py`、`signals/kl_reader.py` 及测试），本泳道**不碰这些文件**。
