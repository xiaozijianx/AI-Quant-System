-- M3.5: 修正概念走势表 (L1 唯一生产口径)
-- 口径: 成员收益减全市场等权后按 ±15% 缩尾, 以 M3 的 weight = confidence × reliability 加权,
--       基准日归一化到 1000; 周节点取最近可用权重, 周内静态。
-- 表与 concept_daily_full 字段对齐, 便于消费链路按开关切换表名。
CREATE TABLE IF NOT EXISTS concept_daily_corrected (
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
    version             varchar(32)  NOT NULL DEFAULT 'civ1',
    created_at          timestamptz  DEFAULT NOW(),
    PRIMARY KEY (trade_date, concept_code)
);

CREATE INDEX IF NOT EXISTS idx_concept_daily_corrected_concept
    ON concept_daily_corrected (concept_code, trade_date);
