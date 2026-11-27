# -*- coding: utf-8 -*-
"""evt_v4: 离线结果标签 (只用于评估与训练, 绝不能作为当日事件或交易信号).

S: 未来 h 日超额进入同规模桶前 q 分位;
E: 未来 h 日自前 20 日高点回撤进入同规模桶后 q 分位且 ≤ 阈值。
标签使用未来数据是故意的: 当天不知道结果, 只能用历史特征预测它。
"""
from __future__ import annotations

import hashlib
from datetime import date as _date
from datetime import timedelta
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from psycopg2.extras import Json, execute_values

from services.rotation.rotation_core import (
    concept_index_table,
    execute_query,
    get_connection,
)
from services.rotation.table_router import state_table
from .events import ensure_table, _load_panel

ANCHOR_VERSION = "evt_v4"
PARAM_SET = "default"
ANCHOR_START = "2026-07-31"
COOLDOWN = 10
HORIZON = 10
Q = 0.80
DRAWDOWN = -0.10
FAMILY = {"S": "start", "E": "ebb"}


def _load_close(start: str, end: str) -> pd.DataFrame:
    y, m, d = (int(x) for x in start.split("-"))
    buf = (_date(y, m, d) - timedelta(days=45)).isoformat()
    rows = execute_query(
        f"""
        SELECT trade_date, concept_code, close_idx
        FROM {concept_index_table()}
        WHERE trade_date BETWEEN %s AND %s AND close_idx > 0
        """,
        (buf, end),
    )
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return pd.DataFrame()
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["close_idx"] = pd.to_numeric(df["close_idx"], errors="coerce")
    return df.pivot(index="trade_date", columns="concept_code", values="close_idx").sort_index()


def _names(start: str, end: str) -> Dict[str, str]:
    rows = execute_query(
        f"""
        SELECT entity_key, MAX(entity_name) AS name
        FROM {state_table()}
        WHERE trade_date BETWEEN %s AND %s AND entity_type = 'concept'
        GROUP BY entity_key
        """,
        (start, end),
    )
    return {str(r["entity_key"]): str(r["name"] or "") for r in rows}


def _forward_drawdown(close: pd.DataFrame, start: str, end: str,
                      horizon: int = HORIZON) -> pd.DataFrame:
    idx = close.index
    dates = [d for d in idx if start <= d <= end]
    dd = pd.DataFrame(index=dates, columns=close.columns, dtype=float)
    for d in dates:
        pos = idx.get_loc(d)
        if pos < 20 or pos + horizon >= len(idx):
            continue
        peak = close.iloc[pos - 20:pos + 1].max()
        trough = close.iloc[pos + 1:pos + 1 + horizon].min()
        dd.loc[d] = (trough / peak - 1.0).values
    return dd


def _episodes(mask: pd.DataFrame, dates: List[str], cooldown: int = COOLDOWN) -> List[Tuple[str, str]]:
    out: List[Tuple[str, str]] = []
    pos = {d: i for i, d in enumerate(dates)}
    for code in mask.columns:
        last = -10**9
        prev = False
        for d in dates:
            cur = bool(mask.at[d, code]) if pd.notna(mask.at[d, code]) else False
            if cur and not prev and pos[d] - last >= cooldown:
                out.append((str(code), d))
                last = pos[d]
            prev = cur
    return out


def build_anchor_labels(start: str = ANCHOR_START, end: str = "2026-10-30",
                        save: bool = True) -> Dict[str, Any]:
    close = _load_close(start, end)
    if close.empty:
        return {"ok": False, "message": "指数数据为空"}
    dates = [d for d in close.index if start <= d <= end]
    ret = close.shift(-HORIZON) / close - 1.0
    excess = ret.sub(ret.mean(axis=1), axis=0)
    vol20 = close.pct_change().rolling(20, min_periods=10).std().shift(1)
    risk_adj = excess / vol20.replace(0, np.nan)
    dd = _forward_drawdown(close, start, end)
    panel = _load_panel(start, end)
    if panel.empty:
        return {"ok": False, "message": "成员数据为空"}
    mc = panel.pivot(index="trade_date", columns="concept_code",
                     values="member_count").reindex(index=close.index, columns=close.columns)
    bucket = pd.cut(mc.stack(), [0, 40, 80, 999],
                    labels=["small", "mid", "large"]).unstack()
    s_mask = pd.DataFrame(False, index=dates, columns=close.columns)
    e_mask = pd.DataFrame(False, index=dates, columns=close.columns)
    for d in dates:
        for b in ("small", "mid", "large"):
            cols = bucket.columns[bucket.loc[d] == b]
            if len(cols) < 5:
                continue
            sr = risk_adj.loc[d, cols].rank(pct=True)
            s_mask.loc[d, cols] = (sr >= Q) & (risk_adj.loc[d, cols] > 0)
            dr = dd.loc[d, cols].rank(pct=True)
            e_mask.loc[d, cols] = (dr <= 1 - Q) & (dd.loc[d, cols] <= DRAWDOWN)
    s_hits = _episodes(s_mask, dates)
    e_hits = _episodes(e_mask, dates)
    names = _names(start, end)
    rows: List[Dict[str, Any]] = []
    for code, d in s_hits:
        rows.append({
            "trade_date": d, "concept_code": code,
            "concept_name": names.get(code, ""),
            "event_type": "S", "event_family": "start",
            "trigger_value": {
                "fwd_excess": _r(excess.at[d, code]),
                "vol20": _r(vol20.at[d, code]),
                "risk_adj": _r(risk_adj.at[d, code]),
                "bucket_rank": _r(
                    risk_adj.loc[d, bucket.columns[bucket.loc[d] == bucket.at[d, code]]]
                    .rank(pct=True).get(code)),
                "horizon": HORIZON, "q": Q,
            },
            "stage": "", "stage_days": None,
        })
    for code, d in e_hits:
        rows.append({
            "trade_date": d, "concept_code": code,
            "concept_name": names.get(code, ""),
            "event_type": "E", "event_family": "ebb",
            "trigger_value": {"drawdown": _r(dd.at[d, code]),
                              "horizon": HORIZON, "threshold": DRAWDOWN},
            "stage": "", "stage_days": None,
        })
    rows.sort(key=lambda r: (r["trade_date"], r["event_type"], r["concept_code"]))
    key_text = "\n".join(f"{r['event_type']}|{r['trade_date']}|{r['concept_code']}" for r in rows)
    rows_hash = hashlib.md5(key_text.encode("utf-8")).hexdigest() if rows else ""
    if save:
        _save(rows, start, end)
    return {
        "ok": True, "version": ANCHOR_VERSION, "param_set": PARAM_SET,
        "start": start, "end": end, "rows": len(rows),
        "events": {"S": len(s_hits), "E": len(e_hits)},
        "rows_hash": rows_hash,
    }


def _save(rows: List[Dict[str, Any]], start: str, end: str) -> int:
    ensure_table()
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                DELETE FROM rotation_event_label
                WHERE event_version = %s AND param_set = %s
                  AND trade_date BETWEEN %s AND %s
                """,
                (ANCHOR_VERSION, PARAM_SET, start, end),
            )
            if rows:
                values = [(
                    ANCHOR_VERSION, PARAM_SET, r["trade_date"], r["concept_code"],
                    r["concept_name"], r["event_type"], r["event_family"],
                    Json(r["trigger_value"]), r["stage"], r["stage_days"], False,
                ) for r in rows]
                execute_values(cursor, """
                    INSERT INTO rotation_event_label
                    (event_version, param_set, trade_date, concept_code, concept_name,
                     event_type, event_family, trigger_value, stage, stage_days, is_backfilled)
                    VALUES %s
                    """, values,
                    template="(%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s)",
                    page_size=500)
        conn.commit()
    finally:
        conn.close()
    return len(rows)


def _r(v: Any) -> Optional[float]:
    if v is None or pd.isna(v):
        return None
    return round(float(v), 6)


def load_anchor_events(start: str = ANCHOR_START, end: str = "2026-10-30") -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date, concept_code, concept_name, event_type, event_family,
               trigger_value, stage, stage_days, is_backfilled
        FROM rotation_event_label
        WHERE event_version = %s AND param_set = %s
          AND trade_date BETWEEN %s AND %s
        """,
        (ANCHOR_VERSION, PARAM_SET, start, end),
    )
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    return df
