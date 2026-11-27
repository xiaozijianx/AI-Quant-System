# -*- coding: utf-8 -*-
"""M8 退潮风险排序展示 (只读, 不写生产表).

RiskScore 权重: 0.30 热度 + 0.25 拥挤 + 0.20 广度背离 + 0.15 断板 + 0.10 阶段.
只输出风险分位/排序, 不输出概率; 原始风险分对 B3 未来 10 日锚点
AUC 全段 0.665 / 正式段 0.631 (2026-11-05 v3 复算).

分位口径: risk_pct 与 strength_pct / opportunity_pct 一致, 越大表示风险越高;
risk_rank 仍为 1 = 风险最高。
"""
from __future__ import annotations

from datetime import date as _date
from datetime import timedelta
from typing import Any, Dict, List, Optional

import pandas as pd

from services.rotation_state.versions import MAIN as STATE_VERSION, is_hmm

from services.rotation.rotation_core import concept_index_table, execute_query
from services.rotation.table_router import state_table

WEIGHTS = {"heat": 0.30, "crowd": 0.25, "divergence": 0.20,
           "break": 0.15, "stage": 0.10}


def _load_ret5(date: str) -> Dict[str, float]:
    y, m, d = (int(x) for x in date.split("-"))
    start = (_date(y, m, d) - timedelta(days=20)).isoformat()
    rows = execute_query(
        f"SELECT trade_date, concept_code, close_idx FROM {concept_index_table()} "
        "WHERE trade_date >= %s AND trade_date <= %s AND close_idx > 0",
        (start, date))
    if not rows:
        return {}
    df = pd.DataFrame.from_records(rows)
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["close_idx"] = pd.to_numeric(df["close_idx"], errors="coerce")
    panel = df.pivot(index="trade_date", columns="concept_code",
                     values="close_idx").sort_index()
    if date not in panel.index:
        return {}
    ret5 = panel / panel.shift(5) - 1
    row = ret5.loc[date].dropna()
    return {str(k): float(v) for k, v in row.items()}


def compute_risk_frame(date: str) -> pd.DataFrame:
    """计算当日全部概念的风险分, 供展示与三分写入复用."""
    # 阶段列随口径: 11 档下取 stage_v2 的 stage(中位缩量/冰点/高潮…),
    # 否则取 base 的人工规则六档。数值特征仍取 base。
    if is_hmm():
        rows = execute_query(
            f"""
            SELECT s.entity_key, s.entity_name, sv.stage AS stage, s.member_count,
                   s.sentiment_score, s.crowding_pct, s.breadth_up_ratio,
                   s.inputs->>'breadth_pct' AS breadth_pct,
                   s.inputs->>'break_pct' AS break_pct
            FROM {state_table()} s
            LEFT JOIN trade_rotation_state_stage_v2 sv
              ON sv.trade_date = s.trade_date AND sv.entity_key = s.entity_key
             AND sv.entity_type = s.entity_type AND sv.state_version = %s
            WHERE s.trade_date = %s AND s.entity_type = 'concept'
            """, (STATE_VERSION, date))
    else:
        rows = execute_query(
            f"""
            SELECT s.entity_key, s.entity_name, s.stage, s.member_count,
                   s.sentiment_score, s.crowding_pct, s.breadth_up_ratio,
                   s.inputs->>'breadth_pct' AS breadth_pct,
                   s.inputs->>'break_pct' AS break_pct
            FROM {state_table()} s
            WHERE s.trade_date = %s AND s.entity_type = 'concept'
            """, (date,))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["entity_key"] = df["entity_key"].astype(str)
    for c in ("sentiment_score", "crowding_pct", "breadth_up_ratio",
              "breadth_pct", "break_pct"):
        df[c] = pd.to_numeric(df[c], errors="coerce")

    ret5 = _load_ret5(date)
    df["ret5"] = df["entity_key"].map(ret5)

    df["p_ret5"] = df["ret5"].rank(pct=True)
    df["p_breadth"] = df["breadth_up_ratio"].rank(pct=True)
    df["c_heat"] = df["sentiment_score"].fillna(0.5)
    df["c_crowd"] = df["crowding_pct"].fillna(0.5)
    df["c_break"] = df["break_pct"].fillna(0.5)
    df["c_div"] = (df["p_ret5"].fillna(0.5) - df["p_breadth"].fillna(0.5)).clip(lower=0)
    # 阶段风险权重: 6 档用 ebb/climax; 11 档不能沿用(ebb 在 11 档不存在,
    # 会把整个阶段分量静默算成 0) —— 按语义映射: 中位缩量=退潮中继(1.0)、
    # 冰点=已跌透但仍在低位(0.85)、滞涨/横盘/冲高=高位钝化(0.6~0.65)、高潮(0.55)。
    if is_hmm():
        _stage_w = {"mid_shrink": 1.0, "ice": 0.85, "high_stall": 0.65,
                    "high_spike": 0.6, "high_flat": 0.6, "climax": 0.55}
    else:
        _stage_w = {"ebb": 1.0, "climax": 0.55}
    df["c_stage"] = df["stage"].map(_stage_w).fillna(0.0)

    df["risk_score"] = (WEIGHTS["heat"] * df["c_heat"]
                        + WEIGHTS["crowd"] * df["c_crowd"]
                        + WEIGHTS["divergence"] * df["c_div"]
                        + WEIGHTS["break"] * df["c_break"]
                        + WEIGHTS["stage"] * df["c_stage"]) * 100
    # 分位方向与其余两轴一致: 分数越高, 分位越大; 之前 ascending=False 导致
    # risk_pct 实际是"安全分位", 使三轴相关的 Risk 方向整体反转。
    df["risk_pct"] = df["risk_score"].rank(ascending=True, pct=True)
    df["risk_rank"] = df["risk_score"].rank(ascending=False, method="min").astype(int)
    return df


def build_risk_score_report(date: Optional[str] = None,
                            top_n: int = 15) -> Dict[str, Any]:
    if date is None:
        rows = execute_query(
            f"SELECT MAX(trade_date) AS d FROM {state_table()} "
            "WHERE entity_type = 'concept'")
        date = str(rows[0]["d"])[:10] if rows and rows[0]["d"] else None
    if not date:
        return {"ok": False, "message": "尚无状态数据"}

    df = compute_risk_frame(date)
    if df.empty:
        return {"ok": False, "message": "该日期无状态数据"}

    top = df.sort_values("risk_score", ascending=False).head(top_n)
    top_rows: List[Dict[str, Any]] = []
    for r in top.itertuples():
        pct = float(r.risk_pct)
        top_rows.append({
            "concept_code": str(r.entity_key),
            "concept_name": r.entity_name,
            "stage": r.stage,
            "risk_score": round(float(r.risk_score), 2),
            "risk_pct": round(pct, 4),
            "risk_rank": int(r.risk_rank),
            "bucket": ("前10%" if pct >= 0.90 else
                       "10-20%" if pct >= 0.80 else
                       "20-50%" if pct >= 0.50 else "后50%"),
            "parts": {
                "heat": round(float(r.c_heat), 3),
                "crowd": round(float(r.c_crowd), 3),
                "divergence": round(float(r.c_div), 3),
                "break": round(float(r.c_break), 3),
                "stage": round(float(r.c_stage), 3),
            },
        })
    top10 = df[df["risk_pct"] >= 0.90]
    return {
        "ok": True, "date": date, "rows": int(len(df)),
        "weights": WEIGHTS,
        "summary": {
            "risk_score_mean": round(float(df["risk_score"].mean()), 2),
            "risk_score_median": round(float(df["risk_score"].median()), 2),
            "top10_mean": round(float(top10["risk_score"].mean()), 2) if len(top10) else None,
            "stage_climax_ebb": int((df["c_stage"] > 0).sum()),
        },
        "top": top_rows,
        "note": "只读风险排序, 不是概率; B3 双窗 AUC 0.686/0.646",
    }
