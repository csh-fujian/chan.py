# Tasks: chan-pattern-sell-signal

## 1. 后端检测器与元数据

- [x] 1.1 `pattern_detector.py`：新增高位上下文辅助 `_bearish_context_ok`（上涨趋势前置判定，`_position_ratio` 高位镜像）与一字板/跌停板判定辅助
- [x] 1.2 `pattern_detector.py`：实现 `detect_dark_cloud_cover`（乌云盖顶：T1 阳线 + T2 高开低走阴线覆盖前实体 ≥1/3）
- [x] 1.3 `pattern_detector.py`：实现 `detect_shooting_star`（射击之星：小实体 + 长上影 ≥阈值×实体 + 短下影 + 爆量）
- [x] 1.4 `pattern_detector.py`：实现 `detect_hanging_man`（吊颈线：射击之星镜像，长下影 + 短上影 + 放量）
- [x] 1.5 `pattern_detector.py`：实现 `detect_bearish_engulfing`（阴包阳与穿头破脚共检测器：先判 `high_engulfing_gap`（穿头破脚），否则判 `high_engulfing`，同一 K 线只报一种）
- [x] 1.6 `PatternHit` 增加 `direction` 字段；5 个检测器接入 `_dedup` 与 `run_detection` 统一出口；`hit_to_row` / `ROW_FIELDS` 透传 direction
- [x] 1.7 `pattern_meta.py`：新增 5 项 PATTERN_META（名称、注意事项、三轴评分项、避坑硬约束），带 `direction='sell'`
- [x] 1.8 `Debug/test_sell_pattern_detector.py`：内存构造 K 线冒烟——5 形态各一个成立样例 + 一个判据不足不报样例 + 非高位丢弃样例 + 一字板剔除样例

## 2. 落库与查询接口

- [x] 2.1 `pattern_store.py`：`_ensure_tables()` 追加 `direction VARCHAR(4) NOT NULL DEFAULT 'buy'` 幂等加列；`upsert_pattern_rows` 行序扩展
- [x] 2.2 `update-win.sql` / `update-mac.sql`：按机器追加 direction 加列变更记录（带执行时间注释，幂等）
- [x] 2.3 `incremental_engine.py`：`_extract_pattern_rows` 落库链路透传 direction（落库前算 grade/qual 逻辑不变）
- [x] 2.4 `routers/pattern.py`：`GET /api/pattern` 增加 `direction` 参数；`direction=sell` 且无 `code` 时按自选 ∪ 监控清单过滤（清单空返回空列表）；`GET /api/pattern/meta` 响应带 direction
- [x] 2.5 `serializer.py`：`pattern[]` 每项带 `direction`
- [x] 2.6 `Debug/test_sell_pattern_api.py`：PG 可用时验证 direction 落库 round-trip 与关注范围过滤语义（含清单为空→空列表、显式 code 不过滤）

## 3. 前端

- [x] 3.1 `components/chan/chan_sell_pattern.ts`：复制 `chan_pattern.ts` 改造为第六个独立 overlay（独立注册/开关/点击 hooks），顶部形态用独立橙红色系警示色板
- [x] 3.2 `components/chan/index.ts` 与 K 线页：注册 `chan_sell_pattern`，overlay 开关独立于买点形态与缠论标识
- [x] 3.3 `src/api/` pattern client：查询与 meta 响应带 direction；K 线页数据流接 `pattern[]` 的 direction 分流（buy→chan_pattern，sell→chan_sell_pattern）
- [x] 3.4 BspView 形态 Tab：增加「买/卖方向」筛选；卖向默认关注范围查询；最近 M 根内确认的关注股票卖向行显示「新卖点信号」徽标；点击弹窗展示该形态注意事项与置信分明细

## 4. 验证

- [x] 4.1 重启 8001 后端（无 --reload 须手动重启，带 PG_DSN，PYTHONIOENCODING=utf-8），`vue-tsc -b` 通过，K 线页手动验证：独立开关生效、卖点标识独立展示、点击弹窗正常
- [x] 4.2 同步文档：`文档/缠论策略.md` 增补 5 个顶部形态判据与实现口径（按缠论文档同步约定）

## 2026-11-28 分数细化（全形态推广）

- [x] 连续强度计分框架（`_clamp01`/`_ramp`/`_vr_strength`/`_shrink_strength`/`_items_ratio`）
- [x] `_score` / `_score_sell` 支持 [0,1] 强度判据 + invalidated ×0.7 折减
- [x] 卖向 4 检测器（乌云盖顶/射击之星/吊颈线/阴包阳）判据连续化
- [x] 买向 8 检测器量能轴连续化（突破放量/缩量/反弹放量）
- [x] 高位分位 `_high_zone_strength`（硬约束布尔语义保留）
- [x] 年代过滤（1996-12-16 前不检测）+ 命中 idx 偏移回填
- [x] no_volume 降级为提示（VETO_TEXT 措辞同步）
- [x] DETECT_PARAMS 单出口（detector 本地副本改转发）
- [x] 测试更新与真实数据验证（分数连续分布、契约测试）

## 2026-11-29 坐标错位三连修 + 底/顶位置判据

- [x] 双重偏移修复（`p.idx -= offset` 与回填 `+offset` 抵消 → 周线 308 周错位，2008 顶部出现 2013 W 底）
- [x] 未确认候选不落库（`run_pattern_detection` 过滤 `confirmed & confirm_idx`，对齐 serializer 口径；清幽灵行 248+1156）
- [x] 停牌 K 线不污染量比基期（`confirm_breakout`/`_sell_vol_ratio`/v_reversal/`_vol_features` 剔除 volume=0；卖向 vr≤0 不报）
- [x] W底/头肩底（量头部）/上升三角补 `_in_low_zone` 低位硬约束
- [x] `_low_zone_strength` 计分项（W底/头肩底/上升三角 +2 权重；低位旗形写死项换真实强度）
- [x] 全库重算 D+W + 8001 重启 + PG 验证（vr=0 清零、2007-08 顶部只剩卖向信号）

- [x] W 底双向平齐约束 + 颈线高度上限 35%（2000-06-09 误报案；周线 10→4 条全部合规）

- [x] 突破确认点固定修复（首个收盘站线即确认，量比宽限窗 3 根，无量降分不否决；2016-07-04 案）

- [x] 放量阈值 1.5→1.2（买/卖向 + 量价同步线；07-04 案例由 59/no_volume → 69/中）

- [x] 放量阈值终值 1.15（用户指定；07-04 案 69 分不变，no_volume 占比 66.7%→63.4%）

## 2026-11-29 预测三态验证修复（验证会话）

- [x] MACD 动能 gain 方向修复（`_macd_gain`：MACD 柱红正绿负，「改善」= 段3 求和比段1 **更大**而非「绝对值更小」；双负区间复用 `_norm_gain` 方向反转——实测段1=-100/段3=-50（应改善）算 0.0、段1=-100/段3=-150（应恶化）算 0.5。修复后 W 底动能轴正常计分）
- [x] pending 三态落库/上图放行（用户确认：预测点要上图。「预测中」只存在于未确认候选上，此前未确认候选整条过滤 → pending 永远不可达。落库 `run_pattern_detection` 与序列化 `_serialize_pattern` 均放行「有预测点且未失效」的候选；pending 行锚定改用预测 K 线避免幽灵行；`detail.confirmed` 标志区分已确认行与 pending 行；前端确认标签跳过 pending 行（只画预测标签），BspView 确认时间列加「预测中」徽标）
- [x] 全库重算 D+W（catch_up force=True；修复前 17654 行 0 预测键 → 重算后带 predict + pending 行落库）

## 2026-11-29 十二种顶部逃顶形态 + 卖向预测

图源：`文档/买卖点走势图/卖点/十二种顶部逃顶形态_01-02 … 11-12`（6 张图，12 种形态）。

- [x] 结构类 4 个检测器（笔端点驱动 + `confirm_breakdown` 向下破位引擎）：`double_top`（M顶）/ `triple_top`（三重顶）/ `head_shoulders_top`（头肩顶）/ `box_top`（矩形顶）
- [x] 蜡烛/曲线类 5 个检测器：`rounding_top`（圆弧顶，抛物线开口向下拟合）/ `bearish_harami`（看跌孕线）/ `deluge`（倾盆大雨）/ `counter_attack`（淡友反攻）/ `evening_star`（黄昏之星，三 K：长阳→星线→长阴深度切入首阳实体 ≥50%）
- [x] `confirm_breakdown`（卖向确认引擎，镜像 `confirm_breakout`）：只用 close 判跌破、「失守 stand_bars 根」代替「站稳」、反抽不过代替回踩确认
- [x] 卖向预测镜像：`_predict_segments_sell`（四段映射）+ `_predict_score(is_sell=True)`（上攻衰减 / 抛压增强两族）+ `_macd_fade` + `_prev_bottom_before`
- [x] 蜡烛类预测的特例语义：确认点=形态日恒早于预点，参考线取**形态日最低价**（不能用 ref_line，那是前阳实体上下沿），`pre_idx > e` 硬约束，三态演化循环 `limit=n` 不按 confirm_idx 截断
- [x] `PatternHit.pre_ref_at`（斜颈线共用）+ `pre_ref_price`（前端竖向目标线的终点价位，经 serializer 输出 `predict.pre_ref_price`）
- [x] 元数据：9 条 `PATTERN_META` / `PREDICT_AXES` / `PREDICT_DESC` / `DETECT_PARAMS`（`top_tol`、`top_min_neck_drop`、`evening_star_min_penetration` 等 13 项）
- [x] 前端：`PatternType` 联合类型 +9；`SELL_TYPE_COLORS` +9（此前新形态落到兜底色）；K 线页 pending 跳过确认标签的判据去掉 `direction === 'buy'` 限制；预测覆盖层参考线终点改用 `pr.pre_ref_price`、
- [x] 同日多标签压制（实测一根 K 线叠 3~4 个卖点标签）：① `high_engulfing_gap > deluge > high_engulfing > evening_star > dark_cloud_cover` 强包含序吸收；② 同确认点的全部卖向形态只留最高分（三重顶/头肩顶/M顶是对同一结构的三种读法）。同日重复从 67 天降到 0
- [x] 测试：`Debug/test_sell_top_patterns.py` 20 项全过；其余三套（`test_sell_pattern_detector` / `test_pattern_predict_e2e` / `test_pattern_detector`）回归全绿；`vue-tsc -b` EXIT=0
- [x] 真实数据验证（sz.000001 日线 8696 根 / sh.600018 4848 根）：13 种卖向形态全部有命中，卖向 739 / 413 条，带预测 298 / 183 条
- [ ] 全库重算（catch_up periods=['1d','1w'] force=True）+ 8001 重启 + PG 行数核对（进行中）

### 2026-11-29 实施期发现并修复的三个真 bug

1. **`_parabola_fit` 让圆弧顶恒为 0 命中**：函数在 `a <= 0`（开口向下 = 锅盖）时
   `return False, {}`，而圆弧顶检测器正是靠 `fit["a"] < 0` 判方向 —— 每个窗口都
   被 `if not fit: continue` 跳过。实测全库 6276 个拟合窗口里「开口向下」报 0 个
   （根本没读到 a）。修复：特征字典与 `ok` 解耦，恒返回 `{"a","r2","vertex_pos"}`，
   `a` 的正负交给调用方判（买向圆弧底用 `ok`，卖向圆弧顶用 `fit`）。修复后全库
   圆弧顶 96 条（49 只日线），买向圆弧底不受影响（ok 语义未变）。
   回归测试：`Debug/test_sell_top_patterns.py::test_parabola_fit_returns_features_both_directions`。

2. **预测判据的量能/动能取值无缓存**：`_vol_sum`/`_macd_sum` 逐根调 `_volume`/
   `_macd_bar`，每次穿 `klu.trade_info.metric` / `klu.macd.macd` 的 getattr 链。
   实测 sz.000001 日线一次 `run_detection`：`_volume` 8100 万次、`_macd_bar`
   6100 万次、耗时 **253 秒** → 全库 49 只需 2 小时以上。修复：新增
   `_series(candles)` 按列表身份预取「量能数组 + MACD 柱数组」并只缓存最近一次
   （检测是单股串行，内存不随股票数涨）；`_vol_features` 与预测主循环内联取值；
   `_macd_bars_series` 用 `list.count(None)` 代替 `all()/any()` 生成器。
   修复后 **18.3 秒**（14×），命中结果逐类型完全一致（831 条）。

3. **卖向预测覆盖层竖向目标线取错边**：前端固定取 `ref_line_high`，卖向参考线是
   下沿（跌破线）。改为后端在预测时记录 `pre_ref_price`（结构类 = 颈线下沿、
   蜡烛类 = 形态日最低价）并经 `/api/klines` 的 `pattern[].predict.pre_ref_price`
   输出——蜡烛类不能用 `ref_line` 反推（那是前阳实体上下沿，差一整段实体高度）。

另外：K 线页「跳过 pending 确认标签」的判据此前写了 `direction === 'buy'`，
卖向 pending 行会同时挂确认标签与预测标签；已去掉方向限制（买/卖同规）。
`SELL_TYPE_COLORS` 此前只登记原 5 种，新形态全落到兜底色，已补全 9 种。

4. **`detail.predict` 漏落 `pre_ref_price`**（校验阶段发现）：`hit_to_row` 的
   predict 字典只有 `pre_idx/pre_date/pre_price/pre_score/...`，`pre_ref_price`
   只加了 serializer 的 API 出口 —— 历史查询（`GET /api/pattern`）还原的
   `predict` 里没有目标位，列表页/回放无法画竖向目标线。已在落库字典补上
   （结构类=颈线下沿、蜡烛类=形态日最低价），并重跑全库让存量行补齐。
