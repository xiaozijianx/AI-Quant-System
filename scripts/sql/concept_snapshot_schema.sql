-- M1: 概念统一快照字段 (只新增, 不改旧 score/composite_score/phase)
ALTER TABLE trade_concept_rotation_daily
    ADD COLUMN IF NOT EXISTS strength_score numeric,
    ADD COLUMN IF NOT EXISTS strength_pct numeric,
    ADD COLUMN IF NOT EXISTS rrg_ratio numeric,
    ADD COLUMN IF NOT EXISTS rrg_momentum numeric,
    ADD COLUMN IF NOT EXISTS trend_state varchar(16),
    ADD COLUMN IF NOT EXISTS trend_state_pct numeric,
    ADD COLUMN IF NOT EXISTS trend_filter boolean,
    ADD COLUMN IF NOT EXISTS trend_score numeric,
    ADD COLUMN IF NOT EXISTS unified_score numeric,
    ADD COLUMN IF NOT EXISTS unified_rank integer,
    ADD COLUMN IF NOT EXISTS legacy_composite_score numeric,
    ADD COLUMN IF NOT EXISTS snapshot_version varchar(16),
    ADD COLUMN IF NOT EXISTS snapshot_detail jsonb,
    ADD COLUMN IF NOT EXISTS snapshot_updated_at timestamptz;

CREATE INDEX IF NOT EXISTS idx_concept_rotation_unified_rank
    ON trade_concept_rotation_daily (trade_date, unified_rank);
