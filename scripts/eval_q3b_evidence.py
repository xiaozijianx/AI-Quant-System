# -*- coding: utf-8 -*-
"""Q3b 阶段条件证据验证 (只读).

基线: q3b_n3_start 顶部 10% 的 3 日启动命中率。
证据: 弱阶段用 touch_n, 高潮阶段用 margin_net_ratio, 都在当日同阶段内取分位。
比较基线、纯证据、基线+证据三种口径的命中率、月度最低与分半稳定。
不改主口径, 不写生产表。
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
START_STAGES = ("ferment", "advance")
EVIDENCE_FEATURE = {"weak": "touch_n", "climax": "margin_net_ratio"}
TOP_Q = 0.9
EVID_Q = 0.8


def _load_signal(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, entity_code AS concept_code,
               value AS base_p
        FROM rotation_signal_daily
        WHERE signal_key = 'q3b_n3_start' AND status <> 'unavailable'
          AND trade_date BETWEEN %s AND %s
        """, (start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["base_p"] = pd.to_numeric(df["base_p"], errors="coerce")
    return df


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
    df["y"] = df[[f"s{h}" for h in (1, 2, 3)]].isin(START_STAGES).any(axis=1)
    df["y"] = np.where(df["stage"].isin(START_STAGES), np.nan, df["y"].astype(float))
    return df


def _load_features(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, concept_code, feature_key, value
        FROM rotation_feature_micro_daily
        WHERE feature_key IN ('touch_n', 'margin_net_ratio')
          AND trade_date BETWEEN %s AND %s
        """, (start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["value"] = pd.to_numeric(df["value"], errors="coerce")
    return df.pivot_table(index=["trade_date", "concept_code"],
                          columns="feature_key", values="value").reset_index()


def _monthly(df: pd.DataFrame, mask: pd.Series, label: str = "y") -> Dict[str, Any]:
    part = df[mask].dropna(subset=[label]).copy()
    if part.empty:
        return {}
    part["ym"] = part["trade_date"].str[:7]
    g = part.groupby("ym")[label].agg(["mean", "size"])
    g = g[g["size"] >= 10]
    if g.empty:
        return {}
    return {"months": int(len(g)), "min": round(float(g["mean"].min()), 4),
            "median": round(float(g["mean"].median()), 4),
            "max": round(float(g["mean"].max()), 4)}


def _halves(df: pd.DataFrame, mask: pd.Series) -> Dict[str, Any]:
    part = df[mask].dropna(subset=["y"])
    if part.empty:
        return {}
    dates = sorted(df["trade_date"].unique())
    mid = dates[len(dates) // 2]
    out = {}
    for tag, sub in (("H1", part[part["trade_date"] < mid]),
                     ("H2", part[part["trade_date"] >= mid])):
        if len(sub):
            out[tag] = {"rows": int(len(sub)),
                        "rate": round(float(sub["y"].mean()), 4)}
    return out


def _summary(df: pd.DataFrame, mask: pd.Series, name: str) -> Dict[str, Any]:
    part = df[mask].dropna(subset=["y"])
    base = float(df.dropna(subset=["y"])["y"].mean())
    if part.empty:
        return {"name": name, "rows": 0}
    rate = float(part["y"].mean())
    return {
        "name": name, "rows": int(len(part)),
        "rate": round(rate, 4),
        "lift": round(rate / base, 2) if base else None,
        "days": int(part["trade_date"].nunique()),
        "monthly": _monthly(df, mask),
        "halves": _halves(df, mask),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Q3b 阶段条件证据验证")
    parser.add_argument("--start", default="2026-01-26")
    parser.add_argument("--end", default="2026-11-16")
    parser.add_argument("--report", default="data/d2_q3b_evidence.json")
    args = parser.parse_args()

    sig = _load_signal(args.start, args.end)
    st = _load_states(args.start, args.end)
    feats = _load_features(args.start, args.end)
    df = sig.merge(st, on=["trade_date", "concept_code"], how="inner")
    df = df.merge(feats, on=["trade_date", "concept_code"], how="inner")
    df = df.dropna(subset=["base_p", "y"]).reset_index(drop=True)
    if df.empty:
        print(json.dumps({"ok": False, "message": "无有效样本"}, ensure_ascii=False))
        return

    # 基线: 当日 base_p 分位
    df["base_pct"] = df.groupby("trade_date")["base_p"].rank(pct=True)
    # 证据: 弱阶段 touch_n, 高潮阶段 margin_net_ratio, 同阶段内当日分位
    df["evidence_raw"] = np.where(
        df["stage"].isin(WEAK_STAGES), df.get("touch_n"),
        np.where(df["stage"].eq("climax"), df.get("margin_net_ratio"), np.nan))
    df["evidence_pct"] = np.nan
    for (_, stage), idx in df.groupby(["trade_date", "stage"]).groups.items():
        if not stage in ("ice", "unknown", "ebb", "diverge", "climax"):
            continue
        vals = df.loc[idx, "evidence_raw"]
        df.loc[idx, "evidence_pct"] = vals.rank(pct=True)

    base_mask = df["base_pct"] >= TOP_Q
    ev_mask = df["evidence_pct"] >= EVID_Q
    both_mask = base_mask & ev_mask
    ev_stage_mask = ev_mask & df["stage"].isin(WEAK_STAGES + ("climax",))

    report = {
        "ok": True, "start": args.start, "end": args.end,
        "rows": int(len(df)), "days": int(df["trade_date"].nunique()),
        "target": "future3_enter_ferment_or_advance",
        "base_rate": round(float(df["y"].mean()), 4),
        "rules": {
            "baseline_top10": _summary(df, base_mask, "基线顶部10%"),
            "evidence_top20": _summary(df, ev_stage_mask, "纯证据顶部20%"),
            "baseline_and_evidence": _summary(df, both_mask, "基线+证据"),
            "evidence_in_weak": _summary(
                df, ev_mask & df["stage"].isin(WEAK_STAGES), "弱阶段证据"),
            "evidence_in_climax": _summary(
                df, ev_mask & df["stage"].eq("climax"), "高潮阶段证据"),
        },
        "stage_rows": {str(k): int(v) for k, v in
                       df["stage"].value_counts().items()},
    }
    path = ROOT / args.report
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str),
                    encoding="utf-8")

    print(f"Q3b 证据验证: {args.start} ~ {args.end}, rows={report['rows']}, "
          f"base={report['base_rate']}")
    for key, item in report["rules"].items():
        print(f"  {key:<24} rows={item.get('rows'):<6} rate={item.get('rate')} "
              f"lift={item.get('lift')} monthly_min="
              f"{(item.get('monthly') or {}).get('min')} "
              f"halves={item.get('halves')}")


if __name__ == "__main__":
    main()
