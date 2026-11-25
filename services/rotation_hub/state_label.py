# -*- coding: utf-8 -*-
"""R4-A: v2 状态标签只读接入.

只读 trade_rotation_state_daily_v2, 不改 v1 stage, 不改统一分。
回滚: ROTATION_STAGE_LABEL=off 时不查询 v2 表。
"""
from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

from services.rotation.rotation_core import execute_query

_TABLE = "trade_rotation_state_daily_v2"
_ON_VALUES = ("on", "1", "true", "yes")


def stage_label_enabled() -> bool:
    """是否启用 v2 标签展示; 默认开启."""
    raw = (os.environ.get("ROTATION_STAGE_LABEL") or "on").strip().lower()
    return raw in _ON_VALUES


def load_stage_labels(date: str) -> Dict[str, Dict[str, Any]]:
    """按概念读取 v2 标签; 表不存在或开关关闭时返回空."""
    if not stage_label_enabled() or not date:
        return {}
    try:
        rows = execute_query(
            f"""
            SELECT entity_key, stage_label, strength_band, trend_axis, stage_days
            FROM {_TABLE}
            WHERE trade_date = %s AND entity_type = 'concept'
            """,
            (date,),
        )
    except Exception:
        return {}
    return {str(r["entity_key"]): r for r in rows}


def attach_stage_label(rows: List[Dict[str, Any]], date: str) -> List[Dict[str, Any]]:
    """给状态行附加 v2 字段; 原字段不动, 缺失时保持 None."""
    labels = load_stage_labels(date)
    out: List[Dict[str, Any]] = []
    for r in rows or []:
        rr = dict(r)
        key = str(rr.get("entity_key") or rr.get("concept_code") or "")
        v = labels.get(key)
        if v:
            rr["stage_label_v2"] = v.get("stage_label")
            rr["strength_band"] = v.get("strength_band")
            rr["trend_axis"] = v.get("trend_axis")
        out.append(rr)
    return out


def attach_single(row: Optional[Dict[str, Any]], date: str) -> Optional[Dict[str, Any]]:
    """单行版本, 供概念详情使用."""
    if not row:
        return row
    return attach_stage_label([row], date)[0]
