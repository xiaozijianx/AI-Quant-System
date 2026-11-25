# -*- coding: utf-8 -*-
"""B1 复合状态定义与落库.

结构轴来自 state_v2 的确认阶段 (含 raw / pending);
趋势轴用统一分 S 的 3 日 trailing 平滑后取 70/40;
方向沿用 rotation 表的 trend_state。

输出 12 个 B1 标签, 结构只作为分项, 不再单独承担共用状态。
只写独立表 trade_rotation_state_b1, 不修改 state_base / stage_v2 / 主口径。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from services.rotation.rotation_core import execute_query, get_connection
from services.rotation.table_router import rotation_table

STAGES = ("ice", "ebb", "diverge", "ferment", "advance", "climax")
B1_LABELS = (
    "ice", "ebb", "diverge", "ferment", "advance", "climax",
    "领先未扩散", "结构退潮·趋势未弱", "弱分歧",
    "结构发酵·趋势不跟", "结构强·趋势弱", "结构高潮·趋势背离",
)
BANDS = ("weak", "mid", "strong")


def _b1_label(stage: str, band: str, tdir: str) -> str:
    """单行 B1 标签: 结构阶段 + 趋势档 + 方向."""
    if stage not in STAGES:
        return "unknown"
    if stage == "ice":
        return "ice" if band == "weak" else "领先未扩散"
    if stage == "ebb":
        return "ebb" if (band == "weak" or tdir == "down") else "结构退潮·趋势未弱"
    if stage == "diverge":
        return "弱分歧" if band == "weak" else "diverge"
    if stage == "ferment":
        return "ferment" if (band in ("mid", "strong") and tdir == "up") \
            else "结构发酵·趋势不跟"
    if stage == "advance":
        return "advance" if band == "strong" else "结构强·趋势弱"
    if stage == "climax":
        return "climax" if band == "strong" else "结构高潮·趋势背离"
    return "unknown"


def _load(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        f"""
        SELECT v.trade_date, v.entity_key AS concept_code, v.entity_name,
               v.stage, v.stage_raw, v.stage_pending, v.stage_days,
               r.unified_score, r.trend_state
        FROM trade_rotation_state_stage_v2 v
        LEFT JOIN {rotation_table()} r
          ON r.trade_date = v.trade_date AND r.concept_code = v.entity_key
        WHERE v.state_version = 'state_v2' AND v.entity_type = 'concept'
          AND v.trade_date BETWEEN %s AND %s
        ORDER BY v.entity_key, v.trade_date
        """, (start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    for c in ("unified_score", "stage_days"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    for c in ("stage", "stage_raw", "stage_pending"):
        df[c] = df[c].astype(str).replace({"None": "unknown", "nan": "unknown"})
    return df


def compute_labels(df: pd.DataFrame) -> pd.DataFrame:
    """在已加载的数据上计算 B1 状态; 不改动入参."""
    df = df.sort_values(["concept_code", "trade_date"]).copy()
    g = df.groupby("concept_code", sort=False)
    df["score_smooth"] = g["unified_score"].transform(
        lambda s: s.rolling(3, min_periods=1).mean())
    df["trend_band"] = "mid"
    df.loc[df["score_smooth"] < 40, "trend_band"] = "weak"
    df.loc[df["score_smooth"] >= 70, "trend_band"] = "strong"
    df.loc[df["score_smooth"].isna(), "trend_band"] = "unknown"

    trend = df["trend_state"].fillna("").astype(str)
    df["trend_dir"] = np.select(
        [trend.isin(["leading", "improving"]),
         trend.isin(["weakening", "lagging"])],
        ["up", "down"], default="flat")

    df["state_b1"] = [
        _b1_label(s, b, d) for s, b, d in
        zip(df["stage"], df["trend_band"], df["trend_dir"])]
    df["state_b1_raw"] = [
        _b1_label(s, b, d) for s, b, d in
        zip(df["stage_raw"], df["trend_band"], df["trend_dir"])]
    df["state_b1_pending"] = [
        _b1_label(s, b, d) if s in STAGES else None
        for s, b, d in
        zip(df["stage_pending"], df["trend_band"], df["trend_dir"])]

    flag = df.groupby("concept_code", sort=False)["state_b1"].transform(
        lambda s: (s != s.shift()).cumsum())
    df["days"] = df.groupby(["concept_code", flag], sort=False).cumcount() + 1
    return df


def persist_b1(start: str, end: str, version: str = "state_b1",
               table: str = "trade_rotation_state_b1") -> Dict[str, Any]:
    """全量重算区间并写入独立 B1 状态表."""
    from psycopg2.extras import execute_values

    df = _load(start, end)
    if df.empty:
        return {"ok": False, "message": "区间无 state_v2 数据"}
    df = compute_labels(df)

    base = Path(__file__).resolve().parent.parent.parent / "scripts" / "sql"
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute((base / "rotation_state_b1_schema.sql").read_text(
                encoding="utf-8"))
            cur.execute(
                f"DELETE FROM {table} WHERE state_version = %s "
                "AND trade_date BETWEEN %s AND %s", (version, start, end))
            params = []
            for r in df.itertuples():
                pending = getattr(r, "state_b1_pending", None)
                if pending is None or (isinstance(pending, float)
                                       and np.isnan(pending)):
                    pending = None
                params.append((
                    r.trade_date, "concept", r.concept_code, r.entity_name,
                    version, r.stage, r.trend_band, r.trend_dir,
                    r.state_b1, r.state_b1_raw, pending, int(r.days),
                    None if pd.isna(r.unified_score) else float(r.unified_score),
                    None if pd.isna(r.score_smooth) else float(r.score_smooth),
                ))
            if params:
                execute_values(cur, f"""
                    INSERT INTO {table}
                    (trade_date, entity_type, entity_key, entity_name,
                     state_version, structure, trend_band, trend_dir,
                     state_b1, state_b1_raw, state_b1_pending, days,
                     score, score_smooth)
                    VALUES %s
                    ON CONFLICT (trade_date, entity_type, entity_key,
                                 state_version)
                    DO UPDATE SET structure = EXCLUDED.structure,
                                  trend_band = EXCLUDED.trend_band,
                                  trend_dir = EXCLUDED.trend_dir,
                                  state_b1 = EXCLUDED.state_b1,
                                  state_b1_raw = EXCLUDED.state_b1_raw,
                                  state_b1_pending = EXCLUDED.state_b1_pending,
                                  days = EXCLUDED.days,
                                  score = EXCLUDED.score,
                                  score_smooth = EXCLUDED.score_smooth,
                                  entity_name = EXCLUDED.entity_name,
                                  updated_at = NOW()
                """, params, page_size=2000)
        conn.commit()
    finally:
        conn.close()

    dist = df["state_b1"].value_counts().to_dict()
    pending = df["state_b1_pending"].notna().sum()
    return {
        "ok": True, "version": version, "start": start, "end": end,
        "rows": int(len(df)), "dates": int(df["trade_date"].nunique()),
        "distribution": {k: int(v) for k, v in dist.items()},
        "pending_rows": int(pending),
        "pending_share": round(float(pending / len(df)), 4),
        "structure_agreement": round(float(
            (df["state_b1"].map(
                lambda x: "unknown" if x == "unknown" else
                ("ice" if x in ("ice", "领先未扩散") else
                 ("ebb" if x in ("ebb", "结构退潮·趋势未弱") else
                  ("diverge" if x in ("diverge", "弱分歧") else
                   ("ferment" if x in ("ferment", "结构发酵·趋势不跟") else
                    ("advance" if x in ("advance", "结构强·趋势弱") else
                     "climax"))))))
            == df["stage"]).mean()), 4),
    }
