-- M3: 概念成员质量版本表 (point-in-time 置信度)
-- 只新增表, 不改 concept_stock_tag / concept_meta 等现有表
CREATE TABLE IF NOT EXISTS concept_member_quality (
    trade_date    date         NOT NULL,
    concept_code  varchar(64)  NOT NULL,
    stock_code    varchar(16)  NOT NULL,
    confidence    numeric(10, 6),
    comovement    numeric(10, 6),
    participation numeric(10, 6),
    reliability   numeric(10, 6),
    weight        numeric(10, 6),
    part_weight   numeric(10, 6),
    lu_days       integer,
    hot_days      integer,
    cold_days     integer,
    reasons       jsonb,
    version       varchar(32)  NOT NULL,
    created_at    timestamptz  DEFAULT NOW(),
    PRIMARY KEY (trade_date, concept_code, stock_code, version)
);

CREATE INDEX IF NOT EXISTS idx_concept_member_quality_concept
    ON concept_member_quality (concept_code, trade_date);

CREATE INDEX IF NOT EXISTS idx_concept_member_quality_stock
    ON concept_member_quality (stock_code, trade_date);
