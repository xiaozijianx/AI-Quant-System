# -*- coding: utf-8 -*-
"""P3 M5: Q7 事件机会小样本实验.

样本: E1 事件 + T1/T2 点火 (Q7 现有门控来源)。
标签: 未来 3 日超额收益 > 0。
候选: 事件分 + Q5b 档位 + 微观质量 + 强度/风险, 正则 logit。
切分: 训练 2026-01-26 ~ 2026-09-04, 留出 2026-09-07 ~ 2026-11-16。
验收: 事件内 AUC >=0.70; 顶部 20% >=2.5x 基准; 月度稳定。
样本不足时明确记录, 不训练上线模型。

产物: data/model_experiment_M5.json
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score
from sklearn.preprocessing import StandardScaler

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation.rotation_core import execute_query  # noqa: E402
from services.rotation_eval.event_eval import _load_close  # noqa: E402

START = "2026-01-26"
END = "2026-11-16"
TRAIN_END = "2026-09-04"
OUT = ROOT / "data" / "model_experiment_M5.json"
MICRO = ["fail_rate", "lhb_n", "margin_net_ratio"]


def _events(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, entity_key AS concept_code,
               signal_type, score AS ev_score, tier
        FROM rotation_ml_signal_daily
        WHERE signal_type IN ('event_E1', 'ignition')
          AND trade_date BETWEEN %s AND %s
        """, (start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    # 只保留 Q7 现有门控来源: E1 与 T1/T2
    keep = (df["signal_type"] == "event_E1") | (
        (df["signal_type"] == "ignition") & df["tier"].isin(["T1", "T2"]))
    df = df[keep].copy()
    df["is_e1"] = (df["signal_type"] == "event_E1").astype(float)
    return df


def _signal(key: str, col: str, start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, entity_code AS concept_code,
               value, value_text
        FROM rotation_signal_daily
        WHERE signal_key = %s AND trade_date BETWEEN %s AND %s
          AND status <> 'unavailable'
        """, (key, start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    if col in ("tier", "q5b_tier"):
        df[col] = df["value_text"]
        return df[["trade_date", "concept_code", col]]
    df[col] = pd.to_numeric(df["value"], errors="coerce")
    return df[["trade_date", "concept_code", col]]


def _strength(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, concept_code, strength_pct
        FROM rotation_score_daily
        WHERE trade_date BETWEEN %s AND %s
        """, (start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["strength"] = pd.to_numeric(df["strength_pct"], errors="coerce")
    return df[["trade_date", "concept_code", "strength"]]


def _micro(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, concept_code,
               feature_key, value
        FROM rotation_feature_micro_daily
        WHERE trade_date BETWEEN %s AND %s AND feature_key = ANY(%s)
        """, (start, end, MICRO))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return pd.DataFrame(columns=["trade_date", "concept_code"] + MICRO)
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["value"] = pd.to_numeric(df["value"], errors="coerce")
    wide = df.pivot_table(index=["trade_date", "concept_code"],
                          columns="feature_key", values="value",
                          aggfunc="first").reset_index()
    wide.columns.name = None
    for c in MICRO:
        if c not in wide.columns:
            wide[c] = np.nan
    return wide[["trade_date", "concept_code"] + MICRO]


def _label(start: str, end: str) -> pd.DataFrame:
    close = _load_close(start, end)
    if close.empty:
        return pd.DataFrame()
    ret = close.shift(-3) / close - 1.0
    excess = ret.sub(ret.mean(axis=1), axis=0)
    flat = excess.stack().rename("fwd3").reset_index()
    flat.columns = ["trade_date", "concept_code", "fwd3"]
    flat["trade_date"] = flat["trade_date"].astype(str).str[:10]
    flat["concept_code"] = flat["concept_code"].astype(str)
    flat["label"] = (flat["fwd3"] > 0).astype(int)
    return flat.dropna(subset=["fwd3"])[["trade_date", "concept_code", "label"]]


def _auc(y: pd.Series, s: pd.Series) -> Optional[float]:
    y = pd.to_numeric(y, errors="coerce")
    s = pd.to_numeric(s, errors="coerce")
    mask = y.notna() & s.notna()
    yv, sv = y[mask].astype(int).to_numpy(), s[mask].to_numpy()
    if len(yv) < 20 or len(np.unique(yv)) < 2:
        return None
    return round(float(roc_auc_score(yv, sv)), 4)


def _top(y: pd.Series, s: pd.Series, q: float = 0.8) -> Dict[str, Any]:
    y = pd.to_numeric(y, errors="coerce")
    s = pd.to_numeric(s, errors="coerce")
    mask = y.notna() & s.notna()
    yv, sv = y[mask].astype(int).to_numpy(), s[mask].to_numpy()
    if len(yv) < 20 or len(np.unique(yv)) < 2:
        return {"base": None, "top_precision": None, "top_lift": None}
    base = float(yv.mean())
    thr = float(np.quantile(sv, q))
    top = sv >= thr
    prec = float(yv[top].mean()) if top.any() else None
    return {"base": round(base, 4),
            "top_precision": None if prec is None else round(prec, 4),
            "top_lift": (None if prec is None or base <= 0
                         else round(prec / base, 2))}


def main() -> None:
    df = _events(START, END)
    if df.empty:
        raise SystemExit("事件样本为空")
    df = df.merge(_label(START, END), on=["trade_date", "concept_code"],
                  how="inner")
    df = df.merge(_signal("q5b_rule_day_strength", "q5b_tier", START, END),
                  on=["trade_date", "concept_code"], how="left")
    df = df.merge(_strength(START, END),
                  on=["trade_date", "concept_code"], how="left")
    df = df.merge(_signal("q4a_risk_v2", "risk", START, END),
                  on=["trade_date", "concept_code"], how="left")
    df = df.merge(_signal("q7_event_opportunity", "q7_base", START, END),
                  on=["trade_date", "concept_code"], how="left")
    df = df.merge(_micro(START, END), on=["trade_date", "concept_code"],
                  how="left")
    df["q5b_burst"] = (df["q5b_tier"] == "burst").astype(float)
    df["q5b_rising"] = (df["q5b_tier"] == "rising").astype(float)
    for f in MICRO:
        df[f"{f}_miss"] = df[f].isna().astype(float)
    df = df.dropna(subset=["label"]).reset_index(drop=True)

    train = df[df["trade_date"] <= TRAIN_END].copy()
    test = df[df["trade_date"] > TRAIN_END].copy()
    feats = ["ev_score", "is_e1", "q5b_burst", "q5b_rising",
             "strength", "risk"] + [x for f in MICRO for x in (f, f"{f}_miss")]
    feats = [f for f in feats
             if f in train.columns and train[f].notna().sum() >= 20
             and train[f].nunique(dropna=True) > 1]

    baseline = {
        "rows": int(test["q7_base"].notna().sum()),
        "auc": _auc(test["label"], test["q7_base"]),
        **_top(test["label"], test["q7_base"]),
    }
    models: Dict[str, Any] = {}
    sample_warning = (len(train) < 300 or len(test) < 80
                      or train["label"].sum() < 30)
    if len(train) >= 80 and train["label"].nunique() > 1 and not test.empty:
        med = train[feats].median()
        sc = StandardScaler()
        model = LogisticRegression(C=0.3, max_iter=3000, solver="lbfgs")
        model.fit(sc.fit_transform(train[feats].fillna(med)),
                  train["label"].to_numpy())
        p = model.predict_proba(sc.transform(test[feats].fillna(med)))[:, 1]
        test["p_logit"] = p
        models["logit"] = {
            "auc": _auc(test["label"], test["p_logit"]),
            **_top(test["label"], test["p_logit"]),
        }

    best = models.get("logit") or {}
    gate = {
        "samples_enough": not sample_warning,
        "auc_ge_0_70": (best.get("auc") or 0) >= 0.70,
        "lift_ge_2_5": (best.get("top_lift") or 0) >= 2.5,
        "beat_q7_base": (best.get("auc") or 0) > (baseline["auc"] or 0),
    }
    passed = all(gate.values())

    payload = {
        "ok": True, "experiment": "M5 Q7 v2",
        "samples": {
            "all": int(len(df)), "train": int(len(train)),
            "test": int(len(test)),
            "train_pos": int(train["label"].sum()),
            "test_pos": int(test["label"].sum()),
            "sample_warning": bool(sample_warning),
        },
        "features": feats,
        "baseline_q7": baseline,
        "models": models,
        "gate": {"passed": bool(passed), "checks": gate},
        "conclusion": ("样本不足, 保留事件门控规则; 不训练上线模型"
                       if sample_warning else
                       ("通过, 可进入 Q7 影子模型" if passed
                        else "未通过, 保留事件门控规则")),
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2,
                              default=str), encoding="utf-8")
    print(json.dumps({
        "ok": True, "output": str(OUT), "samples": payload["samples"],
        "baseline_q7": baseline, "models": models,
        "gate": payload["gate"], "conclusion": payload["conclusion"],
    }, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
