-- M2: 生命周期多维字段 + 板块成员快照 (共享基础设施)
ALTER TABLE trade_rotation_state_daily
    ADD COLUMN IF NOT EXISTS breadth_up_ratio numeric(10, 6),
    ADD COLUMN IF NOT EXISTS breadth_ma20_ratio numeric(10, 6),
    ADD COLUMN IF NOT EXISTS breadth_coverage numeric(10, 6),
    ADD COLUMN IF NOT EXISTS turnover_pct numeric(10, 6),
    ADD COLUMN IF NOT EXISTS leader_amount_ratio numeric(10, 6),
    ADD COLUMN IF NOT EXISTS leader_changed boolean,
    ADD COLUMN IF NOT EXISTS state_score numeric(10, 6),
    ADD COLUMN IF NOT EXISTS confidence numeric(10, 6),
    ADD COLUMN IF NOT EXISTS inputs jsonb;

CREATE TABLE IF NOT EXISTS trade_sector_member_snapshot (
    trade_date   date         NOT NULL,
    sector_level integer      NOT NULL DEFAULT 2,
    sector_name  varchar(128) NOT NULL,
    stock_code   varchar(16)  NOT NULL,
    stock_name   varchar(64),
    source       varchar(32)  DEFAULT 'trade_stock_status',
    created_at   timestamptz  DEFAULT NOW(),
    PRIMARY KEY (trade_date, sector_level, sector_name, stock_code)
);

CREATE INDEX IF NOT EXISTS idx_sector_member_snapshot_sector
    ON trade_sector_member_snapshot (sector_name, sector_level, trade_date);
