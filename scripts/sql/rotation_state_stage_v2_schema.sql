-- 11 档状态标签层：与事实表 trade_rotation_state_base 并行，
-- 状态只写这里（state_version='hmm11'），base 不再写 stage。
--
-- 2026-11-28 单一口径改造后：stage_v2 里只剩 hmm11 一个版本
-- （state_version='state_v2' 的 65,923 行历史影子已删除）。
CREATE TABLE IF NOT EXISTS trade_rotation_state_stage_v2 (
    trade_date    date         NOT NULL,
    entity_type   varchar(16)  NOT NULL,
    entity_key    varchar(64)  NOT NULL,
    entity_name   varchar(100),
    state_version varchar(16)  NOT NULL DEFAULT 'state_v2',
    stage         varchar(16)  NOT NULL,
    stage_days    integer      DEFAULT 0,
    evidence      jsonb,
    stage_raw     varchar(16),
    stage_pending varchar(16),
    stage_label   varchar(32),
    stage_reason  text,
    updated_at    timestamptz  DEFAULT NOW(),
    PRIMARY KEY (trade_date, entity_type, entity_key, state_version)
);

CREATE INDEX IF NOT EXISTS idx_state_stage_v2_date
    ON trade_rotation_state_stage_v2 (state_version, trade_date);

CREATE INDEX IF NOT EXISTS idx_state_stage_v2_entity
    ON trade_rotation_state_stage_v2 (entity_key, trade_date);

-- 兼容旧库：早期版本的表没有这四列，用 ALTER 补齐（幂等）。
ALTER TABLE trade_rotation_state_stage_v2
    ADD COLUMN IF NOT EXISTS stage_raw varchar(16);
ALTER TABLE trade_rotation_state_stage_v2
    ADD COLUMN IF NOT EXISTS stage_pending varchar(16);
ALTER TABLE trade_rotation_state_stage_v2
    ADD COLUMN IF NOT EXISTS stage_label varchar(32);
ALTER TABLE trade_rotation_state_stage_v2
    ADD COLUMN IF NOT EXISTS stage_reason text;
