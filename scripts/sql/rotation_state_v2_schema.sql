-- R2 状态影子表: 强度 x 趋势二维状态, 只读评估, 不参与生产
CREATE TABLE IF NOT EXISTS trade_rotation_state_daily_v2 (
    trade_date          date         NOT NULL,
    entity_type         varchar(16)  NOT NULL,
    entity_key          varchar(128) NOT NULL,
    entity_name         varchar(128),
    member_count        integer,
    limit_up_count      integer,
    new_first_board     integer,
    highest_board       integer,
    promotion_rate      numeric(10, 6),
    break_count         integer,
    sentiment_score     numeric(10, 6),
    stage               varchar(16),
    stage_label         varchar(16),
    stage_reason        text,
    stage_days          integer,
    crowding_pct        numeric(10, 6),
    breadth_up_ratio    numeric(10, 6),
    breadth_ma20_ratio  numeric(10, 6),
    breadth_coverage    numeric(10, 6),
    state_score         numeric(10, 6),
    strength_band       varchar(8),
    trend_axis          varchar(8),
    state_version       varchar(16)  NOT NULL DEFAULT 'state_v2',
    updated_at          timestamptz  DEFAULT NOW(),
    PRIMARY KEY (trade_date, entity_type, entity_key, state_version)
);

CREATE INDEX IF NOT EXISTS idx_rotation_state_v2_entity
    ON trade_rotation_state_daily_v2 (entity_type, entity_key, trade_date);

-- 兼容已建表: 补 stage_label
ALTER TABLE trade_rotation_state_daily_v2
    ADD COLUMN IF NOT EXISTS stage_label varchar(16);

CREATE INDEX IF NOT EXISTS idx_rotation_state_v2_date
    ON trade_rotation_state_daily_v2 (trade_date, stage);
