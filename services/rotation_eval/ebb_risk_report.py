# -*- coding: utf-8 -*-
"""M7 退潮风险排序展示 (只读).

模型未通过概率校准, 对外只展示风险分位/排序, 不展示概率含义。
"""
from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

import pandas as pd

from services.rotation.rotation_core import execute_query
from services.rotation.table_router import state_table
from services.rotation_state.versions import MAIN as STATE_VERSION, is_hmm


def _ebb_enabled() -> bool:
    raw = (os.environ.get("ROTATION_EBB_SIGNAL") or "off").strip().lower()
    return raw in ("on", "1", "true", "yes")


def build_ebb_risk_report(date: Optional[str] = None, top_n: int = 15) -> Dict[str, Any]:
    # 即使开关关闭也返回旧口径结果, 标 stale, 不再完全隐藏
    stale = not _ebb_enabled()
    if date is None:
        rows = execute_query("SELECT MAX(trade_date) AS d FROM rotation_prediction_daily "
                             "WHERE model_version IN ('e1','e2')")
        date = str(rows[0]["d"])[:10] if rows and rows[0]["d"] else None
    if not date:
        return {"ok": False, "message": "尚无预测数据"}
    models = execute_query(
        """
        SELECT model_version, COUNT(*) AS n
        FROM rotation_prediction_daily
        WHERE trade_date = %s AND model_version IN ('e1','e2')
        GROUP BY 1 ORDER BY 2 DESC
        """, (date,))
    if not models:
        return {"ok": False, "message": "该日期无预测"}
    model_version = str(models[0]["model_version"])
    reg = execute_query(
        "SELECT status, metrics FROM rotation_model_registry WHERE model_version = %s",
        (model_version,))
    status = str(reg[0]["status"]) if reg else "unknown"
    metrics = reg[0]["metrics"] if reg else {}
    # 档位随口径: 11 档取 stage_v2(中位缩量/冰点…), 六档取 base。
    # P5 的 p_ebb 模型本身是按六档标签训练的, 本卡只展示"模型概率 + 当前档",
    # 档名列不能停在六档, 否则同页状态卡与这张卡的状态名不一致。
    if is_hmm():
        rows = execute_query(
            f"""
            SELECT p.concept_code, s.entity_name AS concept_name, sv.stage,
                   p.p_ebb
            FROM rotation_prediction_daily p
            LEFT JOIN {state_table()} s
              ON s.trade_date = p.trade_date AND s.entity_key = p.concept_code
             AND s.entity_type = 'concept'
            LEFT JOIN trade_rotation_state_stage_v2 sv
              ON sv.trade_date = p.trade_date AND sv.entity_key = p.concept_code
             AND sv.entity_type = 'concept' AND sv.state_version = %s
            WHERE p.trade_date = %s AND p.model_version = %s AND p.horizon = 10
            """, (STATE_VERSION, date, model_version))
    else:
        rows = execute_query(
            f"""
            SELECT p.concept_code, s.entity_name AS concept_name, s.stage,
                   p.p_ebb
            FROM rotation_prediction_daily p
            LEFT JOIN {state_table()} s
              ON s.trade_date = p.trade_date AND s.entity_key = p.concept_code
             AND s.entity_type = 'concept'
            WHERE p.trade_date = %s AND p.model_version = %s AND p.horizon = 10
            """, (date, model_version))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return {"ok": False, "message": "预测为空"}
    df["p_ebb"] = pd.to_numeric(df["p_ebb"], errors="coerce")
    df = df.dropna(subset=["p_ebb"]).reset_index(drop=True)
    # 分位方向与三轴一致: 概率越高, 分位越大
    df["risk_pct"] = df["p_ebb"].rank(ascending=True, pct=True)
    df["risk_rank"] = df["p_ebb"].rank(ascending=False, method="min").astype(int)
    top = df.sort_values("p_ebb", ascending=False).head(top_n)
    top_rows: List[Dict[str, Any]] = []
    for r in top.itertuples():
        pct = float(r.risk_pct)
        top_rows.append({
            "concept_code": str(r.concept_code),
            "concept_name": r.concept_name,
            "stage": r.stage,
            "risk_pct": round(pct, 4),
            "risk_rank": int(r.risk_rank),
            "risk_score": round(float(r.p_ebb), 4),
            "bucket": ("前10%" if pct >= 0.90 else
                       "10-20%" if pct >= 0.80 else
                       "20-50%" if pct >= 0.50 else "后50%"),
        })
    top10 = df[df["risk_pct"] >= 0.90]
    return {
        "ok": True, "date": date, "model_version": model_version,
        "status": status,
        "rows": int(len(df)),
        "summary": {
            "risk_score_mean": round(float(df["p_ebb"].mean()), 4),
            "risk_score_median": round(float(df["p_ebb"].median()), 4),
            "top10_mean": round(float(top10["p_ebb"].mean()), 4) if len(top10) else None,
        },
        "calibration": (metrics or {}).get("calibration"),
        "gate": (metrics or {}).get("gate"),
        "stale": stale,
        "top": top_rows,
        "note": ("旧口径（civ2/v2）历史对照，仅展示，不参与决策；P5 为当前 shadow 概率"
                 if stale else
                 "模型未通过概率校准，这里展示的是相对风险分位/排序，不是退潮概率。"),
    }
