# -*- coding: utf-8 -*-
"""R2 状态重建影子层: 强度 x 趋势二维状态.

只写 trade_rotation_state_daily_v2, 不碰生产表, 不改统一分与事件。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd
from psycopg2.extras import execute_values

from services.rotation.rotation_core import (
    concept_index_table,
    execute_query,
    get_connection,
)
from services.rotation_state.versions import PROD_VERSION

STATE_VERSION = PROD_VERSION
FORMAL_START = "2026-08-03"
BAND_LOW_Q = 0.33
BAND_HIGH_Q = 0.67
# 退潮最短停留: 由 R1 的 G1.5 (ebb 平均持续 >=4 日) 直接推导, 不扫描参数
MIN_DWELL = {"ebb": 4}

_BAND_LABEL = {"low": "低", "mid": "中", "high": "高"}
_AXIS_LABEL = {"up": "向上", "flat": "走平", "down": "向下"}
# 网格格的中性描述名: 不用 v1 的极值语义 (ebb/ice/climax 留给事件层)
_CELL_LABEL = {
    ("high", "up"): "强势上行",
    ("high", "flat"): "高位走平",
    ("high", "down"): "高位回落",
    ("mid", "up"): "中强上行",
    ("mid", "flat"): "中性",
    ("mid", "down"): "中位回落",
    ("low", "up"): "低位修复",
    ("low", "flat"): "低位走平",
    ("low", "down"): "低位下行",
}

_INSERT_SQL = """
INSERT INTO trade_rotation_state_daily_v2
    (trade_date, entity_type, entity_key, entity_name, member_count,
     limit_up_count, new_first_board, highest_board, promotion_rate,
     break_count, sentiment_score, stage, stage_label, stage_reason, stage_days,
     crowding_pct, breadth_up_ratio, breadth_ma20_ratio, breadth_coverage,
     state_score, strength_band, trend_axis, state_version)
VALUES %s
ON CONFLICT (trade_date, entity_type, entity_key, state_version) DO UPDATE SET
    entity_name       = EXCLUDED.entity_name,
    member_count      = EXCLUDED.member_count,
    limit_up_count    = EXCLUDED.limit_up_count,
    new_first_board   = EXCLUDED.new_first_board,
    highest_board     = EXCLUDED.highest_board,
    promotion_rate    = EXCLUDED.promotion_rate,
    break_count       = EXCLUDED.break_count,
    sentiment_score   = EXCLUDED.sentiment_score,
    stage             = EXCLUDED.stage,
    stage_label       = EXCLUDED.stage_label,
    stage_reason      = EXCLUDED.stage_reason,
    stage_days        = EXCLUDED.stage_days,
    crowding_pct      = EXCLUDED.crowding_pct,
    breadth_up_ratio  = EXCLUDED.breadth_up_ratio,
    breadth_ma20_ratio = EXCLUDED.breadth_ma20_ratio,
    breadth_coverage  = EXCLUDED.breadth_coverage,
    state_score       = EXCLUDED.state_score,
    strength_band     = EXCLUDED.strength_band,
    trend_axis        = EXCLUDED.trend_axis,
    updated_at        = NOW()
"""


def ensure_table() -> None:
    """建影子表 (幂等)."""
    sql_path = Path(__file__).resolve().parent.parent.parent / "scripts" / "sql" / "rotation_state_v2_schema.sql"
    sql = sql_path.read_text(encoding="utf-8")
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(sql)
        conn.commit()
    finally:
        conn.close()


def _load(start: str, end: str) -> pd.DataFrame:
    """读取生产状态行 + 概念涨跌幅, 作为影子计算的唯一输入."""
    idx = concept_index_table()
    rows = execute_query(
        f"""
        SELECT s.trade_date, s.entity_key, s.entity_name, s.member_count,
               s.limit_up_count, s.new_first_board, s.highest_board,
               s.promotion_rate, s.break_count, s.sentiment_score,
               s.stage AS stage_v1, s.stage_days AS stage_days_v1,
               s.crowding_pct, s.breadth_up_ratio, s.breadth_ma20_ratio,
               s.breadth_coverage, s.state_score,
               s.inputs->>'trend_state' AS trend_state,
               s.inputs->>'heat_pct' AS heat_pct,
               s.inputs->>'breadth_pct' AS breadth_pct,
               s.inputs->>'leader_pct' AS leader_pct,
               s.inputs->>'trend_score' AS trend_score,
               c.change_pct, c.close_idx
        FROM trade_rotation_state_daily s
        LEFT JOIN {idx} c
          ON c.trade_date = s.trade_date AND c.concept_code = s.entity_key
        WHERE s.entity_type = 'concept'
          AND s.trade_date >= %s AND s.trade_date <= %s
        ORDER BY s.trade_date, s.entity_key
        """,
        (start, end),
    )
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    for c in ("member_count", "limit_up_count", "new_first_board", "highest_board",
              "promotion_rate", "break_count", "sentiment_score", "stage_days_v1",
              "crowding_pct", "breadth_up_ratio", "breadth_ma20_ratio",
              "breadth_coverage", "state_score", "heat_pct", "breadth_pct",
              "leader_pct", "trend_score", "change_pct", "close_idx"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df


def _map_stage(band: str, axis: str) -> str:
    """强度 x 趋势 3x3 映射."""
    if band == "high":
        return {"up": "advance", "flat": "climax", "down": "ebb"}[axis]
    if band == "mid":
        return {"up": "ferment", "flat": "diverge", "down": "ebb"}[axis]
    return {"up": "repair", "flat": "ice", "down": "ice"}[axis]


def _drivers(row: pd.Series) -> str:
    """按 state_score 的同一组权重, 取前 2 个驱动项."""
    parts = [
        ("热度", row.get("heat_pct"), 0.40),
        ("广度", row.get("breadth_pct"), 0.25),
        ("趋势", (row.get("trend_score") / 100 if pd.notna(row.get("trend_score")) else None), 0.20),
        ("龙头", row.get("leader_pct"), 0.15),
    ]
    scored = []
    for name, value, weight in parts:
        if value is None or pd.isna(value):
            continue
        scored.append((name, float(value) * weight))
    scored.sort(key=lambda x: x[1], reverse=True)
    top = scored[:2]
    return "、".join(f"{name} {value:.2f}" for name, value in top) if top else "无"


def _apply_dwell(df: pd.DataFrame, min_dwell: Dict[str, int]) -> pd.DataFrame:
    """状态最短停留: 旧状态未满最短天数时不切换, 避免单日翻转."""
    out = df.copy()
    stage_out = pd.Series(index=out.index, dtype=object)
    label_out = pd.Series(index=out.index, dtype=object)
    days_out = pd.Series(index=out.index, dtype="int64")
    for _, g in out.groupby("entity_key", sort=False):
        current = None
        current_label = None
        held = 0
        for idx, raw, raw_label in zip(g.index, g["raw_stage"], g["raw_label"]):
            if current is None:
                current, current_label, held = raw, raw_label, 1
            elif raw == current:
                held += 1
            elif held < min_dwell.get(current, 1):
                held += 1
            else:
                current, current_label, held = raw, raw_label, 1
            stage_out.at[idx] = current
            label_out.at[idx] = current_label
            days_out.at[idx] = held
    out["stage"] = stage_out
    out["stage_label"] = label_out
    out["stage_days"] = days_out
    return out


def _compute(df: pd.DataFrame) -> pd.DataFrame:
    """生成影子状态列."""
    out = df.copy()
    score = out["state_score"]
    rank = score.groupby(out["trade_date"]).rank(method="average", pct=True)
    band = np.select(
        [rank <= BAND_LOW_Q, rank >= BAND_HIGH_Q],
        ["low", "high"],
        default="mid",
    )
    out["strength_band"] = band
    # state_score 缺失时按中强度处理, 并在说明里标注
    out.loc[score.isna(), "strength_band"] = "mid"

    trend = out["trend_state"].fillna("none")
    out["trend_axis"] = np.select(
        [trend.isin(("leading", "improving")), trend.isin(("lagging", "weakening"))],
        ["up", "down"],
        default="flat",
    )
    out["raw_stage"] = [
        _map_stage(b, a) for b, a in zip(out["strength_band"], out["trend_axis"])
    ]
    out["raw_label"] = [
        _CELL_LABEL[(b, a)]
        for b, a in zip(out["strength_band"], out["trend_axis"])
    ]

    out = out.sort_values(["entity_key", "trade_date"]).reset_index(drop=True)
    out = _apply_dwell(out, MIN_DWELL)

    reasons: List[str] = []
    for r in out.itertuples(index=False):
        band_text = _BAND_LABEL.get(r.strength_band, r.strength_band)
        axis_text = _AXIS_LABEL.get(r.trend_axis, r.trend_axis)
        score_text = "-" if pd.isna(r.state_score) else f"{float(r.state_score):.2f}"
        prefix = "state_score缺失, 按中强度处理; " if pd.isna(r.state_score) else ""
        reasons.append(
            f"{prefix}状态 {r.stage_label} / 强度 {band_text}({score_text}) / "
            f"趋势 {axis_text} / 连续 {int(r.stage_days)} 日 / "
            f"主驱动 {_drivers(pd.Series(r._asdict()))}"
        )
    out["stage_reason"] = reasons
    return out


def _save(df: pd.DataFrame) -> int:
    """写入影子表, 返回写入行数."""
    rows = [
        (
            r.trade_date, "concept", r.entity_key, r.entity_name,
            None if pd.isna(r.member_count) else int(r.member_count),
            None if pd.isna(r.limit_up_count) else int(r.limit_up_count),
            None if pd.isna(r.new_first_board) else int(r.new_first_board),
            None if pd.isna(r.highest_board) else int(r.highest_board),
            None if pd.isna(r.promotion_rate) else float(r.promotion_rate),
            None if pd.isna(r.break_count) else int(r.break_count),
            None if pd.isna(r.sentiment_score) else float(r.sentiment_score),
            r.stage, r.stage_label, r.stage_reason, int(r.stage_days),
            None if pd.isna(r.crowding_pct) else float(r.crowding_pct),
            None if pd.isna(r.breadth_up_ratio) else float(r.breadth_up_ratio),
            None if pd.isna(r.breadth_ma20_ratio) else float(r.breadth_ma20_ratio),
            None if pd.isna(r.breadth_coverage) else float(r.breadth_coverage),
            None if pd.isna(r.state_score) else float(r.state_score),
            r.strength_band, r.trend_axis, STATE_VERSION,
        )
        for r in df.itertuples(index=False)
    ]
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            execute_values(cursor, _INSERT_SQL, rows, page_size=1000)
        conn.commit()
    finally:
        conn.close()
    return len(rows)


def _eta_by_date(df: pd.DataFrame, value_col: str) -> Optional[float]:
    """按日计算 eta^2, 只在非中性状态且每组至少 5 行时计算."""
    etas: List[float] = []
    for _, g in df.groupby("trade_date"):
        sub = g.dropna(subset=[value_col, "stage"])
        sub = sub[sub["stage"] != "diverge"]
        valid = [name for name, x in sub.groupby("stage") if len(x) >= 5]
        if len(valid) < 2:
            continue
        sub = sub[sub["stage"].isin(valid)]
        total = pd.to_numeric(sub[value_col], errors="coerce")
        ss_total = float(((total - total.mean()) ** 2).sum())
        if ss_total <= 0:
            continue
        ss_between = 0.0
        for _, x in sub.groupby("stage"):
            v = pd.to_numeric(x[value_col], errors="coerce")
            ss_between += len(v) * float((v.mean() - total.mean()) ** 2)
        etas.append(ss_between / ss_total)
    return float(np.mean(etas)) if etas else None


def _episode_stats(df: pd.DataFrame, stage: str) -> Optional[Dict[str, Any]]:
    """完整状态段长度: 只统计已结束的连续段, 末尾未结束段也计入."""
    lengths: List[int] = []
    for _, g in df.groupby("entity_key"):
        g = g.sort_values("trade_date")
        run = 0
        for s in g["stage"]:
            if s == stage:
                run += 1
            else:
                if run:
                    lengths.append(run)
                run = 0
        if run:
            lengths.append(run)
    if not lengths:
        return None
    s = pd.Series(lengths)
    return {"episodes": int(len(s)), "mean": round(float(s.mean()), 2),
            "median": float(s.median())}


def _metrics(df: pd.DataFrame) -> Dict[str, Any]:
    """单版本指标."""
    if df.empty:
        return {"rows": 0}
    d = df.sort_values(["entity_key", "trade_date"]).reset_index(drop=True)
    close = d.pivot(index="trade_date", columns="entity_key",
                    values="close_idx").sort_index()
    close = close.where(close > 0)
    fwd5 = (close.shift(-5) / close - 1).stack().rename("fwd5").reset_index()
    d = d.merge(fwd5, on=["trade_date", "entity_key"], how="left")
    d["next_stage"] = d.groupby("entity_key")["stage"].shift(-1)
    total = len(d)
    dist = d.groupby("stage").size()
    avg_days = d.groupby("stage")["stage_days"].mean()
    reach = d.groupby("stage")["entity_key"].nunique()

    prev = d.groupby("entity_key")["stage"].shift(1)
    trans = d[prev.notna() & (prev != d["stage"])].copy()
    trans["prev_stage"] = prev[prev.notna() & (prev != d["stage"])]
    counts = trans.groupby(["prev_stage", "stage"]).size().reset_index(name="n")
    transitions = [
        {"from": str(r.prev_stage), "to": str(r.stage), "n": int(r.n)}
        for r in counts.sort_values("n", ascending=False).itertuples(index=False)
    ]

    def flow(a: str, b: str) -> int:
        hit = trans[(trans["prev_stage"] == a) & (trans["stage"] == b)]
        return int(len(hit))

    forward = flow("ferment", "advance")
    backward = flow("ferment", "diverge")
    ratio = None
    if backward > 0:
        ratio = round(forward / backward, 4)
    elif forward > 0:
        ratio = float("inf")

    eta_vals = [_eta_by_date(d, c) for c in ("change_pct", "limit_up_count", "breadth_pct")]
    eta_vals = [v for v in eta_vals if v is not None]
    separation = float(np.mean(eta_vals)) if eta_vals else None

    fwd_by_stage = d.groupby("stage")["fwd5"].mean()
    ferm = d[(d["stage"] == "ferment") & d["next_stage"].isin(("advance", "diverge"))]
    ferm_out = ferm.groupby("next_stage")["fwd5"].mean()
    ebb_fwd = d.loc[d["stage"] == "ebb", "fwd5"].mean()
    label_dist = (d.groupby("stage_label").size()
                  if "stage_label" in d.columns else None)

    return {
        "rows": total,
        "dates": int(d["trade_date"].nunique()),
        "neutral_share": round(float((d["stage"] == "diverge").mean()), 4),
        "dist": {str(k): {"rows": int(v), "share": round(float(v) / total, 4)}
                 for k, v in dist.items()},
        "label_dist": {str(k): int(v) for k, v in label_dist.items()}
        if label_dist is not None else None,
        "avg_days": {str(k): round(float(v), 2) for k, v in avg_days.items()},
        "ebb_episodes": _episode_stats(d, "ebb"),
        "reach": {str(k): int(v) for k, v in reach.items()},
        "transitions": transitions,
        "forward": forward,
        "backward": backward,
        "forward_backward_ratio": ratio,
        "stage_separation": round(separation, 4) if separation is not None else None,
        "fwd5_by_stage": {str(k): round(float(v), 4)
                          for k, v in fwd_by_stage.items() if pd.notna(v)},
        "ferment_next_outcome": {str(k): {"fwd5_mean": round(float(v), 4),
                                          "n": int((ferm["next_stage"] == k).sum())}
                                 for k, v in ferm_out.items() if pd.notna(v)},
        "ebb_fwd5_mean": round(float(ebb_fwd), 4) if pd.notna(ebb_fwd) else None,
    }


def compare(v1: pd.DataFrame, v2: pd.DataFrame,
            formal_start: str = FORMAL_START) -> Dict[str, Any]:
    """同日期对比 v1 / v2."""
    v1f = v1[v1["trade_date"] >= formal_start].rename(
        columns={"stage_v1": "stage", "stage_days_v1": "stage_days"})
    v2f = v2[v2["trade_date"] >= formal_start]
    formal_v1 = _metrics(v1f)
    formal_v2 = _metrics(v2f)
    full_v1 = _metrics(v1.rename(
        columns={"stage_v1": "stage", "stage_days_v1": "stage_days"}))
    full_v2 = _metrics(v2)

    v2m = formal_v2
    checks = {
        "G1.3_neutral_le_50": bool(v2m.get("neutral_share") is not None
                                   and v2m["neutral_share"] <= 0.50),
        "G1.4_forward_ge_backward": bool(
            v2m.get("forward_backward_ratio") is not None
            and v2m["forward_backward_ratio"] >= 1.0),
        "G1.5_ebb_days_ge_4": bool(
            (v2m.get("ebb_episodes") or {}).get("mean") is not None
            and v2m["ebb_episodes"]["mean"] >= 4.0),
        "G1.2_stage_sep_ge_060": bool(
            v2m.get("stage_separation") is not None
            and v2m["stage_separation"] >= 0.60),
    }
    checks_row = dict(checks)
    checks_row["G1.5_ebb_days_ge_4"] = bool(
        v2m.get("avg_days", {}).get("ebb") is not None
        and v2m["avg_days"]["ebb"] >= 4.0)
    return {
        "start": str(v1["trade_date"].min()),
        "end": str(v1["trade_date"].max()),
        "rows": int(len(v1)),
        "formal_start": formal_start,
        "formal": {"v1": formal_v1, "v2": formal_v2},
        "full": {"v1": full_v1, "v2": full_v2},
        "checks": checks,
        "checks_row_weighted": checks_row,
        "passed": all(checks.values()),
        "passed_row_weighted": all(checks_row.values()),
    }


def build_shadow(start: Optional[str] = None, end: Optional[str] = None,
                 dry_run: bool = False) -> Dict[str, Any]:
    """构建影子状态并返回对比报告."""
    if start is None:
        start = "2026-01-26"
    if end is None:
        rows = execute_query(
            "SELECT MAX(trade_date) AS d FROM trade_rotation_state_daily "
            "WHERE entity_type = 'concept'")
        end = str(rows[0]["d"])[:10] if rows and rows[0]["d"] else None
    if end is None:
        return {"ok": False, "message": "无状态数据"}

    df = _load(start, end)
    if df.empty:
        return {"ok": False, "message": "窗口内无状态行"}
    v2 = _compute(df)
    written = 0
    if not dry_run:
        ensure_table()
        written = _save(v2)

    return {
        "ok": True,
        "start": start,
        "end": end,
        "rows": int(len(v2)),
        "written": written,
        "dry_run": dry_run,
        "compare": compare(df, v2),
    }
