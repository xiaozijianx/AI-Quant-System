# -*- coding: utf-8 -*-
"""P4-1 Q7 机会窗口 v2: 3 日衰减 + 事件质量 + 结构确认.

窗口: 事件日、+1、+2 个交易日, 权重 1.0 / 0.7 / 0.4。
只使用 E1 与 T1/T2, E4/B2 仍为观察事件。
质量: 事件桥 rank_pct (E1 = ppos/0.40, T1/T2 = core_ret5 事件内分位)。
输出: 每个概念在窗口内的最佳 (权重 x 质量), 以及当日截面分位。
"""
from __future__ import annotations

from typing import Any, Dict, List

import pandas as pd

from services.rotation.rotation_core import execute_query

WINDOW_WEIGHTS = (1.0, 0.7, 0.4)
GATE_TYPES = ("event_E1", "ignition")
CONFIRM_TIERS = ("burst", "rising")


def _trading_dates(end: str, days: int = 3) -> List[str]:
    rows = execute_query(
        "SELECT DISTINCT trade_date FROM trade_stock_daily "
        "WHERE trade_date <= %s ORDER BY trade_date DESC LIMIT %s",
        (end, days))
    return sorted(str(r["trade_date"])[:10] for r in rows)


def load_day(date: str) -> pd.DataFrame:
    """返回当日机会窗口 v2; 无事件时返回空表."""
    dates = _trading_dates(date, len(WINDOW_WEIGHTS))
    if not dates:
        return pd.DataFrame()
    offset = {d: len(dates) - 1 - i for i, d in enumerate(dates)}
    rows = execute_query(
        """
        SELECT trade_date::text AS d, entity_key AS concept_code,
               signal_type, rank_pct, tier
        FROM rotation_ml_signal_daily
        WHERE signal_type = ANY(%s) AND trade_date BETWEEN %s AND %s
        """, (list(GATE_TYPES), dates[0], dates[-1]))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["d"] = df["d"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    # ignition 只保留 T1/T2
    keep = (df["signal_type"] == "event_E1") | (
        (df["signal_type"] == "ignition") & df["tier"].isin(["T1", "T2"]))
    df = df[keep].copy()
    if df.empty:
        return df
    df["window_day"] = df["d"].map(offset).fillna(99).astype(int)
    df = df[df["window_day"] < len(WINDOW_WEIGHTS)]
    if df.empty:
        return df
    df["quality"] = pd.to_numeric(df["rank_pct"], errors="coerce").clip(0.0, 1.0)
    df["weight"] = df["window_day"].map(
        {i: w for i, w in enumerate(WINDOW_WEIGHTS)})
    df["raw_score"] = df["weight"] * df["quality"].fillna(0.0)
    df["source"] = df["signal_type"].map(
        {"event_E1": "E1", "ignition": "T1T2"})
    df = df.sort_values(["concept_code", "raw_score"],
                        ascending=[True, False])
    best = df.drop_duplicates("concept_code", keep="first").copy()
    best["pct"] = best["raw_score"].rank(pct=True)

    tiers = execute_query(
        """
        SELECT entity_code AS concept_code, value_text AS tier
        FROM rotation_signal_daily
        WHERE trade_date = %s AND signal_key = 'q5b_rule_day_strength'
          AND status <> 'unavailable'
        """, (date,))
    tier_map = {str(r["concept_code"]): str(r["tier"]) for r in tiers}
    best["q5b_tier"] = best["concept_code"].map(tier_map)
    best["confirmed"] = best["q5b_tier"].isin(CONFIRM_TIERS)
    return best[["concept_code", "raw_score", "pct", "window_day", "source",
                 "quality", "weight", "q5b_tier", "confirmed"]]


def as_map(date: str) -> Dict[str, Dict[str, Any]]:
    """概念 -> 机会 v2 字段, 供状态卡逐行追加信号."""
    df = load_day(date)
    if df.empty:
        return {}
    return {str(r.concept_code): {
        "raw_score": round(float(r.raw_score), 4),
        "pct": round(float(r.pct), 4),
        "window_day": int(r.window_day),
        "source": str(r.source),
        "quality": round(float(r.quality or 0.0), 4),
        "weight": float(r.weight),
        "q5b_tier": None if pd.isna(r.q5b_tier) else str(r.q5b_tier),
        "confirmed": bool(r.confirmed),
    } for r in df.itertuples()}
