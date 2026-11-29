-- P5 验收日报（rolling 20 个交易日的逐项对账）
-- 由 services/rotation_eval/acceptance.py 写入；每个交易日一行，
-- payload 里存当日 Q1/Q2/Q3b/Q4b/Q5c 的预测 vs 实际与缺口检查。
CREATE TABLE IF NOT EXISTS rotation_acceptance_daily (
    trade_date    date PRIMARY KEY,
    state_version varchar(16) NOT NULL,
    event_version varchar(16),
    window_start  date NOT NULL,
    window_end    date NOT NULL,
    payload       jsonb NOT NULL,
    steps         jsonb,
    elapsed_sec   numeric(8,1),
    created_at    timestamptz NOT NULL DEFAULT now()
);
