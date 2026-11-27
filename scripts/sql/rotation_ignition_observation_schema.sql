-- R4-C: 启动确认观察表 (T1/T2/T3)
-- 只写当日, 不回溯改写历史; R3.9 口径为 in-sample, 仅观察不生成交易指令。
CREATE TABLE IF NOT EXISTS rotation_ignition_observation (
    trade_date      date        NOT NULL,
    concept_code    varchar(32) NOT NULL,
    concept_name    varchar(200),
    tier            varchar(4)  NOT NULL,
    core_ret5       numeric(10, 4),
    first_n         integer,
    board_n         integer,
    in_sample_note  text,
    created_at      timestamptz DEFAULT NOW(),
    PRIMARY KEY (trade_date, concept_code)
);

CREATE INDEX IF NOT EXISTS idx_rotation_ignition_date
    ON rotation_ignition_observation (trade_date);
