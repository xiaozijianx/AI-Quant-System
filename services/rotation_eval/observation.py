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


def _score(p: np.ndarray, y: np.ndarray, n_cls: int = None) -> Dict[str, Any]:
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
    n_cls = int(n_cls or p.shape[1])
    for i in range(n):
        for j in range(n_cls):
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


def _evaluate_hmm(st: Dict[str, Any]) -> Dict[str, Any]:
    """11 档观察期评估: 概率矩阵取状态卡的 p_next1_hmm / p_next3_hmm(jsonb),
    真实去向取 stage_v2(state_version=hmm11) 的次日/3 日档位。

    六档分支读的是卡片 12 个定宽列(p_next1_advance…), 11 档下这些列只是
    project_to_six 的投影, 拿它算 11 档命中率会把"投影恰好相同"记成正确,
    所以这里必须走 jsonb 原件。
    """
    from services.rotation_hub.state_card import ALPHABET
    from services.rotation_state.versions import MAIN as STATE_VERSION

    dates = execute_query(
        f"SELECT DISTINCT trade_date FROM {OUT_TABLE} WHERE NOT is_backfill "
        "ORDER BY trade_date")
    ds = [str(r["trade_date"])[:10] for r in dates]
    if not ds:
        return {**st, "ok": False, "message": "观察期快照为空"}
    start, end = ds[0], max(ds[-1], st.get("last_date") or ds[-1])

    card = execute_query(
        """
        SELECT trade_date, concept_code, p_next1_hmm, p_next3_hmm
        FROM rotation_state_card_daily
        WHERE trade_date BETWEEN %s AND %s
        """, (start, end))
    if not card:
        return {**st, "ok": False, "message": "状态卡无 11 档分布"}
    cdf = pd.DataFrame.from_records(card)
    cdf["trade_date"] = cdf["trade_date"].astype(str).str[:10]
    cdf["concept_code"] = cdf["concept_code"].astype(str)

    # 标签需要多取 5 个交易日, 否则窗口末尾两天没有"次日/3 日"可对
    lab = execute_query(
        """
        SELECT trade_date, entity_key AS concept_code, stage
        FROM trade_rotation_state_stage_v2
        WHERE state_version = %s
          AND entity_type = 'concept'
          AND trade_date BETWEEN %s::date AND (%s::date + INTERVAL '10 day')
        ORDER BY entity_key, trade_date
        """, (STATE_VERSION, start, end))
    ldf = pd.DataFrame.from_records(lab)
    if ldf.empty:
        return {**st, "ok": False, "message": "stage_v2 无 11 档状态"}
    ldf["trade_date"] = ldf["trade_date"].astype(str).str[:10]
    ldf["concept_code"] = ldf["concept_code"].astype(str)
    ldf["stage"] = ldf["stage"].astype(str)
    g = ldf.groupby("concept_code", sort=False)
    ldf["next1"] = g["stage"].shift(-1)
    ldf["next3"] = g["stage"].shift(-3)
    ldf = ldf[ldf["trade_date"] <= end]

    df = cdf.merge(ldf[["trade_date", "concept_code", "stage",
                        "next1", "next3"]],
                   on=["trade_date", "concept_code"], how="left")
    n_cls = len(ALPHABET)
    ymap = {s: i for i, s in enumerate(ALPHABET)}
    out: Dict[str, Any] = {**st, "ok": True, "state_version": STATE_VERSION,
                           "stages": list(ALPHABET)}
    for h, col, label in ((1, "p_next1_hmm", "next1"),
                          (3, "p_next3_hmm", "next3")):
        sub = df.dropna(subset=[label, col]).copy()
        if sub.empty:
            out[str(h)] = {"rows": 0}
            continue
        mat = np.full((len(sub), n_cls), 1.0 / n_cls)
        for i, raw in enumerate(sub[col]):
            dist = raw if isinstance(raw, dict) else {}
            vec = np.array([float(dist.get(s) or 0.0) for s in ALPHABET])
            if vec.sum() <= 0:
                continue
            mat[i] = vec / vec.sum()
        y = sub[label].map(ymap).to_numpy()
        keep = ~pd.isna(y)
        mat, y = mat[keep], y[keep].astype(int)
        sub2 = sub[keep]
        pp = np.full_like(mat, 0.004)
        for i, stage in enumerate(sub2["stage"]):
            pp[i, ymap.get(str(stage), 0)] = 0.98
        out[str(h)] = {
            "rows": int(len(y)),
            "coverage": round(float(len(y)) / max(1, len(df)), 3),
            "model": _score(mat, y, n_cls),
            "persistence": _score(pp, y, n_cls),
        }
    return out


def evaluate() -> Dict[str, Any]:
    st = status()
    if st["days"] == 0:
        return {**st, "ok": False,
                "message": "观察期尚无真实样本; 每日手动采集后自动累积"}
    from services.rotation_state.versions import is_hmm
    if is_hmm():
        return _evaluate_hmm(st)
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
