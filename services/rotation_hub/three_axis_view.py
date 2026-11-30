# -*- coding: utf-8 -*-
"""R4.7 C5.3: 三分展示读取.

只读 rotation_score_daily, 输出当日三轴与状态标签, 供轮动中心与评估页使用。
"""
from __future__ import annotations

from typing import Any, Dict, List

import pandas as pd

from services.rotation_state.tag_era import era_of, note_for
from services.rotation_state.tag_store import (
    LEGACY_TAG_COLUMN,
    TAG_COLUMN,
)
from services.rotation.rotation_core import execute_query
from services.rotation.table_router import rotation_table

TOP_N = 15


def load_three_axis(date: str) -> Dict[str, Any]:
    rows = execute_query(
        f"""
        SELECT x.concept_code, r.concept_name,
               x.strength_score, x.strength_pct, x.strength_status,
               x.opportunity_score, x.opportunity_pct, x.opportunity_status,
               x.opportunity_source, x.risk_score, x.risk_pct, x.risk_status,
               x.decision_tag, x.decision_tag_v2, x.tag_version
        FROM rotation_score_daily x
        LEFT JOIN {rotation_table()} r
          ON r.trade_date = x.trade_date AND r.concept_code = x.concept_code
        WHERE x.trade_date = %s
        """, (date,))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return {"ok": False, "date": date, "message": "当日无三分数据"}
    df["concept_code"] = df["concept_code"].astype(str)
    for c in ("strength_score", "strength_pct", "opportunity_score",
              "opportunity_pct", "risk_score", "risk_pct"):
        df[c] = pd.to_numeric(df[c], errors="coerce")

    # 列名含义见 services.rotation_state.tag_store: v2 指算法代, 不是词表代次
    df["tag_used"] = df[TAG_COLUMN].where(
        df[TAG_COLUMN].notna(), df[LEGACY_TAG_COLUMN])
    tags = df["tag_used"].value_counts().to_dict()
    opp_cov = int(df["opportunity_status"].eq("validated").sum())

    def _mode_status(col: str) -> str:
        """按当日实际取值返回该轴的主导可信度, 不再写死 validated."""
        vals = df[col].dropna().astype(str)
        if vals.empty:
            return "unavailable"
        return str(vals.value_counts().idxmax())

    status_map = {
        "strength": _mode_status("strength_status"),
        "opportunity": _mode_status("opportunity_status"),
        "risk": _mode_status("risk_status"),
    }

    by_code: Dict[str, Dict[str, Any]] = {}
    for r in df.itertuples():
        by_code[str(r.concept_code)] = {
            "s": None if pd.isna(r.strength_pct) else round(float(r.strength_pct), 4),
            "o": None if pd.isna(r.opportunity_pct) else round(float(r.opportunity_pct), 4),
            "r": None if pd.isna(r.risk_pct) else round(float(r.risk_pct), 4),
            "tag": r.tag_used,
            "tag_version": r.tag_version or "v1",
            "tag_era": era_of(date)["key"],
            "o_source": (None if pd.isna(r.opportunity_source) else str(r.opportunity_source)),
            "s_status": r.strength_status,
            "o_status": r.opportunity_status,
            "r_status": r.risk_status,
        }

    top = df.sort_values("strength_score", ascending=False).head(TOP_N)
    items: List[Dict[str, Any]] = [{
        "concept_code": str(r.concept_code),
        "concept_name": r.concept_name or str(r.concept_code),
        "strength_pct": None if pd.isna(r.strength_pct) else round(float(r.strength_pct), 4),
        "opportunity_pct": None if pd.isna(r.opportunity_pct) else round(float(r.opportunity_pct), 4),
        "opportunity_score": None if pd.isna(r.opportunity_score) else round(float(r.opportunity_score), 2),
        "risk_pct": None if pd.isna(r.risk_pct) else round(float(r.risk_pct), 4),
        "decision_tag": r.tag_used,
        "tag_version": r.tag_version or "v1",
        "tag_era": era_of(date),
        "opportunity_status": r.opportunity_status,
        "risk_status": r.risk_status,
    } for r in top.itertuples()]

    return {
        "ok": True, "date": date,
        "summary": {
            "rows": int(len(df)),
            "opportunity_covered": opp_cov,
            "opportunity_coverage": round(opp_cov / len(df), 4) if len(df) else None,
            "tags": tags,
            "tag_era": era_of(date),
            "tag_era_note": note_for(date),
            "status": status_map,
        },
        "items": items, "by_code": by_code,
        "note": "三轴不合成; Risk 已通过 B3 双窗 AUC (0.652/0.630), 仅表示相对风险分位",
    }
