# -*- coding: utf-8 -*-
"""civ3 影子支线: 同页对照 v2/v3 轮动与状态 (备用对照, 非生产线).

只读查询两套独立表, 不改任何环境开关、不写生产表、不影响统一分与排序。
前推段照常展示, 仅用 is_backfilled 标识。

注意: 生产口径已于 R4.7 切到 v3, v2 表停止日常更新, 因此该对照在 v3 起算日之后
会返回 ok=False, 概览页对应卡片自动隐藏; 需要对照历史时先补 v2 表再启用。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

import pandas as pd

from services.rotation.member_canon import snapshot_dates
from services.rotation.rotation_core import execute_query

V2_ROTATION = "trade_concept_rotation_daily"
V3_ROTATION = "trade_concept_rotation_daily_v3"
V2_STATE = "trade_rotation_state_daily"
V3_STATE = "trade_rotation_state_base"
TOP_N = 10


def _load_rotation(table: str, date: str) -> pd.DataFrame:
    rows = execute_query(
        f"""
        SELECT trade_date, concept_code, concept_name, unified_score,
               unified_rank, strength_pct, trend_state
        FROM {table}
        WHERE trade_date = %s
        """, (date,))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["concept_code"] = df["concept_code"].astype(str)
    for c in ("unified_score", "unified_rank", "strength_pct"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df


def _load_stage(table: str, date: str) -> Dict[str, Dict[str, Any]]:
    rows = execute_query(
        f"""
        SELECT entity_key AS concept_code, stage, member_count
        FROM {table}
        WHERE trade_date = %s AND entity_type = 'concept'
        """, (date,))
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        out[str(r["concept_code"])] = {
            "stage": str(r["stage"]) if r.get("stage") else None,
            "member_count": int(r["member_count"]) if r.get("member_count") else 0,
        }
    return out


def _stage_counts(stage_map: Dict[str, Dict[str, Any]]) -> Dict[str, int]:
    counts: Dict[str, int] = {}
    for v in stage_map.values():
        k = v.get("stage") or "none"
        counts[k] = counts.get(k, 0) + 1
    return dict(sorted(counts.items(), key=lambda x: -x[1]))


def build_v3_shadow(date: str) -> Dict[str, Any]:
    """v2/v3 同页对照已下线(2026-11-29 单一口径)。

    原因: 对照读 `trade_rotation_state_base.stage`(六档), P3 已删该列;
    且 v2 轮动表早已停更, 这张卡只在"两表都有数据"的老日期才算出结果,
    在 11 档口径下也没有对照意义。保留函数名与返回结构, 前端照旧隐藏。
    """
    return {"ok": False, "date": date,
            "message": "v2/v3 对照已随单一口径下线"}


def _unused_build_v3_shadow(date: str) -> Dict[str, Any]:
    """返回 v2/v3 的覆盖、统一分相关、阶段分布与 v3 Top10 对照."""
    first_node = (snapshot_dates() or [None])[0]
    is_backfilled = bool(first_node and date < first_node)

    v2 = _load_rotation(V2_ROTATION, date)
    v3 = _load_rotation(V3_ROTATION, date)
    if v2.empty or v3.empty:
        return {"ok": False, "date": date, "message": "轮动表缺少当日数据"}
    st2 = _load_stage(V2_STATE, date)
    st3 = _load_stage(V3_STATE, date)

    merged = v3[["concept_code", "unified_score", "unified_rank", "concept_name"]] \
        .merge(v2[["concept_code", "unified_score", "unified_rank"]],
               on="concept_code", how="inner", suffixes=("_v3", "_v2"))
    corr = None
    if len(merged) >= 5:
        corr = float(merged["unified_score_v3"].rank()
                     .corr(merged["unified_score_v2"].rank()))

    merged["v3_stage"] = merged["concept_code"].map(
        lambda c: (st3.get(c) or {}).get("stage"))
    merged["member_count"] = merged["concept_code"].map(
        lambda c: (st3.get(c) or {}).get("member_count", 0))
    merged["rank_delta"] = (merged["unified_rank_v2"]
                            - merged["unified_rank_v3"])

    top = merged.sort_values("unified_score_v3", ascending=False).head(TOP_N)
    items: List[Dict[str, Any]] = [{
        "concept_code": str(r.concept_code),
        "concept_name": r.concept_name,
        "v3_rank": None if pd.isna(r.unified_rank_v3) else int(r.unified_rank_v3),
        "v2_rank": None if pd.isna(r.unified_rank_v2) else int(r.unified_rank_v2),
        "rank_delta": None if pd.isna(r.rank_delta) else int(r.rank_delta),
        "stage": r.v3_stage,
        "member_count": int(r.member_count or 0),
    } for r in top.itertuples()]

    return {
        "ok": True,
        "date": date,
        "is_backfilled": is_backfilled,
        "first_node": first_node,
        "v2": {"table": V2_ROTATION, "concepts": int(len(v2)),
               "stage_counts": _stage_counts(st2)},
        "v3": {"table": V3_ROTATION, "concepts": int(len(v3)),
               "stage_counts": _stage_counts(st3)},
        "overlap": int(len(merged)),
        "rank_corr": None if corr is None else round(corr, 4),
        "top": items,
        "note": ("前推段: 成员用首个快照外推, 照常参与计算"
                 if is_backfilled else "真实成分段"),
    }
