# Phase 0 整分支 review — fix wave 报告

- 分支：`phase0-mairui`，review 范围 `e0c1839..aba1bf9`
- 基线：744 passed / 186 skipped（review 独立验证）
- 本轮范围：5 个 Important（I-1～I-5）+ 1 个合并前必修的机制问题（M-1，对应 review deferred #5）
- 结果：**752 passed / 186 skipped**；`Debug/test_agent_tools.py` ALL PASS
- 未触碰：其余 14 条已裁定「合并后处理」的 Minor；`CChan`/`CBiList`/`CSegListChan`/`CZSList`/`CBSPointList` 零改动

---

## I-1 · `routers/stocks.py` — `stocks_status` 不再阻塞事件循环

**改动**（`WebAPI/routers/stocks.py`）

- 把原 `async def stocks_status()` 的同步体原样抽成 `_stocks_status_sync() -> dict`（DuckDB 存在性检查、`KLineStore(read_only=True)` 自旋查询、异常→全 0 兜底，返回结构/键不变）。
- 端点改为两行：

```python
@router.get("/status")
async def stocks_status():
    return await asyncio.to_thread(_stocks_status_sync)
```

与 `routers/system.py` 的 `/doctor`（`await asyncio.to_thread(_build_doctor_report)`）同一范式。`asyncio` 在模块顶部原本已导入。

**覆盖测试**：现有 `tests/WebAPI/test_kline_readonly_lock.py::test_stocks_status_retries_on_lock_conflict` 直接 `asyncio.run(stocks_router.stocks_status())`，仍断言撞锁后第二次连接成功且统计不被降级为 0 —— 该用例在本轮全量中通过，同时证明 `to_thread` 路径下 monkeypatch 的模块全局仍生效。

---

## I-2 · `periods` 上限 + 同级别去重

**改动**

1. `WebAPI/agents/registry.py`：`get_multi_level_structure` 的 `periods` schema 增加 `"maxItems": 4`，描述补「最多 4 个」「同级别别名（如 1d 与 D）会自动合并」。
2. `WebAPI/agents/tools/multi_level.py`
   - 新增 `_MAX_PERIODS = 4` 与引导文案 `_TOO_MANY_TEXT`（「最多支持 4 个周期（如 1d、30m、5m、1m），请精简后重试。」）。
   - 新增 `_dedupe_periods()`：按 `PERIOD_MAP` 解析出的 `KL_TYPE` 去重，保留首次出现顺序；未知周期按原始字符串去重（保证每条「不支持的周期」提示仍各出现一次）。
   - `get_multi_level_structure` 在收集/清洗周期后先 `_dedupe_periods`，再去重后 `len > 4` 返回引导文案（不抛异常、不触发任何计算）。
3. 测试（`tests/WebAPI/test_multi_level_tool.py`）
   - `test_too_many_periods_returns_guidance_without_computation`：5 个周期 → 含「最多支持 4 个周期」、不含周期块、`build_structure_context` 调用次数为 0。
   - `test_alias_periods_deduped_by_kl_type`：`["1d","60m","D","1h"]` → 只调 `1d`/`60m` 各一次，输出只有两个周期块。
   - `test_deduped_aliases_do_not_count_toward_limit`：5 个别名去重为 4 个级别 → 正常返回，四个级别各算一次。
   - `test_tool_registered_in_specs_and_funcs` 增加 `periods.maxItems == 4` 断言。

**偏离说明（1 处）**：上限判定放在去重**之后**。理由：去重后的数量才等于真实 CChan 计算次数；`["1d","D","30m","5m","15m"]` 原始 5 项但只需 4 次计算，若按原始长度拒绝会误伤合法请求。原始的 12 周期用例仍然被拒绝，超时风险已消除。已用 `test_deduped_aliases_do_not_count_toward_limit` 钉住该语义。

---

## I-3 · 提示词补齐新工具 + 免责声明

**改动**（`WebAPI/agents/registry.py`）

- `_STRUCTURE_PROMPT` 工作步骤由 4 步扩为 6 步：
  - 新增「跨级别联立 → `get_multi_level_structure(code, periods)`（最多 4 个周期）」；
  - 新增「问某类买卖点/形态历史表现或胜率 → `query_signal_outcome(kind, bsp_type, horizon)`；引用必须带『历史统计，不构成投资建议』」；
  - 原「逐层分析」「只覆盖最近片段」顺延为第 5、6 步。
- `_MARKET_PROMPT` 新增一步：问历史胜率/信号表现时调用 `query_signal_outcome`，引用结论带同一免责声明。
- `_DISCIPLINE` 新增一条：「引用历史统计或胜率数据时，必须在回答中附上『历史统计，不构成投资建议』。」（五个 agent 的提示词都拼了 `_DISCIPLINE`，监控/助手/兜底一并受益）。

**覆盖**：`Debug/test_agent_tools.py` 的提示词约束（≤60 行、禁用词「推荐买入/满仓/胜率承诺」）全部通过；提示词文本本身由该脚本的注册表用例覆盖。

---

## I-4 · K 线成交额/换手率改为 agent 链路显式开启

**改动**

1. `WebAPI/serializer.py`
   - `_serialize_klines(kl_list, with_trade_metrics: bool = False)`：只有开关为 True 时才写 `turnover`/`turnover_rate`；**`None` 时整键省略的语义完全不变**（未改动 `value is not None` 分支）。
   - `serialize_chan(..., with_trade_metrics: bool = False)` 透传给 `_serialize_klines`。
2. `WebAPI/chan_service.py`
   - `get_serialized_chan(symbol, period, with_trade_metrics: bool = False)` 透传开关。
   - 新增 `_without_trade_metrics(result)`：写缓存前剥离 K 线的两个成交字段，保证 agent 链路不会把「胖」K 线写进 `chan_stable_prefix`，`/api/klines` 的缓存命中口径保持默认（瘦）结构；返回给 agent 的 `result` 本身不变。
3. `WebAPI/agents/tools/chan_structure.py`：`build_structure_context` 调 `get_serialized_chan(..., with_trade_metrics=True)`。

**调用方核对**（`serialize_chan`）

| 调用点 | 开关 |
|---|---|
| `WebAPI/main.py:212`（`/api/klines`） | 默认 False |
| `WebAPI/cache.py` docstring 示例 / `chan_service` 计算链路 | 默认 False |
| `Debug/test_divergence_serialize.py`、`Debug/test_entry_dual_link.py` | 默认 False（不关心成交字段） |
| `chan_structure.build_structure_context`（agent 链路） | **True** |

**测试**

- `tests/WebAPI/test_chan_structure_context.py::test_serialize_chan_trade_metrics_opt_in`：用真实 `_serialize_klines`/`serialize_chan` + 最小 fake `kl_list`，断言签名默认值为 `False`、默认输出不含两键、`with_trade_metrics=True` 输出含两键。
- `test_cache_payload_strips_trade_metrics`：缓存剥离不修改原结果、空 K 线原样返回。
- `tests/WebAPI/test_context_sections.py::test_agent_context_requests_trade_metrics`：spy 断言 agent 链路确实传 `with_trade_metrics=True`。
- `tests/WebAPI/test_chan_structure_context.py` 原有两条真实序列化用例改为 `with_trade_metrics=True`（与 agent 链路一致），缺失字段仍省略。

**程序化确认输出**

```
api/klines keys: ['close', 'high', 'low', 'open', 'timestamp', 'volume']
agent keys     : ['close', 'high', 'low', 'open', 'timestamp', 'turnover', 'turnover_rate', 'volume']
cache keys     : ['close', 'high', 'low', 'open', 'timestamp', 'volume']
I-4 CONFIRMED
```

---

## I-5 · `Debug/test_agent_tools.py` 白名单同步

**改动**（按 `registry.py` 实际内容更新，未猜）

- `structure.tools` → `["search_stock", "get_chan_structure", "get_multi_level_structure", "query_signal_outcome"]`
- `market.tools` → `["query_recent_bsp", "query_recent_patterns", "query_signal_outcome", "get_multi_level_structure"]`
- `expected_tools` 增加 `get_multi_level_structure` / `query_signal_outcome`。
- **额外必要修改**：`TOOL_MIN_ROLE` 断言（`:194-198`）也写死了旧的 2 项，T7/T8 已把两个新工具以 `viewer` 加入 `registry.TOOL_MIN_ROLE`；不同步该断言脚本仍会红。已更新为 4 项。
- 两处 `_fake_serialized` 测试桩增加 `**kwargs`，适配 `get_serialized_chan(..., with_trade_metrics=True)`。

**命令与输出**

```
$ PYTHONPATH=. .venv/Scripts/python.exe Debug/test_agent_tools.py
[OK] 注册表 5 键与工具元数据
[OK] effective_agents 覆盖/禁用
[OK] search_stock 三分支
[OK] 结构上下文与 qa.py 等价
[OK] get_chan_structure 与异常兜底
[OK] query_recent_bsp 摘要
[OK] query_recent_patterns 摘要
[OK] 自选/监控列表
[OK] 自选写操作角色校验
[OK] 自选代码归一（meta_sync.normalize_code）
[OK] get_help 帮助文案

ALL PASS
```

（运行中会打印一条预期内的 `RuntimeError: pg down` 日志，来自「异常不外抛」用例。）

---

## M-1 · 分段预算真正生效 + 首段 fail-open

**改动**（`WebAPI/agents/tools/chan_structure.py`）

1. 新增模块常量 `TOTAL_BUDGET_CHARS = 4400`（独立于各段 `budget_tokens` 之和；新增段不再放大总预算）。
2. 新增 `_truncate(text, budget)`：超出预算时保留前段 + `"……（已截断）"`，保证结果长度 ≤ budget；budget 小于标记长度时退化为硬截断。
3. `_collect_sections` 重写：
   - 每段先按自身 `budget_tokens` 截断（**截断但保留**，不整段丢弃）；
   - 首个段无条件保留：若自身截断后仍超 `TOTAL_BUDGET_CHARS`，再按总预算截断后入列 → **绝不返回空串**；
   - 后续段沿用原有「`used + len(text) > TOTAL_BUDGET_CHARS` → 记 warning 并停止追加」。
4. 测试（`tests/WebAPI/test_context_sections.py`）
   - `test_section_over_own_budget_is_truncated_but_kept`：单段 100 字、预算 8 → 段仍在、含「已截断」、长度 ≤ 8。
   - `test_first_section_over_total_budget_is_still_kept`：总预算压到 20、单段 500 字 → 返回非空、含该段前缀、长度 ≤ 20。
   - `test_over_budget_truncates_by_priority` 更新：因单段现在会先截断，原「每段 10 字 + 总预算 24」不再触发丢弃，改为把 `TOTAL_BUDGET_CHARS` monkeypatch 为 20（8+8+8>20），继续断言低优先级段被整体丢弃、高/中顺序正确。
   - 逐字回归 `test_default_sections_match_current_output` 保持原样并通过：默认 6 段输出完全不变（实际约 2454 < 4400，未触发任何截断）。

**未做（按指令）**：review deferred #7 的「恰好等于预算 / 空 SECTIONS」两个边界用例属于已裁定合并后处理的 Minor，本轮未补。

---

## 验证汇总

### 1. 冒烟脚本

`PYTHONPATH=. .venv/Scripts/python.exe Debug/test_agent_tools.py` → **ALL PASS**（11/11）。

### 2. 定向测试

```
$ .venv/Scripts/python.exe -m pytest \
    tests/WebAPI/test_multi_level_tool.py tests/WebAPI/test_context_sections.py \
    tests/WebAPI/test_chan_structure_context.py tests/WebAPI/test_signal_outcome_tool.py \
    tests/WebAPI/routers -v
195 passed, 4 skipped in 2.06s
```

### 3. 全量测试

```
$ .venv/Scripts/python.exe -m pytest tests/ -q
752 passed, 186 skipped in 6.93s
```

对比基线 744 passed / 186 skipped：**+8 passed，0 回归**。新增 8 条用例：I-2 三条、I-4 三条（含 agent 开关 spy、serialize_chan 开关、缓存剥离）、M-1 两条。

### 4. I-4 程序化确认

见上文输出；`/api/klines` 默认口径与缓存均不含 `turnover`/`turnover_rate`，agent 口径含。

---

## 偏离与注意事项

1. **I-2 上限判定在去重之后**（详见 I-2「偏离说明」）——避免把「5 个输入但仅 4 个级别」的合法请求拒掉；真实计算次数仍被限制在 4 次以内。
2. **I-5 额外修了 `TOOL_MIN_ROLE` 断言**（reviewer 只点出 3 处白名单）：不修则脚本仍红，与「修完确认全绿」的目标冲突。属于同一过期断言集合的机械同步。
3. **I-4 额外处理了缓存污染**：agent 链路若把含成交字段的结果直接写入 `chan_stable_prefix`，后续 `/api/klines` 缓存命中会重新带回两个键，等于开关失效。`get_serialized_chan` 在写缓存前调用 `_without_trade_metrics` 剥离；返回值本身保留成交字段。
4. 未改动其余 14 条 Minor（含 deferred #7 的预算边界用例），未改动缠论内核任何文件。

---

## 提交

单个 commit，message 以「整分支 review fix wave」开头，覆盖 I-1～I-5 与 M-1。
