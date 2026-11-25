# -*- coding: utf-8 -*-
"""轮动状态派生层: 实体/阶段/风险枚举.

状态表只存新增派生指标, 趋势分与排名仍以现有轮动结果表为准。
"""
from __future__ import annotations

ENTITY_CONCEPT = "concept"
ENTITY_SECTOR = "sector"
ENTITY_TOPIC = "topic"

CALC_STRICT = "strict"
CALC_LOOSE = "loose"

# 生命周期阶段 (英文键入库, 中文文案在前端/接口层展示)
STAGES = [
    {"key": "ice",     "label": "冰点",   "class": "stage-ice",     "priority": 0},
    {"key": "ebb",     "label": "退潮",   "class": "stage-ebb",     "priority": 1},
    {"key": "diverge", "label": "分歧",   "class": "stage-diverge", "priority": 2},
    {"key": "climax",  "label": "高潮",   "class": "stage-climax",  "priority": 3},
    {"key": "start",   "label": "启动",   "class": "stage-start",   "priority": 4},
    {"key": "ferment", "label": "发酵",   "class": "stage-ferment", "priority": 5},
    {"key": "advance", "label": "主升",   "class": "stage-advance", "priority": 6},
]
STAGE_LABELS = {s["key"]: s["label"] for s in STAGES}
STAGE_CLASS = {s["key"]: s["class"] for s in STAGES}
STAGE_PRIORITY = {s["key"]: s["priority"] for s in STAGES}

# 首版风险标记 (后续可扩展拥挤度/资金流)
RISK_LABELS = {
    "high_board": "高位板",
    "crowded": "成交拥挤",
    "divergence": "高位分歧",
    "break_risk": "断板风险",
    "breadth_weak": "广度偏弱",
}

# 指标口径说明 (接口与前端共用, 避免两套定义)
METRICS = {
    "limit_up_count": {"label": "涨停家数", "unit": "家", "direction": "up",
                       "desc": "该概念当日严格涨停股的股票数"},
    "lianban_count":  {"label": "连板家数", "unit": "家", "direction": "up",
                       "desc": "该概念当日连板(>=2板)股票数"},
    "new_first_board": {"label": "新首板", "unit": "家", "direction": "up",
                        "desc": "该概念当日首板(1板)股票数"},
    "highest_board":  {"label": "最高板", "unit": "板", "direction": "up",
                       "desc": "该概念当日最高连板数"},
    "promotion_rate": {"label": "晋级率", "unit": "%", "direction": "up",
                       "desc": "昨日该概念涨停股今日继续涨停的比例"},
    "break_count":    {"label": "断板数", "unit": "家", "direction": "down",
                       "desc": "昨日 >=3 板但今日不再涨停的股票数"},
    "amount_ratio":   {"label": "成交占比", "unit": "%", "direction": "neutral",
                       "desc": "该概念成交额 / 全 A 成交额"},
    "sentiment_score": {"label": "情绪分", "unit": "", "direction": "up",
                        "desc": "涨停结构截面百分位综合分 (0~1)"},
    "stage_days":     {"label": "阶段天数", "unit": "天", "direction": "up",
                       "desc": "连续处于当前阶段的天数"},
    "breadth_up_ratio": {"label": "上涨占比", "unit": "%", "direction": "up",
                         "desc": "成分股当日上涨家数 / 有前收盘的成员数"},
    "breadth_ma20_ratio": {"label": "站上MA20占比", "unit": "%", "direction": "up",
                           "desc": "收盘价高于 MA20 的成员数 / 有 MA20 的成员数"},
    "breadth_coverage": {"label": "广度覆盖率", "unit": "%", "direction": "neutral",
                         "desc": "当日有行情的成员数 / 成员快照总数"},
    "leader_amount_ratio": {"label": "龙头成交占比", "unit": "%", "direction": "neutral",
                            "desc": "龙头股成交额 / 概念成交额"},
    "state_score":    {"label": "状态分", "unit": "", "direction": "up",
                       "desc": "趋势/热度/广度/龙头按可用维度归一 (0~100)"},
    "confidence":     {"label": "置信度", "unit": "%", "direction": "up",
                       "desc": "数据覆盖度与信号一致度的综合 (0~1)"},
}
