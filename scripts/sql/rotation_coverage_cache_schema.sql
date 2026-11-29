-- 覆盖区间缓存: 健康检查里对 TimescaleDB 超表(trade_stock_daily)做
-- MIN/MAX/COUNT(DISTINCT) 全表扫描一次约 7~9s, 结果按"最新交易日"缓存到
-- 这张小表; 每个新交易日只重算一次, 之后 health 只做一次 MAX 查询(约 2s)。
-- 由 services/rotation_hub/health.py 的 _ensure_coverage() 懒建, 这里给出
-- 完整 DDL 以便新环境初始化。
CREATE TABLE IF NOT EXISTS rotation_coverage_cache (
    table_name   text PRIMARY KEY,
    earliest     date,
    latest       date,
    days         integer,
    computed_at  timestamptz NOT NULL DEFAULT now()
);
