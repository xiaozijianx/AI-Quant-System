-- 口径统一 member_set_v1: 修正概念指数 v2 (tau=0.25 有效成员)
-- 与 concept_daily_corrected 字段一致, 独立表以保留 civ1 回滚。
CREATE TABLE IF NOT EXISTS concept_daily_corrected_v2 (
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
    version             varchar(32)  NOT NULL DEFAULT 'civ2',
    created_at          timestamptz  DEFAULT NOW(),
    PRIMARY KEY (trade_date, concept_code)
);

CREATE INDEX IF NOT EXISTS idx_concept_daily_corrected_v2_concept
    ON concept_daily_corrected_v2 (concept_code, trade_date);
