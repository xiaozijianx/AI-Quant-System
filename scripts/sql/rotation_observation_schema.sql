-- R5.7 观察期快照: 只记录观察起点之后的真实每日状态卡, 不混入历史回填
CREATE TABLE IF NOT EXISTS rotation_observation_daily (
    trade_date     date        NOT NULL,
    concept_code   varchar(32) NOT NULL,
    payload        jsonb       NOT NULL,
    is_backfill    boolean     NOT NULL DEFAULT FALSE,
    created_at     timestamptz DEFAULT NOW(),
    PRIMARY KEY (trade_date, concept_code)
);

CREATE INDEX IF NOT EXISTS idx_rotation_observation_date
    ON rotation_observation_daily (trade_date);
