# -*- coding: utf-8 -*-
"""轮动中心 ViewModel 归一化工具."""
from __future__ import annotations

import math
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional

from services.rotation.rotation_core import PHASE_DESC
from services.rotation_state.model import (
    RISK_LABELS,
    STAGE_CLASS,
    STAGE_LABELS,
    STAGE_PRIORITY,
)
from services.rotation_state.stage_hmm import STAGE_KEYS as _HMM_KEYS
from services.rotation_state.stage_hmm import STAGE_LABELS as _HMM_LABELS
from services.rotation_state.versions import is_hmm

# 11 档口径: 档名/样式/排序都按 11 档给, 每档有自己的 CSS class(见 templates/rotation_hub.html)。
HMM_MAIN = is_hmm()
HMM_ORDER = tuple(_HMM_KEYS[k] for k in sorted(_HMM_KEYS))
HMM_LABELS = {_HMM_KEYS[k]: _HMM_LABELS[k] for k in _HMM_KEYS}
HMM_PRIORITY = {k: n for n, k in enumerate(HMM_ORDER)}


def _label_of(stage: str) -> str:
    if HMM_MAIN:
        return HMM_LABELS.get(stage, stage)
    return STAGE_LABELS.get(stage, stage)


def _class_of(stage: str) -> str:
    # 11 档: 每档有自己的浅底深字样式(与前端色板同色相), 不再投影到 6 档,
    # 否则"低位异动"会穿发酵的绿、"高位横盘"会穿高潮的红, 同一颜色两种语义。
    if HMM_MAIN:
        return f"stage-{stage}" if stage in HMM_LABELS else "stage-na"
    return STAGE_CLASS.get(stage, "stage-diverge")


def _priority_of(stage: str) -> int:
    if HMM_MAIN:
        return HMM_PRIORITY.get(stage, -1)
    return STAGE_PRIORITY.get(stage, 0)


def stage_priority(stage: str) -> int:
    """对外暴露的档位排序权重（6 档 / 11 档自适应）。"""
    return _priority_of(str(stage or ""))


def f(v: Any) -> Optional[float]:
    if v is None:
        return None
    try:
        return float(v)
    except Exception:
        return None


def i(v: Any, default: int = 0) -> int:
    try:
        return int(v)
    except Exception:
        return default


def _date_str(v: Any) -> Optional[str]:
    return str(v) if v is not None else None


def clean_value(v: Any) -> Any:
    """把 Decimal/日期/NaN 转成 JSON 友好的原生类型."""
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (datetime, date)):
        return str(v)
    if isinstance(v, float) and (math.isnan(v) or math.isinf(v)):
        return None
    if isinstance(v, list):
        return [clean_value(x) for x in v]
    if isinstance(v, dict):
        return {k: clean_value(x) for k, x in v.items()}
    return v


def clean_dict(row: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    return {k: clean_value(v) for k, v in (row or {}).items()}


def normalize_state(row: Dict[str, Any]) -> Dict[str, Any]:
    """把状态表行转成前端可直接消费的 ViewModel."""
    stage = row.get("stage") or "diverge"
    sentiment = f(row.get("sentiment_score"))
    amount_ratio = f(row.get("amount_ratio"))
    promotion = f(row.get("promotion_rate"))
    breadth_up = f(row.get("breadth_up_ratio"))
    breadth_ma = f(row.get("breadth_ma20_ratio"))
    breadth_cov = f(row.get("breadth_coverage"))
    leader_amount = f(row.get("leader_amount_ratio"))
    state_score = f(row.get("state_score"))
    confidence = f(row.get("confidence"))
    flags = row.get("risk_flags") or []
    if isinstance(flags, str):
        flags = [flags]
    dq = row.get("data_quality") or {}
    data_gaps: List[str] = []
    if dq.get("breadth_missing"):
        data_gaps.append("广度缺失")
    if breadth_cov is not None and breadth_cov < 0.6:
        data_gaps.append("广度覆盖不足")
    if dq.get("trend_missing"):
        data_gaps.append("趋势缺失")
    if dq.get("breadth_snapshot_lag_days") and int(dq["breadth_snapshot_lag_days"]) > 0:
        data_gaps.append("成员快照滞后")
    confidence_label = ("高" if confidence is not None and confidence >= 0.75 else
                        "中" if confidence is not None and confidence >= 0.5 else "低")
    return {
        "trade_date": _date_str(row.get("trade_date")),
        "entity_type": row.get("entity_type"),
        "concept_code": row.get("entity_key"),
        "concept_name": row.get("entity_name"),
        "entity_name": row.get("entity_name"),
        "member_count": i(row.get("member_count")),
        "limit_up_count": i(row.get("limit_up_count")),
        "lianban_count": i(row.get("lianban_count")),
        "new_first_board": i(row.get("new_first_board")),
        "highest_board": i(row.get("highest_board")),
        "promotion_rate": promotion,
        "promotion_pct": round(promotion * 100, 1) if promotion is not None else None,
        "break_count": i(row.get("break_count")),
        "amount_ratio": amount_ratio,
        "amount_ratio_pct": round(amount_ratio * 100, 2) if amount_ratio is not None else None,
        "leader_code": row.get("leader_code"),
        "leader_name": row.get("leader_name"),
        "leader_board": i(row.get("leader_board")) if row.get("leader_board") is not None else None,
        "sentiment_score": sentiment,
        "sentiment_pct": round(sentiment * 100, 1) if sentiment is not None else None,
        "stage": stage,
        "stage_label": _label_of(stage),
        "stage_label_v2": row.get("stage_label_v2"),
        "strength_band": row.get("strength_band"),
        "trend_axis": row.get("trend_axis"),
        "stage_class": _class_of(stage),
        "stage_priority": _priority_of(stage),
        "stage_reason": row.get("stage_reason"),
        "stage_days": i(row.get("stage_days")),
        "crowding_pct": f(row.get("crowding_pct")),
        "breadth_up_ratio": breadth_up,
        "breadth_up_pct": round(breadth_up * 100, 1) if breadth_up is not None else None,
        "breadth_ma20_ratio": breadth_ma,
        "breadth_ma20_pct": round(breadth_ma * 100, 1) if breadth_ma is not None else None,
        "breadth_coverage": breadth_cov,
        "breadth_coverage_pct": round(breadth_cov * 100, 1) if breadth_cov is not None else None,
        "leader_amount_ratio": leader_amount,
        "leader_amount_pct": round(leader_amount * 100, 2) if leader_amount is not None else None,
        "leader_changed": row.get("leader_changed"),
        "state_score": state_score,
        "confidence": confidence,
        "confidence_pct": round(confidence * 100, 1) if confidence is not None else None,
        "confidence_label": confidence_label,
        "data_gaps": data_gaps,
        "risk_flags": flags,
        "risk_labels": [RISK_LABELS.get(x, x) for x in flags],
        "data_quality": dq,
    }


TREND_STATE_LABELS = {
    "leading": "领先",
    "weakening": "疲软",
    "improving": "改善",
    "lagging": "滞后",
}
TREND_STATE_CLASS = {
    "leading": "trend-leading",
    "weakening": "trend-weakening",
    "improving": "trend-improving",
    "lagging": "trend-lagging",
}


def normalize_rotation(row: Dict[str, Any]) -> Dict[str, Any]:
    """把轮动结果行转成 ViewModel (旧趋势字段 + M1 统一快照字段)."""
    phase = row.get("phase") or "neutral"
    trend_state = row.get("trend_state")
    return {
        "trade_date": _date_str(row.get("trade_date")),
        "concept_code": row.get("concept_code"),
        "concept_name": row.get("concept_name"),
        "member_count": i(row.get("member_count")),
        "rank": i(row.get("rank")),
        "composite_rank": i(row.get("composite_rank")),
        "score": f(row.get("score")),
        "composite_score": f(row.get("composite_score")),
        "phase": phase,
        "phase_label": PHASE_DESC.get(phase, phase),
        "source_prefix": row.get("source_prefix") or "",
        # M1 统一快照
        "strength_score": f(row.get("strength_score")),
        "strength_pct": f(row.get("strength_pct")),
        "rrg_ratio": f(row.get("rrg_ratio")),
        "rrg_momentum": f(row.get("rrg_momentum")),
        "trend_state": trend_state,
        "trend_state_label": TREND_STATE_LABELS.get(trend_state, "-"),
        "trend_state_class": TREND_STATE_CLASS.get(trend_state, "trend-na"),
        "trend_state_pct": f(row.get("trend_state_pct")),
        "trend_filter": row.get("trend_filter"),
        "trend_score": f(row.get("trend_score")),
        "unified_score": f(row.get("unified_score")),
        "unified_rank": i(row.get("unified_rank")) if row.get("unified_rank") is not None else None,
        "legacy_composite_score": f(row.get("legacy_composite_score")),
        "snapshot_version": row.get("snapshot_version"),
    }


def merge_state_into_rotation(rotation: Dict[str, Any],
                              state: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    out = normalize_rotation(rotation)
    if state:
        s = normalize_state(state)
        out.update({
            "stage": s["stage"],
            "stage_label": s["stage_label"],
            "stage_label_v2": s.get("stage_label_v2"),
            "strength_band": s.get("strength_band"),
            "trend_axis": s.get("trend_axis"),
            "stage_class": s["stage_class"],
            "stage_reason": s["stage_reason"],
            "stage_days": s["stage_days"],
            "limit_up_count": s["limit_up_count"],
            "lianban_count": s["lianban_count"],
            "highest_board": s["highest_board"],
            "new_first_board": s["new_first_board"],
            "promotion_rate": s["promotion_rate"],
            "promotion_pct": s["promotion_pct"],
            "break_count": s["break_count"],
            "amount_ratio_pct": s["amount_ratio_pct"],
            "sentiment_score": s["sentiment_score"],
            "sentiment_pct": s["sentiment_pct"],
            "leader_code": s["leader_code"],
            "leader_name": s["leader_name"],
            "leader_board": s["leader_board"],
            "breadth_up_pct": s["breadth_up_pct"],
            "breadth_ma20_pct": s["breadth_ma20_pct"],
            "breadth_coverage_pct": s["breadth_coverage_pct"],
            "leader_amount_pct": s["leader_amount_pct"],
            "leader_changed": s["leader_changed"],
            "state_score": s["state_score"],
            "confidence_pct": s["confidence_pct"],
            "confidence_label": s["confidence_label"],
            "data_gaps": s["data_gaps"],
            "risk_flags": s["risk_flags"],
            "risk_labels": s["risk_labels"],
        })
    else:
        out.update({
            "stage": None, "stage_label": "-", "stage_class": "stage-na",
            "stage_reason": "", "stage_days": 0,
            "limit_up_count": 0, "lianban_count": 0, "highest_board": 0,
            "new_first_board": 0, "promotion_rate": None, "promotion_pct": None,
            "break_count": 0, "amount_ratio_pct": None,
            "sentiment_score": None, "sentiment_pct": None,
            "leader_code": None, "leader_name": None, "leader_board": None,
            "breadth_up_pct": None, "breadth_ma20_pct": None,
            "breadth_coverage_pct": None, "leader_amount_pct": None,
            "leader_changed": None, "state_score": None,
            "confidence_pct": None, "confidence_label": "低",
            "data_gaps": [],
            "risk_flags": [], "risk_labels": [],
        })
    return out


def rank_pct(composite_rank: int, universe_count: int) -> Optional[float]:
    if not universe_count or universe_count <= 1:
        return None
    return round(1 - (max(1, composite_rank) - 1) / (universe_count - 1), 4)


def sort_stage_rows(rows: List[Dict[str, Any]], reverse: bool = True) -> List[Dict[str, Any]]:
    return sorted(
        rows,
        key=lambda r: (_priority_of(r.get("stage") or ""),
                       f(r.get("sentiment_score")) or 0,
                       i(r.get("limit_up_count")),
                       r.get("entity_name") or ""),
        reverse=reverse,
    )
