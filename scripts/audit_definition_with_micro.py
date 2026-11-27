# -*- coding: utf-8 -*-
"""定义层体检: Q1 阶段与 Q6 事件是否需要修改 (只读).

两件事:
1. Q1: 阶段标签与结构质量是否冲突; 冲突样本的后续迁移是否不同。
   若冲突样本的迁移率显著不同, 说明阶段定义缺少结构证据。
2. Q6: E1/B1a 事件内部再按结构质量分层, 看事件命中率能否被拉开。
   若能, 说明事件定义可以增加结构条件。

严格窗口与发现窗口分开报告; 只读, 不改生产。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation.rotation_core import execute_query  # noqa: E402

WEAK_STAGES = ("ice", "unknown", "ebb", "diverge")
STRONG_STAGES = ("ferment", "advance", "climax")
START_STAGES = ("ferment", "advance")
MIN_ROWS = 50


def _load_features(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, concept_code, feature_key, value
        FROM rotation_feature_micro_daily
        WHERE trade_date BETWEEN %s AND %s
        """, (start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["value"] = pd.to_numeric(df["value"], errors="coerce")
    return df.pivot_table(index=["trade_date", "concept_code"],
                          columns="feature_key", values="value").reset_index()


def _load_states(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, entity_key AS concept_code, stage
        FROM trade_rotation_state_stage_v2
        WHERE state_version = 'state_v2' AND trade_date BETWEEN %s AND %s
        ORDER BY entity_key, trade_date
        """, (start, end))
    df = pd.DataFrame.from_records(rows)
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    g = df.groupby("concept_code", sort=False)
    for h in (1, 2, 3):
        df[f"s{h}"] = g["stage"].shift(-h)
    df["y_start"] = df[[f"s{h}" for h in (1, 2, 3)]].isin(START_STAGES).any(axis=1)
    df["y_ebb"] = df[[f"s{h}" for h in (1, 2, 3)]].eq("ebb").any(axis=1)
    return df


def _rate(df: pd.DataFrame, col: str) -> Optional[float]:
    v = df[col].dropna()
    return round(float(v.mean()), 4) if len(v) else None


def _q1_conflict(df: pd.DataFrame) -> Dict[str, Any]:
    """弱阶段里结构活跃、强阶段里结构缺失, 两类冲突的迁移率对比."""
    weak = df[df["stage"].isin(WEAK_STAGES)].copy()
    strong = df[df["stage"].isin(STRONG_STAGES)].copy()
    weak_active = weak[weak["seal_n"].fillna(0) >= 2]
    weak_calm = weak[weak["seal_n"].fillna(0) == 0]
    strong_absent = strong[strong["seal_n"].fillna(0) == 0]
    strong_present = strong[strong["seal_n"].fillna(0) >= 1]
    out = {
        "weak_stage_active": {
            "rows": int(len(weak_active)),
            "next3_start_rate": _rate(weak_active, "y_start"),
        },
        "weak_stage_calm": {
            "rows": int(len(weak_calm)),
            "next3_start_rate": _rate(weak_calm, "y_start"),
        },
        "strong_stage_absent": {
            "rows": int(len(strong_absent)),
            "next3_ebb_rate": _rate(strong_absent, "y_ebb"),
        },
        "strong_stage_present": {
            "rows": int(len(strong_present)),
            "next3_ebb_rate": _rate(strong_present, "y_ebb"),
        },
    }
    a = out["weak_stage_active"]["next3_start_rate"]
    b = out["weak_stage_calm"]["next3_start_rate"]
    c = out["strong_stage_absent"]["next3_ebb_rate"]
    d = out["strong_stage_present"]["next3_ebb_rate"]
    out["weak_gap_pp"] = None if a is None or b is None else round((a - b) * 100, 2)
    out["strong_gap_pp"] = None if c is None or d is None else round((c - d) * 100, 2)
    return out


def _quintile_block(sub: pd.DataFrame, feature: str,
                    label: str) -> Optional[Dict[str, Any]]:
    part = sub.dropna(subset=[feature, label])
    if len(part) < MIN_ROWS or part[label].nunique() < 2:
        return None
    try:
        bins = pd.qcut(part[feature].rank(method="first"), 5,
                       labels=False, duplicates="drop")
    except ValueError:
        return None
    layer = part.groupby(bins)[label].agg(["mean", "size"])
    if len(layer) < 4:
        return None
    return {
        "rows": int(len(part)),
        "base_rate": round(float(part[label].mean()), 4),
        "rates": [round(float(v), 4) for v in layer["mean"].tolist()],
        "buckets": [int(v) for v in layer["size"].tolist()],
        "top": round(float(layer["mean"].iloc[-1]), 4),
        "lift": (round(float(layer["mean"].iloc[-1]) / part[label].mean(), 2)
                 if part[label].mean() else None),
    }


def _q6_events(df: pd.DataFrame, start: str, end: str) -> Dict[str, Any]:
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, concept_code, event_type
        FROM rotation_event_label
        WHERE event_version = 'evt_v6' AND trade_date BETWEEN %s AND %s
          AND event_type IN ('E1', 'E4', 'B1a', 'B3')
        """, (start, end))
    ev = pd.DataFrame.from_records(rows)
    if ev.empty:
        return {}
    ev["trade_date"] = ev["trade_date"].astype(str).str[:10]
    ev["concept_code"] = ev["concept_code"].astype(str)
    out: Dict[str, Any] = {}
    specs = {
        "E1": ("y_start", ("touch_n", "seal_rate", "margin_net_ratio")),
        "E4": ("y_start", ("touch_n", "seal_rate", "margin_net_ratio")),
        "B1a": ("y_ebb", ("fail_rate", "seal_rate", "margin_net_ratio")),
        "B3": ("y_ebb", ("fail_rate", "seal_rate", "margin_net_ratio")),
    }
    for etype, (label, feats) in specs.items():
        sub = ev[ev["event_type"] == etype]
        if sub.empty:
            continue
        m = df.merge(sub[["trade_date", "concept_code"]],
                     on=["trade_date", "concept_code"], how="inner")
        block = {"events": int(len(m)), "base_rate": _rate(m, label),
                 "features": {}}
        for f in feats:
            q = _quintile_block(m, f, label)
            if q:
                block["features"][f] = q
        out[etype] = block
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="Q1/Q6 定义层体检")
    parser.add_argument("--start", default="2026-08-03")
    parser.add_argument("--end", default="2026-11-16")
    parser.add_argument("--report", default="data/d1b_definition_audit.json")
    args = parser.parse_args()

    feats = _load_features(args.start, args.end)
    states = _load_states(args.start, args.end)
    df = states.merge(feats, on=["trade_date", "concept_code"], how="inner")

    report = {
        "ok": True, "start": args.start, "end": args.end,
        "rows": int(len(df)), "days": int(df["trade_date"].nunique()),
        "q1": _q1_conflict(df),
        "q6": _q6_events(df, args.start, args.end),
    }
    path = ROOT / args.report
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str),
                    encoding="utf-8")

    print(f"定义层体检: {args.start} ~ {args.end}, rows={report['rows']}")
    print("\n[Q1 阶段与结构冲突]")
    for key, item in report["q1"].items():
        if isinstance(item, dict):
            print(f"  {key:<24} rows={item['rows']:<6} "
                  f"start={item.get('next3_start_rate')} "
                  f"ebb={item.get('next3_ebb_rate')}")
    print(f"  弱阶段缺口 {report['q1']['weak_gap_pp']}pp, "
          f"强阶段缺口 {report['q1']['strong_gap_pp']}pp")
    print("\n[Q6 事件内部质量分层]")
    for etype, block in report["q6"].items():
        print(f"  {etype}: events={block['events']} base={block['base_rate']}")
        for f, q in block["features"].items():
            print(f"    {f:<18} top={q['top']} lift={q['lift']} "
                  f"rates={q['rates']} n={q['buckets']}")


if __name__ == "__main__":
    main()
