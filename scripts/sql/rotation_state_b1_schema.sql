-- B1 复合状态层: 结构阶段 + 趋势档 + 方向
-- 与 state_base / stage_v2 并行, 不改动主口径
CREATE TABLE IF NOT EXISTS trade_rotation_state_b1 (
    trade_date        date         NOT NULL,
    entity_type       varchar(16)  NOT NULL,
    entity_key        varchar(64)  NOT NULL,
    entity_name       varchar(100),
    state_version     varchar(16)  NOT NULL DEFAULT 'state_b1',
    structure         varchar(16)  NOT NULL,
    trend_band        varchar(8)   NOT NULL,
    trend_dir         varchar(8),
    state_b1          varchar(32)  NOT NULL,
    state_b1_raw      varchar(32),
    state_b1_pending  varchar(32),
    days              integer,
    score             numeric,
    score_smooth      numeric,
    updated_at        timestamptz  DEFAULT NOW(),
    PRIMARY KEY (trade_date, entity_type, entity_key, state_version)
);

CREATE INDEX IF NOT EXISTS idx_state_b1_date
    ON trade_rotation_state_b1 (state_version, trade_date);

CREATE INDEX IF NOT EXISTS idx_state_b1_entity
    ON trade_rotation_state_b1 (entity_key, trade_date);

CREATE INDEX IF NOT EXISTS idx_state_b1_label
    ON trade_rotation_state_b1 (state_version, trade_date, state_b1);
