# -*- coding: utf-8 -*-
"""R3.8 首次点火与早期过滤: 在 E_core 上加 ex-ante 过滤器.

只读评估; 不写生产表、不写事件表。
候选: S1=F2, S2=F1, S3=F1+F2; S0 为未过滤对照(不判定)。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from .core_ignition import (
    DIAG_WIN, FORMAL_WIN, VAL_WIN, MIN_SIZE_N,
    _attach, _attach_anchor, _buckets, _build_events, _corr, _core_index,
    _flag, _hash, _load_core, _load_limits, _load_panel, _stats, _window,
)
from .event_eval import _load_close
from .start_dual_channel import _anchor_table

F1_MAX_RET5 = 0.08      # 核心票组合过去 5 日涨幅上限
F2_LOOKBACK = 20        # 首次点火回看窗口
SAMPLE_MIN_EVENTS = 30
SAMPLE_MIN_CONCEPTS = 15

CANDIDATES = {
    "S1": ("F2",),
    "S2": ("F1",),
    "S3": ("F1", "F2"),
}


def _merge_series(panel: pd.DataFrame, frame: pd.DataFrame, name: str) -> pd.DataFrame:
    s = frame.stack().rename(name).reset_index()
    s.columns = ["trade_date", "concept_code", name]
    return panel.merge(s, on=["trade_date", "concept_code"], how="left")


def _first_flags(raw: pd.DataFrame, pos: Dict[str, int],
                 lookback: int = F2_LOOKBACK) -> pd.DataFrame:
    """F2: 事件日之前 lookback 个交易日内没有同概念 E_core 触发."""
    core = raw[(raw["first_n"] >= 2) & (raw["board_n"] == 0)].copy()
    core["pos"] = [pos.get(d, -10 ** 9) for d in core["trade_date"]]
    core = core.sort_values(["concept_code", "pos"])
    recs = []
    for c, g in core.groupby("concept_code"):
        ps = g["pos"].tolist()
        ds = g["trade_date"].tolist()
        for p, d in zip(ps, ds):
            prior = [x for x in ps if p - lookback <= x < p]
            recs.append({"trade_date": d, "concept_code": c,
                         "is_first20": 1 if not prior else 0})
    return pd.DataFrame.from_records(recs)


def _evaluate(merged: pd.DataFrame, baseline: Dict[str, Any],
              reproducible: bool) -> Dict[str, Any]:
    diag = _stats(_window(merged, DIAG_WIN))
    val = _stats(_window(merged, VAL_WIN))
    formal = _stats(_window(merged, FORMAL_WIN))
    buckets = _buckets(_window(merged, FORMAL_WIN))
    full = merged[(merged["trade_date"] >= FORMAL_WIN[0])
                  & (merged["trade_date"] <= FORMAL_WIN[1])]
    base5 = baseline.get("fwd5_mean")
    checks = {
        "fwd5_mean": formal["fwd5_mean"] is not None and formal["fwd5_mean"] >= 0.50,
        "fwd5_pos": formal["fwd5_pos_share"] is not None and formal["fwd5_pos_share"] >= 0.55,
        "both_windows_positive": (diag["fwd5_mean"] or 0) > 0 and (val["fwd5_mean"] or 0) > 0,
        "gain_over_unfiltered": (base5 is not None and formal["fwd5_mean"] is not None
                                 and formal["fwd5_mean"] >= base5),
        "dist_median": formal["dist_median"] is not None and formal["dist_median"] <= 2,
        "dist_share": formal["dist_share_2"] is not None and formal["dist_share_2"] >= 0.30,
        "bucket_direction": all(b["fwd5_mean"] is not None and b["fwd5_mean"] > 0
                                for b in buckets if b["fwd5_n"] >= MIN_SIZE_N),
        "corr_under_07": ((_corr(full, "unified_score") is not None
                           and abs(_corr(full, "unified_score")) < 0.70)
                          and (_corr(full, "state_score") is not None
                               and abs(_corr(full, "state_score")) < 0.70)),
        "sample": formal["events"] >= SAMPLE_MIN_EVENTS
        and formal["concepts"] >= SAMPLE_MIN_CONCEPTS,
        "reproducible": reproducible,
    }
    return {
        "diag": diag, "val": val, "formal": formal, "buckets": buckets,
        "corr_unified": _corr(full, "unified_score"),
        "corr_state_score": _corr(full, "state_score"),
        "checks": checks,
        "passed": all(checks.values()),
        "failed_checks": [k for k, v in checks.items() if not v],
    }


def evaluate_ignition_filters(start: str = FORMAL_WIN[0],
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

    # 事件候选 (与 R3.7 完全一致)
    events = _flag(raw1, "E_core", pos)

    # 过滤器
    ret5 = core_idx / core_idx.shift(5) - 1.0
    panel = _merge_series(panel, ret5, "core_ret5")
    r1 = close / close.shift(1) - 1.0
    r3 = close / close.shift(3) - 1.0
    panel = _merge_series(panel, r1.sub(r1.mean(axis=1), axis=0), "ex1")
    panel = _merge_series(panel, r3.sub(r3.mean(axis=1), axis=0), "ex3")

    first = _first_flags(raw1, pos)
    events = events.merge(first, on=["trade_date", "concept_code"], how="left")
    events["is_first20"] = events["is_first20"].fillna(0).astype(int)
    events = events.merge(panel[["trade_date", "concept_code", "core_ret5", "ex1", "ex3"]],
                          on=["trade_date", "concept_code"], how="left")

    anchors = _anchor_table(core_idx)

    base_merged = _attach_anchor(
        _attach(panel, events.drop(columns=["core_ret5", "ex1", "ex3"]), close),
        anchors, pos)
    baseline = _stats(_window(base_merged, FORMAL_WIN))
    f3_rows = int(((events["ex1"] > 0) & (events["ex3"] < 0.05)).sum())

    out: Dict[str, Any] = {
        "ok": True, "start": start, "end": end,
        "rows": int(len(panel)), "days": int(panel["trade_date"].nunique()),
        "anchor_source": "core",
        "core": {"nodes": len(nodes),
                 "concepts_with_core": len({k.split("|")[1] for k in core_sets}),
                 "reproducible": reproducible},
        "baseline": baseline,
        "filters": {
            "F1_max_ret5": F1_MAX_RET5,
            "F2_lookback": F2_LOOKBACK,
            "F3_rows_report_only": f3_rows,
            "event_pool": int(len(events)),
        },
        "candidates": {}, "passed_items": [], "near_pass_items": [],
        "note": "S0 为未过滤对照, 不判定; F3 仅报告",
    }

    for name, needed in CANDIDATES.items():
        cond = pd.Series(True, index=events.index)
        if "F1" in needed:
            cond &= events["core_ret5"] < F1_MAX_RET5
        if "F2" in needed:
            cond &= events["is_first20"] == 1
        sub = events[cond.fillna(False)]
        merged = _attach_anchor(
            _attach(panel, sub.drop(columns=["core_ret5", "ex1", "ex3"]), close),
            anchors, pos)
        res = _evaluate(merged, baseline, reproducible)
        out["candidates"][name] = res

    for k, v in out["candidates"].items():
        if v["passed"]:
            out["passed_items"].append(k)
        elif v["failed_checks"] == ["dist_share"]:
            out["near_pass_items"].append(k)

    out["passed_items"].sort(
        key=lambda k: out["candidates"][k]["formal"]["events"], reverse=True)
    out["passed"] = bool(out["passed_items"])
    return out
