-- ============================================================================
-- WebAPI/update-win.sql — Windows 机器 PG（chan 库）变更记录
-- ============================================================================
-- 规范见 CLAUDE.md「数据库 DDL 变更规范」。
--
-- 在 Windows 上运行本系统期间，凡涉及**修改数据库表**（建表 / 加列 / 加索引 /
-- 加约束等）或**数据库初始化数据**（枚举或字典，如 strategy 定义行、
-- permission 权限项、role 角色项等）的变更，都必须在本文件追加对应 SQL。
--
-- 书写约定：
--   - 每次追加在语句前注释**执行时间**：-- 2026-10-13 xxx 表加列
--   - 所有 SQL 必须**幂等可重跑**：
--       建表            → CREATE TABLE IF NOT EXISTS
--       加列/加索引/加约束 → IF NOT EXISTS，或先查 information_schema /
--                          pg_attribute 再执行的 DO 块判断
--       字典数据        → ON CONFLICT ... DO NOTHING / DO UPDATE
--   - 禁止裸 CREATE / ALTER 直接报错重跑。
--
-- 现状：暂无内容。Windows 机器的 chan 库为参考基准库（表结构正确）；历史上
-- WebAPI/update.sql 的语句已废弃并删除。后续在 Windows 上产生的变更再记录于此。
-- ============================================================================

-- 2026-10-14 strategy-volume-breakout-pullback：新增 strategy_signal_b_event 表
-- （B 级事件独立绩效，openspec 变更 strategy-volume-breakout-pullback design D1）。
-- 实际建表由 strategy_store._ensure_tables 惰性 DDL 完成，此处为变更记录（幂等）。
CREATE TABLE IF NOT EXISTS strategy_signal_b_event (
    id         BIGSERIAL PRIMARY KEY,
    signal_id  INT NOT NULL REFERENCES strategy_signal(id) ON DELETE CASCADE,
    b_level    VARCHAR(8) NOT NULL,
    b_time     VARCHAR(19) NOT NULL,
    b_kl_type  VARCHAR(8) NOT NULL,
    price      DOUBLE PRECISION,
    day_pct    DOUBLE PRECISION,
    ret_7d     DOUBLE PRECISION,
    ret_14d    DOUBLE PRECISION,
    ret_30d    DOUBLE PRECISION,
    outcome    VARCHAR,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (signal_id, b_level, b_time)
);

-- 2026-10-15 strategy-volume-breakout-pullback / strategy-signal-outcome 修订：
-- 绩效窗口 7/14/30 → 5/10/15（加权 30%/50%/20%，阈值 5% 不变）。
-- strategy_signal 与 strategy_signal_b_event 幂等加新绩效列；旧列
-- ret_7d/ret_14d/ret_30d 废弃不删（历史行不迁移，重扫自然覆盖）。
-- 实际加列由 strategy_store._ensure_tables 惰性 DDL 完成，此处为变更记录。
ALTER TABLE strategy_signal ADD COLUMN IF NOT EXISTS ret_5d  DOUBLE PRECISION;
ALTER TABLE strategy_signal ADD COLUMN IF NOT EXISTS ret_10d DOUBLE PRECISION;
ALTER TABLE strategy_signal ADD COLUMN IF NOT EXISTS ret_15d DOUBLE PRECISION;
ALTER TABLE strategy_signal_b_event ADD COLUMN IF NOT EXISTS ret_5d  DOUBLE PRECISION;
ALTER TABLE strategy_signal_b_event ADD COLUMN IF NOT EXISTS ret_10d DOUBLE PRECISION;
ALTER TABLE strategy_signal_b_event ADD COLUMN IF NOT EXISTS ret_15d DOUBLE PRECISION;

-- 2026-10-21 chan-standard-bsp / D11：买卖点配置指纹列（Windows 机器上执行）
-- 背景：chan_snapshot 与 chan_stable_prefix 的键都不含配置。切换 bsp_preset 或任一
--       买卖点开关后，快照续算只重算未确认尾部、缓存命中直接返回旧 JSON，导致
--       「配置改了但输出没变」且新旧口径的买卖点混在同一份 bsp_index 里。
-- 做法：两表各加 config_fingerprint（对买卖点相关配置求稳定哈希），读取时比对，
--       不一致即视为缓存未命中 / 强制全量重算。存量行该列为 NULL，视为不匹配。
-- 实际加列由 bsp_store._ensure_tables() 与 cache.py 的惰性 DDL 完成，
-- 此处仅为变更记录。两条语句均幂等，可重复执行。
ALTER TABLE chan_snapshot
    ADD COLUMN IF NOT EXISTS config_fingerprint VARCHAR;
ALTER TABLE chan_stable_prefix
    ADD COLUMN IF NOT EXISTS config_fingerprint VARCHAR;

-- 2026-10-21 chan-standard-bsp / tasks 15.2：三买方向化标签拆分（无 DDL 变更，仅记录）
-- 前端把 3a/3b 拆成 3B(后)/3B(内) 后，后端方向化标签表（bsp_store.DIRECTIONAL_LABELS）
-- 需同步支持四个新标签，否则新标签会拿中文串去匹配原始枚举列、永远 0 行。
-- 该表在代码内，无数据库变更；本段仅作变更记录，无可执行 SQL。

-- 2026-10-25 chan-bsp-ladder-change / D5：bsp_index.ladder 列宽扩容（Windows 机器上执行）
-- 背景：确认阶梯从「单一 L1/L2/L3 标签」改为「三轴组合值」（进度轴 + 佐证轴 + 分型轴），
--       组合串最长如 `L2|L2-3|L3-3`（13 字符），超出旧 VARCHAR(2)。
-- 做法：扩到 VARCHAR(16)（留 3 字符余量）。幂等：先查 information_schema 的当前宽度，
--       仅在不足 16 时 ALTER，重复执行不报错、不缩容。
-- 实际执行由 bsp_store._ensure_tables() 的惰性 DDL 完成，此处为变更记录。
-- 注意：旧 L1/L2/L3 语义已反向重定义，扩容后必须全量回刷 bsp_index（清理旧值）。
DO $$
DECLARE cur_len INT;
BEGIN
    SELECT character_maximum_length INTO cur_len
    FROM information_schema.columns
    WHERE table_name = 'bsp_index' AND column_name = 'ladder';
    IF cur_len IS NOT NULL AND cur_len < 16 THEN
        ALTER TABLE bsp_index ALTER COLUMN ladder TYPE VARCHAR(16);
    END IF;
END $$;

-- 2026-10-25 chan-standard-bsp2-change / D6：bsp_index.ladder 列宽二次扩容（Windows 机器上执行）
-- 背景：T2/T2S 候选点接入五轴阶梯（进度 P | 佐证 S | 确认 C | 分型 K | 时间 T），
--       组合串最长如 `P1|S3|C2|K3|T1`（14 字符），VARCHAR(16) 余量不足，取 32 留余量。
-- 做法：扩到 VARCHAR(32)。幂等：先查 information_schema 的当前宽度，
--       仅在不足 32 时 ALTER，重复执行不报错、不缩容。
-- 实际执行由 bsp_store._ensure_tables() 的惰性 DDL 完成，此处为变更记录。
-- 注意：随本变更 LADDER_SCHEMA_VERSION 升为 bsp2-5axis-v1 触发 fingerprint bump，
--       存量 T2/T2S 行的 NULL ladder 在全量重刷中自然更新为组合值（无需定向回刷）。
DO $$
DECLARE cur_len INT;
BEGIN
    SELECT character_maximum_length INTO cur_len
    FROM information_schema.columns
    WHERE table_name = 'bsp_index' AND column_name = 'ladder';
    IF cur_len IS NOT NULL AND cur_len < 32 THEN
        ALTER TABLE bsp_index ALTER COLUMN ladder TYPE VARCHAR(32);
    END IF;
END $$;

-- 2026-10-25 chan-standard-bsp3-change / D6：T3A/T3B 接入四轴阶梯（Windows 机器上执行）
-- 背景：三买候选点接入四轴阶梯（佐证 S | 确认 C | 分型 K | 时间 T，无进度轴），
--       组合串最长如 `S3|C2|K3|T1`（12 字符），既有 VARCHAR(32) 余量充足，**无需扩容**。
--       本条仅为变更记录：确认列宽满足四轴组合，避免后续误判需要 ALTER。
-- 幂等：仅在宽度不足 32 时 ALTER，重复执行不报错、不缩容。
-- 注意：随本变更 LADDER_SCHEMA_VERSION 升为 bsp3-4axis-v1 触发 fingerprint bump，
--       存量 T3A/T3B 行的 NULL ladder 在全量重刷中自然更新为组合值（无需定向回刷）。
DO $$
DECLARE cur_len INT;
BEGIN
    SELECT character_maximum_length INTO cur_len
    FROM information_schema.columns
    WHERE table_name = 'bsp_index' AND column_name = 'ladder';
    IF cur_len IS NOT NULL AND cur_len < 32 THEN
        ALTER TABLE bsp_index ALTER COLUMN ladder TYPE VARCHAR(32);
    END IF;
END $$;

-- 2026-10-26 chan-config-panel / D1：缠论参数配置真源（Windows 机器上执行）
-- 背景：K 线页新增「缠论参数配置」抽屉，用户保存的参数需持久化并作为计算链路的
--       第三层覆盖（内核默认 → bsp_preset 预设 → 用户显式配置）。单行表（id 固定 1）
--       存全量快照，便于配置指纹取稳定哈希，也避免多行部分更新的中间态。
-- 幂等：CREATE TABLE IF NOT EXISTS；`chk_chan_config_singleton` 防误插第二行。
-- 注意：实际表结构契约在 `WebAPI/chan_config_store._ensure_tables()`（模块导入时执行），
--       本条为变更记录，两处定义须保持一致。
CREATE TABLE IF NOT EXISTS chan_config (
    id          SMALLINT PRIMARY KEY DEFAULT 1,
    config      JSONB NOT NULL DEFAULT '{}',
    overrides   JSONB NOT NULL DEFAULT '{}',
    preset      VARCHAR NOT NULL DEFAULT 'standard',
    version     BIGINT NOT NULL DEFAULT 1,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_by  VARCHAR,
    CONSTRAINT chk_chan_config_singleton CHECK (id = 1)
);

-- 2026-10-26 chan-config-panel / D3 补充：`overrides` 列（旧库升级，Windows 机器上执行）
-- 语义：`config` 存全量快照（展示/审计），`overrides` 只存用户显式改过的键（生效语义）。
--       两者分离才能让「未覆盖项在切档位时跟随预设」成立。
-- 幂等：ADD COLUMN IF NOT EXISTS。
ALTER TABLE chan_config ADD COLUMN IF NOT EXISTS overrides JSONB NOT NULL DEFAULT '{}';

-- 2026-10-26 chan-config-panel / D8：批量重算任务表（Windows 机器上执行）
-- 背景：抽屉内「同步所有股票」对全部 (code, kl_type, autype) 键执行全量重写，
--       耗时数分钟，需可查询的进度与「结果是否已过期」判定（config_version 比对）。
--       不复用 sync_job —— 该表 domains 语义是股票元数据域，与买卖点重算无关。
-- 幂等：CREATE TABLE IF NOT EXISTS。
CREATE TABLE IF NOT EXISTS chan_config_sync_job (
    id             SERIAL PRIMARY KEY,
    config_version BIGINT,
    status         VARCHAR NOT NULL DEFAULT 'running',
    total          INT NOT NULL DEFAULT 0,
    done           INT NOT NULL DEFAULT 0,
    failed         INT NOT NULL DEFAULT 0,
    summary        JSONB,
    started_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at    TIMESTAMPTZ,
    CONSTRAINT chk_chan_config_sync_job_status
        CHECK (status IN ('running','interrupted','done','failed'))
);

-- 2026-11-07 K线页默认展示上证指数 + 灌数标的同步进 PG（Windows 机器上执行）
-- 背景：K 线页搜索下拉走 GET /api/stocks → stock_store.list_stocks()（读 PG stock 表），
--       而灌数链路 Data/download_kl.py 只写 DuckDB。新灌的标的（如大盘指数）DuckDB
--       能算 K 线但搜索搜不到。新增 Data/sync_stock_master.py 做回填，并让灌数脚本
--       自动调用 stock_store.ensure_stock_row() 补建。
-- 数据约定（非 DDL，复用现有 board 列）：
--   指数在 stock.board 上写作 '指数'，由 stock_store.INDEX_BOARD 定义，
--   list_pool_codes(exclude_index=True) 据此把指数排除出逐股元数据同步池
--   （指数没有巨潮档案/财务三表/股东户数，留在池里只会稳定失败），
--   但指数**保留**在 stock 表并出现在搜索下拉（list_stocks 不过滤指数）。
-- 幂等：以下语句可重复执行 —— 先把已存在为 '指数' 的 8 个大盘指数行补齐级别/复权类型，
--       未建行时为空操作（真正的建行由 Data/sync_stock_master.py 完成）。
UPDATE stock SET board = '指数'
 WHERE code IN ('sh.000001','sh.000010','sh.000016','sh.000300',
                'sh.000852','sh.000905','sz.399001','sz.399006')
   AND board <> '指数';

-- 2026-11-08 chan-bsp1-loose-extreme：下线 `bs1_peak_strict`（Windows 机器上执行）
-- 背景：极值判据改为固定的宽松口径（相等极值也算创新高/新低），该开关已从
--       配置面板删除、也从 config_fingerprint.FINGERPRINT_KEYS 移除。
--       旧库里残留的 `true` 会经 load() 送进 CChanConfig 把口径收紧回去，
--       而指纹不再覆盖它 —— 属于「面板看不到却在生效」的静默故障。
-- 代码侧兜底：chan_config_store._RETIRED_KEYS / _drop_retired() 在读取、
--       校验、保存三个出口一律清除，因此本 SQL 只是把存量行也擦干净。
-- 幂等：两处 jsonb 各减一个键，键不存在时语句为空操作。
UPDATE chan_config SET overrides = overrides - 'bs1_peak_strict'
 WHERE overrides ? 'bs1_peak_strict';
UPDATE chan_config SET config = config - 'bs1_peak_strict'
 WHERE config ? 'bs1_peak_strict';

-- 2026-11-08 chan-config-retire-zs-extend：下线 `bsp1_zs_extend_to_seg_end`
--       （「中枢必须延伸到线段末尾」，Windows 机器上执行）
-- 背景：它是 T1/T1P 的路由开关而非判据。开启后中枢未贴到线段末尾的 T1 候选会
--       绕开趋势/新低/DIF/零轴四项标准判据，改走更松的盘整背驰（T1P）通道；
--       实测 49 只日线 23 个成立一买 0 个被否定、反增 8 个，且同一个历史点的
--       类型会随之后线段延伸从 T1 翻转为 T1P。故从配置面板删除、也从
--       config_fingerprint.FINGERPRINT_KEYS 移除（归入 legacy 档由 bsp_preset 区分）。
-- 代码侧兜底：chan_config_store._RETIRED_KEYS / _drop_retired() 在读取、
--       校验、保存三个出口一律清除，因此本 SQL 只是把存量行也擦干净。
-- 幂等：两处 jsonb 各减一个键，键不存在时语句为空操作。
UPDATE chan_config SET overrides = overrides - 'bsp1_zs_extend_to_seg_end'
 WHERE overrides ? 'bsp1_zs_extend_to_seg_end';
UPDATE chan_config SET config = config - 'bsp1_zs_extend_to_seg_end'
 WHERE config ? 'bsp1_zs_extend_to_seg_end';

-- 2026-11-09 chan-entry-point-candidate：bsp_index 加介入点三列（Windows 机器上执行）
-- 背景：介入点候选是买卖点上的独立信号层（不改成立性/数量）。
--       entry_point 标记介入成立（暂时性语义，随数据推进可翻转，随重算刷新）；
--       entry_method（'qjt' 区间套递归 / 'aux' 辅助确认）与 entry_level
--       （方法1 实际递归层数）为诊断信息。不产生额外行（按笔去重 D22 不变）。
-- 幂等：ADD COLUMN IF NOT EXISTS，重复执行不报错；老库旧行默认 FALSE/NULL。
ALTER TABLE bsp_index ADD COLUMN IF NOT EXISTS entry_point BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE bsp_index ADD COLUMN IF NOT EXISTS entry_method VARCHAR(8);
ALTER TABLE bsp_index ADD COLUMN IF NOT EXISTS entry_level INTEGER;

-- 2026-11-20 chan-bsp-grading：bsp_index 加分级两列（Windows 机器上执行）
-- 背景：内部阶梯编号（L2 / P2 …）对普通用户不可读，新增 0~100 强度分让
--       不同买卖点的证据充分度可横向比较。
--       只落**稳定**的分数与定性档位：advice / blocked_by 是随版本调整的
--       句子，落库会让存量行与新文案并存，故由读取侧按当前口径现算
--       （routers/bsp.py:_grade_of 与 serializer 的 grade_from_feature）。
--       两列都为 NULL = 本变更前的存量行，前端按「未评估」处理，不猜分数。
-- 幂等：ADD COLUMN IF NOT EXISTS；老库旧行默认 NULL（不设 NOT NULL 默认值，
--       正是为了区分「未评估」与「0 分」）。
ALTER TABLE bsp_index ADD COLUMN IF NOT EXISTS grade_score SMALLINT;
ALTER TABLE bsp_index ADD COLUMN IF NOT EXISTS grade_qual VARCHAR(8);

-- 2026-11-22 chan-pattern-buy-signal：新建形态信号表 pattern_signal（Windows 机器上执行）
-- 背景：8 个底部起涨形态（W底/头肩底/箱体/三角/旗形/V型/圆弧底/杯柄）的
--       检测结果落 PG，供查询接口与前端展示。
--       只落**稳定**字段：分数/档位/参考线/失效标记/detail JSONB（关键点与
--       量比数据）；注意事项/建议/评分明细等文案由读取侧按当前口径现算
--       （pattern_meta.PATTERN_META），不落库。
--       score/qual 为 NULL = 未评估的存量行，前端按「未评估」处理，不猜分数。
-- 幂等：CREATE TABLE IF NOT EXISTS + CREATE INDEX IF NOT EXISTS，重复执行不报错。
CREATE TABLE IF NOT EXISTS pattern_signal (
    code VARCHAR(32) NOT NULL,
    kl_type VARCHAR(16) NOT NULL,
    autype VARCHAR(16) NOT NULL DEFAULT 'QFQ',
    pattern_type VARCHAR(32) NOT NULL,
    pattern_date VARCHAR(10) NOT NULL,
    confirm_time_key VARCHAR(32) NOT NULL,
    price DOUBLE PRECISION,
    ref_line_high DOUBLE PRECISION,
    ref_line_low DOUBLE PRECISION,
    score SMALLINT,
    qual VARCHAR(8),
    invalid BOOLEAN NOT NULL DEFAULT FALSE,
    veto VARCHAR(32),
    detail JSONB,
    updated_at TIMESTAMP DEFAULT NOW(),
    CONSTRAINT pk_pattern_signal UNIQUE
        (code, kl_type, autype, pattern_type, confirm_time_key)
);
CREATE INDEX IF NOT EXISTS idx_pattern_signal_query
    ON pattern_signal (pattern_type, kl_type, pattern_date);
CREATE INDEX IF NOT EXISTS idx_pattern_signal_code
    ON pattern_signal (code, kl_type);

-- 2026-11-22 chan-pattern-sell-signal: pattern_signal 加 direction 列（买/卖方向维度，存量行回填 'buy'）
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_name = 'pattern_signal' AND column_name = 'direction'
    ) THEN
        ALTER TABLE pattern_signal
            ADD COLUMN direction VARCHAR(4) NOT NULL DEFAULT 'buy';
    END IF;
END
$$;

-- 2026-12-04 企微问答会话与消息表
-- 渠道无关的问答会话/消息（企微 + 后续 Web 问答并入，design §9.2）。
-- 归属 app_user(id)；wecom_msg_id 部分唯一索引用于企微回调重发去重。
-- 幂等：CREATE TABLE / INDEX IF NOT EXISTS，可重复执行。
CREATE TABLE IF NOT EXISTS qa_session (
    id            SERIAL PRIMARY KEY,
    user_id       INTEGER NOT NULL REFERENCES app_user(id),
    channel       VARCHAR NOT NULL,            -- 'wecom' | 'web'
    status        VARCHAR NOT NULL DEFAULT 'open',   -- open | closed
    last_code     VARCHAR,
    last_period   VARCHAR,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_active_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_qa_session_user_open ON qa_session (user_id, channel, status);

CREATE TABLE IF NOT EXISTS qa_message (
    id            SERIAL PRIMARY KEY,
    session_id    INTEGER NOT NULL REFERENCES qa_session(id),
    user_id       INTEGER NOT NULL REFERENCES app_user(id),  -- 冗余，查询强制过滤
    role          VARCHAR NOT NULL,            -- user | assistant
    channel       VARCHAR NOT NULL,
    msg_type      VARCHAR NOT NULL DEFAULT 'text',
    content       TEXT NOT NULL,               -- 用户原文 / 最终回答
    agent         VARCHAR,                     -- structure/market/monitor/helper/fallback/command
    intent        VARCHAR,                     -- router 原始意图 / clarify / rate_limited / command
    confidence    REAL,
    entities      JSONB,                       -- {code, period}
    tool_calls    JSONB,                       -- [{name, ok, ms}]（不含参数值里的敏感内容）
    tokens_in     INTEGER,
    tokens_out    INTEGER,
    latency_ms    INTEGER,
    status        VARCHAR NOT NULL DEFAULT 'ok',   -- ok | error | timeout | blocked | rate_limited
    error         TEXT,
    wecom_msg_id  VARCHAR,                     -- 企微 MsgId，去重
    req_id        VARCHAR,                     -- 企微 req_id，串联日志
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_qa_message_wecom_msg ON qa_message (wecom_msg_id) WHERE wecom_msg_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_qa_message_user_created ON qa_message (user_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_qa_message_session ON qa_message (session_id);

-- 2026-12-04 企微设置/身份/agent配置
-- 设计 §9.1（wecom_identity / wecom_setting）与 §9.3（agent_config）。
-- agent_config 种子行由 agent_store._ensure_tables 按 5 个固定 key 补齐。
-- 幂等：CREATE TABLE IF NOT EXISTS，可重复执行。
CREATE TABLE IF NOT EXISTS wecom_identity (
    user_id       INTEGER PRIMARY KEY REFERENCES app_user(id),
    wecom_userid  VARCHAR NOT NULL,
    chat_id       VARCHAR NOT NULL DEFAULT '',
    display_name  VARCHAR NOT NULL DEFAULT '',
    blocked       BOOLEAN NOT NULL DEFAULT FALSE,
    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CONSTRAINT uq_wecom_identity_userid UNIQUE (wecom_userid)
);

CREATE TABLE IF NOT EXISTS wecom_setting (
    key        TEXT PRIMARY KEY,
    value      JSONB NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS agent_config (
    key           VARCHAR PRIMARY KEY,         -- registry key
    name          VARCHAR NOT NULL,
    system_prompt TEXT NOT NULL,               -- 为空串则用 registry 默认
    enabled       BOOLEAN NOT NULL DEFAULT TRUE,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 2026-12-05 企微推送任务/日志/信号快照
-- 设计 §9.4：push_task（任务，种子两行）、push_log（发送日志，同日成功唯一）、
-- push_signal_snapshot（「较昨日新增」的信号键快照，§10.4 差分用）。
-- 实际惰性 DDL 在 WebAPI/wecom/push_store._ensure_tables()，此处为变更记录；
-- 两处定义须保持一致。
-- 幂等：CREATE TABLE / INDEX IF NOT EXISTS；种子行 ON CONFLICT (key) DO NOTHING，
--       重复执行不会覆盖后台改过的时间/开关/参数。
CREATE TABLE IF NOT EXISTS push_task (
    id          SERIAL PRIMARY KEY,
    key         VARCHAR NOT NULL UNIQUE,       -- 'market_open' / 'market_close'
    name        VARCHAR NOT NULL,
    time        VARCHAR NOT NULL,              -- 'HH:MM' 本地时间
    trading_day_only BOOLEAN NOT NULL DEFAULT TRUE,
    target      VARCHAR NOT NULL DEFAULT 'group_webhook',
    params      JSONB NOT NULL DEFAULT '{}',   -- 渲染器参数
    enabled     BOOLEAN NOT NULL DEFAULT TRUE,
    last_run_at TIMESTAMPTZ,
    last_status VARCHAR
);

CREATE TABLE IF NOT EXISTS push_log (
    id          SERIAL PRIMARY KEY,
    task_id     INTEGER NOT NULL REFERENCES push_task(id),
    task_date   DATE NOT NULL,
    content     TEXT,
    status      VARCHAR NOT NULL,              -- ok | skipped | error
    detail      TEXT,                          -- HTTP 状态 / 跳过原因
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
-- 同一任务同一天成功只发一次；skipped/error 可重复记录
CREATE UNIQUE INDEX IF NOT EXISTS uq_push_log_task_ok
    ON push_log (task_id, task_date) WHERE status = 'ok';

CREATE TABLE IF NOT EXISTS push_signal_snapshot (
    task_date  DATE NOT NULL,
    kind       VARCHAR NOT NULL,               -- bsp | pattern
    sig_key    VARCHAR NOT NULL,               -- bsp: code|kl_type|bsp_date|types
                                               -- pattern: code|kl_type|type|pre_time|outcome
                                               -- （基线回退：code|kl_type|type|pattern_date）
    PRIMARY KEY (task_date, kind, sig_key)
);

INSERT INTO push_task (key, name, time, trading_day_only, target, params, enabled)
VALUES
    ('market_open',  '开盘速览', '09:26', TRUE, 'group_webhook', '{}'::jsonb, TRUE),
    ('market_close', '收盘速览', '17:00', TRUE, 'group_webhook', '{}'::jsonb, TRUE)
ON CONFLICT (key) DO NOTHING;

-- 2026-11-29 形态预测三态（XXX-预）：预测点存在 detail.predict JSONB 内，
-- 无需新建列。这里只补一个表达式索引，供形态页按「预测状态」筛选
-- （detail->'predict'->>'outcome'）。幂等：IF NOT EXISTS。
CREATE INDEX IF NOT EXISTS idx_pattern_signal_predict
    ON pattern_signal ((detail->'predict'->>'outcome'));


-- 2026-11-29 chan_stable_prefix 加列：完整响应体短路缓存
-- 背景：22 种形态检测让 /api/klines 单股涨到 10~15 秒，超前端 15 秒超时。
-- klines/pattern 与缠论结构同源（同一 DuckDB 快照 + 检测代码版本 + 配置
-- 指纹 + 最新 K 线水位 kline_last_ts），一并缓存后命中直接返回。
-- 惰性 DDL 真源在 WebAPI/cache.py::_ensure_cols（模块导入时执行）。
ALTER TABLE chan_stable_prefix ADD COLUMN IF NOT EXISTS klines_json JSONB;
ALTER TABLE chan_stable_prefix ADD COLUMN IF NOT EXISTS pattern_json JSONB;
ALTER TABLE chan_stable_prefix ADD COLUMN IF NOT EXISTS kline_last_ts BIGINT;

-- 2026-11-29 圆弧底分档预测（arc_predict_tiers）：分档预测点存在
-- detail.predict.tiers 数组内，**无需任何 DDL 变更**。
-- 存量行没有 tiers 键 → 读取侧按单预测点处理（向后兼容）。
-- 同一形态多个预测点共用同一条 detail.predict，不新增列/索引。
-- 备注：改检测代码不改 K 线时，chan_stable_prefix 的失效键（DuckDB 最新
-- K 线水位）不变、缓存不会自动失效，验证前须执行：
--   UPDATE chan_stable_prefix SET pattern_json=NULL, klines_json=NULL;

-- 2026-12-01 买卖点档位默认值改为「默认档(default)」（用户定案）：
--   - 内核 _BSP_PRESETS 新增 "default" 键 = 早期 legacy 预设 + 11 项覆盖
--     （介入点开关全开、macd_algo=[peak,full_area]、bsp1_downgrade_to_pz 等）；
--   - "legacy" 键保留（内容 = 纯早期 legacy 预设），用于兼容存量 preset='legacy' 行；
--   - "standard" 改称「自定义档」，仅用户主动切换时使用；
--   - 未配置/存储不可用时的回退档位由 'standard' 改为 'default'。
--   - chan_config.preset 的列默认值同步改为 'default'（新建表用）。
ALTER TABLE chan_config ALTER COLUMN preset SET DEFAULT 'default';

-- 存量行迁移：preset='legacy' + 那 11 项覆盖 == 新默认档展开值，
-- 迁移为 default + 空 overrides 语义完全等价（已逐项核对 effective 一致）。
-- 幂等：已迁移过的行 preset 已是 default，条件自然不成立。
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM chan_config
        WHERE id = 1 AND preset = 'legacy'
    ) THEN
        UPDATE chan_config
        SET preset = 'default',
            overrides = '{}'::jsonb,
            version = version + 1,
            updated_at = NOW(),
            updated_by = 'preset-default-migration'
        WHERE id = 1;
    END IF;
END
$$;

-- 2026-12-06 task_run：任务运行台账（TaskManager，design D13；与
-- WebAPI/tasks/task_store.py 的惰性 DDL 等价）
CREATE TABLE IF NOT EXISTS task_run (
    id          SERIAL PRIMARY KEY,
    kind        VARCHAR,
    status      VARCHAR,
    progress    INT DEFAULT 0,
    params      JSONB DEFAULT '{}',
    error       TEXT,
    started_at  TIMESTAMPTZ,
    ended_at    TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_task_run_kind_started
    ON task_run (kind, started_at DESC);


-- 2026-12-06 notify：通知路由与投递日志（Task 5；与
-- WebAPI/notify/route_store.py 的惰性 DDL 等价）
CREATE TABLE IF NOT EXISTS notify_route (
    event_type VARCHAR PRIMARY KEY,
    channels   JSONB NOT NULL DEFAULT '[]',
    min_role   VARCHAR NOT NULL DEFAULT 'viewer',
    enabled    BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS notify_delivery (
    id         SERIAL PRIMARY KEY,
    event_type VARCHAR,
    event_key  VARCHAR,
    task_id    INT,
    channel    VARCHAR,
    target     VARCHAR,
    status     VARCHAR,
    attempts   INT DEFAULT 1,
    error      TEXT,
    latency_ms INT,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_notify_delivery_created
    ON notify_delivery (created_at DESC);

CREATE INDEX IF NOT EXISTS idx_notify_delivery_channel_status
    ON notify_delivery (channel, status);

CREATE INDEX IF NOT EXISTS idx_notify_delivery_event_key
    ON notify_delivery (event_key, status);

INSERT INTO notify_route (event_type, channels, min_role, enabled)
SELECT v.event_type, v.channels, v.min_role, TRUE
FROM (VALUES
    ('signal.new_bsp', '["in_app"]'::jsonb, 'viewer'),
    ('signal.new_pattern', '["in_app"]'::jsonb, 'viewer'),
    ('signal.new_strategy', '["in_app"]'::jsonb, 'viewer'),
    ('alert.triggered', '["in_app", "wecom_bot"]'::jsonb, 'viewer'),
    ('task.failed', '["in_app"]'::jsonb, 'trader'),
    ('review.daily', '["in_app", "wecom_webhook"]'::jsonb, 'viewer'),
    ('system.data_source_down', '["in_app", "wecom_webhook"]'::jsonb, 'viewer'),
    ('prediction.market_sentiment', '["in_app", "wecom_webhook"]'::jsonb, 'viewer'),
    ('prediction.sector_flow', '["in_app", "wecom_webhook"]'::jsonb, 'viewer'),
    ('prediction.sector_mainline', '["in_app", "wecom_webhook"]'::jsonb, 'viewer'),
    ('prediction.sector_ebb', '["in_app", "wecom_webhook"]'::jsonb, 'viewer'),
    ('prediction.sector_divergence', '["in_app", "wecom_webhook"]'::jsonb, 'viewer')
) AS v(event_type, channels, min_role)
WHERE NOT EXISTS (
    SELECT 1 FROM notify_route r WHERE r.event_type = v.event_type
);

-- 2026-12-06 信号中心 phase 1：统一信号台账（design D2/D13）。
-- 各引擎产出由 WebAPI 进程内同步循环只读适配进本表；backfilled=true 为
-- 首次启动的存量回填，不触发站内通知或外部推送。dedup_key 唯一，
-- 再次出现只更新 last_seen_at/payload/grade_score。
CREATE TABLE IF NOT EXISTS signal_event (
    id            SERIAL PRIMARY KEY,
    kind          VARCHAR NOT NULL,
    market        VARCHAR NOT NULL DEFAULT 'cn',
    code          VARCHAR NOT NULL,
    kl_type       VARCHAR NOT NULL DEFAULT '',
    type          VARCHAR NOT NULL,
    direction     VARCHAR NOT NULL DEFAULT 'neutral',
    time_key      VARCHAR NOT NULL,
    dedup_key     VARCHAR NOT NULL UNIQUE,
    grade_score   DOUBLE PRECISION,
    payload       JSONB NOT NULL DEFAULT '{}',
    source_ref    VARCHAR NOT NULL DEFAULT '',
    status        VARCHAR NOT NULL DEFAULT 'active',
    backfilled    BOOLEAN NOT NULL DEFAULT FALSE,
    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    closed_at     TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_signal_event_kind_status
    ON signal_event (kind, status, first_seen_at DESC);

CREATE INDEX IF NOT EXISTS idx_signal_event_code_kl
    ON signal_event (code, kl_type);

-- 每类来源的首次回填水位（R13）：有行 = 该类已完成回填，后续新键才算新信号。
-- 适配器读取失败不得写入状态行，否则历史信号会被当成新信号推送。
CREATE TABLE IF NOT EXISTS signal_sync_state (
    kind          VARCHAR PRIMARY KEY,
    backfilled_at TIMESTAMPTZ NOT NULL
);

-- 2026-12-06 信号中心 phase 1：T+N 结果（design D5 / §7）。
-- 每个事件每个周期至多一行；status='unfillable' 表示入场日一字板无法成交，
-- 收益类字段为空。评估调度见 WebAPI/signals/outcome.py。
CREATE TABLE IF NOT EXISTS signal_outcome (
    id                   SERIAL PRIMARY KEY,
    signal_event_id      INTEGER NOT NULL,
    horizon              INTEGER NOT NULL,
    entry_date           VARCHAR NOT NULL,
    entry_price          DOUBLE PRECISION,
    eval_date            VARCHAR,
    return_pct           DOUBLE PRECISION,
    benchmark_code       VARCHAR NOT NULL DEFAULT 'sh.000001',
    benchmark_return_pct DOUBLE PRECISION,
    excess_pct           DOUBLE PRECISION,
    direction_correct    BOOLEAN,
    max_favorable_pct    DOUBLE PRECISION,
    max_adverse_pct      DOUBLE PRECISION,
    hit_stop             BOOLEAN,
    hit_target           BOOLEAN,
    first_hit            VARCHAR,
    status               VARCHAR NOT NULL DEFAULT 'ok',
    UNIQUE (signal_event_id, horizon)
);

-- 2026-12-06 预警中心 phase 1：规则 / 触发 / 站内通知（design §7）。
-- condition 由 rule_type + params 生成中文说明；codes 为空时回退为 [code]。
-- alert_trigger.dedup_key 唯一：重复触发不写行、不累加 trigger_count。
CREATE TABLE IF NOT EXISTS alert_rule (
    id                    SERIAL PRIMARY KEY,
    name                  VARCHAR NOT NULL DEFAULT '',
    owner_user_id         INTEGER NOT NULL,
    market                VARCHAR NOT NULL DEFAULT 'cn',
    code                  VARCHAR NOT NULL DEFAULT '',
    codes                 JSONB NOT NULL DEFAULT '[]',
    kl_type               VARCHAR NOT NULL DEFAULT 'K_DAY',
    rule_type             VARCHAR NOT NULL,
    params                JSONB NOT NULL DEFAULT '{}',
    condition             VARCHAR NOT NULL DEFAULT '',
    enabled               BOOLEAN NOT NULL DEFAULT TRUE,
    cooldown_minutes      INTEGER NOT NULL DEFAULT 240,
    max_triggers_per_day  INTEGER NOT NULL DEFAULT 3,
    notify_level          VARCHAR NOT NULL DEFAULT '',
    trigger_count         INTEGER NOT NULL DEFAULT 0,
    last_triggered_at     TIMESTAMPTZ,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_alert_rule_owner
    ON alert_rule (owner_user_id, enabled);

CREATE INDEX IF NOT EXISTS idx_alert_rule_type
    ON alert_rule (rule_type, enabled);

CREATE TABLE IF NOT EXISTS alert_trigger (
    id            SERIAL PRIMARY KEY,
    rule_id       INTEGER NOT NULL,
    code          VARCHAR NOT NULL DEFAULT '',
    triggered_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    snapshot      JSONB NOT NULL DEFAULT '{}',
    message       TEXT NOT NULL DEFAULT '',
    dedup_key     VARCHAR NOT NULL UNIQUE
);

CREATE INDEX IF NOT EXISTS idx_alert_trigger_rule
    ON alert_trigger (rule_id, triggered_at DESC);

CREATE TABLE IF NOT EXISTS notification (
    id          SERIAL PRIMARY KEY,
    user_id     INTEGER NOT NULL,
    event_type  VARCHAR NOT NULL DEFAULT '',
    title       VARCHAR NOT NULL DEFAULT '',
    body        TEXT NOT NULL DEFAULT '',
    ref_type    VARCHAR,
    ref_id      VARCHAR,
    read_at     TIMESTAMPTZ,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_notification_user
    ON notification (user_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_notification_unread
    ON notification (user_id) WHERE read_at IS NULL;

-- 2026-12-06 Phase 2 Task 1：数据源健康表（多源行情熔断与健康展示）。
-- 主键 (provider, api_name)；对外时间统一为毫秒 epoch。
CREATE TABLE IF NOT EXISTS data_source_health (
    provider              VARCHAR NOT NULL,
    api_name              VARCHAR NOT NULL,
    last_success_at       TIMESTAMPTZ,
    last_failure_at       TIMESTAMPTZ,
    consecutive_failures  INTEGER NOT NULL DEFAULT 0,
    avg_latency_ms        INTEGER,
    breaker_open_until    TIMESTAMPTZ,
    last_error            TEXT,
    PRIMARY KEY (provider, api_name)
);

-- 2026-12-06 Phase 2 Task 3：选股运行与结果明细。
-- screening_run 一次运行一行；screening_item 以 (run_id, code) 唯一，
-- replace_items 同事务先删后插。时间对外统一为毫秒 epoch。
CREATE TABLE IF NOT EXISTS screening_run (
    id            SERIAL PRIMARY KEY,
    strategy_key  VARCHAR NOT NULL,
    params        JSONB NOT NULL DEFAULT '{}',
    universe      VARCHAR NOT NULL DEFAULT 'computed',
    as_of         DATE NOT NULL,
    status        VARCHAR NOT NULL DEFAULT 'queued',
    task_run_id   INT,
    item_count    INT NOT NULL DEFAULT 0,
    error         TEXT,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at   TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_screening_run_created
    ON screening_run (created_at DESC, id DESC);

CREATE TABLE IF NOT EXISTS screening_item (
    id              BIGSERIAL PRIMARY KEY,
    run_id          INT NOT NULL
                    REFERENCES screening_run(id) ON DELETE CASCADE,
    code            VARCHAR NOT NULL,
    name            VARCHAR NOT NULL DEFAULT '',
    industries      JSONB NOT NULL DEFAULT '[]',
    price           DOUBLE PRECISION,
    change_pct      DOUBLE PRECISION,
    score           DOUBLE PRECISION,
    reasons         JSONB NOT NULL DEFAULT '[]',
    signal_event_id INT,
    UNIQUE (run_id, code)
);

CREATE INDEX IF NOT EXISTS idx_screening_item_score
    ON screening_item (run_id, score DESC);

-- 2026-12-06 Phase 2 Task 5：新闻条目（东财公告）。
-- content_hash = sha1(source|code|title|url) 唯一；重复采集 ON CONFLICT DO NOTHING。
-- 时间对外统一为毫秒 epoch。
CREATE TABLE IF NOT EXISTS news_item (
    id            BIGSERIAL PRIMARY KEY,
    source        VARCHAR,
    market        VARCHAR DEFAULT 'cn',
    code          VARCHAR,
    title         VARCHAR,
    url           VARCHAR,
    published_at  TIMESTAMPTZ,
    summary       TEXT,
    content_hash  VARCHAR UNIQUE,
    raw           JSONB DEFAULT '{}',
    created_at    TIMESTAMPTZ DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_news_item_code_published
    ON news_item (code, published_at DESC);

CREATE INDEX IF NOT EXISTS idx_news_item_published
    ON news_item (published_at DESC);

-- 2026-12-06 Phase 3 Task 1：组合账户 / 现金 / 成交 / 持仓。
-- 持仓 portfolio_position 由成交流水推导（移动加权平均），replace_positions
-- 同事务先删后插；账户删除级联清理现金/成交/持仓。时间对外统一为毫秒 epoch。
-- 实际建表由 portfolio_store._ensure_tables 惰性 DDL 完成，此处为变更记录（幂等）。
CREATE TABLE IF NOT EXISTS portfolio_account (
    id            SERIAL PRIMARY KEY,
    name          VARCHAR UNIQUE NOT NULL,
    market        VARCHAR DEFAULT 'cn',
    base_currency VARCHAR DEFAULT 'CNY',
    initial_cash  DOUBLE PRECISION DEFAULT 0,
    created_at    TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS portfolio_cash (
    id          SERIAL PRIMARY KEY,
    account_id  INT REFERENCES portfolio_account(id) ON DELETE CASCADE,
    amount      DOUBLE PRECISION NOT NULL,
    occurred_at DATE NOT NULL,
    note        TEXT DEFAULT '',
    created_at  TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS portfolio_trade (
    id              SERIAL PRIMARY KEY,
    account_id      INT REFERENCES portfolio_account(id) ON DELETE CASCADE,
    code            VARCHAR NOT NULL,
    side            VARCHAR NOT NULL CHECK (side IN ('buy', 'sell')),
    qty             DOUBLE PRECISION NOT NULL,
    price           DOUBLE PRECISION NOT NULL,
    fee             DOUBLE PRECISION DEFAULT 0,
    traded_at       DATE NOT NULL,
    signal_event_id INT,
    note            TEXT DEFAULT '',
    created_at      TIMESTAMPTZ DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS portfolio_position (
    id           SERIAL PRIMARY KEY,
    account_id   INT REFERENCES portfolio_account(id) ON DELETE CASCADE,
    code         VARCHAR NOT NULL,
    qty          DOUBLE PRECISION NOT NULL,
    avg_cost     DOUBLE PRECISION NOT NULL,
    realized_pnl DOUBLE PRECISION DEFAULT 0,
    updated_at   TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE (account_id, code)
);

-- 2026-12-06 复盘：每日大盘复盘与情绪快照
CREATE TABLE IF NOT EXISTS market_review (
    id         SERIAL PRIMARY KEY,
    trade_date DATE NOT NULL,
    market     VARCHAR DEFAULT 'cn',
    payload    JSONB,
    markdown   TEXT,
    llm_used   BOOL DEFAULT FALSE,
    created_at TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE (trade_date, market)
);

CREATE TABLE IF NOT EXISTS market_sentiment_snapshot (
    trade_date DATE NOT NULL,
    market     VARCHAR DEFAULT 'cn',
    breadth    JSONB,
    updated_at TIMESTAMPTZ DEFAULT NOW(),
    PRIMARY KEY (trade_date, market)
);

-- 2026-12-06 LLM 用量：场景/供应商/模型/tokens/延迟/成本（月度预算依据）
-- 实际建表由 llm_usage_store._DDL 惰性完成，此处为变更记录（幂等）。
CREATE TABLE IF NOT EXISTS llm_usage (
    id                BIGSERIAL PRIMARY KEY,
    scene             VARCHAR,
    provider          VARCHAR,
    model             VARCHAR,
    prompt_tokens     INT,
    completion_tokens INT,
    latency_ms        INT,
    cost              DOUBLE PRECISION,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_llm_usage_created_at
    ON llm_usage (created_at DESC);
CREATE INDEX IF NOT EXISTS idx_llm_usage_scene_created_at
    ON llm_usage (scene, created_at DESC);

-- 2026-12-06 Phase 3 最终修复：CSV 导入幂等（同 account_id + import_id 只写一次）
-- 同 id 不同 payload_hash 由应用层映射 409；旧账本无自动现金行，不做回填。
CREATE TABLE IF NOT EXISTS portfolio_import (
    id           SERIAL PRIMARY KEY,
    account_id   INT REFERENCES portfolio_account(id) ON DELETE CASCADE,
    import_id    VARCHAR NOT NULL,
    payload_hash VARCHAR NOT NULL,
    imported     INT DEFAULT 0,
    created_at   TIMESTAMPTZ DEFAULT NOW(),
    UNIQUE (account_id, import_id)
);

-- 2026-12-12 Phase 1 T9：交易日历与股票元数据换麦蕊
-- 1) stock 表补麦蕊基础信息列（/hsstock/instrument）：涨停价/跌停价/停牌状态/
--    股本/上市日快照时间；limit_flag 首次赋值（0=正常 -1=跌停 1=涨停 2=停牌；
--    停牌用 2：instrument 无当日成交价，无法判定当日涨跌停，唯一可确定的是 is=1）。
--    实际加列由 WebAPI/stock_store._ensure_tables() 惰性 DDL 完成，此处为变更记录（幂等）。
ALTER TABLE stock ADD COLUMN IF NOT EXISTS up_price      NUMERIC(12,4);
ALTER TABLE stock ADD COLUMN IF NOT EXISTS dp_price      NUMERIC(12,4);
ALTER TABLE stock ADD COLUMN IF NOT EXISTS is_suspended  BOOLEAN;
ALTER TABLE stock ADD COLUMN IF NOT EXISTS limit_flag    SMALLINT NOT NULL DEFAULT 0;
ALTER TABLE stock ADD COLUMN IF NOT EXISTS float_shares  BIGINT;
ALTER TABLE stock ADD COLUMN IF NOT EXISTS total_shares  BIGINT;
ALTER TABLE stock ADD COLUMN IF NOT EXISTS instrument_at TIMESTAMPTZ;

-- 2) 交易日历落 PG（麦蕊 /tcalendar/list/{year}/{licence} 替代 exchange_calendars
--    现场构造；PG 不可用时仍回退 exchange_calendars）。
--    实际建表由 ChanAnalyse/DataAPI/trade_calendar.py 的 _ensure_tables() 完成。
CREATE TABLE IF NOT EXISTS trade_calendar (
    exchange   VARCHAR NOT NULL,
    trade_date DATE NOT NULL,
    source     VARCHAR NOT NULL DEFAULT 'mairui',
    fetched_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (exchange, trade_date)
);

-- 年度拉取标记（含 404/失败的负缓存，避免每次进程启动重打接口）
CREATE TABLE IF NOT EXISTS trade_calendar_fetch (
    exchange   VARCHAR NOT NULL,
    year       INT NOT NULL,
    fetched_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (exchange, year)
);

-- 2026-12-12 Phase 3 Task 3.1：预测台账（prediction_event / prediction_sync_state）。
-- 实际建表由 WebAPI/predictions/prediction_store._ensure_tables() 惰性完成，
-- 此处为变更记录（幂等）。dedup_key = kind:target_type:target_key:trade_date；
-- 同键再次出现只更新 verdict/score/qual/axes_json/evidence_json 并推进
-- last_seen_at，完全未变的行跳过。backfilled=true 为首次回填，不触发通知。
CREATE TABLE IF NOT EXISTS prediction_event (
    id            SERIAL PRIMARY KEY,
    kind          VARCHAR NOT NULL,
    market        VARCHAR NOT NULL DEFAULT 'cn',
    target_type   VARCHAR NOT NULL,
    target_key    VARCHAR NOT NULL,
    trade_date    VARCHAR NOT NULL,
    verdict       VARCHAR NOT NULL,
    score         SMALLINT,
    qual          VARCHAR(16),
    axes_json     JSONB NOT NULL DEFAULT '{}',
    evidence_json JSONB NOT NULL DEFAULT '{}',
    dedup_key     VARCHAR NOT NULL UNIQUE,
    status        VARCHAR NOT NULL DEFAULT 'active',
    backfilled    BOOLEAN NOT NULL DEFAULT FALSE,
    first_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    closed_at     TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_prediction_event_kind_status
    ON prediction_event (kind, status, trade_date DESC);
CREATE INDEX IF NOT EXISTS idx_prediction_event_target
    ON prediction_event (target_type, target_key, trade_date DESC);

-- 每类预测的回填水位：存在行 = 该类已完成首次回填。上游读取失败时不得
-- 写本表（否则历史判定会被当成新预测推送）。
CREATE TABLE IF NOT EXISTS prediction_sync_state (
    kind          VARCHAR PRIMARY KEY,
    backfilled_at TIMESTAMPTZ NOT NULL
);

-- 2026-12-13 Phase 2 Task 2.5：stock_industry 扩展多类型板块归属（sector_map）。
-- 旧主键 (code, industry_name) → UNIQUE (code, sector_type, industry_name)，使同一
-- code 可同时保留 sw1/sw2/gn/csrc/region；旧 akshare 行业行 sector_type 为 NULL，
-- upsert_industries 只替换这部分行。实际演进由 WebAPI/stock_store._ensure_tables()
-- 惰性完成，此处为变更记录（幂等可重跑）。
ALTER TABLE stock_industry ADD COLUMN IF NOT EXISTS sector_type VARCHAR;
ALTER TABLE stock_industry ADD COLUMN IF NOT EXISTS sector_code VARCHAR;
ALTER TABLE stock_industry ADD COLUMN IF NOT EXISTS source VARCHAR;
ALTER TABLE stock_industry ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ;

DO $$
DECLARE
    pk_name text;
    uq_exists boolean;
BEGIN
    SELECT tc.constraint_name INTO pk_name
    FROM information_schema.table_constraints tc
    WHERE tc.table_schema = current_schema()
      AND tc.table_name = 'stock_industry'
      AND tc.constraint_type = 'PRIMARY KEY';

    IF pk_name IS NOT NULL THEN
        EXECUTE 'ALTER TABLE stock_industry DROP CONSTRAINT ' || quote_ident(pk_name);
    END IF;

    SELECT EXISTS (
        SELECT 1
        FROM information_schema.table_constraints tc
        WHERE tc.table_schema = current_schema()
          AND tc.table_name = 'stock_industry'
          AND tc.constraint_type = 'UNIQUE'
          AND tc.constraint_name = 'uq_stock_industry_code_type_name'
    ) INTO uq_exists;

    IF NOT uq_exists THEN
        ALTER TABLE stock_industry
            ADD CONSTRAINT uq_stock_industry_code_type_name
            UNIQUE (code, sector_type, industry_name);
    END IF;
END $$;

CREATE INDEX IF NOT EXISTS idx_si_type ON stock_industry (sector_type, sector_code);

-- 2026-12-13 Phase 7 Task 7.6：板块缠论结构快照（独立表，绝不写 bsp_index）
-- 实际建表由 WebAPI/sector_structure_store._ensure_tables() 惰性完成，此处为
-- 变更记录（幂等）。为什么单独建表：bsp_index 是个股买卖点索引，Phase 5 的
-- 守门统计会把它当个股信号算胜率；板块买卖点混进去会污染分母。
-- sector_code 是裸码（BK0995），与 sector_daily.sector_code 同一码空间；
-- bk. 前缀只存在于 DuckDB 的 kline.code。主键 (sector_code, kl_type, trade_date)
-- 服务 Phase 4 结构轴的按码按日点查；额外索引服务「某交易日全板块」扫描。
CREATE TABLE IF NOT EXISTS sector_structure (
    sector_code    VARCHAR NOT NULL,
    kl_type        VARCHAR NOT NULL,
    trade_date     DATE NOT NULL,
    has_bsp        BOOLEAN NOT NULL DEFAULT FALSE,
    bsp_types      VARCHAR,
    bsp_is_buy     BOOLEAN,
    last_zs_high   DOUBLE PRECISION,
    last_zs_low    DOUBLE PRECISION,
    price          DOUBLE PRECISION,
    structure_json JSONB NOT NULL DEFAULT '{}',
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (sector_code, kl_type, trade_date)
);

-- 2026-12-13 Phase 7.6 补列：最后一个买卖点的日期与笔确认状态。
-- 只有 has_bsp/bsp_is_buy 时无法区分「三年前的买点」与「今天的」，
-- Phase 4 的退潮/分歧判定需要按 bsp_date 窗口 + bsp_is_sure 过滤。
ALTER TABLE sector_structure ADD COLUMN IF NOT EXISTS bsp_date DATE;
ALTER TABLE sector_structure ADD COLUMN IF NOT EXISTS bsp_is_sure BOOLEAN;

CREATE INDEX IF NOT EXISTS idx_sector_structure_date
    ON sector_structure (trade_date DESC);
CREATE INDEX IF NOT EXISTS idx_sector_structure_kl_date
    ON sector_structure (kl_type, trade_date DESC);

-- 2026-12-13 Phase 3 Task 3.2：预测 T+N 评估结果（prediction_outcome）。
-- 列与 signal_outcome 同构，但外键列改名 prediction_event_id：
-- signal_outcome.signal_event_id 是裸 INTEGER 无外键，prediction_event 与
-- signal_event 的 SERIAL id 会撞空间，因此必须独立成表。
-- 实际建表由 WebAPI/predictions/prediction_store._ensure_tables() 惰性完成，
-- 此处为变更记录（幂等）。UNIQUE (prediction_event_id, horizon) 支持幂等
-- upsert；status='unfillable' 表示入场日一字板无法成交，收益类字段为空。
CREATE TABLE IF NOT EXISTS prediction_outcome (
    id                   SERIAL PRIMARY KEY,
    prediction_event_id  INTEGER NOT NULL,
    horizon              INTEGER NOT NULL,
    entry_date           VARCHAR NOT NULL,
    entry_price          DOUBLE PRECISION,
    eval_date            VARCHAR,
    return_pct           DOUBLE PRECISION,
    benchmark_code       VARCHAR NOT NULL DEFAULT 'sh.000001',
    benchmark_return_pct DOUBLE PRECISION,
    excess_pct           DOUBLE PRECISION,
    direction_correct    BOOLEAN,
    max_favorable_pct    DOUBLE PRECISION,
    max_adverse_pct      DOUBLE PRECISION,
    hit_stop             BOOLEAN,
    hit_target           BOOLEAN,
    first_hit            VARCHAR,
    status               VARCHAR NOT NULL DEFAULT 'ok',
    UNIQUE (prediction_event_id, horizon)
);

-- 2026-12-13 Phase 5 Task 5.5：买卖点独立上下文轴（不参与 grade_score）。
-- 实际补列由 WebAPI/bsp_store._ensure_tables() 惰性完成，此处为变更记录（幂等）。
-- context_score：0~30（资金 15 + 板块 10 + 情绪 5）；NULL = 未评估——存量行为
-- NULL，当次外部数据缺失也落 NULL（不写 0）。context_json：三轴明细与 missing
-- 轴名，便于回测与排查。grade_score / grade_qual / 三道边界口径均不变。
ALTER TABLE bsp_index ADD COLUMN IF NOT EXISTS context_score SMALLINT;
ALTER TABLE bsp_index ADD COLUMN IF NOT EXISTS context_json JSONB;

-- 2026-12-23 价格穿越条件预警：按「规则 × 标的」持久化最后观察价与所在侧。
-- 实际建表由 WebAPI/alerts/alert_store._ensure_tables() 惰性完成，此处为变更记录（幂等）。
CREATE TABLE IF NOT EXISTS alert_rule_state (
    rule_id      INTEGER NOT NULL,
    code         VARCHAR NOT NULL,
    last_price   DOUBLE PRECISION,
    last_side    VARCHAR(8) NOT NULL DEFAULT '',
    observed_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (rule_id, code)
);

-- 2026-12-23 企微超级管理员代码任务：提案/执行/审计与结果 outbox。
-- 实际建表由 WebAPI/dev_agent/job_store.py 的惰性 DDL 完成，此处为变更记录（幂等）。
CREATE TABLE IF NOT EXISTS dev_job (
    id               SERIAL PRIMARY KEY,
    kind             VARCHAR(16) NOT NULL DEFAULT 'code_change',
    status           VARCHAR(16) NOT NULL DEFAULT 'proposed',
    stage            VARCHAR(24) NOT NULL DEFAULT '',
    user_id          INTEGER NOT NULL,
    wecom_userid     VARCHAR NOT NULL DEFAULT '',
    session_id       INTEGER,
    channel          VARCHAR(16) NOT NULL DEFAULT 'wecom',
    title            VARCHAR NOT NULL DEFAULT '',
    request_text     TEXT NOT NULL DEFAULT '',
    plan             TEXT NOT NULL DEFAULT '',
    validation       TEXT NOT NULL DEFAULT '',
    remote           VARCHAR(64) NOT NULL DEFAULT '',
    base_branch      VARCHAR NOT NULL DEFAULT '',
    base_sha         VARCHAR NOT NULL DEFAULT '',
    branch           VARCHAR NOT NULL DEFAULT '',
    worktree         VARCHAR NOT NULL DEFAULT '',
    commit_sha       VARCHAR NOT NULL DEFAULT '',
    result_summary   TEXT NOT NULL DEFAULT '',
    error            TEXT NOT NULL DEFAULT '',
    restart_status   VARCHAR(24) NOT NULL DEFAULT '',
    heartbeat_at     TIMESTAMPTZ,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    confirmed_at     TIMESTAMPTZ,
    started_at       TIMESTAMPTZ,
    finished_at      TIMESTAMPTZ,
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_dev_job_status ON dev_job (status, id);
CREATE INDEX IF NOT EXISTS idx_dev_job_user
    ON dev_job (user_id, channel, status, created_at DESC);

CREATE TABLE IF NOT EXISTS dev_outbox (
    id         SERIAL PRIMARY KEY,
    job_id     INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    event      VARCHAR(32) NOT NULL DEFAULT 'status',
    title      VARCHAR NOT NULL DEFAULT '',
    body       TEXT NOT NULL DEFAULT '',
    status     VARCHAR(16) NOT NULL DEFAULT 'pending',
    attempts   INTEGER NOT NULL DEFAULT 0,
    error      TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    sent_at    TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_dev_outbox_pending ON dev_outbox (status, id);

INSERT INTO notify_route (event_type, channels, min_role, enabled)
SELECT 'dev.job', '["wecom_bot","in_app"]'::jsonb, 'viewer', TRUE
WHERE NOT EXISTS (SELECT 1 FROM notify_route WHERE event_type = 'dev.job');
