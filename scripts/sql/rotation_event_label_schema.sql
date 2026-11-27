-- M5: 事件标签表 (evt_v1)
-- 只存事件标签与证据, 不存评估结果; 评估结果每次按信号重算。
-- 计数口径: 同一概念同一事件类型 10 个交易日冷却, 按 episode 计数。
CREATE TABLE IF NOT EXISTS rotation_event_label (
    event_version   varchar(16)  NOT NULL,
    param_set       varchar(32)  NOT NULL DEFAULT 'default',
    trade_date      date         NOT NULL,
    concept_code    varchar(32)  NOT NULL,
    concept_name    varchar(100),
    event_type      varchar(8)   NOT NULL,
    event_family    varchar(8)   NOT NULL,
    trigger_value   jsonb,
    stage           varchar(16),
    stage_days      integer,
    is_backfilled   boolean      NOT NULL DEFAULT FALSE,
    created_at      timestamptz  DEFAULT NOW(),
    PRIMARY KEY (event_version, param_set, trade_date, concept_code, event_type)
);

CREATE INDEX IF NOT EXISTS idx_rotation_event_label_date
    ON rotation_event_label (event_version, trade_date);

CREATE INDEX IF NOT EXISTS idx_rotation_event_label_concept
    ON rotation_event_label (concept_code, trade_date);
