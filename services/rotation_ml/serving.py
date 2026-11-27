# -*- coding: utf-8 -*-
"""R4.5 ML 信号服务: 开关、读取、附着到状态行.

开关 ROTATION_ML_SIGNAL: off 不计算不展示; shadow 只读展示; on 允许排序。
start 信号来自 rotation_ml_signal_daily; ebb 信号沿用 M7 预测表, 不重复训练。
"""
from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

import pandas as pd

from services.rotation.rotation_core import execute_query
from services.rotation.table_router import rotation_table, rotation_v3_mode

MODE_OFF = "off"
MODE_SHADOW = "shadow"
MODE_ON = "on"
DEFAULT_MODE = MODE_SHADOW
# M7 退潮预测仍是 civ2/v2 口径, 切换后暂停展示, 待 B5 重训
EBB_SIGNAL_DEFAULT = "off"
EBB_STALE_NOTE = "M7 退潮模型基于旧口径（civ2/v2），暂停展示，待 B5 重训"


def ebb_signal_enabled() -> bool:
    raw = (os.environ.get("ROTATION_EBB_SIGNAL") or EBB_SIGNAL_DEFAULT).strip().lower()
    return raw in ("on", "1", "true", "yes")


def signal_mode() -> str:
    raw = (os.environ.get("ROTATION_ML_SIGNAL") or DEFAULT_MODE).strip().lower()
    return raw if raw in (MODE_OFF, MODE_SHADOW, MODE_ON) else DEFAULT_MODE


def _load_start(trade_date: str) -> Dict[str, Any]:
    # 同一日期可能同时存在 prod/v3 模型信号, 必须按 data_mode 选一个版本, 不能混用
    mode = "v3" if rotation_v3_mode() else "prod"
    rows = execute_query(
        f"""
        WITH picked AS (
            SELECT s.model_version AS model_version
            FROM rotation_ml_signal_daily s
            LEFT JOIN rotation_model_registry m
              ON m.model_version = s.model_version
            WHERE s.trade_date = %s AND s.signal_type = 'start'
              AND COALESCE(m.metrics->>'data_mode', 'prod') = %s
            GROUP BY s.model_version
            ORDER BY MAX(m.created_at) DESC NULLS LAST
            LIMIT 1
        )
        SELECT s.entity_key, s.score, s.rank_pct, s.tier, s.model_version,
               r.concept_name
        FROM rotation_ml_signal_daily s
        JOIN picked p ON p.model_version = s.model_version
        LEFT JOIN {rotation_table()} r
          ON r.trade_date = s.trade_date AND r.concept_code = s.entity_key
        WHERE s.trade_date = %s AND s.signal_type = 'start'
        ORDER BY s.score DESC
        """,
        (trade_date, mode, trade_date),
    )
    if not rows:
        return {}
    version = str(rows[0]["model_version"])
    return {
        "model_version": version,
        "items": {
            str(r["entity_key"]): {
                "score": None if r["score"] is None else float(r["score"]),
                "rank_pct": None if r["rank_pct"] is None else float(r["rank_pct"]),
                "tier": r["tier"],
                "concept_name": r.get("concept_name") or str(r["entity_key"]),
            } for r in rows
        },
    }


def _load_ebb(trade_date: str) -> Dict[str, Any]:
    if not ebb_signal_enabled():
        return {"stale": True, "note": EBB_STALE_NOTE}
    rows = execute_query(
        f"""
        SELECT p.concept_code, p.p_ebb, p.model_version, r.concept_name
        FROM rotation_prediction_daily p
        LEFT JOIN {rotation_table()} r
          ON r.trade_date = p.trade_date AND r.concept_code = p.concept_code
        WHERE p.trade_date = %s AND p.p_ebb IS NOT NULL
        ORDER BY p.p_ebb DESC
        """,
        (trade_date,),
    )
    if not rows:
        return {}
    version = str(rows[0]["model_version"])
    p = pd.Series([float(r["p_ebb"]) for r in rows])
    rank = p.rank(pct=True)
    items: Dict[str, Dict[str, Any]] = {}
    for i, r in enumerate(rows):
        rp = float(rank.iloc[i])
        tier = "high" if rp >= 0.90 else ("mid" if rp >= 0.70 else "low")
        items[str(r["concept_code"])] = {
            "score": round(float(r["p_ebb"]), 6),
            "rank_pct": round(rp, 6),
            "tier": tier,
            "concept_name": r.get("concept_name") or str(r["concept_code"]),
        }
    return {"model_version": version, "items": items}


def load_ml_signals(trade_date: Optional[str], signal_type: str = "start") -> Dict[str, Any]:
    """读取当日 ML 信号; off 或数据缺失时返回 enabled=False."""
    mode = signal_mode()
    if mode == MODE_OFF or not trade_date:
        return {"enabled": False, "mode": mode, "date": trade_date,
                "signal_type": signal_type, "items": {}, "top": [], "rows": 0}
    data = _load_start(trade_date) if signal_type == "start" else _load_ebb(trade_date)
    if data.get("stale"):
        return {"enabled": False, "mode": mode, "date": trade_date,
                "signal_type": signal_type, "items": {}, "top": [], "rows": 0,
                "stale": True, "note": data.get("note")}
    items: Dict[str, Dict[str, Any]] = data.get("items") or {}
    top: List[Dict[str, Any]] = []
    for code, v in sorted(items.items(),
                          key=lambda kv: (kv[1].get("score") or 0), reverse=True)[:10]:
        top.append({"concept_code": code,
                    "concept_name": v.get("concept_name") or code,
                    "score": v.get("score"), "rank_pct": v.get("rank_pct"),
                    "tier": v.get("tier")})
    return {
        "enabled": True, "mode": mode, "date": trade_date,
        "signal_type": signal_type,
        "model_version": data.get("model_version"),
        "items": items, "top": top, "rows": len(items),
    }


def attach_ml_signal(rows: List[Dict[str, Any]],
                     trade_date: Optional[str],
                     signal_type: str = "start") -> Dict[str, Any]:
    """给状态行附加 ML 字段; on 模式下返回排序键, 其他模式只读展示."""
    payload = load_ml_signals(trade_date, signal_type)
    if not payload.get("enabled"):
        return payload
    prefix = "ml_start" if signal_type == "start" else "ml_ebb"
    for r in rows:
        code = str(r.get("concept_code") or r.get("entity_key") or "")
        hit = payload["items"].get(code)
        if not hit:
            continue
        r[f"{prefix}_score"] = hit.get("score")
        r[f"{prefix}_pct"] = hit.get("rank_pct")
        r[f"{prefix}_tier"] = hit.get("tier")
    payload["attached"] = sum(
        1 for r in rows if r.get(f"{prefix}_score") is not None)
    return payload
