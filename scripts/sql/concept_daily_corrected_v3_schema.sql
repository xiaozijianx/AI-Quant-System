-- R4.7 civ3: 严格 E(t) 指数 (m3_v1, weight>=0.25, 成员数>=10, 缺失权重不补 1.0)
-- 与 v2 字段一致, 独立表以保留 civ2 回滚。
CREATE TABLE IF NOT EXISTS concept_daily_corrected_v3 (
    trade_date          date         NOT NULL,
    concept_code        varchar(32)  NOT NULL,
    concept_name        varchar(100),
    change_pct          numeric(8, 4),
    stock_count         integer,
    rise_count          integer,
    fall_count          integer,
    flat_count          integer,
    limit_up            integer,
    limit_down          integer,
    top_stock           varchar(20),
    top_stock_pct       numeric(8, 2),
    open_idx            numeric(14, 4),
    high_idx            numeric(14, 4),
    low_idx             numeric(14, 4),
    close_idx           numeric(14, 4),
    total_volume        bigint,
    total_amount        numeric(22, 2),
    kline_stock_count   integer,
    base_date           date,
    effective_weight    numeric(14, 4),
    weighted_members    integer,
    source_node         date,
    tag_source_date     date,
    is_backfilled       boolean      NOT NULL DEFAULT FALSE,
    is_weight_backfilled boolean     NOT NULL DEFAULT FALSE,
    version             varchar(32)  NOT NULL DEFAULT 'civ3',
    created_at          timestamptz  DEFAULT NOW(),
    PRIMARY KEY (trade_date, concept_code)
);

CREATE INDEX IF NOT EXISTS idx_concept_daily_corrected_v3_concept
    ON concept_daily_corrected_v3 (concept_code, trade_date);
