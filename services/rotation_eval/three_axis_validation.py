# -*- coding: utf-8 -*-
"""R4.7 C5.2: 三轴验收.

验收项:
1. 三轴两两 |Spearman| < 0.70;
2. Opportunity: 未来 5 日 E1 锚点 AUC >= 0.60, 或 Top20% 5 日超额高于底部分桶;
3. Risk: 未来 5 日最大回撤 <= -8% 的锚点 AUC >= 0.60, 正式段与全段同向
   (2026-11-15 起 Risk 轴改用 Q4a 主口径 q4a_risk_v2, 验收目标同步);
4. 组合矩阵: 重点观察档 5 日超额高于单一 Strength 最高档。

Opportunity 部分验证的是三分 O 中间口径(含 E4/B2 与 heuristic 0),
不是 Q7 事件门控主口径; Q7 验收以注册表 q7_event_opportunity 证据为准。
只读 rotation_score_daily 与 v3 指数/事件, 不写生产表。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd
from sklearn.metrics import roc_auc_score

from services.rotation.rotation_core import execute_query
from services.rotation_eval.event_eval import _load_close
from services.rotation_eval.events import load_events

FORMAL_START = "2026-08-03"
OPP_HORIZON = 5
RISK_HORIZON = 5
RISK_THRESHOLD = -0.08


def _scores(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date, concept_code, strength_pct, opportunity_pct,
               risk_pct, opportunity_status, decision_tag
        FROM rotation_score_daily
        WHERE trade_date BETWEEN %s AND %s
        """, (start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    for c in ("strength_pct", "opportunity_pct", "risk_pct"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df


def _excess5(start: str, end: str) -> pd.DataFrame:
    close = _load_close(start, end)
    if close.empty:
        return pd.DataFrame(columns=["trade_date", "concept_code", "excess5"])
    ret = close.shift(-5) / close - 1.0
    excess = ret.sub(ret.mean(axis=1), axis=0)
    flat = excess.stack().rename("excess5").reset_index()
    flat.columns = ["trade_date", "concept_code", "excess5"]
    flat["trade_date"] = flat["trade_date"].astype(str).str[:10]
    flat["concept_code"] = flat["concept_code"].astype(str)
    return flat


def _drawdown_positives(start: str, end: str, dates: List[str],
                        horizon: int, threshold: float) -> set:
    """把未来 horizon 日最大回撤 <= threshold 的行标为正例.

    与 Q4c/Q4a 的标签口径一致: t+1..t+h 的最低价相对 t 日收盘,
    只用窗口完整的交易日。
    """
    close = _load_close(start, end)
    if close.empty:
        return set()
    fwd_min = (close.shift(-1).rolling(horizon, min_periods=1).min()
               .shift(-(horizon - 1)))
    dd = fwd_min / close - 1.0
    valid_dates = set(dates[:-horizon]) if len(dates) > horizon else set()
    pos = set()
    for d in valid_dates:
        if d not in dd.index:
            continue
        row = dd.loc[d].dropna()
        for code, v in row.items():
            if float(v) <= threshold:
                pos.add((d, str(code)))
    return pos


def _forward_event_labels(etype: str, start: str, end: str,
                          dates: List[str], horizon: int) -> set:
    """把事件转换为“事件前 horizon 日内”的正例集合."""
    events = load_events("evt_v5", "default", start, end)
    if events.empty:
        return set()
    sub = events[events["event_type"] == etype]
    pos = {d: i for i, d in enumerate(dates)}
    out = set()
    for r in sub.itertuples():
        c = str(r.concept_code)
        i = pos.get(str(r.trade_date))
        if i is None:
            continue
        for k in range(1, horizon + 1):
            if i - k >= 0:
                out.add((dates[i - k], c))
    return out


def _auc(df: pd.DataFrame, score_col: str,
         positives: set) -> Dict[str, Any]:
    sub = df.dropna(subset=[score_col]).copy()
    if sub.empty:
        return {"auc": None, "n": 0, "pos": 0}
    sub["y"] = [1 if (d, c) in positives else 0
                for d, c in zip(sub["trade_date"], sub["concept_code"])]
    if sub["y"].nunique() < 2:
        return {"auc": None, "n": int(len(sub)), "pos": int(sub["y"].sum())}
    return {"auc": round(float(roc_auc_score(sub["y"], sub[score_col])), 4),
            "n": int(len(sub)), "pos": int(sub["y"].sum())}


def _top_bottom(df: pd.DataFrame, score_col: str,
                ret_col: str = "excess5") -> Dict[str, Any]:
    sub = df.dropna(subset=[score_col, ret_col])
    if sub.empty:
        return {"top": None, "bottom": None, "diff": None, "n": 0}
    top = sub[sub[score_col] >= 0.80][ret_col]
    bottom = sub[sub[score_col] <= 0.20][ret_col]
    return {
        "top": round(float(top.mean()) * 100, 3) if len(top) else None,
        "bottom": round(float(bottom.mean()) * 100, 3) if len(bottom) else None,
        "diff": (round(float((top.mean() - bottom.mean()) * 100), 3)
                 if len(top) and len(bottom) else None),
        "n": int(len(sub)),
    }


def _tag_stats(df: pd.DataFrame, ret_col: str = "excess5") -> Dict[str, Any]:
    sub = df.dropna(subset=[ret_col])
    out: Dict[str, Any] = {}
    for tag, g in sub.groupby("decision_tag"):
        out[str(tag)] = {"n": int(len(g)),
                         "mean_excess": round(float(g[ret_col].mean()) * 100, 3)}
    top_strength = sub[sub["strength_pct"] >= 0.90][ret_col]
    out["_strength_top10"] = {
        "n": int(len(top_strength)),
        "mean_excess": (round(float(top_strength.mean()) * 100, 3)
                        if len(top_strength) else None),
    }
    return out


def _corr(df: pd.DataFrame) -> Dict[str, Any]:
    out = {}
    for a, b in (("strength_pct", "risk_pct"),
                 ("strength_pct", "opportunity_pct"),
                 ("opportunity_pct", "risk_pct")):
        sub = df[[a, b]].dropna()
        val = None
        if len(sub) >= 30 and sub[a].nunique() > 1 and sub[b].nunique() > 1:
            val = round(float(sub[a].rank().corr(sub[b].rank())), 4)
        out[f"{a}_vs_{b}"] = {"corr": val, "n": int(len(sub))}
    return out


def validate(start: str = "2026-01-26", end: str = "2026-10-30") -> Dict[str, Any]:
    scores = _scores(start, end)
    if scores.empty:
        return {"ok": False, "message": "三分表为空"}
    excess = _excess5(start, end)
    df = scores.merge(excess, on=["trade_date", "concept_code"], how="left")
    dates = sorted(scores["trade_date"].unique())

    e1_pos = _forward_event_labels("E1", start, end, dates, OPP_HORIZON)
    dd_pos = _drawdown_positives(start, end, dates, RISK_HORIZON,
                                 RISK_THRESHOLD)
    opp = df[df["opportunity_pct"].notna()]
    opp_auc = _auc(opp, "opportunity_pct", e1_pos)
    risk_auc_full = _auc(df, "risk_pct", dd_pos)
    formal = df[df["trade_date"] >= FORMAL_START]
    risk_auc_formal = _auc(formal, "risk_pct", dd_pos)

    opp_top = _top_bottom(opp, "opportunity_pct")
    tags = _tag_stats(df)
    corr = _corr(df)

    opp_pass = bool((opp_auc["auc"] is not None and opp_auc["auc"] >= 0.60)
                    or (opp_top["diff"] is not None and opp_top["diff"] > 0))
    risk_pass = bool(
        risk_auc_full["auc"] is not None and risk_auc_full["auc"] >= 0.60
        and risk_auc_formal["auc"] is not None and risk_auc_formal["auc"] >= 0.60
        and risk_auc_full["auc"] > 0.5 and risk_auc_formal["auc"] > 0.5)
    corr_pass = all(v["corr"] is None or abs(v["corr"]) < 0.70 for v in corr.values())
    focus = (tags.get("重点观察") or {}).get("mean_excess")
    strength_top = (tags.get("_strength_top10") or {}).get("mean_excess")
    matrix_return_pass = bool(focus is not None and strength_top is not None
                              and focus > strength_top)
    matrix_status = ("validated" if (matrix_return_pass and opp_pass and risk_pass)
                     else "experimental")

    return {
        "ok": True, "start": start, "end": end,
        "rows": int(len(df)), "days": len(dates),
        "correlation": corr, "correlation_pass": corr_pass,
        "opportunity": {
            "anchor_auc_e1_next5": opp_auc, "top_bottom": opp_top,
            "pass": opp_pass,
            "note": ("锚点 AUC 接近随机, 通过依据是 Top/Bottom 5 日超额差"
                     if (opp_auc["auc"] or 0) < 0.60 else None),
            "status": "validated" if opp_pass else "shadow",
        },
        "risk": {
            "anchor_auc_mdd_next5_full": risk_auc_full,
            "anchor_auc_mdd_next5_formal": risk_auc_formal,
            "pass": risk_pass,
            "note": ("未来 5 日 -8% 回撤锚点 AUC 低于 0.5, 风险分方向反了"
                     if (risk_auc_full["auc"] or 0) < 0.5 else None),
            "status": "validated" if risk_pass else "shadow",
        },
        "matrix": {
            "tag_stats": tags, "focus_vs_strength_top": {
                "focus": focus, "strength_top": strength_top,
            },
            "return_pass": matrix_return_pass,
            "pass": matrix_return_pass,
            "status": matrix_status,
            "note": ("收益条件通过, 但 Risk 仍为 shadow, 整体标 experimental"
                     if (matrix_return_pass and not risk_pass) else None),
        },
        "gate": bool(corr_pass and opp_pass and risk_pass and matrix_return_pass),
    }
