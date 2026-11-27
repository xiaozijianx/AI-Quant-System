# -*- coding: utf-8 -*-
"""R5.4 启动/疑似启动组合评估.

不新增专用模型, 复用:
- 状态模型 3 日 p_next3_ferment + p_next3_advance;
- E1 事件、T1/T2 观察、启动模型信号;
- 状态卡已写入的 p_start_now / p_start_next3 / start_state。

标签:
- start_event = E1 当日, 或从非 ferment/advance 进入 ferment/advance;
- start_now = t-2 ~ t 内出现 start_event;
- start_next3 = t+1 ~ t+3 内出现 start_event。
"""
from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd

from services.rotation.rotation_core import execute_query
from services.rotation.table_router import state_table
from services.rotation_state.versions import MAIN as STATE_VERSION
from services.rotation_eval.eval_scope import event_version, start_stages as start_stages_of

TOP_FRAC = 0.10
THRESHOLDS = (0.20, 0.30, 0.50)


def _load(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        f"""
        SELECT trade_date, entity_key AS concept_code, stage
        FROM trade_rotation_state_stage_v2
        WHERE state_version = '{STATE_VERSION}' AND entity_type = 'concept'
          AND trade_date BETWEEN %s AND %s
        ORDER BY entity_key, trade_date
        """, (start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["stage"] = df["stage"].astype(str)
    e1 = execute_query(
        """
        SELECT trade_date, concept_code FROM rotation_event_label
        WHERE event_version = %s AND event_type = 'E1'
          AND trade_date BETWEEN %s AND %s
        """, (event_version(), start, end))
    e1_set = {(str(r["trade_date"])[:10], str(r["concept_code"])) for r in e1}
    g = df.groupby("concept_code", sort=False)
    df["prev_stage"] = g["stage"].shift(1)
    # 六档: 从非 ferment/advance 进入发酵/主升; 11 档: 按语义角色取启动档
    start_stages = start_stages_of()
    trans = (df["stage"].isin(start_stages)
             & ~df["prev_stage"].isin(start_stages))
    df["event"] = [bool((d, c) in e1_set) or bool(t)
                   for d, c, t in zip(df["trade_date"], df["concept_code"], trans)]
    # start_now: t-2 ~ t
    df["start_now"] = (df.groupby("concept_code", sort=False)["event"]
                       .transform(lambda s: s.rolling(3, min_periods=1).max()))
    # start_next3: t+1 ~ t+3
    g = df.groupby("concept_code", sort=False)
    nxt = (g["event"].shift(-1) | g["event"].shift(-2) | g["event"].shift(-3))
    df["start_next3"] = nxt.fillna(False)
    return df


def _card(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date, concept_code, p_start_now, p_start_next3,
               start_state, start_status
        FROM rotation_state_card_daily
        WHERE trade_date BETWEEN %s AND %s
        """, (start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    for c in ("p_start_now", "p_start_next3"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df


def _top_metrics(df: pd.DataFrame, score: str, label: str) -> Dict[str, Any]:
    sub = df.dropna(subset=[score, label]).copy()
    if sub.empty:
        return {"rows": 0}
    sub["rank"] = sub.groupby("trade_date")[score].rank(pct=True)
    pred = sub["rank"] >= (1.0 - TOP_FRAC)
    y = sub[label].astype(int)
    tp = int((pred & (y == 1)).sum())
    fp = int((pred & (y == 0)).sum())
    fn = int((~pred & (y == 1)).sum())
    recall = tp / (tp + fn) if (tp + fn) else None
    precision = tp / (tp + fp) if (tp + fp) else None
    return {"rows": int(len(sub)), "positives": int(y.sum()),
            "predicted": int(pred.sum()), "tp": tp, "fp": fp, "fn": fn,
            "recall": round(recall, 4) if recall is not None else None,
            "precision": round(precision, 4) if precision is not None else None}


def _threshold_metrics(df: pd.DataFrame, score: str, label: str,
                       thr: float) -> Dict[str, Any]:
    sub = df.dropna(subset=[score, label]).copy()
    if sub.empty:
        return {"rows": 0}
    pred = sub[score] >= thr
    y = sub[label].astype(int)
    tp = int((pred & (y == 1)).sum())
    fp = int((pred & (y == 0)).sum())
    fn = int((~pred & (y == 1)).sum())
    recall = tp / (tp + fn) if (tp + fn) else None
    precision = tp / (tp + fp) if (tp + fp) else None
    return {"threshold": thr, "predicted": int(pred.sum()),
            "recall": round(recall, 4) if recall is not None else None,
            "precision": round(precision, 4) if precision is not None else None}


def _latest_date() -> str:
    """状态卡与状态表的共同最新交易日; 都不存在时退回空串。"""
    rows = execute_query(
        """
        SELECT MIN(d) AS d FROM (
          SELECT MAX(trade_date) AS d FROM rotation_state_card_daily
          UNION ALL
          SELECT MAX(trade_date) AS d FROM trade_rotation_state_stage_v2
           WHERE state_version = %s
        ) t
        """, (STATE_VERSION,))
    return str(rows[0]["d"])[:10] if rows and rows[0]["d"] else ""


def evaluate(start: str = "2026-01-26", end: Optional[str] = None,
             warmup: int = 10) -> Dict[str, Any]:
    # end 不再写死: 原来固定 2026-10-30, 页面会永远比状态表慢三周。
    end = end or _latest_date()
    if not end:
        return {"ok": False, "message": "没有可用的交易日"}
    base = _load(start, end)
    card = _card(start, end)
    if base.empty or card.empty:
        return {"ok": False, "message": "状态或状态卡为空"}
    df = base.merge(card, on=["trade_date", "concept_code"], how="inner")
    dates = sorted(df["trade_date"].unique())
    df = df[df["trade_date"].isin(set(dates[warmup:]))].copy()

    now_top = _top_metrics(df, "p_start_now", "start_now")
    next3_top = _top_metrics(df, "p_start_next3", "start_next3")
    now_thr = {str(t): _threshold_metrics(df, "p_start_now", "start_now", t)
               for t in THRESHOLDS}
    next3_thr = {str(t): _threshold_metrics(df, "p_start_next3", "start_next3", t)
                 for t in THRESHOLDS}

    # 三态口径: confirmed/suspected 都算预测正例
    state_pred = df["start_state"].isin(["confirmed", "suspected"])
    for label, name in (("start_now", "now"), ("start_next3", "next3")):
        y = df[label].astype(int)
        tp = int((state_pred & (y == 1)).sum())
        fp = int((state_pred & (y == 0)).sum())
        fn = int((~state_pred & (y == 1)).sum())
        rec = tp / (tp + fn) if (tp + fn) else None
        pre = tp / (tp + fp) if (tp + fp) else None
        if name == "now":
            now_state = {"predicted": int(state_pred.sum()),
                         "recall": round(rec, 4) if rec is not None else None,
                         "precision": round(pre, 4) if pre is not None else None}
        else:
            next3_state = {"predicted": int(state_pred.sum()),
                           "recall": round(rec, 4) if rec is not None else None,
                           "precision": round(pre, 4) if pre is not None else None}

    gate_now = bool(now_top.get("recall") is not None and now_top["recall"] >= 0.5
                    and now_top.get("precision") is not None
                    and now_top["precision"] >= 0.5)
    gate_next3 = bool(next3_top.get("recall") is not None
                      and next3_top["recall"] >= 0.5
                      and next3_top.get("precision") is not None
                      and next3_top["precision"] >= 0.5)
    gate = gate_now and gate_next3
    return {
        "ok": True, "start": start, "end": end, "warmup": warmup,
        "rows": int(len(df)), "dates": len(dates),
        "now": {"top10": now_top, "thresholds": now_thr,
                "state_rule": now_state},
        "next3": {"top10": next3_top, "thresholds": next3_thr,
                  "state_rule": next3_state},
        "gate": gate, "gate_now": gate_now, "gate_next3": gate_next3,
        "status": "validated" if gate else "experimental",
        "note": ("组合规则 gate 通过" if gate else
                 "组合规则未达 0.5/0.5, 保留 experimental 展示; 不新增专用模型"),
    }


def save_report(payload: Dict[str, Any], path: str = None) -> str:
    target = Path(path) if path else (
        Path(__file__).resolve().parent.parent.parent
        / "data" / "r5_4_start_eval.json")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2,
                                 default=str), encoding="utf-8")
    return str(target)
