-- 概念轮动状态唯一读取视图（11 档单一口径）
--
-- 背景：trade_rotation_state_base 历史上自带人工规则六档（stage/stage_reason/stage_days），
-- 由 lifecycle.apply_lifecycle 每日写入。2026-11-28 起统一为 HMM 11 档单一口径：
--   * base 只承载"事实特征"，不再写 stage 三列（新行为 NULL/0）；
--   * 状态一律取 trade_rotation_state_stage_v2（state_version='hmm11'）；
--   * 所有原先读 base.stage 的代码统一改读本视图，列名保持不变，无需改 SQL 结构。
--
-- 说明：2025-01-13 之前 base 有 2024 年预热期数据，但 hmm11 状态从 2025-01-13 起才有，
-- 因此视图用 INNER JOIN，只暴露"有 11 档状态"的日期区间。
CREATE OR REPLACE VIEW v_rotation_state_current AS
SELECT
    b.trade_date,
    b.entity_type,
    b.entity_key,
    b.calc_source,
    b.entity_name,
    b.member_count,
    b.limit_up_count,
    b.lianban_count,
    b.new_first_board,
    b.highest_board,
    b.promotion_rate,
    b.break_count,
    b.touch_fail_count,
    b.break_ratio,
    b.amount_ratio,
    b.leader_code,
    b.leader_name,
    b.leader_board,
    b.sentiment_score,
    v.stage          AS stage,
    v.stage_reason   AS stage_reason,
    v.stage_days     AS stage_days,
    b.crowding_pct,
    b.risk_flags,
    b.data_quality,
    b.updated_at,
    b.breadth_up_ratio,
    b.breadth_ma20_ratio,
    b.breadth_coverage,
    b.turnover_pct,
    b.leader_amount_ratio,
    b.leader_changed,
    b.state_score,
    b.confidence,
    b.inputs
FROM trade_rotation_state_base b
JOIN trade_rotation_state_stage_v2 v
  ON v.trade_date = b.trade_date
 AND v.entity_type = b.entity_type
 AND v.entity_key = b.entity_key
 AND v.state_version = 'hmm11';
