# -*- coding: utf-8 -*-
"""Q5b 当日爆发强度: 规则版绝对口径, 不并入统一分.

统一分回答"全市场谁更强", 主要由历史动量与分位决定;
本模块只回答"今天是否在爆发", 只用当日涨停结构, 不看历史涨幅。
两者并列展示, 不做合成, 避免用趋势分冒充当日强度。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Set

import pandas as pd

from services.rotation.rotation_core import execute_query

from .utils import f, i

TIER_LABELS = {
    "burst": "爆发",
    "rising": "走强",
    "steady": "平稳",
    "fading": "断板",
    "dormant": "休眠",
}


def covered(date: str) -> bool:
    """当日是否有严格涨停明细; 缺失日不能把 0 家当成转弱."""
    rows = execute_query(
        "SELECT EXISTS(SELECT 1 FROM dragon_limit_up_daily "
        "WHERE trade_date = %s AND is_strict_limit_up = TRUE) AS ok", (date,))
    return bool(rows and rows[0]["ok"])


def _tier(lu: int, nf: int, hb: int) -> str:
    """按绝对涨停结构分档; 阈值固定, 不随市场分位漂移."""
    if lu >= 5 or (lu >= 3 and nf >= 2):
        return "burst"
    if lu >= 2 and (nf >= 1 or hb >= 2):
        return "rising"
    if lu >= 1:
        return "steady"
    return "fading"


def compute(row: Dict[str, Any]) -> Dict[str, Any]:
    """单概念当日爆发强度; 输出 0-100 规则分与分档."""
    lu = i(row.get("limit_up_count")) or 0
    nf = i(row.get("new_first_board")) or 0
    lb = i(row.get("lianban_count")) or 0
    hb = i(row.get("highest_board")) or 0
    prev_lu = i(row.get("prev_limit_up_count")) or 0
    up = f(row.get("breadth_up_pct"))

    # 权重: 只用涨停结构, 不含广度, 避免与 Q5a 强度重复计价;
    # 昨日涨停保留 5%, 让断板档分数高于休眠档, 保持五档单调。
    raw = (0.50 * min(lu / 8.0, 1.0)
           + 0.20 * min(nf / 5.0, 1.0)
           + 0.10 * min(lb / 4.0, 1.0)
           + 0.15 * min(hb / 6.0, 1.0)
           + 0.05 * min(prev_lu / 5.0, 1.0))
    score = round(raw * 100.0, 1)
    tier = _tier(lu, nf, hb)
    return {
        "score": score,
        "tier": tier,
        "label": TIER_LABELS[tier],
        "evidence": {
            "limit_up_count": lu,
            "new_first_board": nf,
            "lianban_count": lb,
            "highest_board": hb,
            "breadth_up_pct": None if up is None else round(up, 1),
        },
    }


def attach(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """给概念行附着 day_strength 字段; 原地修改并返回."""
    for r in rows:
        d = compute(r)
        r["day_strength"] = d["score"]
        r["day_strength_tier"] = d["tier"]
        r["day_strength_label"] = d["label"]
        r["day_strength_evidence"] = d["evidence"]
    return rows


def compute_panel(rows: List[Dict[str, Any]],
                  ignition_codes: Optional[Set[str]] = None) -> List[Dict[str, Any]]:
    """当日全市场批量分档: 绝对阈值 + 断板/休眠 + 点火强化.

    阈值保持绝对口径, 不随市场分位漂移; lu_rank 只作证据记录。
    rows 需含: concept_code, limit_up_count, new_first_board, lianban_count,
    highest_board, breadth_up_pct, prev_limit_up_count。
    """
    lu_list = [max(0, i(r.get("limit_up_count")) or 0) for r in rows]
    rank = (pd.Series(lu_list).rank(pct=True).tolist() if lu_list else [])
    out: List[Dict[str, Any]] = []
    for r, lu, rk in zip(rows, lu_list, rank):
        nf = i(r.get("new_first_board")) or 0
        lb = i(r.get("lianban_count")) or 0
        hb = i(r.get("highest_board")) or 0
        prev_lu = i(r.get("prev_limit_up_count")) or 0
        up = f(r.get("breadth_up_pct"))
        # 与 compute 同口径: 纯涨停结构 + 昨日涨停残留, 不含广度
        raw = (0.50 * min(lu / 8.0, 1.0)
               + 0.20 * min(nf / 5.0, 1.0)
               + 0.10 * min(lb / 4.0, 1.0)
               + 0.15 * min(hb / 6.0, 1.0)
               + 0.05 * min(prev_lu / 5.0, 1.0))
        score = round(raw * 100.0, 1)
        ig = bool(ignition_codes) and str(r.get("concept_code")) in ignition_codes
        vol = bool(r.get("volume_confirm"))
        # 绝对阈值 + 点火强化 + 放量确认: 缩量爆发降为走强
        if lu >= 5 or (lu >= 3 and nf >= 2) or (ig and lu >= 3):
            tier = "burst" if vol else "rising"
        elif (lu >= 2 and (nf >= 1 or hb >= 2)) or (ig and lu >= 2):
            tier = "rising"
        elif lu >= 1:
            tier = "steady"
        elif prev_lu >= 1:
            tier = "fading"
        else:
            tier = "dormant"
        out.append({
            "score": score,
            "tier": tier,
            "label": TIER_LABELS[tier],
            "lu_rank": round(float(rk), 4),
            "evidence": {
                "limit_up_count": lu,
                "new_first_board": nf,
                "lianban_count": lb,
                "highest_board": hb,
                "breadth_up_pct": None if up is None else round(up, 1),
                "prev_limit_up_count": prev_lu,
                "ignition": ig,
                "volume_confirm": vol,
            },
        })
    return out


__all__ = ["compute", "compute_panel", "attach", "covered", "TIER_LABELS"]
