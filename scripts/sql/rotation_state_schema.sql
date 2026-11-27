-- 轮动中心共享状态表 (派生层, 只存新增派生指标, 不复制轮动趋势分)
-- 数据来源: dragon_limit_up_daily / 生产概念指数表(默认 concept_daily_corrected) / trade_stock_daily / trade_concept_rotation_daily
CREATE TABLE IF NOT EXISTS trade_rotation_state_daily (
    trade_date          date         NOT NULL,
    entity_type         varchar(16)  NOT NULL,
    entity_key          varchar(128) NOT NULL,
    calc_source         varchar(16)  NOT NULL DEFAULT 'strict',
    entity_name         varchar(128),
    member_count        integer,
    limit_up_count      integer      NOT NULL DEFAULT 0,
    lianban_count       integer      NOT NULL DEFAULT 0,
    new_first_board     integer      NOT NULL DEFAULT 0,
    highest_board       integer      NOT NULL DEFAULT 0,
    promotion_rate      numeric(10, 6),
    break_count         integer      NOT NULL DEFAULT 0,
    amount_ratio        numeric(12, 8),
    leader_code         varchar(16),
    leader_name         varchar(64),
    leader_board        integer,
    sentiment_score     numeric(10, 6),
    stage               varchar(16),
    stage_reason        text,
    stage_days          integer,
    crowding_pct        numeric(10, 6),
    risk_flags          jsonb,
    data_quality        jsonb,
    updated_at          timestamptz  DEFAULT NOW(),
    PRIMARY KEY (trade_date, entity_type, entity_key, calc_source)
);

CREATE INDEX IF NOT EXISTS idx_rotation_state_entity
    ON trade_rotation_state_daily (entity_type, entity_key, trade_date);

CREATE INDEX IF NOT EXISTS idx_rotation_state_date
    ON trade_rotation_state_daily (trade_date, entity_type, stage);
