-- M4: 概念展示层归组映射 (只影响展示, 不改原始表与计算)
CREATE TABLE IF NOT EXISTS concept_display_group (
    version       varchar(32)  NOT NULL,
    concept_code  varchar(64)  NOT NULL,
    display_head  varchar(64)  NOT NULL,
    head_name     varchar(128),
    layer         varchar(16)  NOT NULL,
    enabled       boolean      NOT NULL DEFAULT TRUE,
    evidence      jsonb,
    created_at    timestamptz  DEFAULT NOW(),
    PRIMARY KEY (version, concept_code)
);

CREATE INDEX IF NOT EXISTS idx_concept_display_group_head
    ON concept_display_group (display_head, version);
