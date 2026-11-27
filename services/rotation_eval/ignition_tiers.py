# -*- coding: utf-8 -*-
"""R3.9 启动确认信号: T1 强延续 / T2 早期确认 / T3 空档.

只读评估; 不写生产表、不写事件表。
注意: 本轮为 in-sample 口径冻结, 不构成样本外验证。
"""
from __future__ import annotations

from typing import Any, Dict

import numpy as np
import pandas as pd

from .core_ignition import (
    DIAG_WIN, FORMAL_WIN, VAL_WIN, MIN_SIZE_N,
    _attach, _attach_anchor, _buckets, _build_events, _corr, _core_index,
    _flag, _hash, _load_core, _load_limits, _load_panel, _stats, _window,
)
from .event_eval import _load_close
from .start_dual_channel import _anchor_table

T1_MIN_RET5 = 0.08
T2_MAX_RET5 = 0.0

T1_MIN_EVENTS = 30
T1_MIN_CONCEPTS = 20
T1_FWD5 = 1.00
T1_POS5 = 0.65
T1_FWD10 = 1.50
T1_DD = -4.00
T1_FAIL = 0.15

T2_MIN_EVENTS = 10
T2_MIN_CONCEPTS = 8
T2_FWD10 = 2.00
T2_POS10 = 0.55
T2_FAIL = 0.10


def _tier_checks(tier: str, res: Dict[str, Any], reproducible: bool) -> Dict[str, bool]:
    formal = res["formal"]
    diag, val = res["diag"], res["val"]
    corr_ok = ((res["corr_unified"] is not None and abs(res["corr_unified"]) < 0.70)
               and (res["corr_state_score"] is not None
                    and abs(res["corr_state_score"]) < 0.70))
    if tier == "T1":
        return {
            "sample": formal["events"] >= T1_MIN_EVENTS
            and formal["concepts"] >= T1_MIN_CONCEPTS,
            "fwd5_mean": formal["fwd5_mean"] is not None
            and formal["fwd5_mean"] >= T1_FWD5,
            "fwd5_pos": formal["fwd5_pos_share"] is not None
            and formal["fwd5_pos_share"] >= T1_POS5,
            "fwd10_mean": formal["fwd10_mean"] is not None
            and formal["fwd10_mean"] >= T1_FWD10,
            "dd10": formal["dd10_mean"] is not None and formal["dd10_mean"] >= T1_DD,
            "failure": formal["failure_share"] is not None
            and formal["failure_share"] <= T1_FAIL,
            "both_windows": (diag["fwd5_mean"] or 0) > 0 and (val["fwd5_mean"] or 0) > 0,
            "corr_under_07": corr_ok,
            "reproducible": reproducible,
        }
    return {
        "sample": formal["events"] >= T2_MIN_EVENTS
        and formal["concepts"] >= T2_MIN_CONCEPTS,
        "fwd10_mean": formal["fwd10_mean"] is not None
        and formal["fwd10_mean"] >= T2_FWD10,
        "fwd10_pos": formal["fwd10_pos_share"] is not None
        and formal["fwd10_pos_share"] >= T2_POS10,
        "fwd5_mean": formal["fwd5_mean"] is not None and formal["fwd5_mean"] > 0,
        "failure": formal["failure_share"] is not None
        and formal["failure_share"] <= T2_FAIL,
        "both_windows": (diag["fwd10_mean"] or 0) > 0 and (val["fwd10_mean"] or 0) > 0,
        "corr_under_07": corr_ok,
        "reproducible": reproducible,
    }


def evaluate_ignition_tiers(start: str = FORMAL_WIN[0],
                            end: str = FORMAL_WIN[1]) -> Dict[str, Any]:
    panel = _load_panel(start, end)
    if panel.empty:
        return {"ok": False, "message": "窗口内无面板数据"}

    nodes, by_stock, core_sets, by_concept = _load_core()
    lu = _load_limits(start, end)
    close = _load_close("2026-05-01", end)
    core_idx = _core_index(nodes, by_concept, list(close.index))
    pos = {d: i for i, d in enumerate(close.index)}

    raw1 = _build_events(nodes, by_stock, lu)
    raw2 = _build_events(nodes, by_stock, lu)
    reproducible = _hash(raw1) == _hash(raw2)

    ev = _flag(raw1, "E_core", pos)
    ret5 = core_idx / core_idx.shift(5) - 1.0
    r = ret5.stack().rename("core_ret5").reset_index()
    r.columns = ["trade_date", "concept_code", "core_ret5"]
    ev = ev.merge(r, on=["trade_date", "concept_code"], how="left")
    ev["tier"] = np.where(ev["core_ret5"] >= T1_MIN_RET5, "T1",
                          np.where(ev["core_ret5"] < T2_MAX_RET5, "T2", "T3"))

    anchors = _anchor_table(core_idx)
    out: Dict[str, Any] = {
        "ok": True, "start": start, "end": end,
        "rows": int(len(panel)), "days": int(panel["trade_date"].nunique()),
        "anchor_source": "core",
        "in_sample": True,
        "sample_out_validated": False,
        "thresholds": {
            "T1_min_ret5": T1_MIN_RET5, "T2_max_ret5": T2_MAX_RET5,
            "T1_min_events": T1_MIN_EVENTS, "T1_fwd5": T1_FWD5,
            "T1_pos5": T1_POS5, "T1_fwd10": T1_FWD10, "T1_dd": T1_DD,
            "T2_min_events": T2_MIN_EVENTS, "T2_fwd10": T2_FWD10,
            "T2_pos10": T2_POS10, "T2_fail": T2_FAIL,
        },
        "r5_requirements": {"T1_events": 30, "T2_events": 15},
        "tiers": {}, "passed_items": [],
        "note": "仅口径冻结与同段复核; 样本外验证留给 R5",
    }

    for tier in ("T1", "T2", "T3"):
        sub = ev[ev["tier"] == tier].drop(columns=["core_ret5"])
        merged = _attach_anchor(_attach(panel, sub, close), anchors, pos)
        res = {
            "diag": _stats(_window(merged, DIAG_WIN)),
            "val": _stats(_window(merged, VAL_WIN)),
            "formal": _stats(_window(merged, FORMAL_WIN)),
            "buckets": _buckets(_window(merged, FORMAL_WIN)),
            "corr_unified": _corr(merged[(merged["trade_date"] >= FORMAL_WIN[0])
                                         & (merged["trade_date"] <= FORMAL_WIN[1])],
                                  "unified_score"),
            "corr_state_score": _corr(merged[(merged["trade_date"] >= FORMAL_WIN[0])
                                             & (merged["trade_date"] <= FORMAL_WIN[1])],
                                      "state_score"),
        }
        if tier == "T3":
            res.update({"checks": None, "passed": None, "failed_checks": []})
        else:
            checks = _tier_checks(tier, res, reproducible)
            res["checks"] = checks
            res["passed"] = all(checks.values())
            res["failed_checks"] = [k for k, v in checks.items() if not v]
        out["tiers"][tier] = res

    out["passed_items"] = [k for k in ("T1", "T2") if out["tiers"][k]["passed"]]
    out["passed"] = bool(out["passed_items"])
    out["core"] = {"nodes": len(nodes), "reproducible": reproducible,
                   "concepts_with_core": len({k.split("|")[1] for k in core_sets})}
    return out
