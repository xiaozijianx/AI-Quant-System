-- S9 信号长表: 一行一个"问题域 x 算法"格子的输出
-- 加问题或加算法只注册 signal_key 并写本表, 不再给状态卡加列。
CREATE TABLE IF NOT EXISTS rotation_signal_daily (
    trade_date   date        NOT NULL,
    entity_type  varchar(16) NOT NULL DEFAULT 'concept',
    entity_code  varchar(32) NOT NULL,
    signal_key   varchar(64) NOT NULL,
    value        numeric(12,6),
    value_text   varchar(64),
    status       varchar(16) NOT NULL,
    as_of        date,
    evidence     jsonb,
    created_at   timestamptz DEFAULT NOW(),
    PRIMARY KEY (trade_date, entity_type, entity_code, signal_key)
);

CREATE INDEX IF NOT EXISTS idx_rotation_signal_date_key
    ON rotation_signal_daily (trade_date, signal_key);
