# -*- coding: utf-8 -*-
"""R5.5 风险分解评估: 高潮 / 退潮 / 断板.

不新增合成分, 只评估已有分量:
- 退潮: M8 Risk 规则分位 (C5 已验证) + P5 10/20 日概率 (shadow);
- 高潮: 状态卡 p_climax_next3 / climax_level;
- 断板: 状态卡 break_risk (state.inputs.break_pct)。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict

import numpy as np
import pandas as pd
from sklearn.metrics import roc_auc_score

from services.rotation.rotation_core import execute_query
from services.rotation.table_router import state_table
from services.rotation_eval.eval_scope import is_fall, is_hmm, state_version

TOP_FRAC = 0.10


def _base(start: str, end: str) -> pd.DataFrame:
    """状态标签来源随口径走: 11 档读 stage_v2, 六档读 state_base。

    断板数/inputs 仍来自 state_base(11 档那边没有这两列), 按 (日期, 代码) 并回去。
    """
    if is_hmm():
        stage_rows = execute_query(
            f"""
            SELECT trade_date, entity_key AS concept_code, stage
            FROM trade_rotation_state_stage_v2
            WHERE state_version = '{state_version()}' AND entity_type = 'concept'
              AND trade_date BETWEEN %s AND %s
            ORDER BY entity_key, trade_date
            """, (start, end))
    else:
        stage_rows = execute_query(
            f"""
            SELECT trade_date, entity_key AS concept_code, stage
            FROM {state_table()}
            WHERE entity_type = 'concept' AND trade_date BETWEEN %s AND %s
            ORDER BY entity_key, trade_date
            """, (start, end))
    extra_rows = execute_query(
        f"""
        SELECT trade_date, entity_key AS concept_code, break_count
        FROM {state_table()}
        WHERE entity_type = 'concept' AND trade_date BETWEEN %s AND %s
        """, (start, end))
    df = pd.DataFrame.from_records(stage_rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["stage"] = df["stage"].astype(str)
    extra = pd.DataFrame.from_records(extra_rows)
    if not extra.empty:
        extra["trade_date"] = extra["trade_date"].astype(str).str[:10]
        extra["concept_code"] = extra["concept_code"].astype(str)
        df = df.merge(extra, on=["trade_date", "concept_code"], how="left")
    else:
        df["break_count"] = 0
    df["break_count"] = pd.to_numeric(df["break_count"], errors="coerce").fillna(0)
    g = df.groupby("concept_code", sort=False)
    df["next1"] = g["stage"].shift(-1)
    df["next2"] = g["stage"].shift(-2)
    df["next3"] = g["stage"].shift(-3)
    df["next_break"] = (g["break_count"].shift(-1) > 0).astype(int)
    if is_hmm():
        # 11 档: 高潮=未来 3 日进入 climax; 退潮=未来 3 日"走低"(与 Q4b 同一判据)
        nxt_climax = (df["next1"].eq("climax") | df["next2"].eq("climax")
                      | df["next3"].eq("climax"))
        nxt_fall = [bool(is_fall(c, n1) or is_fall(c, n2) or is_fall(c, n3))
                    for c, n1, n2, n3 in zip(df["stage"], df["next1"],
                                             df["next2"], df["next3"])]
        df["climax_event"] = nxt_climax.astype(int)
        df["ebb_event"] = pd.Series(nxt_fall, index=df.index).astype(int)
    else:
        nxt_climax = (df["next1"].eq("climax") | df["next2"].eq("climax")
                      | df["next3"].eq("climax"))
        nxt_ebb = (df["next1"].eq("ebb") | df["next2"].eq("ebb")
                   | df["next3"].eq("ebb"))
        df["climax_event"] = (nxt_climax
                              | (nxt_ebb & df["stage"].isin(["advance", "climax"]))).astype(int)
        df["ebb_event"] = nxt_ebb.astype(int)
    return df


def _card(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date, concept_code, p_climax_next3, climax_level,
               break_risk, p_ebb_10d, p_ebb_20d, risk_status
        FROM rotation_state_card_daily
        WHERE trade_date BETWEEN %s AND %s
        """, (start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    for c in ("p_climax_next3", "break_risk", "p_ebb_10d", "p_ebb_20d"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df


def _auc(df: pd.DataFrame, score: str, label: str) -> Dict[str, Any]:
    sub = df.dropna(subset=[score, label])
    if sub.empty or sub[label].nunique() < 2:
        return {"auc": None, "rows": int(len(sub)),
                "pos": int(sub[label].sum()) if len(sub) else 0}
    return {"auc": round(float(roc_auc_score(sub[label], sub[score])), 4),
            "rows": int(len(sub)), "pos": int(sub[label].sum())}


def _top_frac(df: pd.DataFrame, score: str, label: str,
              frac: float = TOP_FRAC) -> Dict[str, Any]:
    sub = df.dropna(subset=[score, label]).copy()
    if sub.empty:
        return {"rows": 0}
    sub["rank"] = sub.groupby("trade_date")[score].rank(pct=True)
    pred = sub["rank"] >= (1.0 - frac)
    y = sub[label].astype(int)
    tp = int((pred & (y == 1)).sum())
    fp = int((pred & (y == 0)).sum())
    fn = int((~pred & (y == 1)).sum())
    recall = tp / (tp + fn) if (tp + fn) else None
    precision = tp / (tp + fp) if (tp + fp) else None
    return {"rows": int(len(sub)), "positives": int(y.sum()),
            "predicted": int(pred.sum()), "frac": frac,
            "recall": round(recall, 4) if recall is not None else None,
            "precision": round(precision, 4) if precision is not None else None}


def _threshold(df: pd.DataFrame, score: str, label: str,
               threshold: float) -> Dict[str, Any]:
    sub = df.dropna(subset=[score, label]).copy()
    if sub.empty:
        return {"rows": 0}
    pred = sub[score] >= threshold
    y = sub[label].astype(int)
    tp = int((pred & (y == 1)).sum())
    fp = int((pred & (y == 0)).sum())
    fn = int((~pred & (y == 1)).sum())
    recall = tp / (tp + fn) if (tp + fn) else None
    precision = tp / (tp + fp) if (tp + fp) else None
    return {"threshold": threshold, "predicted": int(pred.sum()),
            "recall": round(recall, 4) if recall is not None else None,
            "precision": round(precision, 4) if precision is not None else None}


def _lead_days(df: pd.DataFrame, score: str, label: str,
               threshold: float = 0.30) -> Dict[str, Any]:
    sub = df.dropna(subset=[score]).copy()
    sub["pos"] = sub.groupby("concept_code").cumcount()
    event_pos = {}
    for code, g in sub.groupby("concept_code", sort=False):
        event_pos[code] = list(g.loc[g[label] == 1, "pos"].astype(int))
    leads = []
    for r in sub[sub[score] >= threshold].itertuples():
        pos = int(r.pos)
        nxt = [p for p in event_pos.get(str(r.concept_code), []) if p > pos]
        if nxt and nxt[0] - pos <= 5:
            leads.append(nxt[0] - pos)
    return {"n": len(leads),
            "median": round(float(np.median(leads)), 2) if leads else None,
            "mean": round(float(np.mean(leads)), 2) if leads else None}


def _read(path: str) -> Dict[str, Any]:
    p = Path(__file__).resolve().parent.parent.parent / "data" / path
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def evaluate(start: str = "2026-01-26", end: str = "2026-10-30",
             warmup: int = 10) -> Dict[str, Any]:
    base = _base(start, end)
    card = _card(start, end)
    if base.empty or card.empty:
        return {"ok": False, "message": "状态或状态卡为空"}
    df = base.merge(card, on=["trade_date", "concept_code"], how="inner")
    dates = sorted(df["trade_date"].unique())
    df = df[df["trade_date"].isin(set(dates[warmup:]))].copy()

    climax_auc = _auc(df, "p_climax_next3", "climax_event")
    climax_top = _top_frac(df, "p_climax_next3", "climax_event", 0.10)
    climax_top1 = _top_frac(df, "p_climax_next3", "climax_event", 0.01)
    climax_thr = {str(t): _threshold(df, "p_climax_next3", "climax_event", t)
                  for t in (0.3, 0.5)}
    climax_lead = _lead_days(df, "p_climax_next3", "climax_event", 0.30)
    break_auc = _auc(df, "break_risk", "next_break")
    break_top = _top_frac(df, "break_risk", "next_break", 0.10)
    break_top1 = _top_frac(df, "break_risk", "next_break", 0.01)
    break_thr = {str(t): _threshold(df, "break_risk", "next_break", t)
                 for t in (0.5, 0.8)}

    c5 = _read("r4_7_c5_axis_validation.json")
    b5 = _read("r4_7_b5_p5_risk.json")
    risk_valid = (c5.get("risk") or {})
    p5_10 = ((b5.get("stages") or {}).get("10") or {}).get("train") or {}
    p5_20 = ((b5.get("stages") or {}).get("20") or {}).get("train") or {}

    climax_pass = bool(climax_auc.get("auc") is not None
                       and climax_auc["auc"] >= 0.60
                       and climax_top.get("precision") is not None
                       and climax_top["precision"] >= 0.35)
    break_pass = bool(break_auc.get("auc") is not None
                      and break_auc["auc"] >= 0.60
                      and break_top.get("precision") is not None
                      and break_top["precision"] >= 0.35)
    ebb_pass = bool(risk_valid.get("pass"))
    gate = bool(ebb_pass and climax_pass and break_pass)
    return {
        "ok": True, "start": start, "end": end, "warmup": warmup,
        "rows": int(len(df)), "dates": len(dates),
        "ebb": {
            "rule": {"auc_full": (risk_valid.get("anchor_auc_b3_next10_full") or {}).get("auc"),
                     "auc_formal": (risk_valid.get("anchor_auc_b3_next10_formal") or {}).get("auc"),
                     "status": risk_valid.get("status"),
                     "pass": ebb_pass},
            "p5_10d": {"holdout": p5_10.get("holdout"), "gate": p5_10.get("gate"),
                       "status": "experimental" if not p5_10.get("gate") else "validated"},
            "p5_20d": {"holdout": p5_20.get("holdout"), "gate": p5_20.get("gate"),
                       "status": "experimental" if not p5_20.get("gate") else "validated"},
        },
        "climax": {"auc": climax_auc, "top10": climax_top,
                   "top1pct": climax_top1, "thresholds": climax_thr,
                   "lead_days": climax_lead, "pass": climax_pass,
                   "status": "validated" if climax_pass else "experimental"},
        "break": {"auc": break_auc, "top10": break_top,
                  "top1pct": break_top1, "thresholds": break_thr,
                  "pass": break_pass,
                  "status": "validated" if break_pass else "experimental"},
        "gate": gate,
        "note": "退潮=规则已验证+P5 experimental；高潮/断板未过门槛则标 experimental，不隐藏",
    }


def save_report(payload: Dict[str, Any], path: str = None) -> str:
    target = Path(path) if path else (
        Path(__file__).resolve().parent.parent.parent
        / "data" / "r5_5_risk_breakdown.json")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2,
                                 default=str), encoding="utf-8")
    return str(target)
