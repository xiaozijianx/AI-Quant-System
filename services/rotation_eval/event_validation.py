# -*- coding: utf-8 -*-
"""M5b: evt_v5 四类校验 (外部结果 / 规模稳健 / 可复现 / 独立性)."""
from __future__ import annotations

from datetime import date as _date
from datetime import timedelta
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from services.rotation.rotation_core import execute_query
from .events import EVENT_FAMILY, EVENT_VERSION, PARAM_SET, build_event_labels, load_events, _load_panel
from .event_eval import EVAL_START_BY_TYPE, EXCLUDE, SIGNAL_FIELDS, _load_close

# 事件定义直接使用的字段 (用于独立性检查)
DEF_FIELDS = {
    "E1": {"member_count", "new_first_board", "nf_ratio"},
    "E2": {"stage", "breadth_up_ratio", "breadth_ma20_ratio"},
    "E3": {"trend_state", "breadth_up_ratio"},
    "E4": {"close_idx"},
    "B1a": {"stage"},
    "B1b": {"stage", "stage_days"},
    "B2": {"crowding_pct_bucket", "breadth_chg3"},
    "B3": {"limit_up_count", "prev_limit_up", "lu_drop_share"},
}
BUCKETS = [("10-19", 0, 20), ("20-39", 20, 40), ("40-79", 40, 80), ("80+", 80, 9999)]


def _outcome_panel(start: str, end: str) -> pd.DataFrame:
    y, m, d = (int(x) for x in start.split("-"))
    close = _load_close((_date(y, m, d) - timedelta(days=45)).isoformat(), end)
    ret = close.shift(-10) / close - 1.0
    return ret.sub(ret.mean(axis=1), axis=0)


def _validate_type(etype: str, events: pd.DataFrame, panel: pd.DataFrame,
                   excess: pd.DataFrame, eval_start: Optional[str] = None) -> Dict[str, Any]:
    # eval_start 优先: validate() 传入的窗口不能被全局 EVAL_START_BY_TYPE 覆盖
    start = eval_start or EVAL_START_BY_TYPE.get(etype, "2026-07-31")
    sub = events[(events["event_type"] == etype) & (events["trade_date"] >= start)]
    vals: List[float] = []
    for r in sub.itertuples():
        d, c = str(r.trade_date), str(r.concept_code)
        if d in excess.index and c in excess.columns:
            v = excess.at[d, c]
            if pd.notna(v):
                vals.append(float(v))
    arr = np.asarray(vals) if vals else np.array([])
    avg_mc = panel.groupby("concept_code")["member_count"].mean()
    counts = sub.groupby("concept_code").size()
    df = pd.DataFrame({"n": counts.reindex(avg_mc.index).fillna(0)})
    df["mc"] = avg_mc
    corr = float(df["n"].corr(df["mc"])) if len(df) >= 5 and df["mc"].nunique() > 1 else None
    buckets = []
    for label, lo, hi in BUCKETS:
        sel = df[(df["mc"] >= lo) & (df["mc"] < hi)]
        buckets.append({
            "bucket": label, "concepts": int(len(sel)),
            "events": int(sel["n"].sum()),
        })
    every_bucket = all(b["events"] > 0 for b in buckets if b["concepts"] > 0)
    pass_size = bool(corr is not None and abs(corr) < 0.15 and every_bucket)
    if etype in ("E1", "E2", "E4"):
        pass_outcome = bool(len(arr) > 0 and arr.mean() > 0)
    elif etype in ("B1a", "B1b", "B2", "B3"):
        pass_outcome = bool(len(arr) > 0 and arr.mean() < 0)
    else:
        pass_outcome = None  # 观察类不作硬性要求
    allowed = set(SIGNAL_FIELDS) - EXCLUDE.get(etype, set())
    pass_independence = not (DEF_FIELDS.get(etype, set()) & allowed)
    return {
        "event_type": etype, "family": EVENT_FAMILY.get(etype),
        "eval_start": eval_start,
        "events": int(len(sub)), "concepts": int(sub["concept_code"].nunique()),
        "outcome_mean": round(float(arr.mean()) * 100, 2) if len(arr) else None,
        "outcome_median": round(float(np.median(arr)) * 100, 2) if len(arr) else None,
        "outcome_positive_share": round(float((arr > 0).mean()), 4) if len(arr) else None,
        "size_corr": round(corr, 3) if corr is not None else None,
        "buckets": buckets,
        "pass_outcome": pass_outcome,
        "pass_size": pass_size,
        "pass_independence": bool(pass_independence),
        "passed": bool(pass_outcome is not False and pass_size and pass_independence),
    }


def validate(start: str = "2026-07-03", end: str = "2026-10-30",
             version: str = EVENT_VERSION, param_set: str = PARAM_SET,
             eval_start: Optional[str] = None) -> Dict[str, Any]:
    # eval_start 只截断评估窗口; start 仍用于面板加载与可复现重建(保持构建热身)
    eval_start = eval_start or start
    events = load_events(version, param_set, eval_start, end)
    if events.empty:
        return {"ok": False, "message": "事件标签为空"}
    panel = _load_panel(start, end)
    excess = _outcome_panel(start, end)
    rows = [_validate_type(t, events, panel, excess, eval_start) for t in EVENT_FAMILY]

    # 可复现: 同版本构建两次, 比较 rows_hash
    b1 = build_event_labels(start=start, end=end, save=False, version=version)
    b2 = build_event_labels(start=start, end=end, save=False, version=version)
    repro = bool(b1.get("rows_hash") and b1.get("rows_hash") == b2.get("rows_hash"))
    for r in rows:
        r["pass_reproducible"] = repro

    hard = [r for r in rows if r["event_type"] != "E3"]
    m5_closed = all(r["passed"] and r["pass_reproducible"] for r in hard)
    return {
        "ok": True, "version": version, "param_set": param_set,
        "start": start, "end": end, "eval_start": eval_start,
        "rows_hash": b1.get("rows_hash"),
        "reproducible": repro, "types": rows,
        "m5_closed": m5_closed,
        "note": "E3 为观察事件, 不参与收口硬性判定",
    }
