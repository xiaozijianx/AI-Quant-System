-- R4.7 C5: 三分轴日表 (Strength / Opportunity / Risk)
CREATE TABLE IF NOT EXISTS rotation_score_daily (
    trade_date          date        NOT NULL,
    concept_code        varchar(32) NOT NULL,
    strength_score      numeric(10, 4),
    strength_pct        numeric(10, 6),
    strength_status     varchar(16),
    opportunity_score   numeric(10, 4),
    opportunity_pct     numeric(10, 6),
    opportunity_status  varchar(16),
    opportunity_source  varchar(32),
    risk_score          numeric(10, 4),
    risk_pct            numeric(10, 6),
    risk_status         varchar(16),
    decision_tag        varchar(32),
    detail              jsonb,
    created_at          timestamptz DEFAULT NOW(),
    PRIMARY KEY (trade_date, concept_code)
);

CREATE INDEX IF NOT EXISTS idx_rotation_score_date
    ON rotation_score_daily (trade_date);

CREATE INDEX IF NOT EXISTS idx_rotation_score_tag
    ON rotation_score_daily (trade_date, decision_tag);

-- P4-2 Q8 标签 v2: 结构确认 + 机会 + 强度 + 风险; 旧 decision_tag 保留对照
ALTER TABLE rotation_score_daily
    ADD COLUMN IF NOT EXISTS decision_tag_v2 varchar(32);
ALTER TABLE rotation_score_daily
    ADD COLUMN IF NOT EXISTS tag_version varchar(8) NOT NULL DEFAULT 'v1';

CREATE INDEX IF NOT EXISTS idx_rotation_score_tag_v2
    ON rotation_score_daily (trade_date, decision_tag_v2);
