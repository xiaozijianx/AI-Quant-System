# -*- coding: utf-8 -*-
"""M5 P3 诊断: 阶段滞后(H1)、广度滞后/背离(H2).

只用独立锚点 E1/E4 检验阶段与广度; 不用 E2 检验阶段自身。
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from services.rotation.rotation_core import concept_index_table, execute_query
from services.rotation.table_router import state_table
from .eval_scope import stage_expr, state_source
from .events import (EVENT_FAMILY, PARAM_SET, PRODUCTION_EVENT_VERSION, SIGNAL_START,
                     load_events)

LOOKAHEAD = 10


def _load_panel(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        f"""
        SELECT s.trade_date, s.entity_key AS concept_code,
               {stage_expr('s')} AS stage, s.breadth_up_ratio
        FROM {state_source('s')}
        WHERE s.trade_date BETWEEN %s AND %s AND s.entity_type = 'concept'
        ORDER BY s.entity_key, s.trade_date
        """,
        (start, end),
    )
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["breadth_up_ratio"] = pd.to_numeric(df["breadth_up_ratio"], errors="coerce")
    return df


def _load_close(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        f"""
        SELECT trade_date, concept_code, close_idx
        FROM {concept_index_table()}
        WHERE trade_date BETWEEN %s AND %s AND close_idx > 0
        """,
        (start, end),
    )
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return pd.DataFrame()
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["close_idx"] = pd.to_numeric(df["close_idx"], errors="coerce")
    return df.pivot(index="trade_date", columns="concept_code", values="close_idx").sort_index()


def _series_map(df: pd.DataFrame, col: str) -> Dict[str, pd.Series]:
    out: Dict[str, pd.Series] = {}
    for code, g in df.groupby("concept_code", sort=False):
        out[str(code)] = g.set_index("trade_date")[col]
    return out


def _stage_change_lag(events: pd.DataFrame, stages: Dict[str, pd.Series],
                      start: str, end: str) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    for etype in ("E1", "E4"):
        sub = events[events["event_type"] == etype]
        lead: List[int] = []
        lag: List[int] = []
        none_n = 0
        prior5 = 0
        prior5_div = 0
        for r in sub.itertuples():
            d, c = str(r.trade_date), str(r.concept_code)
            s = stages.get(c)
            if s is None or d not in s.index:
                continue
            j = s.index.get_loc(d)
            if j + LOOKAHEAD >= len(s):
                continue
            if j >= 5:
                prior5 += 1
                if str(s.iloc[j - 5]) == "diverge":
                    prior5_div += 1
            changed_before = False
            for k in range(max(1, j - 4), j + 1):
                if s.iloc[k] != s.iloc[k - 1]:
                    changed_before = True
                    lead.append(j - k)
                    break
            if changed_before:
                continue
            lag_after = None
            for k in range(j + 1, min(len(s), j + LOOKAHEAD + 1)):
                if s.iloc[k] != s.iloc[k - 1]:
                    lag_after = k - j
                    break
            if lag_after is None:
                none_n += 1
            else:
                lag.append(lag_after)
        n = lead.__len__() + lag.__len__() + none_n
        results.append({
            "event_type": etype, "n_events": int(len(sub)),
            "n_eval": n,
            "lead_n": len(lead), "lag_n": len(lag), "none_n": none_n,
            "lead_median": round(float(np.median(lead)), 1) if lead else None,
            "lag_median": round(float(np.median(lag)), 1) if lag else None,
            "prior5_diverge_share": round(prior5_div / prior5, 4) if prior5 else None,
            "stage_lag_verdict": bool(
                (lag and len(lag) >= len(lead) and float(np.median(lag)) >= 3)
                or (prior5 and prior5_div / prior5 > 0.5)
            ),
        })
    return results


def _breadth_lag(events: pd.DataFrame, breadth: Dict[str, pd.Series],
                 start: str, end: str) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    for etype in ("E1", "E4"):
        sub = events[events["event_type"] == etype]
        lead: List[int] = []
        lag: List[int] = []
        none_n = 0
        for r in sub.itertuples():
            d, c = str(r.trade_date), str(r.concept_code)
            s = breadth.get(c)
            if s is None or d not in s.index:
                continue
            j = s.index.get_loc(d)
            if j + LOOKAHEAD >= len(s):
                continue
            rising = (s > s.shift(1))
            if bool(rising.iloc[j]) and j >= 1:
                k = j
                while k > 0 and bool(rising.iloc[k]):
                    k -= 1
                lead.append(j - k)
                continue
            found = None
            for k in range(j + 1, min(len(s), j + LOOKAHEAD + 1)):
                if bool(rising.iloc[k]):
                    found = k - j
                    break
            if found is None:
                none_n += 1
            else:
                lag.append(found)
        n = len(lead) + len(lag) + none_n
        lag_share = len(lag) / n if n else 0.0
        results.append({
            "event_type": etype, "n_events": int(len(sub)), "n_eval": n,
            "lead_n": len(lead), "lag_n": len(lag), "none_n": none_n,
            "lead_median": round(float(np.median(lead)), 1) if lead else None,
            "lag_median": round(float(np.median(lag)), 1) if lag else None,
            "breadth_lag_verdict": bool(lag_share >= 0.5 and lag
                                        and float(np.median(lag)) >= 2),
        })
    return results


def _divergence_precision(events: pd.DataFrame, breadth: Dict[str, pd.Series],
                          close: pd.DataFrame, start: str, end: str,
                          horizon: int = LOOKAHEAD) -> Dict[str, Any]:
    """价格 5 日涨、广度环比降的背离日, 之后 h 日内是否出现退潮事件."""
    dates = [d for d in close.index if start <= d <= end]
    ret5 = close.pct_change(5)
    ebb = events[events["event_family"] == "ebb"]
    ebb_set: Dict[str, set] = defaultdict(set)
    for r in ebb.itertuples():
        ebb_set[str(r.concept_code)].add(str(r.trade_date))
    hits = total = 0
    event_days = 0
    for t in dates:
        for c in close.columns:
            r5 = ret5.at[t, c]
            b = breadth.get(str(c))
            if b is None or t not in b.index or pd.isna(r5):
                continue
            pos = b.index.get_loc(t)
            if pos == 0:
                continue
            b_now, b_prev = b.iloc[pos], b.iloc[pos - 1]
            if pd.isna(b_now) or pd.isna(b_prev):
                continue
            if r5 <= 0 or b_now >= b_prev:
                continue
            total += 1
            j = close.index.get_loc(t)
            window = close.index[j + 1:j + horizon + 1]
            if any(d in ebb_set.get(str(c), set()) for d in window):
                hits += 1
    # 基准率: 退潮事件 / 概念日
    n_days = len(dates)
    n_concepts = len(close.columns)
    base = len(ebb) / (n_days * n_concepts) if n_days and n_concepts else None
    return {
        "divergence_pairs": total, "hits": hits,
        "precision": round(hits / total, 4) if total else None,
        "base_rate": round(base, 4) if base else None,
        "lift": round((hits / total) / base, 2) if total and base else None,
        "rows": len(ebb),
    }


def diagnose(signal_start: str = SIGNAL_START, end: Optional[str] = None,
             version: str = PRODUCTION_EVENT_VERSION, param_set: str = PARAM_SET) -> Dict[str, Any]:
    end = end or _latest_event_date()
    start_buf = _shift_days(signal_start, -30)
    events = load_events(version, param_set, signal_start, end)
    if events.empty:
        return {"ok": False, "message": "事件标签为空"}
    # E4 依赖指数收益, 7/31 前为权重回溯, 不进入诊断
    events = events[~((events["event_type"] == "E4")
                      & (events["trade_date"] < SIGNAL_START))]
    panel = _load_panel(start_buf, end)
    if panel.empty:
        return {"ok": False, "message": "状态数据为空"}
    close = _load_close(start_buf, end)
    stages = _series_map(panel, "stage")
    breadth = _series_map(panel, "breadth_up_ratio")
    return {
        "ok": True, "signal_start": signal_start, "end": end,
        "stage_lag": _stage_change_lag(events, stages, signal_start, end),
        "breadth_lag": _breadth_lag(events, breadth, signal_start, end),
        "divergence": _divergence_precision(events, breadth, close, signal_start, end),
    }


def _latest_event_date() -> str:
    rows = execute_query("SELECT MAX(trade_date) AS d FROM rotation_event_label")
    return str(rows[0]["d"])[:10] if rows and rows[0]["d"] else SIGNAL_START


def _shift_days(d: str, delta: int) -> str:
    from datetime import date as _d
    from datetime import timedelta
    y, m, dd = (int(x) for x in d.split("-"))
    return (_d(y, m, dd) + timedelta(days=delta)).isoformat()
