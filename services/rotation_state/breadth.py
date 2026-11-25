# -*- coding: utf-8 -*-
"""概念广度: 按每日成员快照 + 个股前复权日线计算.

breadth_up_ratio    当日上涨成员数 / 有前收盘的成员数
breadth_ma20_ratio  收盘高于 MA20 的成员数 / 有 MA20 的成员数
breadth_coverage    当日有行情的成员数 / 快照成员数
"""
from __future__ import annotations

from datetime import date as _date
from datetime import timedelta
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from services.rotation.member_canon import load_member_sets
from services.rotation.rotation_core import execute_query

_MA_WINDOW = 20
_LOOKBACK_BUFFER_DAYS = 45


def _load_close_panel(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT stock_code, trade_date, close_price
        FROM trade_stock_daily
        WHERE trade_date >= %s AND trade_date <= %s
          AND close_price IS NOT NULL
        """,
        (start, end),
    )
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    df["trade_date"] = pd.to_datetime(df["trade_date"])
    df["close_price"] = pd.to_numeric(df["close_price"], errors="coerce")
    return df.pivot(index="trade_date", columns="stock_code", values="close_price").sort_index()


def compute_concept_breadth(dates: List[str]) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """返回 {(trade_date, concept_code): 广度指标}."""
    target_dates = sorted(str(d) for d in dates)
    if not target_dates:
        return {}
    end = target_dates[-1]
    y, m, d = (int(x) for x in target_dates[0].split("-"))
    start = (_date(y, m, d) - timedelta(days=_LOOKBACK_BUFFER_DAYS)).isoformat()

    close_panel = _load_close_panel(start, end)
    if close_panel.empty:
        return {}
    # 统一成员口径: m3_v1, weight>=0.25, 成员数>=10, 首节点前推
    member_sets = load_member_sets(target_dates)

    prev_close = close_panel.shift(1)
    ma20 = close_panel.rolling(_MA_WINDOW).mean()
    up = (close_panel > prev_close) & close_panel.notna() & prev_close.notna()
    above = (close_panel > ma20) & close_panel.notna() & ma20.notna()

    out: Dict[Tuple[str, str], Dict[str, Any]] = {}
    for target in target_dates:
        ts = pd.Timestamp(target)
        if ts not in close_panel.index:
            continue
        members = member_sets.get(target)
        if members is None or members.empty:
            continue
        snapshot = str(members["snapshot_date"].iloc[0])
        is_backfilled = bool(members["is_backfilled"].iloc[0])

        codes = members["stock_code"].tolist()
        close_row = close_panel.loc[ts].reindex(codes)
        up_row = up.loc[ts].reindex(codes).fillna(False)
        above_row = above.loc[ts].reindex(codes).fillna(False)
        prev_row = prev_close.loc[ts].reindex(codes)
        ma_row = ma20.loc[ts].reindex(codes)

        df = members.copy()
        df["w"] = pd.to_numeric(df["weight"], errors="coerce").fillna(0.0)
        df["has_close"] = close_row.notna().values
        df["has_prev"] = prev_row.notna().values
        df["up"] = up_row.astype(bool).values
        df["has_ma20"] = ma_row.notna().values
        df["above"] = above_row.astype(bool).values
        df["up_w"] = df["w"] * df["up"]
        df["prev_w"] = df["w"] * df["has_prev"]
        df["above_w"] = df["w"] * df["above"]
        df["ma_w"] = df["w"] * df["has_ma20"]

        grouped = df.groupby("concept_code").agg(
            member_count=("stock_code", "nunique"),
            data_count=("has_close", "sum"),
            ret_w=("prev_w", "sum"),
            up_w=("up_w", "sum"),
            ma_w=("ma_w", "sum"),
            above_w=("above_w", "sum"),
        )
        lag_days = (ts - pd.Timestamp(snapshot)).days
        for code, r in grouped.iterrows():
            member_count = int(r["member_count"])
            data_count = int(r["data_count"])
            ret_w = float(r["ret_w"])
            ma_w = float(r["ma_w"])
            coverage = data_count / member_count if member_count else None
            up_ratio = float(r["up_w"]) / ret_w if ret_w > 0 else None
            ma20_ratio = float(r["above_w"]) / ma_w if ma_w > 0 else None
            out[(target, str(code))] = {
                "breadth_up_ratio": round(up_ratio, 6) if up_ratio is not None else None,
                "breadth_ma20_ratio": round(ma20_ratio, 6) if ma20_ratio is not None else None,
                "breadth_coverage": round(coverage, 6) if coverage is not None else None,
                "breadth_member_count": member_count,
                "breadth_data_count": data_count,
                "breadth_snapshot_date": snapshot,
                "breadth_snapshot_lag_days": lag_days,
                "breadth_is_backfilled": is_backfilled,
            }
    return out
