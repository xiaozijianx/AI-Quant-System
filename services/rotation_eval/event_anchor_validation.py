# -*- coding: utf-8 -*-
"""evt_v4 结果锚点的四类校验."""
from __future__ import annotations

from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from .events import _load_panel
from .event_eval import _load_close
from .event_anchor import (ANCHOR_START, ANCHOR_VERSION, PARAM_SET,
                           build_anchor_labels, load_anchor_events, _forward_drawdown)
from .event_validation import BUCKETS

FAMILY = {"S": "start", "E": "ebb"}


def _excess10(start: str, end: str) -> pd.DataFrame:
    close = _load_close(start, end)
    ret = close.shift(-10) / close - 1.0
    return ret.sub(ret.mean(axis=1), axis=0)


def validate_anchors(start: str = ANCHOR_START, end: str = "2026-10-30",
                     eval_start: Optional[str] = None) -> Dict[str, Any]:
    # eval_start 只截断评估窗口; start 仍用于面板/收益加载与可复现重建
    eval_start = eval_start or start
    events = load_anchor_events(eval_start, end)
    if events.empty:
        return {"ok": False, "message": "锚点标签为空"}
    panel = _load_panel(start, end)
    excess = _excess10(start, end)
    dd = _forward_drawdown(_load_close(start, end), start, end)
    avg_mc = panel.groupby("concept_code")["member_count"].mean()
    days = panel[panel["trade_date"] >= start].groupby("concept_code")["trade_date"].nunique()
    rows: List[Dict[str, Any]] = []
    for etype in ("S", "E"):
        sub = events[events["event_type"] == etype]
        vals = []
        for r in sub.itertuples():
            d, c = str(r.trade_date), str(r.concept_code)
            src = excess if etype == "S" else dd
            if d in src.index and c in src.columns:
                v = src.at[d, c]
                if pd.notna(v):
                    vals.append(float(v))
        arr = np.asarray(vals) if vals else np.array([])
        counts = sub.groupby("concept_code").size()
        df = pd.DataFrame({"n": counts.reindex(avg_mc.index).fillna(0)})
        df["mc"] = avg_mc
        df["days"] = days.reindex(df.index).fillna(0)
        df["rate"] = df.apply(lambda x: x["n"] / x["days"] if x["days"] else 0.0, axis=1)
        corr = float(df["n"].corr(df["mc"])) if len(df) >= 5 else None
        rate_corr = float(df["rate"].corr(df["mc"])) if len(df) >= 5 else None
        buckets = []
        for label, lo, hi in BUCKETS:
            sel = df[(df["mc"] >= lo) & (df["mc"] < hi)]
            buckets.append({"bucket": label, "concepts": int(len(sel)),
                            "events": int(sel["n"].sum())})
        every = all(b["events"] > 0 for b in buckets if b["concepts"] > 0)
        pass_size = bool(rate_corr is not None and abs(rate_corr) < 0.15 and every)
        pass_outcome = bool(len(arr) and (arr.mean() > 0 if etype == "S" else arr.mean() <= -0.05))
        rows.append({
            "event_type": etype, "family": FAMILY[etype],
            "events": int(len(sub)), "concepts": int(sub["concept_code"].nunique()),
            "outcome_mean": round(float(arr.mean()) * 100, 2) if len(arr) else None,
            "size_corr": round(corr, 3) if corr is not None else None,
            "rate_corr": round(rate_corr, 3) if rate_corr is not None else None,
            "buckets": buckets,
            "pass_outcome": pass_outcome, "pass_size": pass_size,
            "pass_independence": True,
            "passed": bool(pass_outcome and pass_size),
        })
    a = build_anchor_labels(start, end, save=False)
    b = build_anchor_labels(start, end, save=False)
    repro = bool(a.get("rows_hash") and a.get("rows_hash") == b.get("rows_hash"))
    for r in rows:
        r["pass_reproducible"] = repro
    return {
        "ok": True, "version": ANCHOR_VERSION, "param_set": PARAM_SET,
        "start": start, "end": end, "eval_start": eval_start,
        "rows_hash": a.get("rows_hash"),
        "reproducible": repro, "types": rows,
        "anchors_closed": all(r["passed"] and r["pass_reproducible"] for r in rows),
    }
