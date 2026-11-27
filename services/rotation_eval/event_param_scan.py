# -*- coding: utf-8 -*-
"""R4.5 Phase 0: 事件参数敏感性扫描.

目的: 在不改判定门槛的前提下, 判断 E1/E2/E4/B1a/B1b/B2 是否存在
"原参数只差一点"或"参数邻域稳定"的可用组合。

方法:
- 单轴扫描 (one-at-a-time): 每次只改一个参数, 便于判断邻域稳健性;
- 复用 evt_v5 的构建与四类校验 (outcome / size / independence);
- 额外约束: 事件数 >= 20, 且同一轴上下各一档都必须方向一致、size 达标、桶覆盖完整。
"""
from __future__ import annotations

import copy
import json
from typing import Any, Dict, List, Optional

import pandas as pd

from services.rotation.rotation_core import member_set_eval_start
from services.rotation_eval.event_validation import _outcome_panel, _validate_type
from services.rotation_eval.events import (
    DEFAULT_PARAMS,
    _load_panel,
    build_event_labels,
    load_events,
)

SCAN_EVENTS = ("E1", "E2", "E4", "B2")

# 单轴扫描网格: 包含默认值本身, 便于对比基准
GRIDS: Dict[str, Dict[str, List[Any]]] = {
    "E4": {
        "cold_rank": [0.25, 0.30, 0.35],
        "hot_rank": [0.45, 0.50, 0.55],
        "cold_days": [8, 10, 12],
    },
    "B2": {
        "min_members": [20, 30, 40],
        "crowd_min": [0.85, 0.90, 0.95],
    },
    "E1": {
        "small_min_nf": [2, 3, 4],
        "small_min_ratio": [0.10, 0.12, 0.15],
    },
}
MIN_EVENTS = 20


def _combos(event_type: str) -> List[Dict[str, Any]]:
    """生成单轴扫描组合; 默认值组合打上 is_default 标记."""
    out = [{"axis": "default", "value": None, "override": {}, "is_default": True}]
    seen = {json.dumps({}, sort_keys=True)}
    for axis, vals in GRIDS[event_type].items():
        for v in vals:
            if v == DEFAULT_PARAMS[event_type].get(axis):
                key = json.dumps({axis: v}, sort_keys=True)
                if key in seen:
                    continue
                out.append({"axis": axis, "value": v,
                            "override": {axis: v}, "is_default": False})
                seen.add(key)
                continue
            out.append({"axis": axis, "value": v,
                        "override": {axis: v}, "is_default": False})
            seen.add(json.dumps({axis: v}, sort_keys=True))
    return out


def _params_with(event_type: str, override: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    p = copy.deepcopy(DEFAULT_PARAMS)
    p[event_type].update(override)
    return p


def _metrics(etype: str, rows: List[Dict[str, Any]], panel: pd.DataFrame,
             excess: pd.DataFrame, eval_start: str) -> Dict[str, Any]:
    df = pd.DataFrame(rows)
    if df.empty:
        return {"events": 0, "passed": False, "pass_outcome": False,
                "pass_size": False, "pass_independence": True,
                "buckets": [], "size_corr": None, "outcome_mean": None}
    df = df[["trade_date", "concept_code", "event_type"]].copy()
    return _validate_type(etype, df, panel, excess, eval_start)


def _axis_stable(results: List[Dict[str, Any]]) -> Dict[str, bool]:
    """同一参数轴上所有取值都满足方向/size/桶覆盖, 才算稳定."""
    axes: Dict[str, List[Dict[str, Any]]] = {}
    for r in results:
        if r["is_default"]:
            continue
        axes.setdefault(r["axis"], []).append(r)
    out: Dict[str, bool] = {}
    for axis, items in axes.items():
        ok = True
        for r in items:
            m = r["metrics"]
            if (m.get("pass_outcome") is not True or m.get("pass_size") is not True
                    or (m.get("events") or 0) < MIN_EVENTS):
                ok = False
                break
        out[axis] = ok
    return out


def _verdict(results: List[Dict[str, Any]], axis_stable: Dict[str, bool],
             etype: str) -> Dict[str, Any]:
    """给出可上线 / 仅 shadow / 不上线结论, 并记录最接近通过的组合."""
    passed = [r for r in results
              if r["metrics"].get("passed") and (r["metrics"].get("events") or 0) >= MIN_EVENTS]
    near = []
    for r in results:
        m = r["metrics"]
        corr = m.get("size_corr")
        if (m.get("pass_outcome") is True and corr is not None
                and abs(corr) <= 0.25 and (m.get("events") or 0) >= MIN_EVENTS):
            near.append(r)
    base = next(r for r in results if r["is_default"])
    base_ok = base["metrics"].get("passed") and (base["metrics"].get("events") or 0) >= MIN_EVENTS

    if passed and all(axis_stable.values()) and axis_stable:
        verdict = "可全局上线"
        reason = "原参数或邻域稳定组合通过三项门槛"
    elif passed:
        verdict = "仅 shadow"
        reason = "有组合通过门槛, 但同轴邻域不稳定, 存在过拟合风险"
    elif near:
        verdict = "仅 shadow"
        reason = "方向正确且 size 接近门槛, 可作为只读观察, 不参与排序"
    elif etype == "E2":
        verdict = "反向警示"
        reason = "方向与启动相反, 改为伪启动警示, 不进入启动侧"
    else:
        verdict = "不上线"
        reason = "方向或结构不满足上线条件"

    best = None
    if passed:
        best = max(passed, key=lambda r: abs(r["metrics"].get("outcome_mean") or 0))
    elif near:
        best = min(near, key=lambda r: abs(r["metrics"].get("size_corr") or 1))
    return {
        "verdict": verdict, "reason": reason,
        "base_passed": bool(base_ok),
        "best_combo": (None if best is None else
                       {"axis": best["axis"], "value": best["value"],
                        "metrics": best["metrics"]}),
    }


def scan(start: str = "2026-07-03", end: str = "2026-10-30",
         events: Optional[List[str]] = None,
         version: str = "evt_v5") -> Dict[str, Any]:
    eval_start = member_set_eval_start()
    rows_all = load_events(version, "default", start, end)
    panel = _load_panel(start, end)
    excess = _outcome_panel(start, end)
    base_events = rows_all[["trade_date", "concept_code", "event_type"]] \
        if not rows_all.empty else pd.DataFrame()

    out: Dict[str, Any] = {}
    for etype in (events or SCAN_EVENTS):
        combos = _combos(etype)
        results: List[Dict[str, Any]] = []
        base_metrics = None
        for c in combos:
            if c["is_default"]:
                df = base_events[base_events["event_type"] == etype] \
                    if not base_events.empty else pd.DataFrame()
                if df.empty:
                    m = {"events": 0, "passed": False}
                else:
                    m = _validate_type(etype, df, panel, excess, eval_start)
                base_metrics = m
            else:
                built = build_event_labels(start=start, end=end,
                                           params=_params_with(etype, c["override"]),
                                           save=False, version=version,
                                           return_rows=True)
                if not built.get("ok"):
                    continue
                sub = [r for r in built["rows_data"] if r["event_type"] == etype]
                m = _metrics(etype, sub, panel, excess, eval_start)
            results.append({**c, "metrics": m})
        stable = _axis_stable(results)
        verdict = _verdict(results, stable, etype)
        if base_metrics is not None:
            verdict["base_metrics"] = base_metrics
        out[etype] = {
            **verdict,
            "axis_stable": stable,
            "results": results,
        }
    return {"ok": True, "start": start, "end": end, "eval_start": eval_start,
            "version": version, "min_events": MIN_EVENTS, "grids": GRIDS,
            "events": out}


def summary(payload: Dict[str, Any]) -> Dict[str, Any]:
    """精简输出, 便于命令行查看."""
    res = {}
    for etype, item in (payload.get("events") or {}).items():
        base = item.get("base_metrics") or {}
        res[etype] = {
            "verdict": item["verdict"],
            "reason": item["reason"],
            "events": base.get("events"),
            "outcome_mean": base.get("outcome_mean"),
            "positive_share": base.get("outcome_positive_share"),
            "size_corr": base.get("size_corr"),
            "pass_outcome": base.get("pass_outcome"),
            "pass_size": base.get("pass_size"),
            "axis_stable": item.get("axis_stable"),
            "best_combo": (None if not item.get("best_combo") else
                           {"axis": item["best_combo"]["axis"],
                            "value": item["best_combo"]["value"],
                            "events": item["best_combo"]["metrics"].get("events"),
                            "outcome_mean": item["best_combo"]["metrics"].get("outcome_mean"),
                            "size_corr": item["best_combo"]["metrics"].get("size_corr"),
                            "passed": item["best_combo"]["metrics"].get("passed")}),
        }
    return res
