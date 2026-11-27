-- D1 微观结构特征: 股票级龙虎数据按 E(t) 聚合到概念日
CREATE TABLE IF NOT EXISTS rotation_feature_micro_daily (
    trade_date      date        NOT NULL,
    concept_code    varchar(64) NOT NULL,
    feature_key     varchar(48) NOT NULL,
    value           numeric,
    snapshot_date   date,
    is_backfilled   boolean     NOT NULL DEFAULT false,
    created_at      timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (trade_date, concept_code, feature_key)
);

CREATE INDEX IF NOT EXISTS idx_rfm_daily_key_date
    ON rotation_feature_micro_daily (feature_key, trade_date);

COMMENT ON TABLE rotation_feature_micro_daily IS 'D1 微观结构特征长表, 只读派生, 不改生产口径';
COMMENT ON COLUMN rotation_feature_micro_daily.is_backfilled IS '成分快照晚于目标日时为 true, 该段存在前视, 只能用于发现';
