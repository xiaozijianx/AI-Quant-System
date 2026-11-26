-- R5.1 每个概念每天的状态卡: 输出优先, 核心字段不允许空白
CREATE TABLE IF NOT EXISTS rotation_state_card_daily (
    trade_date        date        NOT NULL,
    concept_code      varchar(32) NOT NULL,
    concept_name      varchar(64),
    current_stage     varchar(16) NOT NULL,
    -- 主口径切到 11 档时 current_stage 存 11 档, 六档生命周期值留在这里;
    -- 默认口径下两者相同, 老代码读 current_stage 行为不变。
    current_stage_six varchar(16),
    stage_days        integer,
    stage_confidence  numeric(6,4),
    data_quality      jsonb,
    p_next1_advance   numeric(6,4),
    p_next1_climax    numeric(6,4),
    p_next1_diverge   numeric(6,4),
    p_next1_ebb       numeric(6,4),
    p_next1_ferment   numeric(6,4),
    p_next1_ice       numeric(6,4),
    p_next3_advance   numeric(6,4),
    p_next3_climax    numeric(6,4),
    p_next3_diverge   numeric(6,4),
    p_next3_ebb       numeric(6,4),
    p_next3_ferment   numeric(6,4),
    p_next3_ice       numeric(6,4),
    state_status      varchar(16) NOT NULL,
    p_start_now       numeric(6,4),
    p_start_next3     numeric(6,4),
    start_state       varchar(16) NOT NULL,
    start_evidence    jsonb,
    start_status      varchar(16) NOT NULL,
    p_climax_next3    numeric(6,4),
    climax_level      varchar(8),
    p_ebb_10d         numeric(6,4),
    p_ebb_20d         numeric(6,4),
    break_risk        numeric(6,4),
    risk_status       varchar(16),
    p_opportunity_5d  numeric(6,4),
    opportunity_status varchar(16),
    opportunity_source varchar(32),
    strength_pct      numeric(10,6),
    strength_status   varchar(16),
    summary_text      text,
    detail            jsonb,
    created_at        timestamptz DEFAULT NOW(),
    PRIMARY KEY (trade_date, concept_code)
);

CREATE INDEX IF NOT EXISTS idx_rotation_state_card_date
    ON rotation_state_card_daily (trade_date);

ALTER TABLE rotation_state_card_daily
    ADD COLUMN IF NOT EXISTS next1_status varchar(16);
ALTER TABLE rotation_state_card_daily
    ADD COLUMN IF NOT EXISTS next3_status varchar(16);

-- S9 契约收口: 状态卡只放每个问题域的主口径, 佐证与分量进 rotation_signal_daily
ALTER TABLE rotation_state_card_daily
    ADD COLUMN IF NOT EXISTS p_start_now_primary numeric(6,4);
ALTER TABLE rotation_state_card_daily
    ADD COLUMN IF NOT EXISTS p_start_next3_primary numeric(6,4);
ALTER TABLE rotation_state_card_daily
    ADD COLUMN IF NOT EXISTS start_next3_status varchar(16);

-- S18: 进入退潮主口径切换为历史先验(阶段+天数桶), P5 保留为佐证
ALTER TABLE rotation_state_card_daily
    ADD COLUMN IF NOT EXISTS p_ebb_10d_primary numeric(6,4);
ALTER TABLE rotation_state_card_daily
    ADD COLUMN IF NOT EXISTS ebb10_status varchar(16);

-- Q4c: 大幅回撤主口径切到未来 5 日 -8%, 旧 p_ebb_20d 保留为 20 日对照
ALTER TABLE rotation_state_card_daily
    ADD COLUMN IF NOT EXISTS p_drawdown_5d numeric(6,4);
ALTER TABLE rotation_state_card_daily
    ADD COLUMN IF NOT EXISTS drawdown_5d_status varchar(16);

-- Q5c: 未来爆发主口径, 未来 3 个交易日内任一日达到 burst 档
ALTER TABLE rotation_state_card_daily
    ADD COLUMN IF NOT EXISTS p_burst_3d numeric(6,4);
ALTER TABLE rotation_state_card_daily
    ADD COLUMN IF NOT EXISTS burst_3d_status varchar(16);
-- Q5c 佐证: 阶段天数桶 x Q2 高潮三分位的冷门偏热提示
ALTER TABLE rotation_state_card_daily
    ADD COLUMN IF NOT EXISTS p_ignite_3d numeric(6,4);
ALTER TABLE rotation_state_card_daily
    ADD COLUMN IF NOT EXISTS ignite_3d_status varchar(16);

-- B1 复合状态(2026-11-18 主口径): 结构确认阶段 x 趋势档 x 趋势方向.
-- 结构轴与 state_v2 确认阶段同源, 趋势档为统一分 S 的 3 日平滑后取 70/40;
-- v2 的 current_stage / p_next3_* 等字段全部保留, 作为对照与回滚口径。
ALTER TABLE rotation_state_card_daily
    ADD COLUMN IF NOT EXISTS current_state_b1 varchar(32);
ALTER TABLE rotation_state_card_daily
    ADD COLUMN IF NOT EXISTS structure varchar(16);
ALTER TABLE rotation_state_card_daily
    ADD COLUMN IF NOT EXISTS trend_band varchar(8);
ALTER TABLE rotation_state_card_daily
    ADD COLUMN IF NOT EXISTS trend_dir varchar(8);
ALTER TABLE rotation_state_card_daily
    ADD COLUMN IF NOT EXISTS state_b1_pending varchar(32);
ALTER TABLE rotation_state_card_daily
    ADD COLUMN IF NOT EXISTS state_b1_days integer;
ALTER TABLE rotation_state_card_daily
    ADD COLUMN IF NOT EXISTS p_next3_b1 jsonb;
ALTER TABLE rotation_state_card_daily
    ADD COLUMN IF NOT EXISTS p_structure_b1 jsonb;
ALTER TABLE rotation_state_card_daily
    ADD COLUMN IF NOT EXISTS q3b_b1 numeric(10,7);
ALTER TABLE rotation_state_card_daily
    ADD COLUMN IF NOT EXISTS q4b_b1 numeric(10,7);
ALTER TABLE rotation_state_card_daily
    ADD COLUMN IF NOT EXISTS q5c_b1 numeric(10,7);
ALTER TABLE rotation_state_card_daily
    ADD COLUMN IF NOT EXISTS b1_status varchar(16);

-- P3 HMM 11 档通道(2026-11-25): 影子口径, 默认不参与主口径计算;
-- v2 的 p_next1_*/p_next3_* 六列与 B1 各列全部保留作对照与回滚。
-- p_next1_hmm / p_next3_hmm 是 {档位 key: 概率} 的 jsonb, 不用 11 个定宽列,
-- 因为 11 档的可枚举性由 state_registry 保证, 加列会随档位调整反复改表。
ALTER TABLE rotation_state_card_daily
    ADD COLUMN IF NOT EXISTS current_state_hmm varchar(16);
ALTER TABLE rotation_state_card_daily
    ADD COLUMN IF NOT EXISTS state_prob_hmm numeric(6,4);
ALTER TABLE rotation_state_card_daily
    ADD COLUMN IF NOT EXISTS state_days_hmm integer;
ALTER TABLE rotation_state_card_daily
    ADD COLUMN IF NOT EXISTS p_next1_hmm jsonb;
ALTER TABLE rotation_state_card_daily
    ADD COLUMN IF NOT EXISTS p_next3_hmm jsonb;
-- 同上两列是 Q2 主口径(11 档 ML 模型预测); 转移概率先验单独存, 作佐证口径,
-- 免得"模型预测"与"马尔可夫先验"混在一列里分不开。
ALTER TABLE rotation_state_card_daily
    ADD COLUMN IF NOT EXISTS p_next1_hmm_prior jsonb;
ALTER TABLE rotation_state_card_daily
    ADD COLUMN IF NOT EXISTS p_next3_hmm_prior jsonb;
ALTER TABLE rotation_state_card_daily
    ADD COLUMN IF NOT EXISTS hmm_status varchar(16);

-- P2.5: Q4c/Q5c 主口径用 1e-6 原始分做 tie-breaker, 4 位小数会把它抹平;-- 只在精度不足时扩到 7 位, 避免每次 ensure_table 重写整表。
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'rotation_state_card_daily'
          AND column_name = 'p_drawdown_5d'
          AND numeric_scale < 7
    ) THEN
        ALTER TABLE rotation_state_card_daily
            ALTER COLUMN p_drawdown_5d TYPE numeric(10,7),
            ALTER COLUMN p_burst_3d TYPE numeric(10,7);
    END IF;
END $$;
