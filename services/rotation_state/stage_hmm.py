# -*- coding: utf-8 -*-
"""L1 状态落表: 把 HMM 11 档写入阶段表.

复用 trade_rotation_state_stage_v2, 用 state_version='hmm11' 隔离,
不改生产链路。产出 stage / stage_label / stage_reason / stage_days / evidence,
其中 evidence 携带后验概率、稳定性、风险标记与关键特征快照。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

import pandas as pd
from psycopg2.extras import Json, execute_values

from services.rotation.rotation_core import execute_query, get_connection
from services.rotation.table_router import stage_table

STAGE_VERSION = "hmm11"

# 11 档英文键供程序判断, 中文名与 hmm_state.STATE_NAMES_11 一致
STAGE_KEYS = {
    0: "ice", 1: "low_shift", 2: "low_start", 3: "mid_shrink",
    4: "mid_diverge", 5: "mid_limit", 6: "advance", 7: "climax",
    8: "high_stall", 9: "high_flat", 10: "high_spike",
}
STAGE_LABELS = {
    0: "冰点", 1: "低位异动", 2: "低位启动", 3: "中位缩量",
    4: "中位分歧", 5: "中位涨停", 6: "主升", 7: "高潮",
    8: "高位滞涨", 9: "高位横盘", 10: "高位冲高",
}
# 换种子不变率, 实测 2026-11-25 (seed 52 vs 99, 147268 行)
STAGE_STABILITY = {
    0: 0.954, 1: 0.957, 2: 0.621, 3: 0.915, 4: 0.854, 5: 0.399,
    6: 0.464, 7: 0.989, 8: 0.788, 9: 0.953, 10: 0.000,
}
MODEL_VERSION = "hmm_state_v2"


def ensure_columns() -> None:
    """阶段表补中文名与解释列, 已存在则跳过."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"ALTER TABLE {stage_table()} "
                f"ADD COLUMN IF NOT EXISTS stage_label varchar(32)")
            cur.execute(
                f"ALTER TABLE {stage_table()} "
                f"ADD COLUMN IF NOT EXISTS stage_reason text")
        conn.commit()
    finally:
        conn.close()


def _load(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        f"""
        SELECT h.trade_date::text AS d, h.entity_key AS code,
               COALESCE(h.entity_name, b.entity_name) AS entity_name,
               h.state_id_stable, h.state_days, h.state_prob,
               h.inputs,
               b.limit_up_count, b.highest_board, b.break_count,
               b.break_ratio, b.crowding_pct, b.breadth_up_ratio
        FROM trade_rotation_state_hmm h
        LEFT JOIN trade_rotation_state_base b
          ON b.trade_date = h.trade_date
         AND b.entity_key = h.entity_key
         AND b.entity_type = 'concept'
        WHERE h.model_version = %s AND h.entity_type = 'concept'
          AND h.trade_date BETWEEN %s AND %s
        ORDER BY h.entity_key, h.trade_date
        """, (MODEL_VERSION, start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    for c in ("state_id_stable", "state_days", "limit_up_count",
              "highest_board", "break_count"):
        df[c] = pd.to_numeric(df[c], errors="coerce").fillna(0).astype(int)
    for c in ("state_prob", "break_ratio", "crowding_pct", "breadth_up_ratio"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df


def _f(v: Any, default: float = 0.0) -> float:
    if v is None:
        return default
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def _px_text(px: float) -> str:
    """价格相对多空线的偏离, 按符号给出高于/低于."""
    side = "高于" if px >= 0 else "低于"
    return f"价格{side}多空线{abs(px):.1f}%"


def _brk_text(v: Any) -> str:
    if v is None or pd.isna(v):
        return "炸板率-"
    return f"炸板率{float(v):.2f}"


def _reason(s: int, row: pd.Series) -> str:
    """按档位模板生成业务解释, 填入当日实际证据.

    只描述当日事实, 不重复档名结论, 避免个体样本与类别均值不一致时自相矛盾。
    """
    feats = row["inputs"] or {}
    p20 = _f(feats.get("ppos"))
    p60 = _f(feats.get("ppos60"))
    p250 = _f(feats.get("ppos250"))
    px = _f(feats.get("px_dev")) * 100
    lu = int(row["limit_up_count"])
    hb = int(row["highest_board"])
    brk = _brk_text(row["break_ratio"])
    wide = _f(row["breadth_up_ratio"])
    crowd = _f(row["crowding_pct"])
    turn = _f(feats.get("turn_q"))
    vol = _f(feats.get("vol_ratio"))
    pos = f"{p20:.2f}/{p60:.2f}/{p250:.2f}"

    if s == 0:
        return (f"三周期低位({pos})，涨停{lu}家，宽度{wide:.2f}，"
                f"{_px_text(px)}")
    if s == 1:
        return (f"低位有涨停({lu}家)，连板高度{hb}，"
                f"相对强弱{_f(feats.get('rs20')):+.3f}，{_px_text(px)}")
    if s == 2:
        return (f"中低位回升({pos})，涨停{lu}家，连板高度{hb}，{_px_text(px)}")
    if s == 3:
        return (f"中位缩量({pos})，涨停{lu}家，换手分位{turn:.2f}，"
                f"拥挤分位{crowd:.1f}，{_px_text(px)}")
    if s == 4:
        return (f"中位分歧({pos})，涨停{lu}家，{brk}，宽度{wide:.2f}，"
                f"{_px_text(px)}")
    if s == 5:
        return (f"中位偏上({pos})，涨停{lu}家，连板高度{hb}，{_px_text(px)}")
    if s == 6:
        return (f"三周期高位({pos})，涨停{lu}家，连板高度{hb}，"
                f"量比{vol:.2f}，{_px_text(px)}")
    if s == 7:
        return (f"三周期见顶({pos})，涨停{lu}家，最高板{hb}，"
                f"量比{vol:.2f}，{_px_text(px)}")
    if s == 8:
        return (f"短期高位但中期回落({pos})，涨停{lu}家，连板高度{hb}，"
                f"量比{vol:.2f}，{_px_text(px)}")
    if s == 9:
        return (f"高位无涨停({pos})，拥挤分位{crowd:.1f}，{brk}，"
                f"宽度{wide:.2f}，{_px_text(px)}")
    return (f"短期极顶({pos})，涨停{lu}家，连板高度{hb}，"
            f"量比{vol:.2f}，宽度{wide:.2f}，{_px_text(px)}")


def _risk_flags(s: int, row: pd.Series) -> List[str]:
    """风险标记按 11 档重映射; 断板规则保留原口径."""
    flags: List[str] = []
    if int(row["highest_board"]) >= 5:
        flags.append("high_board")
    crowd = _f(row["crowding_pct"])
    if crowd >= 0.9:
        flags.append("crowded")
    if s in (7, 10):
        flags.append("divergence")
    if s in (8, 10) or int(row["break_count"]) >= 2:
        flags.append("break_risk")
    return flags


def build(start: str, end: str) -> List[tuple]:
    df = _load(start, end)
    if df.empty:
        return []
    rows: List[tuple] = []
    for _, r in df.iterrows():
        s = int(r["state_id_stable"])
        feats = r["inputs"] or {}
        ev = {
            "state_prob": round(_f(r["state_prob"]), 4),
            "stability": STAGE_STABILITY.get(s, 0.0),
            "risk_flags": _risk_flags(s, r),
            "ppos": feats.get("ppos"),
            "ppos60": feats.get("ppos60"),
            "ppos250": feats.get("ppos250"),
            "px_dev": feats.get("px_dev"),
            "limit_up": int(r["limit_up_count"]),
            "highest_board": int(r["highest_board"]),
            "break_count": int(r["break_count"]),
            "break_ratio": None if pd.isna(r["break_ratio"]) else round(_f(r["break_ratio"]), 4),
            "crowding": None if pd.isna(r["crowding_pct"]) else round(_f(r["crowding_pct"]), 4),
            "breadth": None if pd.isna(r["breadth_up_ratio"]) else round(_f(r["breadth_up_ratio"]), 4),
        }
        rows.append((
            r["d"], "concept", r["code"], r["entity_name"],
            STAGE_VERSION, STAGE_KEYS[s], STAGE_LABELS[s],
            _reason(s, r), int(r["state_days"]), Json(ev),
        ))
    return rows


def save(rows: List[tuple], start: str, end: str) -> int:
    if not rows:
        return 0
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"DELETE FROM {stage_table()} "
                f"WHERE state_version = %s AND trade_date BETWEEN %s AND %s",
                (STAGE_VERSION, start, end))
            execute_values(
                cur,
                f"""
                INSERT INTO {stage_table()}
                    (trade_date, entity_type, entity_key, entity_name,
                     state_version, stage, stage_label, stage_reason,
                     stage_days, evidence)
                VALUES %s
                """,
                rows,
                page_size=2000,
            )
        conn.commit()
    finally:
        conn.close()
    return len(rows)


def run(start: str, end: str) -> Dict[str, Any]:
    ensure_columns()
    rows = build(start, end)
    n = save(rows, start, end)
    dist: Dict[str, int] = {}
    for r in rows:
        dist[r[6]] = dist.get(r[6], 0) + 1
    return {"ok": True, "version": STAGE_VERSION, "rows": n,
            "start": start, "end": end,
            "states": len(dist),
            "distribution": dict(sorted(dist.items(), key=lambda x: -x[1]))}
