-- S10 信号注册表: 一行一个"问题域 x 算法"格子的元数据
-- 注意: question 不设 CHECK, 便于扩充问题域; 定义骨架仍在 contract.py
CREATE TABLE IF NOT EXISTS rotation_signal_registry (
    signal_key    varchar(64) PRIMARY KEY,
    question      varchar(8)  NOT NULL,
    algorithm     varchar(16) NOT NULL,
    target        varchar(48) NOT NULL,
    horizon       integer     NOT NULL DEFAULT 0,
    scale         varchar(16) NOT NULL,
    status        varchar(16) NOT NULL,
    is_primary    boolean     NOT NULL DEFAULT FALSE,
    source_table  varchar(64),
    source_field  varchar(64),
    source_filter jsonb,
    owner_stage   varchar(32),
    evidence      jsonb,
    updated_at    timestamptz NOT NULL DEFAULT NOW(),
    CONSTRAINT ck_signal_algorithm CHECK (
        algorithm IN ('rule', 'xsec', 'prior', 'ml', 'event')),
    CONSTRAINT ck_signal_status CHECK (
        status IN ('validated', 'shadow', 'experimental', 'heuristic',
                   'stale', 'unavailable')),
    CONSTRAINT ck_signal_scale CHECK (
        scale IN ('probability', 'percentile', 'count', 'score', 'enum'))
);

-- 同一问题域只允许一个主口径
CREATE UNIQUE INDEX IF NOT EXISTS uq_signal_primary
    ON rotation_signal_registry (question) WHERE is_primary;

-- 佐证角色: primary 主口径 / corroborate 有效佐证 / historical 历史对照 /
-- pending_move 待迁移 / deprecated 已废弃
ALTER TABLE rotation_signal_registry
    ADD COLUMN IF NOT EXISTS role varchar(24) NOT NULL DEFAULT 'corroborate';

-- 口径版本: 同一问题域的主口径可以有 v1/v2, 但 is_primary 仍只允许一个
ALTER TABLE rotation_signal_registry
    ADD COLUMN IF NOT EXISTS version varchar(16) NOT NULL DEFAULT 'v1';

-- 算法族扩充: ensemble (同口径成员综合). 仅旧约束不含 ensemble 时重建一次,
-- 避免每次 ensure_table 都做 DDL.
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'ck_signal_algorithm'
          AND conrelid = 'rotation_signal_registry'::regclass
          AND pg_get_constraintdef(oid) LIKE '%ensemble%'
    ) THEN
        ALTER TABLE rotation_signal_registry
            DROP CONSTRAINT IF EXISTS ck_signal_algorithm;
        ALTER TABLE rotation_signal_registry
            ADD CONSTRAINT ck_signal_algorithm CHECK (
                algorithm IN ('rule', 'xsec', 'prior', 'ml', 'event', 'ensemble'));
    END IF;
END $$;
