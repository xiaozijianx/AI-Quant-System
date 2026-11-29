-- 轮动状态事实表（11 档单一口径）
--
-- 历史：本表原名 trade_rotation_state_daily，随"状态→HMM 11 档"改造改名为
--       trade_rotation_state_base；2026-11-28 的单一口径改造又 DROP 掉
--       stage / stage_reason / stage_days 三列。
--       现在本表只存"事实特征"，状态一律取 trade_rotation_state_stage_v2
--       （state_version='hmm11'）；对外通过视图 v_rotation_state_current 读取，
--       视图保留 stage / stage_reason / stage_days 三个列名以兼容旧 SQL。
--
-- 数据来源：dragon_limit_up_daily / 生产概念指数表 / trade_stock_daily /
--           trade_concept_rotation_daily。
CREATE TABLE IF NOT EXISTS trade_rotation_state_base (
    trade_date          date         NOT NULL,
    entity_type         varchar(16)  NOT NULL,
    entity_key          varchar(128) NOT NULL,
    calc_source         varchar(16)  NOT NULL DEFAULT 'strict',
    entity_name         varchar(128),
    member_count        integer      DEFAULT 0,
    limit_up_count      integer      NOT NULL DEFAULT 0,
    lianban_count       integer      NOT NULL DEFAULT 0,
    new_first_board     integer      NOT NULL DEFAULT 0,
    highest_board       integer      NOT NULL DEFAULT 0,
    promotion_rate      numeric(10, 6),
    break_count         integer      NOT NULL DEFAULT 0,
    touch_fail_count    integer      DEFAULT 0,
    break_ratio         numeric(12, 6),
    amount_ratio        numeric(12, 8),
    leader_code         varchar(16),
    leader_name         varchar(64),
    leader_board        integer      DEFAULT 0,
    sentiment_score     numeric(10, 6),
    crowding_pct        numeric(10, 6),
    breadth_up_ratio    numeric(10, 6),
    breadth_ma20_ratio  numeric(10, 6),
    breadth_coverage    numeric(10, 6),
    turnover_pct        numeric(10, 6),
    leader_amount_ratio numeric(10, 6),
    leader_changed      boolean,
    state_score         numeric(10, 6),
    confidence          numeric(10, 6),
    inputs              jsonb,
    risk_flags          jsonb,
    data_quality        jsonb,
    updated_at          timestamptz  DEFAULT now(),
    PRIMARY KEY (trade_date, entity_type, entity_key, calc_source)
);

CREATE INDEX IF NOT EXISTS idx_state_base_entity
    ON trade_rotation_state_base (entity_type, entity_key, trade_date);
