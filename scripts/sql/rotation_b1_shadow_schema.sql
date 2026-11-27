-- B1 shadow 预测表: 只读对照, 不进入主口径
CREATE TABLE IF NOT EXISTS rotation_state_b1_shadow (
    trade_date          date         NOT NULL,
    concept_code        varchar(64)  NOT NULL,
    model_version       varchar(64)  NOT NULL,
    top_state           varchar(32),
    top_prob            numeric,
    p_state             jsonb,
    top_structure       varchar(16),
    p_structure         jsonb,
    p_start_structural  numeric,
    p_ebb_structural    numeric,
    temperature         numeric,
    updated_at          timestamptz  DEFAULT NOW(),
    PRIMARY KEY (trade_date, concept_code, model_version)
);

CREATE INDEX IF NOT EXISTS idx_state_b1_shadow_date
    ON rotation_state_b1_shadow (model_version, trade_date);

CREATE TABLE IF NOT EXISTS rotation_q5c_b1_shadow (
    trade_date          date         NOT NULL,
    concept_code        varchar(64)  NOT NULL,
    model_version       varchar(64)  NOT NULL,
    score               numeric,
    rank_pct            numeric,
    updated_at          timestamptz  DEFAULT NOW(),
    PRIMARY KEY (trade_date, concept_code, model_version)
);

CREATE INDEX IF NOT EXISTS idx_q5c_b1_shadow_date
    ON rotation_q5c_b1_shadow (model_version, trade_date);
