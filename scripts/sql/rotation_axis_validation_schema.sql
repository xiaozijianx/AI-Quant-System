-- 三分验收历史轨迹（S/R/O 三轴的共动/机会/风险/矩阵四项）
-- 由 services/rotation_eval/axis_validation.py 每个交易日 upsert 一行，
-- 页面"三分验收"卡底部的最近 10 日轨迹读的就是这张表。
-- 注意：CREATE TABLE IF NOT EXISTS 不会给旧表补新列，新增列必须同时用
--       ALTER TABLE ... ADD COLUMN IF NOT EXISTS（下方）保证幂等升级。
CREATE TABLE IF NOT EXISTS rotation_axis_validation_daily (
    trade_date           date PRIMARY KEY,
    generated_at         timestamptz NOT NULL DEFAULT now(),
    gate                 boolean NOT NULL,
    correlation_pass     boolean,
    opportunity_pass     boolean,
    risk_pass            boolean,
    matrix_pass          boolean,
    opportunity_diff     double precision,
    opportunity_ci_low   double precision,
    opportunity_ci_high  double precision,
    risk_auc             double precision,
    risk_auc_ci_low      double precision,
    risk_auc_ci_high     double precision,
    matrix_focus         double precision,
    matrix_strength_top  double precision,
    matrix_same_stage    double precision,
    matrix_ci_low        double precision,
    matrix_ci_high       double precision,
    rows                 integer,
    days                 integer,
    version              integer,
    payload              jsonb
);

ALTER TABLE rotation_axis_validation_daily
    ADD COLUMN IF NOT EXISTS matrix_same_stage double precision;
