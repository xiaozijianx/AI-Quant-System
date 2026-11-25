# -*- coding: utf-8 -*-
"""Q5a 强度方向: 统一分 strength_pct 自身的变化.

方向 = strength_pct(t) - strength_pct(t-3), 同口径同尺度, 不改变排序。
"""
from __future__ import annotations

from typing import Any, Dict

import pandas as pd

from services.rotation.rotation_core import execute_query

UP = 0.05
DOWN = -0.05
LAG = 3


def compute(date: str) -> Dict[str, Dict[str, Any]]:
    """返回 {concept_code: {direction, diff}}; direction 为 up/flat/down."""
    rows = execute_query(
        """
        SELECT trade_date::text AS d, concept_code, strength_pct
        FROM rotation_score_daily
        WHERE trade_date IN (
            SELECT DISTINCT trade_date FROM rotation_score_daily
            WHERE trade_date <= %s ORDER BY trade_date DESC LIMIT %s)
        """, (date, LAG + 1))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return {}
    df["d"] = df["d"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["strength_pct"] = pd.to_numeric(df["strength_pct"], errors="coerce")
    df = df.sort_values(["concept_code", "d"])
    g = df.groupby("concept_code", sort=False)
    df["prev"] = g["strength_pct"].shift(LAG)
    last = df[df["d"] == date]
    out: Dict[str, Dict[str, Any]] = {}
    for r in last.itertuples():
        if pd.isna(r.strength_pct) or pd.isna(r.prev):
            continue
        diff = float(r.strength_pct - r.prev)
        direction = "up" if diff >= UP else ("down" if diff <= DOWN else "flat")
        out[str(r.concept_code)] = {"direction": direction,
                                    "diff": round(diff, 4)}
    return out
