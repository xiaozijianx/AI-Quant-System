-- member_set_v1: 全链路统一成员集合视图
-- v1: weight >= 0.25 的有效成员 (tau 冻结值)
-- raw: 原始标签, 仅用于回滚与对照, weight 固定 1.0
CREATE OR REPLACE VIEW concept_member_set_v1 AS
SELECT trade_date, concept_code, stock_code, weight
FROM concept_member_quality
WHERE version = 'm3_v1' AND weight >= 0.25;

CREATE OR REPLACE VIEW concept_member_set_raw AS
SELECT trade_date, concept_code, stock_code, 1.0::numeric AS weight
FROM concept_stock_tag;
