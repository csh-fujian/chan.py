-- ============================================================================
-- WebAPI/update-mac.sql — macOS 机器 PG（chan 库）变更记录
-- ============================================================================
-- 规范见 CLAUDE.md「数据库 DDL 变更规范」。
--
-- 在 macOS 上运行本系统期间，凡涉及**修改数据库表**（建表 / 加列 / 加索引 /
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
-- 现状：历史上 WebAPI/update.sql 的语句已废弃并删除；当前 mac 库已对齐代码契约
-- （各 store 模块 _ensure_tables 的惰性 DDL）。后续在 mac 上产生的变更记录于此。
-- ============================================================================


-- 2026-10-13 monitor 表补 updated_at 列
-- 现象：monitor 由 monitor_store._ensure_tables() 惰性建表，建表语句不含
--       updated_at；而 init.sql 无条件 DROP+CREATE 挂 trg_monitor_updated_at
--       BEFORE UPDATE 触发器，该触发器会写 NEW.updated_at。表已存在时 init.sql
--       的 CREATE TABLE IF NOT EXISTS 为 no-op，故出现「有触发器、无列」，
--       任何 UPDATE monitor 都报 record "new" has no field "updated_at"。
-- 修复：补列（惰性 DDL 已同步加到 monitor_store._ensure_tables()，本段仅为记录）。
ALTER TABLE monitor
    ADD COLUMN IF NOT EXISTS updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW();

-- 2026-10-21 chan-standard-bsp / D11：买卖点配置指纹列（macOS 机器上执行）
-- 与 update-win.sql 同批变更的另一侧记录。背景与语义完全一致：
-- chan_snapshot / chan_stable_prefix 的键不含配置，切档位后旧结果会被直接复用，
-- 表现为「配置改了但输出没变」。两表各加 config_fingerprint 供读取时比对。
-- 本段在 macOS 上运行期间产生，实际加列由各 store 的惰性 DDL 完成，此处仅为记录。
-- 两条语句均幂等，可重复执行（重复执行不报错）。
ALTER TABLE chan_snapshot
    ADD COLUMN IF NOT EXISTS config_fingerprint VARCHAR;
ALTER TABLE chan_stable_prefix
    ADD COLUMN IF NOT EXISTS config_fingerprint VARCHAR;

-- 2026-11-08 chan-config-retire-zs-extend：下线 `bsp1_zs_extend_to_seg_end`
--       （「中枢必须延伸到线段末尾」，macOS 机器上执行）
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

-- 2026-11-22 chan-pattern-buy-signal：新建形态信号表 pattern_signal（Windows 机器上产生的变更，mac 侧同步执行）
-- 说明同 update-win.sql 同日条目：惰性 DDL 的变更记录，幂等可重复执行。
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

-- 2026-11-29 形态预测三态（XXX-预）：预测点存在 detail.predict JSONB 内，
-- 无需新建列。这里只补一个表达式索引，供形态页按「预测状态」筛选
-- （detail->'predict'->>'outcome'）。幂等：IF NOT EXISTS。
CREATE INDEX IF NOT EXISTS idx_pattern_signal_predict
    ON pattern_signal ((detail->'predict'->>'outcome'));


-- 2026-11-29 圆弧底分档预测（arc_predict_tiers）：分档预测点存在
-- detail.predict.tiers 数组内，**无需任何 DDL 变更**。
-- 存量行没有 tiers 键 → 读取侧按单预测点处理（向后兼容）。
-- 备注：改检测代码不改 K 线时，缓存失效键（DuckDB 最新 K 线水位）不变，
-- 验证前须执行：UPDATE chan_stable_prefix SET pattern_json=NULL, klines_json=NULL;

-- 2026-12-01 买卖点档位默认值改为「默认档(default)」（用户定案）：
--   - 内核 _BSP_PRESETS 新增 "default" 键 = 早期 legacy 预设 + 11 项覆盖；
--   - "legacy" 键保留（内容 = 纯早期 legacy 预设），兼容存量 preset='legacy' 行；
--   - "standard" 改称「自定义档」，仅用户主动切换时使用；
--   - 未配置/存储不可用时的回退档位由 'standard' 改为 'default'。
ALTER TABLE chan_config ALTER COLUMN preset SET DEFAULT 'default';

-- 存量行迁移（幂等）：preset='legacy' + 11 项覆盖 == 新默认档展开值，
-- 迁移为 default + 空 overrides 语义完全等价（已逐项核对 effective 一致）。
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

-- 2026-12-12 Phase 1 T9：交易日历与股票元数据换麦蕊（与 update-win.sql 同批变更）
-- 1) stock 表补麦蕊基础信息列（/hsstock/instrument）：涨停价/跌停价/停牌状态/
--    股本/上市日快照时间；limit_flag 首次赋值（0=正常 -1=跌停 1=涨停 2=停牌）。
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

-- 2026-12-14 Mac 首次初始化：bsp_index 由 WebAPI/init.sql 预建时缺 is_sure / ladder，
-- 而 bsp_store._ensure_tables() 的 CREATE TABLE IF NOT EXISTS 不会补列，导致首次
-- catch-up 写 bsp_index 报 "column is_sure does not exist"。实际补列在惰性 DDL，
-- 这里仅留变更记录（幂等）。
ALTER TABLE bsp_index ADD COLUMN IF NOT EXISTS is_sure BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE bsp_index ADD COLUMN IF NOT EXISTS ladder  VARCHAR(32);

-- 2026-12-15 K 线页板块信息展示与麦蕊板块入库：
-- 1) stock 表补 region（地域板块短名，与 industry_l1 对称）；
-- 2) stock_industry 补 short_name（展示短名）及 (code, sector_type, rank) 复合索引；
-- 实际加列/加索引由 WebAPI/stock_store._ensure_tables() 惰性 DDL 完成，此处为变更记录（幂等）。
ALTER TABLE stock ADD COLUMN IF NOT EXISTS region VARCHAR NOT NULL DEFAULT '';
ALTER TABLE stock_industry ADD COLUMN IF NOT EXISTS short_name VARCHAR;
CREATE INDEX IF NOT EXISTS idx_si_code_type ON stock_industry (code, sector_type, rank);

-- 2026-12-16 缠论盘中走势监测（chan_watch）：
-- 1) chan_watch_subscription：用户绑定的指数/个股监测列表（默认含上证/创业板/科创50）；
-- 2) chan_watch_alert_log：盘中信号与涨跌幅预警去重日志；
-- 实际建表由 WebAPI/chan_watch/watch_store._ensure_tables() 惰性维护，此处为变更记录（幂等）。
CREATE TABLE IF NOT EXISTS chan_watch_subscription (
    id            SERIAL PRIMARY KEY,
    user_id       INTEGER NOT NULL,
    code          VARCHAR(16) NOT NULL,
    name          VARCHAR(64) NOT NULL DEFAULT '',
    target_type   VARCHAR(16) NOT NULL DEFAULT 'stock',
    periods       JSONB NOT NULL DEFAULT '["5m","15m","30m"]',
    pct_threshold DOUBLE PRECISION NOT NULL DEFAULT 3.0,
    enabled       BOOLEAN NOT NULL DEFAULT TRUE,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (user_id, code)
);
CREATE INDEX IF NOT EXISTS idx_chan_watch_sub_user_enabled
    ON chan_watch_subscription (user_id, enabled);

CREATE TABLE IF NOT EXISTS chan_watch_alert_log (
    id         SERIAL PRIMARY KEY,
    user_id    INTEGER NOT NULL,
    code       VARCHAR(16) NOT NULL,
    period     VARCHAR(16) NOT NULL,
    event_type VARCHAR(32) NOT NULL,
    event_key  VARCHAR(128) NOT NULL,
    bar_time   VARCHAR(32) NOT NULL DEFAULT '',
    summary    TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (user_id, event_key)
);
CREATE INDEX IF NOT EXISTS idx_chan_watch_alert_created
    ON chan_watch_alert_log (created_at DESC);

-- 2026-12-17 缠论盘中走势监测新增 60m（60 分钟）周期，并将存量默认订阅平滑升级为 5m/15m/30m/60m（幂等）。
ALTER TABLE chan_watch_subscription
    ALTER COLUMN periods SET DEFAULT '["5m","15m","30m","60m"]'::jsonb;
UPDATE chan_watch_subscription
    SET periods = '["5m","15m","30m","60m"]'::jsonb,
        updated_at = NOW()
    WHERE periods = '["5m","15m","30m"]'::jsonb;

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
