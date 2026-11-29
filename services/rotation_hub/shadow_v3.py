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


