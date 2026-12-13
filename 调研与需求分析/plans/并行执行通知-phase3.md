# 并行执行通知 — Phase 3（2026-12-13）

> 用途：告知同一工作树内其它会话「哪些文件已被 Phase 3 占用/提交」，避免互相回退。
> 覆盖范围：本文件只描述 **Phase 3 Task 3.3–3.6**，Phase 2 的旧通知见
> `并行执行通知.md`（已过期，其 5 条 lane 早已合入）。

## 已提交（main，按顺序）

| 提交 | 内容 | 触碰文件 |
|---|---|---|
| `954ebf3` | 3.3 情绪周期判定 + 验证脚本 | `WebAPI/predictions/sentiment.py`、`Script/validate_sentiment.py`、`WebAPI/tasks/eod.py`、`tests/WebAPI/predictions/test_sentiment.py`、`tests/WebAPI/tasks/test_eod*.py` |
| `cda43ab` | 3.4 板块资金判定 | `WebAPI/predictions/sector_flow.py`、`WebAPI/tasks/eod.py`、`tests/WebAPI/predictions/test_sector_flow.py`、`tests/WebAPI/tasks/test_eod*.py` |
| `b1e7dea` | 3.5 可选上下文段 | `WebAPI/agents/tools/chan_structure.py`、`WebAPI/predictions/sentiment.py`、`tests/WebAPI/test_sentiment_sections.py` |
| `26d0c76` | 3.6 三个 Agent 工具 | `WebAPI/agents/tools/sentiment.py`、`WebAPI/agents/registry.py`、`WebAPI/agents/runner.py`、`Debug/test_agent_tools.py`、`tests/WebAPI/test_sentiment_tools.py` |
| `41f9ef9` | 台账 + 区分度报告 | `调研与需求分析/plans/并行执行台账.md`、`调研与需求分析/reports/phase3-情绪区分度.md` |

## 对外接口契约（其它 lane 可直接消费）

- `prediction_event(kind='market_sentiment')`：`axes_json` 除嵌套 `indicators` /
  `percentiles` 外，**平铺** `cycle`、`broken_rate`、`limit_up_count`、
  `max_streak`、`seal_ratio_mean`；缺值时不写键。
- `prediction_event(kind='sector_flow')`：`target_key=BK####`，`axes_json` 含
  `direction` / `net_inflow` / `net_inflow_rate` / `streak_days` /
  `concentration` / `main_retail_divergence` / `rank_today` / `rank_change`。
- `POST_STEPS` 现为：`signal_sync → outcome_eval → prediction_eval → alert_eod →
  market_snapshot → sentiment_judge → sector_snapshot → money_flow_snapshot →
  sector_flow_judge → factor_snapshot → market_review`。改 `eod.py` 时请保留这两个
  judge 步骤（读取失败时它们不写状态行）。

## 观察到另一会话在改（本会话未触碰，也不提交）

`ChanAnalyse/DataAPI/DuckStore.py`（`limit_pool_daily` 注册）、`Data/snapshot_market.py`、
`Data/eastmoney_sectors.py`、`WebAPI/signals/kl_reader.py`（`money_flow_snapshot`）、
`WebAPI/screening/runner.py` / `strategies.py`、`tests/WebAPI/screening/*`、
`tests/DataAPI/test_limit_pool_daily.py`、`Script/check_sector_code_map.py`。

> 这些文件处于未提交状态；本会话刻意没有修改 `kl_reader.py` / `DuckStore.py`，
> 也没有把它们的改动卷进 Phase 3 的提交。
