-- R4.5 ML 通用信号表: 多类型信号 (start / ebb / risk) 统一落库
CREATE TABLE IF NOT EXISTS rotation_ml_signal_daily (
    trade_date     date        NOT NULL,
    entity_key     varchar(32) NOT NULL,
    signal_type    varchar(16) NOT NULL,
    model_version  varchar(32) NOT NULL,
    score          numeric(10, 6),
    rank_pct       numeric(10, 6),
    tier           varchar(8),
    features       jsonb,
    created_at     timestamptz DEFAULT NOW(),
    PRIMARY KEY (trade_date, entity_key, signal_type, model_version)
);

CREATE INDEX IF NOT EXISTS idx_rotation_ml_signal_date
    ON rotation_ml_signal_daily (trade_date, signal_type);
