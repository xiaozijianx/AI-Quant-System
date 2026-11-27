# -*- coding: utf-8 -*-
"""R5.7 观察期: 每日真实快照 + 进度 + 样本外状态评估.

观察起点之后的状态卡才进入样本外; 历史回填可显式标记 is_backfill, 不计入 40 日。
"""
from __future__ import annotations

import json
import os
from decimal import Decimal
from pathlib import Path
from typing import Any, Dict, List

import numpy as np
import pandas as pd
from psycopg2.extras import Json, execute_values

from services.rotation.rotation_core import execute_query, get_connection
from services.rotation.table_router import state_table

OUT_TABLE = "rotation_observation_daily"
STAGES = ("advance", "climax", "diverge", "ebb", "ferment", "ice")
REQUIRED_DAYS = 40
OBS_START = (os.environ.get("ROTATION_OBS_START") or "2026-11-05").strip()


def ensure_table() -> None:
    sql = (Path(__file__).resolve().parent.parent.parent
           / "scripts" / "sql" / "rotation_observation_schema.sql"
           ).read_text(encoding="utf-8")
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(sql)
        conn.commit()
    finally:
        conn.close()


def _safe(v: Any) -> Any:
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, dict):
        return {k: _safe(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_safe(x) for x in v]
    return v


def record_day(date: str, backfill: bool = False) -> Dict[str, Any]:
    """把指定日期的状态卡冻结到观察表; 历史日期自动标 is_backfill."""
    ensure_table()
    rows = execute_query(
        "SELECT * FROM rotation_state_card_daily WHERE trade_date = %s",
        (date,))
    if not rows:
        return {"ok": False, "date": date, "message": "当日无状态卡"}
    flag = bool(backfill or date < OBS_START)
    values = []
    for r in rows:
        payload = {k: v for k, v in r.items()
                   if k not in ("trade_date", "created_at", "concept_code")}
        values.append((date, str(r["concept_code"]), Json(_safe(payload)), flag))
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(f"DELETE FROM {OUT_TABLE} WHERE trade_date = %s", (date,))
            execute_values(cur, f"""
                INSERT INTO {OUT_TABLE}
                (trade_date, concept_code, payload, is_backfill)
                VALUES %s
            """, values, page_size=500,
                template="(%s, %s, %s::jsonb, %s)")
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "date": date, "rows": len(values),
            "is_backfill": flag, "start": OBS_START}


def status() -> Dict[str, Any]:
    ensure_table()
    rows = execute_query(
        f"""
        SELECT COUNT(DISTINCT trade_date) AS days,
               MIN(trade_date) AS first_date,
               MAX(trade_date) AS last_date
        FROM {OUT_TABLE} WHERE NOT is_backfill
        """)
    r = rows[0] if rows else {}
    days = int(r.get("days") or 0)
    return {
        "ok": True, "start": OBS_START, "required_days": REQUIRED_DAYS,
        "days": days, "remaining": max(0, REQUIRED_DAYS - days),
        "ready": days >= REQUIRED_DAYS,
        "first_date": str(r["first_date"])[:10] if r.get("first_date") else None,
        "last_date": str(r["last_date"])[:10] if r.get("last_date") else None,
    }


def _score(p: np.ndarray, y: np.ndarray) -> Dict[str, Any]:
    n = len(y)
    if n == 0:
        return {"rows": 0}
    p = np.clip(p, 1e-9, 1.0)
    p = p / p.sum(axis=1, keepdims=True)
    ll = -np.mean(np.log(p[np.arange(n), y]))
    onehot = np.zeros_like(p)
    onehot[np.arange(n), y] = 1.0
    brier = np.mean(np.sum((p - onehot) ** 2, axis=1))
    top1 = np.mean(np.argmax(p, axis=1) == y)
    bins = {}
    for i in range(n):
        for j in range(len(STAGES)):
            b = min(9, int(p[i, j] * 10))
            bins.setdefault(b, []).append((p[i, j], 1.0 if j == y[i] else 0.0))
    ece = 0.0
    total = sum(len(v) for v in bins.values())
    for v in bins.values():
        ece += len(v) / total * abs(np.mean([x[0] for x in v])
                                    - np.mean([x[1] for x in v]))
    return {"rows": int(n), "log_loss": round(float(ll), 4),
            "brier": round(float(brier), 4),
            "top1": round(float(top1), 4),
            "ece": round(float(ece), 4)}


def evaluate() -> Dict[str, Any]:
    st = status()
    if st["days"] == 0:
        return {**st, "ok": False,
                "message": "观察期尚无真实样本; 每日手动采集后自动累积"}
    rows = execute_query(
        f"""
        SELECT trade_date, concept_code, payload
        FROM {OUT_TABLE} WHERE NOT is_backfill
        ORDER BY trade_date, concept_code
        """)
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return {**st, "ok": False, "message": "观察期快照为空"}
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    payload = pd.json_normalize(df["payload"])
    payload = payload.loc[:, ~payload.columns.duplicated()]
    for c in ("concept_code", "trade_date"):
        if c in payload.columns:
            payload = payload.drop(columns=[c])
    df = pd.concat([df[["trade_date", "concept_code"]], payload], axis=1)

    dates = sorted(df["trade_date"].unique())
    base_rows = execute_query(
        f"""
        SELECT trade_date, entity_key AS concept_code, stage
        FROM {state_table()}
        WHERE entity_type = 'concept' AND trade_date BETWEEN %s AND %s
        ORDER BY entity_key, trade_date
        """, (dates[0], dates[-1]))
    base = pd.DataFrame.from_records(base_rows)
    base["trade_date"] = base["trade_date"].astype(str).str[:10]
    base["concept_code"] = base["concept_code"].astype(str)
    base["stage"] = base["stage"].astype(str)
    g = base.groupby("concept_code", sort=False)
    base["next1"] = g["stage"].shift(-1)
    base["next3"] = g["stage"].shift(-3)
    df = df.merge(base[["trade_date", "concept_code", "stage", "next1", "next3"]],
                  on=["trade_date", "concept_code"], how="left")
    ymap = {s: i for i, s in enumerate(STAGES)}
    out: Dict[str, Any] = {**st, "ok": True}
    for h, label, cols in (
            (1, "next1", [f"p_next1_{s}" for s in STAGES]),
            (3, "next3", [f"p_next3_{s}" for s in STAGES])):
        sub = df.dropna(subset=[label]).copy()
        if sub.empty:
            out[str(h)] = {"rows": 0}
            continue
        missing = [c for c in cols if c not in sub.columns]
        if missing:
            out[str(h)] = {"rows": 0, "message": f"缺字段 {missing[:3]}"}
            continue
        p = sub[cols].apply(pd.to_numeric, errors="coerce").fillna(1.0 / len(STAGES)).to_numpy()
        y = sub[label].map(ymap).to_numpy()
        pp = np.full_like(p, 0.004)
        for i, stage in enumerate(sub["stage"]):
            pp[i, ymap.get(str(stage), 0)] = 0.98
        out[str(h)] = {"model": _score(p, y), "persistence": _score(pp, y)}
    return out


def save_report(payload: Dict[str, Any], path: str = None) -> str:
    target = Path(path) if path else (
        Path(__file__).resolve().parent.parent.parent
        / "data" / "r5_7_observation.json")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2,
                                 default=str), encoding="utf-8")
    return str(target)
