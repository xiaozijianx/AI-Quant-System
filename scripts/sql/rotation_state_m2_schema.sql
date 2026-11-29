-- 板块成员快照（M2 研究期建的共享表，仍在被概念轮动/板块分析使用）
--
-- 历史：本文件原来还负责给 trade_rotation_state_daily 补 9 个生命周期字段
--       （breadth_* / turnover_pct / leader_amount_ratio / leader_changed /
--       state_score / confidence / inputs）。那张表已改名为
--       trade_rotation_state_base，这 9 列现在直接写在
--       rotation_state_schema.sql 的建表语句里，因此这里不再重复 ALTER
--       （否则新库会因为找不到旧表名而报 UndefinedTable）。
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
