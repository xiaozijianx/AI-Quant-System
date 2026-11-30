# -*- coding: utf-8 -*-
"""轮动中心视图/指标注册表.

新页与旧页共用同一份指标定义, 避免同一指标两套口径。
"""
from __future__ import annotations

from typing import Any, Dict, List

from services.rotation_state import stage_vocab as V
from services.rotation_state.model import METRICS, RISK_LABELS

VIEWS: List[Dict[str, Any]] = [
    {
        "key": "overview",
        "label": "概览",
        "enabled": True,
        "desc": "市场状态 + 强势主线 + 发酵/退潮 + 风险",
    },
    {
        "key": "concept-strength",
        "label": "概念强度",
        "enabled": True,
        "desc": "概念轮动强度热力图与排名变化",
    },
    {
        "key": "concept-sentiment",
        "label": "概念生命周期",
        "enabled": True,
        "desc": "概念涨停结构 + 情绪分 + 阶段矩阵",
    },
    {
        "key": "evaluation",
        "label": "评估",
        "enabled": True,
        "desc": "前瞻收益、IC、分组与阶段/置信度诊断",
    },
]


def get_registry() -> Dict[str, Any]:
    return {
        "views": VIEWS,
        # 11 档英文键（页面自带配色，这里只给键名，不再下发六档的中文/样式表）
        "stages": list(V.STAGE_ORDER),
        "metrics": METRICS,
        "risk_labels": RISK_LABELS,
    }


__all__ = ["VIEWS", "get_registry"]
