# -*- coding: utf-8 -*-
"""第一层: 状态条件证据字典.

对每个预测行, 在每个当前状态下, 检查微观结构特征能否拉开目标状态的发生率:
- Q3b: 未来 3 日进入 ferment/advance
- Q4b: 未来 3 日进入 ebb
- Q4c: 未来 5 日最大回撤 <= -8%
- Q5c: 未来 3 日进入 climax
- Q3a: E1 事件后 5 日进入 ferment/advance (只在 E1 事件内)

口径: 全历史, 包含成分快照前推段, 不过滤 is_backfilled。

采用标准:
- 该状态内样本 >= 200, 每档 >= 30
- 较好一端绝对发生率 >= max(10%, 1.5 倍基准)
- 前后两段方向一致, 且两段较好一端都 >= 1.2 倍各自基准
- 五档单调, 或顶底差 >= 5pp

输出: data/evidence_library.json
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation.rotation_core import execute_query  # noqa: E402
from services.rotation_state.versions import MAIN as STATE_VERSION  # noqa: E402
from services.rotation_eval.event_eval import _load_close  # noqa: E402

MIN_ROWS = 200
MIN_BUCKET = 30
MIN_LIFT = 1.5
MIN_HALF_LIFT = 1.2
MIN_GAP_PP = 5.0
MIN_ABS = 0.10

START_STAGES = ("ferment", "advance")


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


def _load_states(start: str, end: str, horizon: int = 5) -> pd.DataFrame:
    rows = execute_query(
        f"""
        SELECT trade_date::text AS trade_date, entity_key AS concept_code, stage
        FROM trade_rotation_state_stage_v2
        WHERE state_version = '{STATE_VERSION}' AND trade_date BETWEEN %s AND %s
        ORDER BY entity_key, trade_date
        """, (start, end))
    df = pd.DataFrame.from_records(rows)
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    g = df.groupby("concept_code", sort=False)
    for h in range(1, horizon + 1):
        df[f"s{h}"] = g["stage"].shift(-h)
    return df


def _drawdown(close: pd.DataFrame, horizon: int = 5,
              threshold: float = -0.08) -> pd.DataFrame:
    fwd_min = (close.shift(-1).rolling(horizon, min_periods=1).min()
               .shift(-(horizon - 1)))
    dd = fwd_min / close - 1.0
    flat = dd.stack().rename("dd").reset_index()
    flat.columns = ["trade_date", "concept_code", "dd"]
    flat["trade_date"] = flat["trade_date"].astype(str).str[:10]
    flat["concept_code"] = flat["concept_code"].astype(str)
    flat = flat.dropna(subset=["dd"])
    flat["y"] = (flat["dd"] <= threshold).astype(float)
    return flat[["trade_date", "concept_code", "y"]]


def _target(panel: pd.DataFrame, stages: Tuple[str, ...], horizon: int,
            exclude_current: bool = True) -> pd.Series:
    cols = [f"s{h}" for h in range(1, horizon + 1)]
    hit = panel[cols].isin(stages).any(axis=1).astype(float)
    if exclude_current:
        hit = hit.where(~panel["stage"].isin(stages))
    return hit


def _stats(sub: pd.DataFrame, feature: str, label: str) -> Optional[Dict[str, Any]]:
    part = sub.dropna(subset=[feature, label])
    if len(part) < MIN_ROWS or part[label].nunique() < 2:
        return None
    try:
        bins = pd.qcut(part[feature].rank(method="first"), 5,
                       labels=False, duplicates="drop")
    except ValueError:
        return None
    layer = part.groupby(bins)[label].agg(["mean", "size"])
    layer = layer[layer["size"] >= MIN_BUCKET]
    if len(layer) < 4:
        return None
    rates = [float(v) for v in layer["mean"].tolist()]
    base = float(part[label].mean())
    top, bottom = rates[-1], rates[0]
    best = max(top, bottom)
    direction = "increasing" if top >= bottom else "decreasing"
    mono = (all(rates[i] <= rates[i + 1] for i in range(len(rates) - 1))
            or all(rates[i] >= rates[i + 1] for i in range(len(rates) - 1)))
    gap = abs(top - bottom) * 100

    # 分半: 两段都要在同方向上有提升
    dates = sorted(part["trade_date"].unique())
    mid = dates[len(dates) // 2]
    halves: Dict[str, Any] = {}
    half_ok = True
    for tag, seg in (("H1", part[part["trade_date"] < mid]),
                     ("H2", part[part["trade_date"] >= mid])):
        if len(seg) < MIN_ROWS // 2 or seg[label].nunique() < 2:
            half_ok = False
            continue
        try:
            hb = pd.qcut(seg[feature].rank(method="first"), 5,
                         labels=False, duplicates="drop")
        except ValueError:
            half_ok = False
            continue
        hl = seg.groupby(hb)[label].agg(["mean", "size"])
        hl = hl[hl["size"] >= MIN_BUCKET // 2]
        if len(hl) < 4:
            half_ok = False
            continue
        h_rate = float(hl["mean"].iloc[-1] if direction == "increasing"
                       else hl["mean"].iloc[0])
        h_base = float(seg[label].mean())
        lift = h_rate / h_base if h_base else 0.0
        halves[tag] = {"rows": int(len(seg)), "base": round(h_base, 4),
                       "best": round(h_rate, 4), "lift": round(lift, 2)}
        half_ok = half_ok and lift >= MIN_HALF_LIFT

    adopted = (best >= max(MIN_ABS, MIN_LIFT * base) and half_ok
               and (mono or gap >= MIN_GAP_PP))
    return {
        "rows": int(len(part)),
        "base_rate": round(base, 4),
        "rates": [round(v, 4) for v in rates],
        "buckets": [int(v) for v in layer["size"].tolist()],
        "top": round(top, 4),
        "bottom": round(bottom, 4),
        "best": round(best, 4),
        "lift": round(best / base, 2) if base else None,
        "direction": direction,
        "monotonic": bool(mono),
        "gap_pp": round(gap, 2),
        "halves": halves,
        "adopted": bool(adopted),
    }


def _evaluate_row(panel: pd.DataFrame, target: pd.Series,
                  feature_cols: List[str]) -> Dict[str, Any]:
    df = panel.copy()
    df["y"] = target
    df = df.dropna(subset=["y"])
    out: Dict[str, Any] = {
        "base_rate": round(float(df["y"].mean()), 4),
        "rows": int(len(df)),
        "stages": {},
    }
    for stage, sub in df.groupby("stage"):
        feats: Dict[str, Any] = {}
        adopted: List[str] = []
        for f in feature_cols:
            s = _stats(sub, f, "y")
            if s is None:
                continue
            feats[f] = s
            if s["adopted"]:
                adopted.append(f)
        if feats:
            out["stages"][str(stage)] = {
                "rows": int(len(sub)),
                "features": feats,
                "adopted": adopted,
            }
    out["adopted_count"] = sum(len(v["adopted"]) for v in out["stages"].values())
    out["stages_with_evidence"] = sum(
        1 for v in out["stages"].values() if v["adopted"])
    return out


def _composite_validation(df: pd.DataFrame, target: pd.Series,
                          stage_map: Dict[str, Dict[str, str]]) -> Dict[str, Any]:
    """按状态条件合成证据分: 每个状态只用该状态采纳的特征."""
    work = df.copy()
    work["y"] = target
    work["evidence"] = np.nan
    for stage, feats in stage_map.items():
        idx = work.index[work["stage"] == stage]
        if len(idx) == 0:
            continue
        parts = []
        for feat, direction in feats.items():
            if feat not in work.columns:
                continue
            pct = work.loc[idx].groupby("trade_date")[feat].rank(pct=True)
            parts.append(pct if direction == "increasing" else 1.0 - pct)
        if parts:
            work.loc[idx, "evidence"] = pd.concat(parts, axis=1).mean(axis=1)
    part = work.dropna(subset=["evidence", "y"])
    if part.empty:
        return {}
    thr = 0.8
    top = part[part["evidence"] >= thr]
    base = float(part["y"].mean())
    if top.empty:
        return {}
    rate = float(top["y"].mean())
    dates = sorted(part["trade_date"].unique())
    mid = dates[len(dates) // 2]
    halves = {}
    for tag, seg in (("H1", part[part["trade_date"] < mid]),
                     ("H2", part[part["trade_date"] >= mid])):
        st = seg[seg["evidence"] >= thr]
        if len(st):
            halves[tag] = {"rows": int(len(st)),
                           "rate": round(float(st["y"].mean()), 4)}
    return {
        "rows": int(len(part)), "base_rate": round(base, 4),
        "top_rows": int(len(top)), "top_rate": round(rate, 4),
        "top_lift": round(rate / base, 2) if base else None,
        "halves": halves,
    }


def build(start: str, end: str) -> Dict[str, Any]:
    features = _load_features(start, end)
    states = _load_states(start, end, horizon=5)
    close = _load_close(start, end)
    if features.empty or states.empty or close.empty:
        return {"ok": False, "message": "特征、状态或行情为空"}
    df = states.merge(features, on=["trade_date", "concept_code"], how="inner")
    feature_cols = [c for c in features.columns
                    if c not in ("trade_date", "concept_code")]
    dd = _drawdown(close)
    df = df.merge(dd, on=["trade_date", "concept_code"], how="left")

    rows: Dict[str, Any] = {}
    rows["Q3b"] = _evaluate_row(
        df, _target(df, START_STAGES, 3), feature_cols)
    rows["Q3b"]["target"] = "enter_ferment_or_advance_3d"
    rows["Q4b"] = _evaluate_row(
        df, _target(df, ("ebb",), 3), feature_cols)
    rows["Q4b"]["target"] = "enter_ebb_3d"
    rows["Q5c"] = _evaluate_row(
        df, _target(df, ("climax",), 3), feature_cols)
    rows["Q5c"]["target"] = "enter_climax_3d"
    rows["Q4c"] = {"target": "drawdown_5d_le_-8pct", "stages": {},
                   "base_rate": round(float(df["y"].dropna().mean()), 4)
                   if df["y"].notna().any() else None,
                   "rows": int(df["y"].notna().sum())}
    for stage, sub in df.dropna(subset=["y"]).groupby("stage"):
        feats: Dict[str, Any] = {}
        adopted: List[str] = []
        for f in feature_cols:
            s = _stats(sub, f, "y")
            if s is None:
                continue
            feats[f] = s
            if s["adopted"]:
                adopted.append(f)
        if feats:
            rows["Q4c"]["stages"][str(stage)] = {
                "rows": int(len(sub)), "features": feats,
                "adopted": adopted}
    rows["Q4c"]["adopted_count"] = sum(
        len(v["adopted"]) for v in rows["Q4c"]["stages"].values())
    rows["Q4c"]["stages_with_evidence"] = sum(
        1 for v in rows["Q4c"]["stages"].values() if v["adopted"])

    # Q3a: 只在 E1 事件内看未来 5 日启动
    ev = execute_query(
        """
        SELECT trade_date::text AS trade_date, concept_code
        FROM rotation_event_label
        WHERE event_version = 'evt_v6' AND event_type = 'E1'
          AND trade_date BETWEEN %s AND %s
        """, (start, end))
    if ev:
        evdf = pd.DataFrame.from_records(ev)
        evdf["trade_date"] = evdf["trade_date"].astype(str).str[:10]
        evdf["concept_code"] = evdf["concept_code"].astype(str)
        e1 = df.merge(evdf.drop_duplicates(),
                      on=["trade_date", "concept_code"], how="inner")
        rows["Q3a"] = _evaluate_row(
            e1, _target(e1, START_STAGES, 5, exclude_current=False),
            feature_cols)
        rows["Q3a"]["target"] = "E1_then_enter_ferment_or_advance_5d"
    else:
        rows["Q3a"] = {"target": "E1_then_enter_ferment_or_advance_5d",
                       "message": "区间无 E1 事件", "stages": {}}

    # 组合证据验证: 每个状态只用该状态采纳的特征
    targets = {
        "Q3b": _target(df, START_STAGES, 3),
        "Q4b": _target(df, ("ebb",), 3),
        "Q5c": _target(df, ("climax",), 3),
        "Q4c": df["y"],
    }
    validations: Dict[str, Any] = {}
    for key in ("Q3b", "Q4b", "Q5c", "Q4c"):
        stage_map: Dict[str, Dict[str, str]] = {}
        for stage, item in rows[key]["stages"].items():
            if not item.get("adopted"):
                continue
            stage_map[stage] = {
                f: item["features"][f]["direction"] for f in item["adopted"]
            }
        if stage_map:
            validations[key] = _composite_validation(df, targets[key], stage_map)

    return {
        "ok": True, "start": start, "end": end,
        "rows": int(len(df)), "days": int(df["trade_date"].nunique()),
        "criteria": {
            "min_rows": MIN_ROWS, "min_bucket": MIN_BUCKET,
            "min_lift": MIN_LIFT, "min_half_lift": MIN_HALF_LIFT,
            "min_gap_pp": MIN_GAP_PP, "min_abs": MIN_ABS,
        },
        "registry": rows,
        "composite_validation": validations,
    }
