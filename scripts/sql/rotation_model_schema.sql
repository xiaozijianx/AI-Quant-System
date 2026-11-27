-- M7 可复用退潮概率系统: 标签/模型/预测/评估
CREATE TABLE IF NOT EXISTS rotation_outcome_label (
    label_version  varchar(16) NOT NULL,
    label_type     varchar(8)  NOT NULL,   -- E=退潮
    trade_date     date        NOT NULL,
    concept_code   varchar(32) NOT NULL,
    horizon        integer     NOT NULL,
    outcome        numeric(12, 6),
    is_positive    boolean     NOT NULL,
    created_at     timestamptz DEFAULT NOW(),
    PRIMARY KEY (label_version, label_type, trade_date, concept_code, horizon)
);

CREATE TABLE IF NOT EXISTS rotation_model_registry (
    model_version  varchar(32) NOT NULL,
    model_type     varchar(32) NOT NULL,
    label_version  varchar(16) NOT NULL,
    feature_version varchar(16) NOT NULL,
    horizon        integer     NOT NULL,
    train_start    date,
    train_end      date,
    metrics        jsonb,
    artifact_path  text,
    status         varchar(16) NOT NULL DEFAULT 'candidate',
    created_at     timestamptz DEFAULT NOW(),
    PRIMARY KEY (model_version)
);

CREATE TABLE IF NOT EXISTS rotation_prediction_daily (
    trade_date     date        NOT NULL,
    concept_code   varchar(32) NOT NULL,
    model_version  varchar(32) NOT NULL,
    horizon        integer     NOT NULL,
    p_ebb          numeric(10, 6),
    features       jsonb,
    created_at     timestamptz DEFAULT NOW(),
    PRIMARY KEY (trade_date, concept_code, model_version, horizon)
);

CREATE TABLE IF NOT EXISTS rotation_model_eval_daily (
    eval_date      date        NOT NULL,
    model_version  varchar(32) NOT NULL,
    horizon        integer     NOT NULL,
    metrics        jsonb,
    created_at     timestamptz DEFAULT NOW(),
    PRIMARY KEY (eval_date, model_version, horizon)
);
