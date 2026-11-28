# -*- coding: utf-8 -*-
"""S10 信号注册表种子: 把现有矩阵实现写入 rotation_signal_registry (幂等).

用法:
    python scripts/seed_signal_registry.py

说明:
- 只登记已有实现的格子; 空格不写, 避免把"未实现"伪装成"有输出"。
- 重复执行只更新定义字段, 不覆盖人工维护的 status 与 evidence。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from psycopg2.extras import Json, execute_values  # noqa: E402

from services.rotation.rotation_core import get_connection  # noqa: E402
from services.rotation_hub.signal_registry import REGISTRY_TABLE, ensure_table  # noqa: E402
from services.rotation_state.versions import is_hmm  # noqa: E402

# signal_key, question, algorithm, target, horizon, scale, status, is_primary,
# source_table, source_field, source_filter, owner_stage, evidence
SIGNALS = [
    # Q0 市场级状态: 第一段的落点, 现有实现是 overview 的规则分档
    ("q0_rule_market_regime", "Q0", "rule", "market_regime", 0, "enum", "heuristic", False,
     "computed", "market_state", {"module": "rotation_hub.overview"}, "overview",
     {"note": "涨停家数/晋级率/断板/最高板规则分档; 对应第一段市场温度",
      "audit": "135 日: 强 11.1% / 回暖 16.3% / 分化 57.0% / 弱 15.6%; 内部一致单调, 收益参考倒挂符合强情绪后回落",
      "known_issue": "日频温度, 1.75 天一段, 短于 5-10 天主周期; 涨停明细仅覆盖 2026-04-22 起; 阈值需按季度复核; 已降为佐证"}),
    ("q0_xsec_market_regime", "Q0", "xsec", "market_regime", 0, "enum",
     "heuristic", True, "rotation_signal_daily", "value",
     {"signal_key": "q0_xsec_market_regime"}, "overview",
     {"note": "六维投票: 广度/涨停/跌停/成交额水平/量能趋势/涨停溢价, 各取 60 日分位; 8 日平滑 + 方向; 量能低于 40% 分位时封顶分化",
      "audit": "116 日: 强 6.9% / 偏强 6.9% / 分化 48.3% / 弱 37.9%; 平均 3.6 天一段; 7 月 18 弱、10 月 13 弱、9 月 8 弱 12 分化、8 月 18 分化",
      "known_issue": "涨停溢价有 1 日滞后; 覆盖从 2026-05-22 起; 量能封顶会让缩量反弹(8/11 月)判分化; 最新一天溢价缺失用平滑票; 2026-11-11 升为主口径, rule 降为佐证"}),

    ("q1_state_v2", "Q1", "rule", "current_stage", 0, "enum", "shadow", False,
     "trade_rotation_state_stage_v2", "stage", {"state_version": "state_v2"},
     "state_v2",
     {"note": "七类状态 + 未判断兜底; 速度/加速度/广度/换手多维证据, 2 日确认",
      "audit": "覆盖 100%, 7.2 日切换一次, 七类证据清晰, 预警事件覆盖 50.7%",
      "role": "佐证: B1 的结构轴来源, 2026-11-18 起主状态降为对照",
      "known_issue": "冰点与未判断边界抖动占全部切换 19.1%, 属低位无方向样本"}),
    # Q1 主口径(2026-11-18): 结构 x 趋势档 x 方向 的 12 类复合状态
    ("q1_state_b1", "Q1", "rule", "current_state", 0, "enum", "validated", True,
     "rotation_state_card_daily", "current_state_b1",
     {"state_version": "state_b1"}, "define_b1",
     {"note": "结构 = state_v2 确认阶段(含 2 日确认); 趋势档 = 统一分 3 日平滑后 70/40; 方向 = trend_state",
      "audit": "63,332 行/195 日: 结构一致率 100%, 待确认 38.2%, 12 类分布与 smooth3 完全一致",
      "role": "主口径: 把结构、趋势档与方向合成一个状态, 解决同一概念在不同页面状态不一致",
      "known_issue": "趋势档阈值 70/40 为固定口径, 需按季度复核; 待确认标签只作提示, 不覆盖当前状态"}),
    ("q1_rule_stage", "Q1", "rule", "current_stage", 0, "enum", "heuristic", False,
     "trade_rotation_state_base", "stage", None, "M2",
     {"m2": "有条件通过", "stage_separation": 0.4086,
      "note": "五维综合 66.77; 旧版状态, 保留对照"}),
    # Q1 11 档主口径(2026-11-26): HMM 直接解码的状态本身
    ("q1_state_hmm11", "Q1", "ml", "current_state", 0, "enum", "shadow", False,
     "rotation_state_card_daily", "current_state_hmm",
     {"state_version": "hmm11"}, "define_hmm",
     {"note": "GaussianHMM 16 档合并 11 档 + A-B-A 平滑; 因果前向滤波, 不用未来信息",
      "audit": "201 日 65,276 行 100% 非空; 新一轮 filter 重算与 viterbi 逐行一致率 95.8%; "
               "切换率 32.4%, 条件熵 1.70bit(6 档 0.70bit); 停留均值 1.9~4.2 天",
      "role": "主口径: 状态本身, 不再做结构×趋势的二次合成",
      "known_issue": "state_prob 后验饱和(中位 0.9999), 不可当置信度; "
                     "主升/高潮要求 20/60/250 日同时在高位, 深跌后可能数月不触发"}),
    ("q1_event_stage", "Q1", "event", "current_stage", 0, "enum", "shadow", False,
     "rotation_signal_daily", "value_text", {"signal_key": "q1_event_stage"}, "state_card",
     {"note": "E1/E4 -> 发酵, B3/B1a -> 退潮, 只作阶段佐证"}),
    # 11 档下的 Q1 佐证: 同一个 HMM 解码的"未平滑"结果(不做 A-B-A 合并)。
    # 同口径、同问题、不同机制 —— 平滑有没有把当日判断改掉, 一眼能看出来。
    ("q1_state_hmm11_raw", "Q1", "ml", "current_state", 0, "enum", "shadow", False,
     "trade_rotation_state_hmm", "state_name", {"state_version": "hmm11"}, "define_hmm",
     {"role": "佐证: 未平滑 Viterbi 档(与主口径同一次解码, 未做 A-B-A 合并)",
      "note": "与主口径(current_state_hmm, 平滑后)不一致时说明当日落在 A-B-A 短段上, "
              "按主口径取值; 两者都用 state_days 判断停留",
      "state_version": "hmm11"}),

    ("q2_ml_stage_n3", "Q2", "ml", "stage_distribution", 3, "probability", "shadow", False,
     "rotation_state_card_daily", "p_next3_*", {"model": "state_v2_20261117_pending_3d"}, "R5.4",
     {"role": "佐证: v2 六类分布, 2026-11-18 起主口径降为对照", "data_mode": "v2",
      "audit": "53,016 行: top1 0.719, log_loss 0.735, Brier 0.388; 各阶段 AUC 0.887-0.957; 控制当前阶段后 0.805-0.917",
      "plain": "报会变(当前阶段概率<50%) 10,652 条, 其中 67.3% 真变; 真变后去向 72.0% 对上; 概率<30% 时报变 77.8% 真变",
      "known_issue": "gate=False 因 top1 仅高于持续性 2.4pp(holdout 段), 未达 5pp 门槛; 全样本 +5.4pp; 分布预测应以 log_loss 为准"}),
    # Q2 主口径(2026-11-18): B1 复合状态 12 类头的结构折回 6 类分布
    ("q2_b1_structure_n3", "Q2", "ml", "stage_distribution", 3, "probability",
     "validated", True, "rotation_state_card_daily", "p_structure_b1",
     {"model": "state_b1_20261118_n3"}, "b1_shadow",
     {"role": "主口径", "data_mode": "b1",
      "audit": "2026-09-07~11-16 OOS: 结构 top1 70.19% 对 v2 69.97%, log_loss 0.8198 对 0.8644, ECE 0.0132 对 0.0732; top1 一致率 94.18%",
      "plain": "同样报未来 3 日六类结构, B1 的概率更校准, 且与当前状态使用同一套复合定义",
      "known_issue": "训练截止 2026-09-01, 需按月滚动重训复核; 模型覆盖从 2026-09-07 起, 更早日期不伪造概率"}),
    ("q2_ml_stage_n1", "Q2", "ml", "stage_distribution", 1, "probability", "validated", False,
     "rotation_state_card_daily", "p_next1_*", {"model": "state_v2_20261113_1d"}, "R5.4",
     {"role": "佐证", "data_mode": "v2",
      "audit": "53,668 行: top1 0.900, log_loss 0.282, Brier 0.151; 各阶段 AUC 0.980-0.996",
      "plain": "只报 2.5% 的样本; 报会变 1,301 条中 71.3% 真变, 真变后去向 96.7% 对上; 稀疏高精, 作短期确认",
      "note": "1 日视野独立定档, 不可与 3 日主口径直接比较"}),
    ("q2_prior_stage_3d", "Q2", "prior", "stage_distribution", 3, "probability", "validated", False,
     "trade_rotation_state_stage_v2", "h3", {"state_version": "state_v2"}, "R5.2",
     {"role": "佐证", "data_mode": "v2",
      "audit": "53,016 行: top1 0.648, log_loss 1.136, Brier 0.531; 各阶段 AUC 0.768-0.862",
      "plain": "报会变 7,908 条中 48.1% 真变, 真变后去向 44.4% 对上; 明显弱于主口径, 只作历史规律对照",
      "note": "阶段+天数桶扩张窗口先验, 与 ML 混合无增益(0.7 权重 log_loss 0.779)"}),
    ("q2_rule_mode_stage", "Q2", "rule", "stage_distribution", 3, "enum", "heuristic", False,
     "rotation_signal_daily", "value_text", {"signal_key": "q2_rule_mode_stage"}, "R5.2",
     {"role": "佐证", "audit": "top1 0.719 与 ML 持平, 但只给单阶段无概率分布, 只能作点预测对照",
      "note": "历史阶段转移众数"}),
    ("q2_event_path", "Q2", "event", "stage_distribution", 1, "probability", "heuristic", False,
     "rotation_signal_daily", "value", {"signal_key": "q2_event_path"}, "state_card",
     {"role": "佐证", "method": "11 档: 当日事件在 evt_v7 靶子表里指向的档位, "
                                "value = 模型次日分布落在这些档的合计概率; 6 档: 路径粗映射",
      "audit": "6 档 top1 0.381 低于持续性 0.665; 11 档改成'事件指向的档 vs 模型给的"
               "概率合计'的对照, 用来判断事件是否走在分布前面",
      "known_issue": "只在当日有事件时才有值; 它与主口径背离时以主口径为准"}),

    # Q2 HMM 11 档口径(2026-11-26): 模型预测下一档分布 + 转移概率先验, 两条互为对照
    ("q2_hmm_ml_n1", "Q2", "ml", "stage_distribution", 1, "probability", "validated", False,
     "rotation_state_card_daily", "p_next1_*", {"model": "hmm11_20261126b_1d"}, "state_model",
     {"role": "主口径(hmm)", "data_mode": "hmm11",
      "audit": "holdout 2026-11-24 前 27,583 行: log_loss 0.9716 对先验 1.1764(-17.4%), ECE 0.0083, flip AUC 0.7272; top1 0.6682 略低于猜不变 0.6758(11 档切换率 32.4%, 属结构特性)",
      "plain": "报下一交易日 11 档分布; 概率低档位差时确实更常换档",
      "note": "log-loss 与 flip AUC 均过门槛; top1 不作门槛, 因 11 档条件熵 1.70 bit 天然低于猜不变"}),
    ("q2_hmm_ml_n3", "Q2", "ml", "stage_distribution", 3, "probability", "validated", False,
     "rotation_state_card_daily", "p_next3_*", {"model": "hmm11_20261126b_3d"}, "state_model",
     {"role": "佐证(hmm 3 日视野)", "data_mode": "hmm11",
      "audit": "同段 27,256 行: log_loss 1.6245 对先验 1.8125(-10.4%), ECE 0.0239, flip AUC 0.7018; top1 0.3907 与猜不变 0.3940 持平",
      "note": "3 日视野条件熵更高, 只作趋势参考, 不作主口径"}),
    ("q2_hmm_prior_n1", "Q2", "prior", "stage_distribution", 1, "probability", "validated", False,
     "rotation_state_card_daily", "p_next1_hmm_prior", {"state_version": "hmm11"}, "state_card",
     {"role": "佐证(hmm 转移概率)", "data_mode": "hmm11",
      "audit": "同一 holdout: log_loss 1.1764, ECE 0.0056, flip AUC 0.6286",
      "plain": "HMM 自己的档位转移矩阵, 不含个股特征, 是模型的对照分母",
      "note": "按 档位×停留天数桶 条件化, 同桶同档的概念分布完全相同(每日仅 8~9 个不同值)"}),
    ("q2_hmm_prior_n3", "Q2", "prior", "stage_distribution", 3, "probability", "validated", False,
     "rotation_state_card_daily", "p_next3_hmm_prior", {"state_version": "hmm11"}, "state_card",
     {"role": "佐证(hmm 3 日转移)", "data_mode": "hmm11",
      "audit": "同段: log_loss 1.8125, ECE 0.0109, flip AUC 0.6582",
      "note": "由 1 日转移矩阵三步连乘得到, 误差随时长放大"}),

    ("q3a_rule_now", "Q3a", "rule", "start_now", 0, "probability", "experimental", False,
     "rotation_signal_daily", "value", {"signal_key": "q3a_rule_now"}, "R3.9",
     {"in_sample": True, "role": "佐证",
      "note": "点火档位映射 0.85/0.75/0.35, 非校准概率; 5 日内 62.6% 进入高潮, 语义是加速确认而非启动"}),
    ("q3a_event_now", "Q3a", "event", "start_now", 0, "probability", "shadow", True,
     "rotation_signal_daily", "value", {"signal_key": "q3a_event_now"}, "state_v2",
     {"event": "E1", "version": "evt_v6", "role": "主口径",
      "audit": "487 条/59 日; 90.1% 从未启动状态触发; 5 日内 43.1% 进入 ferment/advance; 与点火同日重合 0.94%",
      "known_issue": "跟随 Q6 evt_v6 为 shadow; 5 日收益 -0.63%(基准 -0.48%), 结构事件价值在标记迁移而非立即上涨"}),
    ("q3a_xsec_ignition", "Q3a", "xsec", "start_now", 0, "percentile", "experimental", False,
     "rotation_signal_daily", "value", {"signal_key": "q3a_xsec_ignition"}, "state_card",
     {"of": "q3a_rule_now",
      "note": "点火档位分的当日截面分位; 只对当日点火事件排名, 非事件无值"}),
    ("q3a_e1_grade", "Q3a", "event", "start_now_grade", 0, "enum", "shadow", False,
     "rotation_signal_daily", "value_text", {"signal_key": "q3a_e1_grade"}, "state_v2",
     {"event": "E1", "rule": "strong: ppos 0.30-0.40; deep: ppos <0.15; normal: 其余",
      "audit": "strong 170 行/44 日, 5 日启动率 53.5%(对照 33.2%), 增量 +20.4pp; deep 75 行, 10 日收益 +5.11%"}),
    ("q3a_event_e4", "Q3a", "event", "start_now", 0, "probability", "shadow", False,
     "rotation_signal_daily", "value", {"signal_key": "q3a_event_e4"}, "state_v2",
     {"event": "E4", "version": "evt_v6",
      "audit": "1,957 行/78 日; 5 日启动率 44.2%(对照 28.7%), 增量 +15.5pp; 10 日收益 -1.04%; 佐证不替代 E1"}),
    ("q3a_rule_start", "Q3a", "rule", "start_now", 0, "probability", "experimental", False,
     "rotation_signal_daily", "value", {"signal_key": "q3a_rule_start"}, "R3.9",
     {"rule": "点火且当日位置 <0.40",
      "audit": "68 行/16 日; 5 日启动率 39.7%(对照 19.8%), 增量 +19.9pp; 纯度 98.5%; 5 日收益 -0.64%"}),
    ("q3a_xsec_start", "Q3a", "xsec", "start_now", 0, "percentile", "experimental", False,
     "rotation_signal_daily", "value", {"signal_key": "q3a_xsec_start"}, "state_card",
     {"formula": "0.30*(1-位置分位)+0.25*平滑速度分位+0.20*加速度分位+0.25*广度分位",
      "audit": "Top10% 5 日启动率 40.5% vs Bottom10% 22.6%; E1 命中率 2.1% vs 0.05%"}),

    # Q3b 主口径(2026-11-18): B1 12 类折回结构的 P(发酵)+P(推进)
    ("q3b_b1_start", "Q3b", "ml", "start_probability", 3, "probability",
     "validated", True, "rotation_signal_daily", "value",
     {"signal_key": "q3b_b1_start"}, "b1_shadow",
     {"formula": "P(ferment)+P(advance) from B1 12 类结构折回",
      "role": "主口径", "direction": "同向",
      "audit": "2026-09-07~11-16 OOS: AUC 0.8278 对 v2 0.8308, Top10 39.92% 对 38.51%, lift 4.68 对 4.51",
      "plain": "挑出的最高 10% 里约 39.9% 在 3 日内启动, 全市场基线约 8.6%",
      "note": "已在发酵/推进/高潮的结构不计入新启动"}),
    # Q3b 11 档口径: 与 q3b_n3_start 同一个量(同一份 n3 分布求和), 目标集合随当前档变化。
    # 不再另开 signal_key——两个键装同一个数字，早晚会漂移。
    ("q3b_n3_start", "Q3b", "ml", "start_probability", 3, "probability", "shadow", False,
     "rotation_signal_daily", "value", {"signal_key": "q3b_n3_start"}, "state_model_n3",
     {"formula": "P(ferment)+P(advance) from state_model n3",
      "role": "佐证: v2 阶段模型导出, 2026-11-18 起主口径降为对照", "direction": "同向",
      "audit": "未启动子集 45,756 行: 均值 13.5% 对实际 13.4%; 五档 1.6%->2.7% 至 34.0%->27.4%; 最高 20% 27.4%(基线 13.4%); 前后段 25.3%/30.7%",
      "plain": "它挑出的最可能启动的 20% 里, 实际 27.4% 启动; 全市场平均只有 13.4%",
      "note": "不另训二分类: 实测最高 20% 仅 20.9%, 且前两档高估"}),
    ("q3b_ml_5d", "Q3b", "ml", "start_probability", 5, "probability", "stale", False,
     "rotation_signal_daily", "value", {"signal_key": "q3b_ml_5d"}, "M5",
     {"target": "start_return_5d", "role": "历史", "direction": "参考",
      "note": "收益口径启动模型已废弃(2026-11-13); 与阶段口径不同源, 历史只覆盖 7 日",
      "plain": "那 7 天里挑出的最高 20% 有 55.9% 启动, 但样本不足且语义不符, 不再使用"}),
    ("q3b_stage_model_3d", "Q3b", "ml", "start_probability", 3, "probability", "stale", False,
     "rotation_signal_daily", "value", {"signal_key": "q3b_stage_model_3d"}, "R5.4",
     {"stage": "ferment", "note": "旧阶段转移单阶段信号, 已被 n3 导出替代; 实测 31.4% vs 27.2% 无区分"}),
    ("q3b_prior_3d", "Q3b", "prior", "start_probability", 3, "probability", "heuristic", False,
     "rotation_signal_daily", "value", {"signal_key": "q3b_prior_3d"}, "S3",
     {"stage": "ferment+advance", "role": "佐证", "direction": "同向",
      "note": "纯历史先验, 覆盖全但弱",
      "plain": "挑出的最高 20% 有 27.4% 启动, 最低 20% 只有 2.7%, 能分冷热但强度只有 2 倍"}),
    ("q3b_event_launch", "Q3b", "event", "start_probability", 3, "probability", "heuristic", False,
     "rotation_signal_daily", "value", {"signal_key": "q3b_event_launch"}, "state_card",
     {"method": "事件窗口实测校准", "role": "佐证", "direction": "同向",
      "note": "E1 -> 0.26, E4 -> 0.35 (按实测启动率), 仅事件日有值",
      "plain": "E4 之后 34.5% 启动、E1 之后 25.7%, 都高于 13.4% 基线"}),
    ("q3b_rule_tier", "Q3b", "rule", "start_probability", 3, "probability", "heuristic", False,
     "rotation_signal_daily", "value", {"signal_key": "q3b_rule_tier"}, "state_card",
     {"method": "阶段基线+点火覆盖, 实测校准", "role": "佐证", "direction": "同向",
      "note": "点火 0.34 / 分歧 0.19 / 退潮 0.11 / 冰点 0.08 / 其他 0.13"}),

    # Q4a 旧五要素风险分: 2026-11-13 降为历史, 2026-11-15 三分表已切主口径
    ("q4a_rule_risk_pct", "Q4a", "rule", "risk_score", 0, "percentile", "stale", False,
     "rotation_score_daily", "risk_pct", {"axis": "risk"}, "three_axis",
     {"role": "历史", "direction": "参考",
      "note": "旧五要素风险分位, 回撤 AUC 0.560; 自 2026-11-15 起 score_daily.risk_pct 已与 q4a_risk_v2 同源, 该条不再提供独立口径",
      "flags_as_evidence": True}),
    ("q4a_rule_flags", "Q4a", "rule", "risk_flags", 0, "count", "validated", False,
     "trade_rotation_state_base", "risk_flags", None, "M8",
     {"role": "佐证", "direction": "同向(弱)",
      "audit": "控制主口径后: 高风险组有标记 -3.98% vs 无标记 -3.56%, 差 0.42pp; 退潮率无增量",
      "note": "高位板/拥挤/背离/断板标记, 只补回撤方向, 不作独立打分"}),
    ("q4a_event_b3", "Q4a", "event", "risk_flags", 10, "enum", "shadow", False,
     "rotation_signal_daily", "value", {"signal_key": "q4a_event_b3"}, "M5",
     {"role": "佐证", "direction": "反向", "event": "B3",
      "audit": "B3 事件后 5 日 +0.94%, 10 日 -2.31%(非事件 -1.01%); 高风险组 10 日 -5.24%",
      "note": "B3 涨停腰斩=退潮已启动, 10 日视野; B1a 未通过 Q6 验收, 不并入"}),
    # 影子口径: 换手+拥挤, 行体检(2026-11-12)显著优于旧五要素风险分
    ("q4a_risk_v2", "Q4a", "rule", "risk_score", 0, "percentile", "validated", True,
     "rotation_signal_daily", "value", {"signal_key": "q4a_risk_v2"},
     "q4a_scan_20261112",
     {"formula": "0.65*换手分位 + 0.35*拥挤分位", "role": "主口径",
      "audit": "未来 5 日最大回撤 AUC 0.610(后段 0.679), 十分位回撤 -2.24%->-3.85% 单调; 旧口径 AUC 0.579",
      "note": "位置/断板/热度无增量; 2026-11-13 升主口径, 旧五要素降 historical; 2026-11-15 起三分表 risk_pct 与 Q8 风险项均使用本信号"}),
    # 佐证: 位置分叉, 补主口径分不清的"高位过热"与"下跌放量"
    ("q4a_pos_branch", "Q4a", "xsec", "risk_score", 0, "enum", "validated", False,
     "rotation_signal_daily", "value_text", {"signal_key": "q4a_pos_branch"},
     "q4a_scan_20261113",
     {"role": "佐证", "direction": "分叉",
      "audit": "高风险x低位 回撤-4.97%/退潮5.6%; 高风险x高位 回撤-3.23%/退潮31.5%",
      "note": "仅风险>=0.80 时给出; 高位看退潮, 低位看杀跌"}),

    # Q4b 主口径(2026-11-18): B1 结构头的 3 日退潮概率
    ("q4b_b1_ebb", "Q4b", "ml", "stage_ebb", 3, "probability", "validated", True,
     "rotation_signal_daily", "value", {"signal_key": "q4b_b1_ebb"}, "b1_shadow",
     {"formula": "P(ebb) from B1 结构头",
      "role": "主口径", "direction": "同向",
      "audit": "2026-09-07~11-16 OOS: AUC 0.8072 对 v2 0.8052, Top10 17.77% 对 17.97%",
      "plain": "挑出的最高 10% 里约 17.8% 在 3 日内进入退潮, 全市场基线约 4.2%",
      "note": "已在退潮的结构不计入新退潮"}),
    # Q4b 11 档口径: 与 q4b_n3_ebb 同一个量(同一份 n3 分布求和), 目标集合随当前档变化。
    # 不另开 signal_key, 理由同 Q3b。
    ("q4b_n3_ebb", "Q4b", "ml", "stage_ebb", 3, "probability", "shadow", False,
     "rotation_signal_daily", "value", {"signal_key": "q4b_n3_ebb"}, "state_model_n3",
     {"formula": "P(ebb) from state_model n3",
      "role": "佐证: v2 阶段模型, 2026-11-18 起主口径降为对照", "direction": "同向",
      "audit": "未退潮子集 58,183 行: 3 日基线 4.8%; 最高 20% 实际退潮 13.0%, 最低 20% 0.8%, 差 12.2pp(2.7 倍)",
      "plain": "它挑出的最可能退潮的 20% 里, 实际 13% 退了; 全市场平均只有 4.8%",
      "note": "视野 3 日; 5 日视野下区分 17.4pp 更强, 但版面按短周期取 3 日"}),
    ("q4b_prior_ebb_3d", "Q4b", "prior", "stage_ebb", 3, "probability", "heuristic", False,
     "rotation_signal_daily", "value", {"signal_key": "q4b_prior_ebb_3d"}, "state_card",
     {"method": "阶段+天数桶历史频率", "role": "佐证", "direction": "同向",
      "audit": "最高 20% 10.3% / 最低 20% 1.2%, 差 9.1pp",
      "plain": "纯历史基率: 挑出的最高 20% 有 10.3% 退潮, 最低 20% 只有 1.2%"}),
    ("q4b_pos_ebb", "Q4b", "xsec", "stage_ebb", 3, "percentile", "validated", False,
     "rotation_signal_daily", "value", {"signal_key": "q4b_pos_ebb"}, "state_card",
     {"field": "ppos20", "role": "佐证", "direction": "同向",
      "audit": "位置单独最高20% 9.5% / 最低20% 1.9%, 差 7.6pp; 主口径 n3 高档内 低0.5%/中8.5%/高16.6%",
      "plain": "位置越高越危险: 已经涨到高位的概念, 未来 3 日更容易退潮",
      "note": "与 n3 相关 0.666, 但在 n3 分档内仍有增量, 作为方向性佐证"}),
    ("q4b_ebb_10d", "Q4b", "ml", "stage_ebb", 10, "probability", "stale", False,
     "rotation_signal_daily", "value", {"signal_key": "q4b_ebb_10d"}, "P5",
     {"model": "ebb_v20261105_v3_10",
      "note": "P5 标签是 20 日回撤, 在阶段退潮上几乎无效(差 3.4pp); 已移出 Q4b"}),
    ("q4b_prior_ebb_10d", "Q4b", "prior", "stage_ebb", 10, "probability", "heuristic", False,
     "rotation_signal_daily", "value", {"signal_key": "q4b_prior_ebb_10d"}, "R5.2",
     {"method": "阶段+天数桶历史进入退潮频率", "role": "历史", "direction": "参考",
      "note": "10 日视野, advance 阶段高先验组退潮率反而低 11.7pp; 降为对照"}),
    ("q4b_rule_ebb", "Q4b", "rule", "stage_ebb", 3, "probability", "heuristic", False,
     "rotation_signal_daily", "value", {"signal_key": "q4b_rule_ebb"}, "state_card",
     {"method": "阶段 x 停留天数 实测基线", "role": "佐证", "direction": "同向",
      "note": "advance 0.07/0.13/0.21; climax 0.11/0.25/0.27; diverge 0.05/0.03; ferment 0.005; ice 0.003",
      "plain": "推进阶段停 1-3 天 6.6%, 4-7 天 13.2%, 8 天以上 21%; 高潮阶段最危险"}),
    ("q4b_event_ebb", "Q4b", "event", "stage_ebb", 3, "probability", "heuristic", False,
     "rotation_signal_daily", "value", {"signal_key": "q4b_event_ebb"}, "state_card",
     {"method": "事件窗口实测校准", "role": "佐证", "direction": "同向",
      "note": "B1a 0.26 / B3 0.05 (按实测); B3 属确认类, 不作预警",
      "plain": "B1a 之后 3 日 25.7% 退潮; B3 之后只有 5.0%, 因为它触发时多已退潮"}),

    # Q4c 主口径(2026-11-13): 未来 5 日 -8% 回撤, Q4a 风险分箱校准
    # 2026-11-14 尾箱细化: 0.9-1.0 拆成 0.9-0.93 / 0.93-1.0
    ("q4c_risk_cal_5d", "Q4c", "prior", "drawdown_5d", 5, "probability", "experimental", False,
     "rotation_signal_daily", "value", {"signal_key": "q4c_risk_cal_5d"}, "state_card",
     {"method": "Q4a 风险分箱 + 到期样本扩张窗口校准",
      "role": "V1 证据", "direction": "同向",
      "audit": "前 40 个交易日为校准成熟期; 之后覆盖 100%; 五档 0.7/4.3/6.5/11.0/14.1; Brier 0.0667 对基线 0.0675; 尾箱 0.9-0.93 实测 19.4%, 0.93-1.0 实测 21.5%; 2026-11-17 P2.5 起降为 V1 证据",
      "plain": "风险最高的 20% 里, 5 日内有 14.1% 出现 8% 以上回撤; 最低 20% 只有 0.7%",
      "note": "概率按 5 日 -8%; 早期样本不足时不出值; 累计校准会把 1-4 月低命中段带入, 尾部概率水平偏低",
      "known_issue": "2026-11-15 分段复核: 4-5 月 AUC 0.241, 平静段风险排序反向; 换佐证口径不能解决, 需行情条件化"}),
    ("q4c_stage_5d", "Q4c", "rule", "drawdown_5d", 5, "probability", "heuristic", False,
     "rotation_signal_daily", "value", {"signal_key": "q4c_stage_5d"}, "state_card",
     {"method": "阶段 x 停留天数实测基线", "role": "佐证", "direction": "同向",
      "audit": "climax 1-3/4-7/8+ 天 7.8/11.5/15.5%; advance 6.5/5.4/3.6%; 分歧 8.5%; 冰点 5.2%; 高风险段内 1-3/4-6/7-11 天 16.5/23.1/31.8%",
      "plain": "高潮阶段停得越久越危险, 推进阶段相反; 作为阶段方向佐证"}),
    # Q4c V2 主口径(2026-11-17 P2.5): vol_crowd + 1e-6 raw tie-breaker
    ("q4c_vol_crowd_5d", "Q4c", "prior", "drawdown_5d", 5, "probability", "experimental", True,
     "rotation_signal_daily", "value", {"signal_key": "q4c_vol_crowd_5d"}, "state_card",
     {"method": "0.65*20日波动率分位 + 0.35*拥挤分位, 20 桶累计到期命中率 + 1e-6 raw tie-breaker",
      "role": "主口径 V2", "direction": "同向",
      "audit": ("2026-11-17 P2.5: 全历史 149 日 AUC 0.6868 对 V1 0.6181; "
                "strict 70 日 AUC 0.7592 对 0.6801; strict 五档 0.6/2.8/3.4/8.4/15.4 单调; "
                "8-11 月顶部 10% 命中 4.8/20.4/34.8/5.2%, 均高于当月基准; "
                "raw tie-breaker 解决 20 桶 Top20 并列"),
      "plain": "波动越大、越拥挤的概念, 5 日内出现 8% 回撤的概率越高; 高波动段排序有效, 平静段会反向",
      "known_issue": ("4-5 月 AUC 0.341 反向; 尾部概率低估"
                      "(最高桶预测 12.3% vs 实际 21.6%); "
                      "1e-6 tie-breaker 不改变显示精度, 只用于同概率排序; V1 保留回滚")}),
    ("q4c_ml_5d", "Q4c", "ml", "drawdown_5d", 5, "probability", "stale", False,
     "rotation_signal_daily", "value", {"signal_key": "q4c_ml_5d"}, "challenger",
     {"model": "q4c_hgb_20261113", "role": "历史",
      "audit": "2026-11-14 归因: 特征稀释(单特征 vol20 日 AUC 0.826, 加到 8 个特征降到 0.707), 波动率与回撤关系 1-4 月反向, 等渗在训练集内部校准导致尾部外推到 99.9%",
      "plain": "专用二分类不如直接校准 Q4a 风险分, 已停用"}),
    ("q4c_ebb_20d", "Q4c", "ml", "ebb_drawdown", 20, "probability", "stale", False,
     "rotation_signal_daily", "value", {"signal_key": "q4c_ebb_20d"}, "P5",
     {"model": "ebb_v20261105_v3_20",
      "role": "历史", "note": "只有 14 天预测, 0 条到期标签, 无法验收; 已停用"}),
    ("q4c_prior_drawdown_20d", "Q4c", "prior", "ebb_drawdown", 20, "probability", "stale", False,
     "", "", {"threshold": -0.10}, "S3",
     {"samples": 54000, "role": "历史", "note": "20 日先验排序反向(-5.7pp), 且未落长表; 已停用"}),
    ("q4c_event_drawdown", "Q4c", "event", "ebb_drawdown", 20, "probability", "stale", False,
     "rotation_signal_daily", "value", {"signal_key": "q4c_event_drawdown"}, "state_card",
     {"method": "B3/B1a 事件条件概率", "role": "历史",
      "note": "5 日口径下 B1a 3.4% / B3 6.8%, 低于基线 7.5%; 事件是确认不是预警, 已停写"}),

    ("q5a_xsec_unified", "Q5a", "xsec", "unified_score", 0, "score", "validated", True,
     "trade_concept_rotation_daily_v3", "unified_score", {"snapshot_version": "m2_civ1"}, "M8",
     {"note": "0.55 趋势 + 0.45 情绪 - 拥挤; 分位字段为 strength_pct"}),

    ("q5b_rule_day_strength", "Q5b", "rule", "day_strength", 0, "score", "validated", True,
     "computed", "day_strength", {"module": "rotation_hub.day_strength"}, "S4",
     {"note": "绝对阈值 + 断板/休眠 + 点火强化; 涨停结构按 E(t) 重建, 覆盖 2026-01-26 起全部 194 个交易日; 未样本外"}),
    ("q5b_event_ignition", "Q5b", "event", "day_burst", 0, "probability", "shadow", False,
     "rotation_signal_daily", "value", {"signal_key": "q5b_event_ignition"}, "R3.9",
     {"role": "佐证: 点火强化档位", "note": "点火命中, 强化 burst/rising"}),
    ("q5b_xsec_day", "Q5b", "xsec", "day_strength", 0, "percentile", "experimental", False,
     "rotation_signal_daily", "value", {"signal_key": "q5b_xsec_day"}, "state_card",
     {"of": "day_strength", "note": "当日强势分的截面分位"}),
    ("q5b_event_burst", "Q5b", "event", "day_strength", 0, "score", "shadow", False,
     "rotation_signal_daily", "value", {"signal_key": "q5b_event_burst"}, "state_card",
     {"note": "E1/E4 -> 1.0, E2/E3 -> 0.5, 其余 0"}),

    # Q5c 未来爆发(2026-11-14): 未来 3 个交易日内任一日达到 burst 档
    ("q5c_burst_3d", "Q5c", "prior", "future_burst", 3, "probability", "validated", False,
     "rotation_state_card_daily", "p_burst_3d", {"signal_key": "q5c_burst_3d"},
     "state_card",
     {"method": "当日档位 x 阶段桶 16 格, 扩张窗口只用到期标签",
      "role": "V1 证据", "direction": "同向",
      "audit": "2026-01-26~11-16 可评估 63,008 行/194 日, 覆盖 95.8%; Brier 0.1055 对基线 0.1330, 日截面 AUC 0.778; 前 10% 命中 54.1%(基线 15.8%); 未爆发池前 10% 26.0%(基线 11.3%)",
      "plain": "把当日档位和所处阶段合起来, 挑出的最可能爆发的 10% 里 54.1% 在 3 日内爆发, 全市场平均只有 15.8%",
      "known_issue": "涨停结构按 E(t) 重建, 覆盖 194 个交易日; 每格至少 100 个成熟样本, 早期不足直接不出值; 16 格仍偏粗, 加涨停家数与 Q2 高潮概率无增量(同覆盖 Brier 0.0622->0.0621)",
      "corroborate": "q2_ml_stage_n3.p_next3_climax (方向佐证)"}),
    # Q5c V2(2026-11-17 P2.5): advance/diverge 结构五档校准, 其他阶段沿用 V1
    ("q5c_burst_3d_v2", "Q5c", "prior", "future_burst", 3, "probability", "experimental", False,
     "rotation_state_card_daily", "p_burst_3d", {"signal_key": "q5c_burst_3d_v2"},
     "state_card",
     {"method": "advance/diverge: q5c_struct_3d 五档 -> 历史爆发率 4.2/9.5/13.4/19.3/36.8%; 其他阶段沿用 V1",
      "role": "V2 回滚/证据", "direction": "同向",
      "audit": "2026-08-03~11-16 结构 evidence 10,174 行: AUC 0.7285, 顶 10% 45.1% vs 16.6%, lift 2.71, 月度全正; 固定校准为 in-sample, 状态 experimental",
      "plain": "推进/分歧阶段, 当天封板结构越强, 未来 3 日爆发概率越高; 其他阶段仍用原档位x阶段概率",
      "note": "V1 保留为证据和回滚; M3 会按时间切分重估五档概率",
      "known_issue": "五档概率来自 70 日 in-sample, 需 M3 或滚动校准复核; Top20 仍可能有同档并列, 页面用原始结构分 tie-breaker"}),
    # Q5c 主口径(2026-11-18): B1 结构 + 当日档位 + 微结构模型
    ("q5c_b1_burst_3d", "Q5c", "ml", "future_burst", 3, "probability",
     "experimental", True, "rotation_signal_daily", "value",
     {"signal_key": "q5c_b1_burst_3d"}, "b1_shadow",
     {"model_version": "q5c_b1_20261118",
      "role": "主口径", "direction": "同向",
      "audit": "2026-09-07~11-16 OOS: AUC 0.7812 对 v3 0.7854, Top10 36.73% 对 35.77%, Top10 重合 69.76%, rank IC 0.8875",
      "plain": "按 B1 复合状态、Q5b 档位和封板/龙虎结构学习未来 3 日爆发概率, 与页面状态同源",
      "known_issue": "依赖 B1 状态与 Q5b 档位, 缺失日不可用; 训练截止 2026-09-01, 需按月滚动重训"}),
    # Q5c 11 档口径(2026-11-26): 同样的标签(Q5b 档位未来 3 日爆发), 但特征是 11 档阶段
    # + 位置类特征。与 6 档版是两个不同模型, 值不可互换, 所以单独占一个 key。
    ("q5c_hmm_ml_burst_3d", "Q5c", "ml", "future_burst", 3, "probability",
     "validated", False, "rotation_signal_daily", "value",
     {"signal_key": "q5c_hmm_ml_burst_3d"}, "q5c_model",
     {"model_version": "q5c_hmm11_20261126",
      "role": "主口径(11 档)", "direction": "同向",
      "audit": ("2026-09-07~11-24 OOS 15,386 行: AUC 0.8849(基线 0.1072), "
                "顶部 10% 命中 51.2%, lift 4.77; 分层单调 0.1%/0.7%/3.9%/11.0%/37.9%; "
                "月度最低 46.2%(顶 10% 口径)"),
      "plain": "11 档状态 + 位置(20/60/250 日相对位置、拥挤度、偏离度)+ Q5b 档位 + 封板结构, "
               "挑出的最高 10% 里 51% 在 3 日内爆发, 全市场平均 10.7%",
      "note": ("标签没变, 仍是 Q5b 档位未来 3 日爆发, 不引用状态名; 变的是状态特征和位置特征。"
               "同窗口不加位置特征只有 AUC 0.7607, 位置是主要增量")}),
    # Q5c V3(2026-11-17 P3 M3): 保留为对照与回滚
    ("q5c_ml_burst_3d", "Q5c", "ml", "future_burst", 3, "probability", "shadow", False,
     "rotation_signal_daily", "value", {"signal_key": "q5c_ml_burst_3d"}, "q5c_model",
     {"model_version": "q5c_v3_20261117_lag1",
      "role": "佐证: v3 模型, 2026-11-18 起主口径降为对照", "direction": "同向",
      "audit": "2026-09-07~11-16 OOS 12,657 行: AUC 0.7781, 顶部 10% 34.99%, lift 3.24, Brier 0.0853, ECE 0.0024",
      "plain": "按阶段、Q5b 档位和封板/龙虎结构学习未来 3 日爆发概率",
      "known_issue": "依赖 Q5b 档位, 档位缺失日不可用; 历史 2026-09-07 之前保留 V2 历史值, 不重写"}),
    ("q5c_ignite_3d", "Q5c", "prior", "future_burst", 3, "probability", "heuristic", False,
     "rotation_signal_daily", "value", {"signal_key": "q5c_ignite_3d"}, "state_card",
     {"method": "阶段天数桶(1-3/4-7/8+) x Q2 高潮概率三分位的 9 格历史频率",
      "role": "佐证", "direction": "同向",
      "audit": "仅非爆发档: 1-3 天高热档实际 10.9%, 8 天以上冷档 0.5%; Brier 0.0441 对基线 0.0457",
      "plain": "只对还没爆发、也没走强的概念给偏热提示: 停留时间短且 Q2 高潮概率高的更容易点火",
      "note": "只给 fading/steady/dormant; 与主口径同 target 同视野, 不改概率"}),

    ("q6_event_evt_v6", "Q6", "event", "event_label", 0, "enum", "shadow", True,
     "rotation_event_label", "event_type", {"event_version": "evt_v6"}, "state_v2",
     {"note": "state_v2 对齐事件: 预警 E1/E2/E4/B0/B1a/B1b + 确认 B3, 观察 E3/B2",
      "audit": "192 日 27425 条; 相对基线增量: B1a +40.3pp, B0 +25.5pp, E2 +22.8pp, E4 +18.9pp, E1 +14.8pp, B1b +12.2pp, B3 +8.3pp",
      "verdict": "分事件定档: validated E2/E4/B0/B1a/B3; shadow E1(月度依赖); experimental B1b; observe E3/B2",
      "known_issue": "E1 月度依赖: 7/8/11 月 +30.9/+46.6/+27.6pp, 2/5/6/9/10 月为 -3.7/-5.7/-2.0/-18.9/-4.3pp; 切分点 06-24 前 +0.1pp、08-31 后 -0.4pp, 结论随切点反转; Q0 过滤已验证否决(弱市组 104/121 条集中在 7 月, Q0 平滑滞后), 条件化须用同步指标且放第 5 层; B2/E3 频率 11.6%/12.3% 仅观察"}),
    ("q6_event_evt_v5", "Q6", "event", "event_label", 0, "enum", "shadow", False,
     "rotation_event_label", "event_type", {"event_version": "evt_v5"}, "M5",
     {"note": "旧版事件, 保留对照"}),
    ("q6_event_evt_v7", "Q6", "event", "event_label", 0, "enum", "shadow", False,
     "rotation_event_label", "event_type", {"event_version": "evt_v7"}, "hmm11",
     {"note": "11 档事件契约: 触发条件与 evt_v6 完全相同(9 个 mask 不引用状态名), "
              "只有「事件承诺指向哪个档」变了",
      "contract": {"warn": ["E2", "E4", "B1a"], "confirm": ["B3"],
                   "observe": ["E1", "B0", "B1b", "E3", "B2"],
                   "targets": {"mid_diverge": ["E4", "B3"], "mid_limit": ["B1a", "B3"],
                               "high_stall": ["E2"], "high_flat": ["E2"],
                               "high_spike": ["E2"]}},
      "audit": "样本外两切分(IS→OOS)增量: E4 +12.1/+14.2pp, B1a +11.7/+11.1pp, "
               "B3 +17.4/+18.6pp(须成对), E2 +11.8/+14.1pp(唯一用高块); "
               "B1b +5.3/+9.3pp 未达预警线降观察; E1 r=0.01、B0 方向反转, 不定靶",
      "verdict": "warn E2/E4/B1a; confirm B3; observe E1/B0/B1b/E3/B2",
      "known_issue": "靶子集合是从样本外挑出来的, 存在选择性偏差; 上线后需按季度重跑 "
                     "eval 复核, 不允许再回全窗口重新挑靶"}
     ),

    # Q7/Q8 判断层: 由事实层与预测层派生, 可信度取依赖项最差档。
    # Q7 主口径 2026-11-15 改为事件门控(E1/T1T2): 机会稀疏输出, 无事件日无机会;
    # 事件内 AUC 0.670、头部超额 +2.28pp、胜率 69%, 覆盖约 3.9%;
    # 2026-11-17 M5b 复核: 全市场收益型机会不可由现有输入预测(AUC 0.49-0.54),
    # 规则合成保留为"关注度列表", 全市场状态候选, 不预测收益; E4/B2 记观察证据。
    ("q7_event_opportunity", "Q7", "event", "opportunity_score", 0, "percentile",
     "shadow", True, "rotation_state_card_daily", "p_opportunity_5d",
     {"axis": "opportunity", "sources": ["E1", "T1T2"]}, "state_card",
     {"gate": ["E1", "T1T2"],
      "note": "事件门控机会分位, 只由 E1/T1T2 触发; 页面主口径为状态卡字段, 三分表 opportunity_pct 保留全事件源供 Q7 观察证据",
      "audit": "事件内 AUC 0.670, 头部超额 +2.28pp, 胜率 69%, 覆盖 3.9%",
      "excluded": "E4(0.416) 与 B2(0.515) 无增量, 只作观察证据",
      "depends_on": ["Q3a", "Q3b", "Q5a", "Q4a"],
      "status_rule": "Q3a 为 shadow, 本行不得高于 shadow"}),
    ("q7_event_watch", "Q7", "event", "opportunity_watch", 0, "percentile",
     "experimental", False, "rotation_signal_daily", "value",
     {"signal_key": "q7_event_watch"}, "state_card",
     {"note": "观察类事件(E4/B2)机会分位, 不计入机会主口径",
      "role": "佐证: 只做观察, 不参与机会"}),
    ("q7_rule_opportunity", "Q7", "rule", "opportunity_score", 0, "percentile",
     "experimental", False, "rotation_signal_daily", "value",
     {"signal_key": "q7_rule_opportunity"}, "state_card",
     {"formula": "0.50*强度 + 0.30*未来3日爆发 + 0.20*(1-风险), 缺失项按剩余权重归一",
      "role": "关注度: 全市场状态候选, 不预测收益",
      "display": "第三段 Q7 关注度列表",
      "note": "M5b 证明全市场收益型机会不可由现有输入预测; 本信号只做状态关注排序, 不冒充收益机会",
      "audit": "覆盖 100%, 截面 AUC 0.574, 顶底20%日价差 +0.43pp; 相对单用强度无增量",
      "depends_on": ["Q5a", "Q5c", "Q4a"]}),
    ("q7_rule_composite", "Q7", "rule", "opportunity_score", 0, "percentile", "experimental", False,
     "rotation_signal_daily", "value", {"signal_key": "q7_rule_composite"}, "state_card",
     {"formula": "0.35*start_now + 0.30*start_next3 + 0.20*strength + 0.15*(1-risk)",
      "note": "旧权重规则合成(含启动项), 启动项实测无区分力, 保留历史对照"}),
    ("q7_xsec_composite", "Q7", "xsec", "opportunity_score", 0, "percentile", "experimental", False,
     "rotation_signal_daily", "value", {"signal_key": "q7_xsec_composite"}, "state_card",
     {"of": "q7_rule_composite", "note": "旧规则合成分的当日截面分位"}),
    ("q8_rule_decision", "Q8", "rule", "decision_tag", 0, "enum", "shadow", False,
     "rotation_score_daily", "decision_tag", {"axis": "decision"}, "three_axis",
     {"note": "V1 组合行动标签, 保留对照; 页面已切 v2",
      "gate": ["E1", "T1T2"],
      "audit": ("193 日 62,749 行覆盖 100%; 重点观察 168 行 +3.28%/胜率 75.6%, "
                "风险优先 156 行 +2.09%/67.9%, 待确认 250 行 +2.34%/72.4%, "
                "事件观察 757 行 +1.09%/61.0%, 强度观察 +0.33%/53.0%, "
                "无事件 -0.02%, 忽略 -0.18%/44.8%"),
      "known_issue": ("2026-11-15 风险分改用 Q4a 主口径 q4a_risk_v2 后重算; "
                      "M8 旧口径下重点观察 116 行 +2.89%、风险优先 208 行 +2.60%, "
                      "两组合计表现基本持平; 重点观察 8 月 -3.02%、10 月 -1.70%, "
                      "事件样本集中在 5-10 月"),
      "depends_on": ["Q7", "Q5a", "Q4a"],
      "status_rule": "取依赖项最差档, Q7 为 shadow 故本行 shadow"}),
    ("q8_rule_decision_v2", "Q8", "rule", "decision_tag", 0, "enum", "shadow", True,
     "rotation_score_daily", "decision_tag_v2", {"axis": "decision"}, "three_axis",
     {"note": "Q8 v2: 结构确认 + 机会 + 强度 + 风险; 无事件只给强度观察/弱势/无事件",
      "gate": ["E1", "T1T2"],
      "audit": ("194 日 63,008 行: 风险优先 163 行 burst3 76.5%/+1.55%, "
                "重点观察 108 行 28.7%/+1.96%, 待确认 168 行 38.6%/+1.42%, "
                "事件观察 1,200 行 28.3%/-0.33%, 事件观察(待结构确认) 1,690 行 21.2%/0%, "
                "强度观察 13.2%/+0.08%, 弱势 8.7%/-0.09%; 忽略 0%; "
                "结构确认组 burst3 31.4% vs 21.2% (+10.2pp)"),
      "depends_on": ["Q7", "Q5a", "Q4a"],
      "status_rule": "取依赖项最差档, Q7 为 shadow 故本行 shadow"}),

    # 变化语义并入 Q1: 阶段迁移的跳级/反复作为 Q1 派生视图, 不再单独立问题域。
]


# 单一口径: 六档/B1 时代的问题域已下线, 这些键不再入库(数据库里也已清掉)。
# 保留定义只为让 diff 显示"删了什么", 插入时统一跳过。
LEGACY_KEYS = {
    "q1_state_v2", "q1_state_b1", "q2_b1_structure_n3", "q3b_b1_start",
    "q4b_b1_ebb", "q5c_b1_burst_3d",
}


def main() -> None:
    ensure_table()
    rows = []
    for (key, q, algo, target, horizon, scale, status, primary,
         table, field, filt, stage, evidence) in SIGNALS:
        if status == "stale" or key in LEGACY_KEYS:
            # 单一口径: 旧口径遗留信号不再入库(历史行由下方 DELETE 清掉)
            continue
        rows.append((key, q, algo, target, horizon, scale, status, primary,
                     table or None, field or None,
                     Json(filt) if filt else None, stage, Json(evidence)))
    # 主口径由种子统一管理: 先清空本次涉及问题域的主口径标记, 再按种子重设,
    # 避免切换主口径时触发 uq_signal_primary 冲突或旧主口径残留。
    primary_qs = sorted({s[1] for s in SIGNALS if s[7]})
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            # 单一口径: 清掉旧口径留下的 stale 行, 避免页面/体检读到
            cur.execute(f"DELETE FROM {REGISTRY_TABLE} WHERE status = 'stale'")
            cur.execute(
                f"UPDATE {REGISTRY_TABLE} SET is_primary = FALSE "
                "WHERE question = ANY(%s) AND is_primary", (primary_qs,))
            execute_values(cur, f"""
                INSERT INTO {REGISTRY_TABLE}
                    (signal_key, question, algorithm, target, horizon, scale,
                     status, is_primary, source_table, source_field,
                     source_filter, owner_stage, evidence)
                VALUES %s
                ON CONFLICT (signal_key) DO UPDATE SET
                    question = EXCLUDED.question,
                    algorithm = EXCLUDED.algorithm,
                    target = EXCLUDED.target,
                    horizon = EXCLUDED.horizon,
                    scale = EXCLUDED.scale,
                    is_primary = EXCLUDED.is_primary,
                    source_table = EXCLUDED.source_table,
                    source_field = EXCLUDED.source_field,
                    source_filter = EXCLUDED.source_filter,
                    owner_stage = EXCLUDED.owner_stage,
                    evidence = EXCLUDED.evidence,
                    updated_at = NOW()
            """, rows, page_size=100,
                template="(" + ", ".join(["%s"] * 13) + ")")
            # 主口径切换时同步 role/version/status, 避免详情与体检继续读 V1
            for key, role, version, status in (
                    ("q7_event_opportunity", "primary", "v1", None),
                    ("q7_rule_opportunity", "corroborate", "v1", None),
                    # 2026-11-18 B1 全切: 新口径升主, v2/v3 保留为对照与回滚
                    ("q1_state_b1", "primary", "v1", None),
                    ("q1_state_v2", "corroborate", "v1", "shadow"),
                    ("q2_b1_structure_n3", "primary", "v1", None),
                    ("q2_ml_stage_n3", "corroborate", "v3", "shadow"),
                    ("q3b_b1_start", "primary", "v1", None),
                    ("q3b_n3_start", "corroborate", "v1", "shadow"),
                    ("q4b_b1_ebb", "primary", "v1", None),
                    ("q4b_n3_ebb", "corroborate", "v1", "shadow"),
                    ("q5c_b1_burst_3d", "primary", "v1", "experimental"),
                    ("q5c_ml_burst_3d", "corroborate", "v3", "shadow"),
                    ("q5c_hmm_ml_burst_3d", "corroborate", "v1", "shadow"),
                    ("q5c_burst_3d", "corroborate", "v1", None),
                    ("q5c_burst_3d_v2", "corroborate", "v2", None),
                    ("q4c_risk_cal_5d", "corroborate", "v1", None),
                    ("q4c_vol_crowd_5d", "primary", "v2", "experimental"),
                    ("q8_rule_decision", "corroborate", "v1", None),
                    ("q8_rule_decision_v2", "primary", "v2", None)):
                if status is None:
                    cur.execute(
                        f"UPDATE {REGISTRY_TABLE} SET role = %s, version = %s "
                        "WHERE signal_key = %s", (role, version, key))
                else:
                    cur.execute(
                        f"UPDATE {REGISTRY_TABLE} SET role = %s, version = %s, "
                        "status = %s WHERE signal_key = %s",
                        (role, version, status, key))
            # Q2 主口径: 默认 B1 结构分布; ROTATION_STATE=hmm11 时切到 11 档次日分布。
            # 必须在 INSERT 之后执行——INSERT 会把 is_primary 写回定义值(B1=True)。
            # 顺序是先降后升: uq_signal_primary 是 (question) WHERE is_primary 的
            # 部分唯一索引, 同一时刻只允许一个主口径。
            q2_main_key = "q2_hmm_ml_n1" if is_hmm() else "q2_b1_structure_n3"
            for key in ("q2_b1_structure_n3", "q2_hmm_ml_n1"):
                if key == q2_main_key:
                    continue
                cur.execute(
                    f"UPDATE {REGISTRY_TABLE} SET is_primary = FALSE, "
                    "role = 'corroborate', status = 'shadow' "
                    "WHERE signal_key = %s", (key,))
            cur.execute(
                f"UPDATE {REGISTRY_TABLE} SET is_primary = TRUE, role = 'primary', "
                "version = 'v1', status = 'validated' WHERE signal_key = %s",
                (q2_main_key,))
            # hmm 的 3 日视野与两条转移先验恒为佐证; 六阶段旧口径在 hmm 下退为对照
            for key, status in (("q2_hmm_ml_n3", "validated"),
                                ("q2_hmm_prior_n1", "validated"),
                                ("q2_hmm_prior_n3", "validated"),
                                ("q2_ml_stage_n3", "shadow"),
                                ("q2_ml_stage_n1", "shadow"),
                                ("q2_prior_stage_3d", "shadow")):
                cur.execute(
                    f"UPDATE {REGISTRY_TABLE} SET role = 'corroborate', "
                    "status = %s WHERE signal_key = %s", (status, key))
            # Q1 主口径: 默认 B1 复合状态; ROTATION_STATE=hmm11 时切到 11 档状态本身。
            q1_main_key = "q1_state_hmm11" if is_hmm() else "q1_state_b1"
            for key in ("q1_state_b1", "q1_state_hmm11"):
                if key == q1_main_key:
                    continue
                cur.execute(
                    f"UPDATE {REGISTRY_TABLE} SET is_primary = FALSE, "
                    "role = 'corroborate', status = 'shadow' "
                    "WHERE signal_key = %s", (key,))
            cur.execute(
                f"UPDATE {REGISTRY_TABLE} SET is_primary = TRUE, role = 'primary', "
                "version = 'v1', status = 'validated' WHERE signal_key = %s",
                (q1_main_key,))
            # Q3b/Q4b 主口径: 默认 B1 结构头(6 档语义); ROTATION_STATE=hmm11 时切到
            # n3 模型分布上的"走高/走低"条件概率(随当前档变化, 不是固定集合)。
            # 11 档不新增 signal_key——与 q3b_n3_start/q4b_n3_ebb 是同一个数字,
            # 只是目标集合换了定义; 判定口径写在 evidence 的 target/from/to 里。
            for q, b1_key, hmm_key in (
                    ("Q3b", "q3b_b1_start", "q3b_n3_start"),
                    ("Q4b", "q4b_b1_ebb", "q4b_n3_ebb")):
                main_key = hmm_key if is_hmm() else b1_key
                for key in (b1_key, hmm_key):
                    if key == main_key:
                        continue
                    cur.execute(
                        f"UPDATE {REGISTRY_TABLE} SET is_primary = FALSE, "
                        "role = 'corroborate', status = 'shadow' "
                        "WHERE signal_key = %s", (key,))
                cur.execute(
                    f"UPDATE {REGISTRY_TABLE} SET is_primary = TRUE, role = 'primary', "
                    "version = 'v1', status = 'validated' WHERE signal_key = %s",
                    (main_key,))
            # Q5c 主口径: 默认 B1 版(6 档); hmm11 切到用 11 档阶段+位置特征训练的模型。
            # 两个模型不同, 值不可互换, 所以各占一个 key。
            q5c_main = ("q5c_hmm_ml_burst_3d" if is_hmm() else "q5c_b1_burst_3d")
            for key in ("q5c_b1_burst_3d", "q5c_hmm_ml_burst_3d"):
                if key == q5c_main:
                    continue
                cur.execute(
                    f"UPDATE {REGISTRY_TABLE} SET is_primary = FALSE, "
                    "role = 'corroborate', status = 'shadow' "
                    "WHERE signal_key = %s", (key,))
            cur.execute(
                f"UPDATE {REGISTRY_TABLE} SET is_primary = TRUE, role = 'primary', "
                "version = 'v1', status = 'validated' WHERE signal_key = %s",
                (q5c_main,))
            # q3b_n3_start/q4b_n3_ebb 装的是同一个数字, 已合并回去。
            cur.execute(
                f"DELETE FROM {REGISTRY_TABLE} "
                "WHERE signal_key IN ('q3b_hmm_start', 'q4b_hmm_ebb')")
            # Q6 主口径: 默认 evt_v6(六档事件); ROTATION_STATE=hmm11 时切到
            # evt_v7(11 档事件契约, 触发不变, 靶子按样本外验证重定)。
            q6_main_key = "q6_event_evt_v7" if is_hmm() else "q6_event_evt_v6"
            for key in ("q6_event_evt_v6", "q6_event_evt_v7"):
                if key == q6_main_key:
                    continue
                cur.execute(
                    f"UPDATE {REGISTRY_TABLE} SET is_primary = FALSE, "
                    "role = 'corroborate', status = 'shadow' "
                    "WHERE signal_key = %s", (key,))
            cur.execute(
                f"UPDATE {REGISTRY_TABLE} SET is_primary = TRUE, role = 'primary', "
                "version = 'v1', status = 'validated' WHERE signal_key = %s",
                (q6_main_key,))
            # Q7/Q8 元数据随口径走: 11 档下门控源从 E1/T1T2 换成 B0/T1T2/E5,
            # 旧 evidence 里写的是"事件内 AUC 0.670 / 头部超额 +2.28pp"(收益口径,
            # 实测事件对 10 日超额≈0), 必须换掉, 否则列头 tooltip 与注册表都在骗人。
            if is_hmm():
                import json as _json
                cur.execute(
                    f"UPDATE {REGISTRY_TABLE} SET source_filter = %s, evidence = %s "
                    "WHERE signal_key = 'q7_event_opportunity'",
                    (_json.dumps({"axis": "opportunity",
                                  "sources": ["structural"]}, ensure_ascii=False),
                     _json.dumps({
                         "method": "structural_migration_p10",
                         "formula": "P(未来 10 日走高到更强档 | 当日档位), 全历史转移先验",
                         "note": "11 档: 结构机会 = 档位的上行迁移概率(ice 0.766 / low_shift 0.626"
                                 " / mid_diverge 0.498 / high_flat 0.250 / advance 0.183),"
                                 " 所有概念每天都有值; 绝对阈值 0.60/0.40 分高中低",
                         "audit": "对'未来 10 日是否真的上行迁移' AUC 0.698"
                                  "(2025 0.747 / 2026 0.715); 对 10 日相对超额无 edge"
                                  "(顶 10% -0.03% / 底 10% +0.22%), 属结构筛选, 非收益预测",
                         "replaced": "2026-11-27 的门控版(7/324 行有值)与线性版"
                                     "(位置+迹象-过热, 迁移 AUC 仅 0.669);"
                                     " 收益拟合版会随窗口翻转(climax 全历史 +0.64% vs 近 4 月 -4.65%)",
                         "state_version": "hmm11",
                     }, ensure_ascii=False)))
                cur.execute(
                    f"UPDATE {REGISTRY_TABLE} SET evidence = %s "
                    "WHERE signal_key IN ('q8_rule_decision_v2', 'q8_rule_decision')",
                    (_json.dumps({
                        "method": "opportunity_tercile_x_risk_tercile",
                        "note": "Q8 11 档版: 强势机会/机会/中性观察/谨慎/高风险"
                                "(机会三分位 x 风险三分位, 不追均匀)",
                        "audit": "2026-08~11 未来 10 日相对超额: 高机会/低风险 +1.51%,"
                                 " 高/中 +0.84%, 中/低 +0.86%, 高/高 +0.49%, 中/中 +0.31%,"
                                 " 低/低 +0.48%, 中/高 -0.49%, 低/中 -1.10%, 低/高 -3.08%",
                        "state_version": "hmm11",
                    }, ensure_ascii=False),))
                # 注意: q6_event_quality 有两条来源——row_evidence 的规则型
                # (B1a/B3 退潮确认强度, 仍然有效) 与 rotation_ml/event_quality 的
                # ML 版(evt_v5 + 未来 10 日超额, 已退役)。只有后者退役, 前者继续
                # 作为 Q6 的佐证展示, 所以这里保持 shadow, 只在 evidence 里注明。
                cur.execute(
                    f"UPDATE {REGISTRY_TABLE} SET status = 'shadow', "
                    "evidence = COALESCE(evidence, '{}'::jsonb) || %s::jsonb "
                    "WHERE signal_key = 'q6_event_quality'",
                    (_json.dumps({"producer": "row_evidence(规则型): B1a/B3 退潮确认强度",
                                  "ml_variant": "rotation_ml/event_quality 已退役: "
                                                "evt_v5 + 未来 10 日超额训练, 实测无 edge",
                                  "state_version": "hmm11"}, ensure_ascii=False),))
                # Q2 的事件路径佐证在 11 档下重新定义过(事件靶子表 -> 次日分布
                # 的合计概率), 之前 DB 里是手工标成 stale/deprecated 的, 这里恢复。
                cur.execute(
                    f"UPDATE {REGISTRY_TABLE} SET status = 'heuristic', "
                    "role = 'corroborate' WHERE signal_key = 'q2_event_path'")
                # q5c_struct_3d 由 row_evidence 按 advance/mid_diverge/high_stall
                # 写(11 档映射), 仍有效; 之前误列入 stale 名单, 这里恢复。
                cur.execute(
                    f"UPDATE {REGISTRY_TABLE} SET status = 'shadow' "
                    "WHERE signal_key = 'q5c_struct_3d'")
                # Q3b/Q4b 的规则与事件佐证: 原来用写死的 6 档常数(11 档下 stage
                # 永远匹配不上, 会静默落到 else 默认值)。改成 11 档实测基率表,
                # 不可算的档写 unavailable 而不是 0。
                for key, note in (
                        ("q3b_event_launch",
                         "11 档: 当日事件对应的 3 日走高实测率(B0 52.5% / E5 48.2% / "
                         "B1a 41.1% / B3 35.7% / B1b 35.3% / B2 33.1% / E2 32.7% / "
                         "E3 32.4% / E1 31.2% / E4 31.1%), 基线 34.2%"),
                        ("q3b_rule_tier",
                         "11 档: 当前档的 3 日走高实测率(冰点 40.0% / 中位缩量 25.7% / "
                         "中位分歧 47.7% / 高位横盘 29.9%); 已在向上动档写 unavailable"),
                        ("q4b_rule_ebb",
                         "11 档: 当前档的 3 日走低实测率(中位涨停 31.7% / 高位横盘 26.6% / "
                         "高位滞涨 24.2% / 主升 15.8% / 高位冲高 11.7% / 高潮 6.9%); "
                         "低位与中位静档不写值"),
                        ("q4b_event_ebb",
                         "11 档: 当日事件对应的 3 日走低实测率(E1 36.8% / E4 30.5% / "
                         "B3 28.7% / B1a 27.5% / B2 25.4% / B1b 22.4% / E3 21.2% / "
                         "E2 17.9% / B0 14.4%)")):
                    cur.execute(
                        f"UPDATE {REGISTRY_TABLE} "
                        "SET evidence = COALESCE(evidence, '{}'::jsonb) || %s::jsonb "
                        "WHERE signal_key = %s",
                        (_json.dumps({"state_version": "hmm11",
                                      "method": "实测基率表(2025-01-13~2026-11-24, "
                                                "147,970 行, evt_v7)",
                                      "note": note}, ensure_ascii=False), key))

                # Q5c 的 V1/V2 两条佐证是"当日档位 x 阶段桶"的历史爆发率, 11 档下
                # 只要阶段桶映射对上(已在 state_card 修)就仍然有效, 之前被误标 stale,
                # 这里显式恢复(ON CONFLICT 不覆盖 status, 必须单独 UPDATE)。
                for key, status in (("q5c_burst_3d", "validated"),
                                    ("q5c_burst_3d_v2", "experimental")):
                    cur.execute(
                        f"UPDATE {REGISTRY_TABLE} SET status = %s "
                        "WHERE signal_key = %s", (status, key))

                for old_key, new_key in (
                        ("q1_state_b1", "q1_state_hmm11"),
                        ("q1_state_v2", "q1_state_hmm11"),
                        ("q1_rule_stage", "q1_state_hmm11"),
                        ("q2_b1_structure_n3", "q2_hmm_ml_n3"),
                        ("q2_ml_stage_n1", "q2_hmm_ml_n1"),
                        ("q2_ml_stage_n3", "q2_hmm_ml_n3"),
                        ("q2_prior_stage_3d", "q2_hmm_prior_n3"),
                        ("q3b_b1_start", "q3b_n3_start"),
                        ("q4b_b1_ebb", "q4b_n3_ebb"),
                        ("q5c_b1_burst_3d", "q5c_hmm_ml_burst_3d"),
                        ("q5c_ml_burst_3d", "q5c_hmm_ml_burst_3d"),
                        ("q6_event_evt_v5", "q6_event_evt_v7"),
                        ("q6_event_evt_v6", "q6_event_evt_v7"),
                        ("q8_rule_decision", "q8_rule_decision_v2")):
                    cur.execute(
                        f"UPDATE {REGISTRY_TABLE} SET status = 'stale', "
                        "evidence = COALESCE(evidence, '{}'::jsonb) || %s::jsonb "
                        "WHERE signal_key = %s",
                        (_json.dumps({
                            "cross_version": True,
                            "replaced_by": new_key,
                            "retired_reason": "旧状态口径(6 档/B1/v2), 与 hmm 11 档不是同一套定义, "
                                              "不能作为同一问题的佐证; 切回 state_b1 时由 seeder 恢复",
                        }, ensure_ascii=False), old_key))
            cur.execute(f"SELECT COUNT(*) AS n, "
                        f"COUNT(*) FILTER (WHERE is_primary) AS p "
                        f"FROM {REGISTRY_TABLE}")
            stat = cur.fetchone()
        conn.commit()
    finally:
        conn.close()
    print(f"注册表写入完成: 共 {stat[0]} 条, 主口径 {stat[1]} 条")


if __name__ == "__main__":
    main()
