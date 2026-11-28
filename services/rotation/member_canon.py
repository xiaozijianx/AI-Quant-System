# -*- coding: utf-8 -*-
"""R4.7 C0: 统一成员口径加载器.

唯一口径:
- 版本 m3_v1 的软权重;
- weight >= 0.25;
- 概念有效成员数 >= 10;
- 快照取不晚于目标日的最近周节点, 首个节点之前用首个节点前推并标记。

原始成员 concept_stock_tag 只允许用于 concept_daily_full 与审计,
生产评分、状态、事件、ML 一律通过本模块取成员。
"""
from __future__ import annotations

from bisect import bisect_right
from typing import Dict, Iterable, List, Optional

import pandas as pd

from services.rotation.rotation_core import execute_query

TAU = 0.25
MIN_MEMBERS = 10
NODE_VERSION = "m3_v1"
MEMBER_VIEW = "concept_member_set_v1"


def snapshot_dates(end_date: Optional[str] = None) -> List[str]:
    """返回成员视图的全部周节点日期, 升序."""
    sql = f"SELECT DISTINCT trade_date FROM {MEMBER_VIEW}"
    params: tuple = ()
    if end_date:
        sql += " WHERE trade_date <= %s"
        params = (end_date,)
    rows = execute_query(sql + " ORDER BY trade_date", params)
    return [str(r["trade_date"])[:10] for r in rows]


def snapshot_for(target_date: str, snaps: Optional[List[str]] = None) -> Optional[str]:
    """目标日对应的成员快照日: 最近不晚于目标日; 早于首节点时用首节点."""
    dates = snaps if snaps is not None else snapshot_dates()
    if not dates:
        return None
    i = bisect_right(dates, target_date)
    return dates[i - 1] if i else dates[0]


def _load_snapshot(snapshot: str) -> pd.DataFrame:
    rows = execute_query(
        f"""
        SELECT trade_date, concept_code, stock_code, weight
        FROM {MEMBER_VIEW}
        WHERE trade_date = %s
        """,
        (snapshot,),
    )
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["stock_code"] = df["stock_code"].astype(str)
    df["weight"] = pd.to_numeric(df["weight"], errors="coerce")
    df = df[df["weight"].notna() & (df["weight"] >= TAU)].reset_index(drop=True)
    return df


def _filter_min(df: pd.DataFrame, min_members: Optional[int]) -> pd.DataFrame:
    if df.empty or not min_members:
        return df
    counts = df.groupby("concept_code")["stock_code"].transform("count")
    return df[counts >= min_members].reset_index(drop=True)


def load_members(target_date: str, min_members: Optional[int] = MIN_MEMBERS,
                 snaps: Optional[List[str]] = None) -> pd.DataFrame:
    """读取目标日的 E(t).

    返回列: concept_code, stock_code, weight, snapshot_date, is_backfilled。
    min_members=None 时不做成员数下限过滤, 用于审计。
    """
    snapshot = snapshot_for(target_date, snaps)
    if not snapshot:
        return pd.DataFrame(columns=["concept_code", "stock_code", "weight",
                                     "snapshot_date", "is_backfilled"])
    df = _load_snapshot(snapshot)
    df = _filter_min(df, min_members)
    if df.empty:
        return df
    df["snapshot_date"] = snapshot
    df["is_backfilled"] = snapshot > target_date
    return df[["concept_code", "stock_code", "weight",
               "snapshot_date", "is_backfilled"]]


def load_member_sets(dates: Iterable[str],
                     min_members: Optional[int] = MIN_MEMBERS) -> Dict[str, pd.DataFrame]:
    """批量读取多个目标日的 E(t), 返回 {trade_date: DataFrame}."""
    targets = sorted({str(d)[:10] for d in dates})
    if not targets:
        return {}
    snaps = snapshot_dates()
    if not snaps:
        return {}
    mapping = {d: snapshot_for(d, snaps) for d in targets}
    used = sorted({s for s in mapping.values() if s})
    placeholders = ",".join("%s" for _ in used)
    rows = execute_query(
        f"""
        SELECT trade_date, concept_code, stock_code, weight
        FROM {MEMBER_VIEW}
        WHERE trade_date IN ({placeholders})
        """,
        tuple(used),
    )
    raw = pd.DataFrame.from_records(rows)
    if raw.empty:
        return {}
    raw["trade_date"] = raw["trade_date"].astype(str).str[:10]
    raw["concept_code"] = raw["concept_code"].astype(str)
    raw["stock_code"] = raw["stock_code"].astype(str)
    raw["weight"] = pd.to_numeric(raw["weight"], errors="coerce")
    raw = raw[raw["weight"].notna() & (raw["weight"] >= TAU)]

    out: Dict[str, pd.DataFrame] = {}
    for target, snapshot in mapping.items():
        if not snapshot:
            continue
        df = raw[raw["trade_date"] == snapshot].copy()
        df = _filter_min(df, min_members)
        if df.empty:
            continue
        df["snapshot_date"] = snapshot
        df["is_backfilled"] = snapshot > target
        out[target] = df[["concept_code", "stock_code", "weight",
                          "snapshot_date", "is_backfilled"]].reset_index(drop=True)
    return out


def member_counts(df: pd.DataFrame) -> pd.Series:
    """按概念统计有效成员数."""
    if df.empty:
        return pd.Series(dtype="int64")
    return df.groupby("concept_code")["stock_code"].nunique()


def valid_concepts(df: pd.DataFrame, min_members: int = MIN_MEMBERS) -> set:
    """返回满足成员数下限的概念集合."""
    counts = member_counts(df)
    return set(counts[counts >= min_members].index)
