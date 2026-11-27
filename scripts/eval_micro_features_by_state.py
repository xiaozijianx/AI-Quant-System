# -*- coding: utf-8 -*-
"""D1 微结构特征的状态靶子体检 (只读).

不看收益 IC。对每个状态迁移行:
- Q3b: 当前不在 ferment/advance, 未来 3 日进入 ferment/advance
- Q4b: 当前不在 ebb, 未来 3 日进入 ebb
- Q5c: 当前不在 climax, 未来 3 日进入 climax
在每个当前状态内部按特征分五档, 看目标状态发生率是否被拉开;
同时报绝对发生率、提升倍数、单调方向与样本量。
产物: data/d1_state_target_eval.json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation.rotation_core import execute_query  # noqa: E402

TARGETS = {
    "Q3b_start": {"stages": ("ferment", "advance"), "horizon": 3},
    "Q4b_ebb": {"stages": ("ebb",), "horizon": 3},
    "Q5c_climax": {"stages": ("climax",), "horizon": 3},
}
MIN_STAGE_ROWS = 100
MIN_BUCKET_ROWS = 30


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
    return df


def _target_label(df: pd.DataFrame, stages: tuple, horizon: int) -> pd.Series:
    cols = [f"s{h}" for h in range(1, horizon + 1)]
    hit = df[cols].isin(stages).any(axis=1)
    eligible = ~df["stage"].isin(stages)
    return pd.Series(np.where(eligible, hit.astype(int), np.nan),
                     index=df.index, dtype="float")


def _evaluate(df: pd.DataFrame, feature: str, label: str) -> Dict[str, Any]:
    """在当前状态内部做五档分层; 方向未知, 上下两端都报."""
    out: Dict[str, Any] = {"stages": {}}
    for stage, g in df.groupby("stage"):
        sub = g.dropna(subset=[feature, label])
        if len(sub) < MIN_STAGE_ROWS or sub[label].nunique() < 2:
            continue
        try:
            bins = pd.qcut(sub[feature].rank(method="first"), 5,
                           labels=False, duplicates="drop")
        except ValueError:
            continue
        layer = sub.groupby(bins)[label].agg(["mean", "size"])
        layer = layer[layer["size"] >= MIN_BUCKET_ROWS]
        if len(layer) < 4:
            continue
        rates = [float(v) for v in layer["mean"].tolist()]
        base = float(sub[label].mean())
        top, bottom = rates[-1], rates[0]
        best = max(top, bottom)
        direction = ("increasing" if rates[-1] > rates[0]
                     else "decreasing" if rates[-1] < rates[0] else "flat")
        mono_up = all(rates[i] <= rates[i + 1] for i in range(len(rates) - 1))
        mono_down = all(rates[i] >= rates[i + 1] for i in range(len(rates) - 1))
        # 分半稳定: 前后两段的方向是否一致
        dates = sorted(sub["trade_date"].unique())
        mid = dates[len(dates) // 2] if dates else None
        halves: Dict[str, Any] = {}
        for tag, part in (("H1", sub[sub["trade_date"] < mid]),
                          ("H2", sub[sub["trade_date"] >= mid])):
            if len(part) < MIN_STAGE_ROWS or part[label].nunique() < 2:
                continue
            try:
                pb = pd.qcut(part[feature].rank(method="first"), 5,
                             labels=False, duplicates="drop")
            except ValueError:
                continue
            pl = part.groupby(pb)[label].agg(["mean", "size"])
            pl = pl[pl["size"] >= MIN_BUCKET_ROWS]
            if len(pl) < 4:
                continue
            halves[tag] = {
                "rows": int(len(part)),
                "base_rate": round(float(part[label].mean()), 4),
                "top": round(float(pl["mean"].iloc[-1]), 4),
                "bottom": round(float(pl["mean"].iloc[0]), 4),
            }
        out["stages"][str(stage)] = {
            "rows": int(len(sub)),
            "base_rate": round(base, 4),
            "rates": [round(v, 4) for v in rates],
            "buckets": [int(v) for v in layer["size"].tolist()],
            "top": round(top, 4),
            "bottom": round(bottom, 4),
            "best": round(best, 4),
            "best_lift": round(best / base, 2) if base else None,
            "direction": direction,
            "monotonic": bool(mono_up or mono_down),
            "halves": halves,
        }
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="D1 状态靶子体检")
    parser.add_argument("--start", default="2026-01-26")
    parser.add_argument("--end", default="2026-11-16")
    parser.add_argument("--report", default="data/d1_state_target_eval.json")
    args = parser.parse_args()

    feats = _load_features(args.start, args.end)
    states = _load_states(args.start, args.end)
    if feats.empty or states.empty:
        print(json.dumps({"ok": False, "message": "特征或状态为空"},
                         ensure_ascii=False))
        return
    df = states.merge(feats, on=["trade_date", "concept_code"], how="inner")
    feature_cols = [c for c in feats.columns
                    if c not in ("trade_date", "concept_code")]

    report: Dict[str, Any] = {
        "ok": True, "start": args.start, "end": args.end,
        "rows": int(len(df)), "days": int(df["trade_date"].nunique()),
        "targets": {},
    }
    for name, cfg in TARGETS.items():
        label = f"y_{name}"
        df[label] = _target_label(df, cfg["stages"], cfg["horizon"])
        eligible = df.dropna(subset=[label])
        res: Dict[str, Any] = {
            "target": f"enter_{'/'.join(cfg['stages'])}_{cfg['horizon']}d",
            "base_rate": round(float(eligible[label].mean()), 4),
            "rows": int(len(eligible)),
            "features": {},
        }
        for feature in feature_cols:
            res["features"][feature] = _evaluate(df, feature, label)
        report["targets"][name] = res

    path = ROOT / args.report
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str),
                    encoding="utf-8")

    print(f"D1 状态靶子体检: {args.start} ~ {args.end}, rows={report['rows']}")
    for name, res in report["targets"].items():
        print(f"\n[{name}] target={res['target']} base={res['base_rate']} "
              f"rows={res['rows']}")
        rows = []
        for feature, item in res["features"].items():
            for stage, s in item["stages"].items():
                rows.append((feature, stage, s["base_rate"], s["best"],
                             s["best_lift"], s["monotonic"], s["direction"]))
        rows.sort(key=lambda r: (r[4] or 0), reverse=True)
        for r in rows[:12]:
            print(f"  {r[0]:<20}{r[1]:<10} base={r[2]:<7}{r[3]:<7}"
                  f"lift={r[4]:<5} mono={r[5]} {r[6]}")


if __name__ == "__main__":
    main()
