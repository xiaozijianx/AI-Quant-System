# -*- coding: utf-8 -*-
"""R4.5 ML 特征 (f4): 只用 <= t 的日线信息.

在 f2 的广度/拥挤/强度/趋势之上, 补齐规模结构、量价与阶段字段。
横截面分位按当日同规模桶计算, 避免大概念与小概念直接比较。
"""
from __future__ import annotations

from datetime import date as _date
from datetime import timedelta
from typing import List

import pandas as pd

from services.rotation.rotation_core import execute_query
from services.rotation.table_router import rotation_table, state_table
from services.rotation_eval.event_eval import _load_close
from services.rotation_eval.events import _load_panel

FEATURE_VERSION = "f4"
BUFFER_DAYS = 45

BASE_FEATURES: List[str] = [
    "member_count", "limit_up_count", "new_first_board", "lianban_count",
    "break_count", "turnover_pct", "crowding_pct", "sentiment_score",
    "breadth_up_ratio", "breadth_ma20_ratio", "breadth_up_chg", "breadth_chg3",
    "strength_pct", "trend_score", "unified_score",
    "close_ret5", "close_ret20", "vol20",
    "stage_days", "stage_ferment", "trend_up",
]

RANK_FEATURES: List[str] = [
    "strength_pct_xrank", "crowding_pct_xrank", "close_ret5_xrank",
]

FEATURES: List[str] = BASE_FEATURES + RANK_FEATURES


def _flat(frame: pd.DataFrame, name: str) -> pd.DataFrame:
    s = frame.stack().rename(name).reset_index()
    s.columns = ["trade_date", "concept_code", name]
    return s


def load_features(start: str, end: str) -> pd.DataFrame:
    """构建 f3 特征面板; 含规模桶内当日横截面分位."""
    panel = _load_panel(start, end)
    if panel.empty:
        return panel
    y, m, d = (int(x) for x in start.split("-"))
    buffer_start = (_date(y, m, d) - timedelta(days=BUFFER_DAYS)).isoformat()

    rot_rows = execute_query(
        f"""
        SELECT trade_date, concept_code, unified_score, strength_pct, trend_score
        FROM {rotation_table()}
        WHERE trade_date BETWEEN %s AND %s
        """,
        (start, end),
    )
    rot = pd.DataFrame.from_records(rot_rows)
    if rot.empty:
        return pd.DataFrame()
    rot["trade_date"] = rot["trade_date"].astype(str).str[:10]
    rot["concept_code"] = rot["concept_code"].astype(str)

    st_rows = execute_query(
        f"""
        SELECT trade_date, entity_key AS concept_code, turnover_pct
        FROM {state_table()}
        WHERE trade_date BETWEEN %s AND %s AND entity_type = 'concept'
        """,
        (start, end),
    )
    st = pd.DataFrame.from_records(st_rows)
    if not st.empty:
        st["trade_date"] = st["trade_date"].astype(str).str[:10]
        st["concept_code"] = st["concept_code"].astype(str)
        rot = rot.merge(st, on=["trade_date", "concept_code"], how="left")
        rot["turnover_pct"] = pd.to_numeric(rot["turnover_pct"], errors="coerce")

    close = _load_close(buffer_start, end)
    if close.empty:
        return pd.DataFrame()
    ret1 = close.pct_change()
    ret5 = close.pct_change(5)
    ret20 = close.pct_change(20)
    vol20 = ret1.rolling(20, min_periods=10).std()
    px = _flat(ret5, "close_ret5") \
        .merge(_flat(ret20, "close_ret20"), on=["trade_date", "concept_code"], how="outer") \
        .merge(_flat(vol20, "vol20"), on=["trade_date", "concept_code"], how="outer")

    df = panel.merge(rot, on=["trade_date", "concept_code"], how="left") \
              .merge(px, on=["trade_date", "concept_code"], how="left")
    for c in ("unified_score", "strength_pct", "trend_score",
              "close_ret5", "close_ret20", "vol20"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df["stage_ferment"] = (df["stage"].astype(str) == "ferment").astype(float)
    df["trend_up"] = df["trend_state"].astype(str).isin(
        ["leading", "improving"]).astype(float)
    df["breadth_up_chg"] = df.groupby("concept_code", sort=False)["breadth_up_ratio"].diff()

    g = df.groupby(["trade_date", "size_bucket"], observed=False)
    for src, dst in (("strength_pct", "strength_pct_xrank"),
                     ("crowding_pct", "crowding_pct_xrank"),
                     ("close_ret5", "close_ret5_xrank")):
        df[dst] = g[src].rank(pct=True)
    return df
