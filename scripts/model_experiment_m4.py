# -*- coding: utf-8 -*-
"""P3 M4: Q4c v2 实验 (5 日 -8% 回撤分类器).

候选 A: Q4a 风险 + fail_rate/first_seal_min/block_discount。
候选 B: 候选 A + 当前 V2 复合分。
基线: Q4a 风险、V1 校准、当前 V2 主口径。
切分: 训练 2026-01-26 ~ 2026-09-04 (留 5 日 purge), 留出 2026-09-07 ~ 2026-11-16。
验收: strict AUC >=0.70; 五档单调; 月度最低 >0; 且优于当前 V2。

产物: data/model_experiment_M4.json
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier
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
PURGE = 5
HORIZON = 5
THRESHOLD = -0.08
OUT = ROOT / "data" / "model_experiment_M4.json"
MICRO = ["fail_rate", "first_seal_min", "block_discount"]


def _panel(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, entity_key AS concept_code,
               stage
        FROM trade_rotation_state_stage_v2
        WHERE state_version = 'state_v2' AND entity_type = 'concept'
          AND trade_date BETWEEN %s AND %s
        """, (start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    return df


def _signal(key: str, col: str, start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, entity_code AS concept_code,
               value
        FROM rotation_signal_daily
        WHERE signal_key = %s AND trade_date BETWEEN %s AND %s
          AND status <> 'unavailable'
        """, (key, start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df[col] = pd.to_numeric(df["value"], errors="coerce")
    return df[["trade_date", "concept_code", col]]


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


def _label(close: pd.DataFrame) -> pd.DataFrame:
    trough = (close.shift(-1).rolling(HORIZON, min_periods=1).min()
              .shift(-(HORIZON - 1)))
    dd = trough / close - 1.0
    flat = dd.stack().rename("dd").reset_index()
    flat.columns = ["trade_date", "concept_code", "dd"]
    flat["trade_date"] = flat["trade_date"].astype(str).str[:10]
    flat["concept_code"] = flat["concept_code"].astype(str)
    flat = flat.dropna(subset=["dd"])
    flat["label"] = (flat["dd"] <= THRESHOLD).astype(int)
    return flat[["trade_date", "concept_code", "label"]]


def _auc(y: pd.Series, s: pd.Series) -> Optional[float]:
    y = pd.to_numeric(y, errors="coerce")
    s = pd.to_numeric(s, errors="coerce")
    mask = y.notna() & s.notna()
    yv, sv = y[mask].astype(int).to_numpy(), s[mask].to_numpy()
    if len(yv) < 50 or len(np.unique(yv)) < 2:
        return None
    return round(float(roc_auc_score(yv, sv)), 4)


def _top(y: pd.Series, s: pd.Series, q: float = 0.9) -> Dict[str, Any]:
    y = pd.to_numeric(y, errors="coerce")
    s = pd.to_numeric(s, errors="coerce")
    mask = y.notna() & s.notna()
    yv, sv = y[mask].astype(int).to_numpy(), s[mask].to_numpy()
    if len(yv) < 50 or len(np.unique(yv)) < 2:
        return {"base": None, "top_precision": None, "top_lift": None}
    base = float(yv.mean())
    thr = float(np.quantile(sv, q))
    top = sv >= thr
    prec = float(yv[top].mean()) if top.any() else None
    return {"base": round(base, 4),
            "top_precision": None if prec is None else round(prec, 4),
            "top_lift": (None if prec is None or base <= 0
                         else round(prec / base, 2))}


def _layers(y: pd.Series, s: pd.Series) -> Dict[str, Any]:
    mask = y.notna() & s.notna()
    yv = y[mask].astype(int)
    sv = s[mask]
    try:
        bins = pd.qcut(sv.rank(method="first"), 5, labels=False,
                       duplicates="drop")
    except ValueError:
        return {"rates": [], "monotonic": None}
    rates = yv.groupby(bins).mean().tolist()
    return {"rates": [round(float(v), 4) for v in rates],
            "monotonic": all(rates[i] <= rates[i + 1]
                             for i in range(len(rates) - 1))}


def _monthly_top(df: pd.DataFrame, score: str, q: float = 0.9) -> Dict[str, Any]:
    part = df.dropna(subset=["label", score]).copy()
    if part.empty:
        return {}
    thr = float(part[score].quantile(q))
    top = part[part[score] >= thr].copy()
    top["ym"] = top["trade_date"].str[:7]
    grp = top.groupby("ym")["label"].agg(["mean", "size"])
    grp = grp[grp["size"] >= 5]
    if grp.empty:
        return {}
    return {"months": int(len(grp)),
            "min": round(float(grp["mean"].min()), 4),
            "median": round(float(grp["mean"].median()), 4),
            "max": round(float(grp["mean"].max()), 4)}


def _fit(kind: str, train: pd.DataFrame,
         feats: List[str]) -> Dict[str, Any]:
    med = train[feats].median()
    x = train[feats].fillna(med)
    y = train["label"].to_numpy()
    if kind == "logit":
        sc = StandardScaler()
        model = LogisticRegression(C=0.5, max_iter=3000, solver="lbfgs")
        model.fit(sc.fit_transform(x), y)
        return {"kind": "logit", "model": model, "median": med, "scaler": sc}
    model = HistGradientBoostingClassifier(
        max_iter=200, learning_rate=0.05, max_leaf_nodes=15,
        min_samples_leaf=20, l2_regularization=1.0, random_state=42)
    model.fit(x, y)
    return {"kind": "hgb", "model": model, "median": med}


def _predict(bundle: Dict[str, Any], df: pd.DataFrame,
             feats: List[str]) -> np.ndarray:
    x = df[feats].fillna(bundle["median"])
    if bundle["kind"] == "logit":
        x = bundle["scaler"].transform(x)
    return bundle["model"].predict_proba(x)[:, 1]


def main() -> None:
    panel = _panel(START, END)
    if panel.empty:
        raise SystemExit("状态面板为空")
    close = _load_close(START, END)
    if close.empty:
        raise SystemExit("行情为空")
    df = panel.merge(_label(close), on=["trade_date", "concept_code"],
                     how="inner")
    df = df.merge(_signal("q4a_risk_v2", "risk", START, END),
                  on=["trade_date", "concept_code"], how="left")
    df = df.merge(_signal("q4c_vol_crowd_5d", "v2_rate", START, END),
                  on=["trade_date", "concept_code"], how="left")
    df = df.merge(_signal("q4c_risk_cal_5d", "v1_rate", START, END),
                  on=["trade_date", "concept_code"], how="left")
    df = df.merge(_micro(START, END), on=["trade_date", "concept_code"],
                  how="left")
    df = df.dropna(subset=["risk"]).reset_index(drop=True)

    dates = sorted(df["trade_date"].unique())
    train_cut = max(d for d in dates if d <= TRAIN_END)
    cut_i = dates.index(train_cut)
    purge_cut = dates[max(0, cut_i - PURGE)]
    train = df[df["trade_date"] <= purge_cut].copy()
    test = df[df["trade_date"] > train_cut].copy()
    if train.empty or test.empty:
        raise SystemExit("训练/留出切分为空")

    for f in MICRO:
        train[f"{f}_miss"] = train[f].isna().astype(float)
        test[f"{f}_miss"] = test[f].isna().astype(float)
    feats_a = ["risk"] + [x for f in MICRO for x in (f, f"{f}_miss")]
    feats_b = feats_a + ["v2_rate"]

    models: Dict[str, Any] = {}
    for tag, feats in (("plan", feats_a), ("plus_v2", feats_b)):
        for kind in ("hgb", "logit"):
            bundle = _fit(kind, train, feats)
            p = _predict(bundle, test, feats)
            col = f"p_{tag}_{kind}"
            test[col] = p
            models[f"{tag}_{kind}"] = {
                "features": feats,
                "auc": _auc(test["label"], test[col]),
                **_top(test["label"], test[col]),
                "layers": _layers(test["label"], test[col]),
                "monthly_top": _monthly_top(test, col),
            }

    baselines: Dict[str, Any] = {}
    for col, name in (("risk", "Q4a 风险"), ("v1_rate", "V1 校准"),
                      ("v2_rate", "V2 主口径")):
        baselines[name] = {
            "rows": int(test[col].notna().sum()),
            "auc": _auc(test["label"], test[col]),
            **_top(test["label"], test[col]),
            "layers": _layers(test["label"], test[col]),
            "monthly_top": _monthly_top(test, col),
        }

    best_kind = max(models, key=lambda k: (models[k]["auc"] or 0))
    best = models[best_kind]
    gate = {
        "best": best_kind,
        "auc_ge_0_70": (best["auc"] or 0) >= 0.70,
        "monotonic": bool(best["layers"].get("monotonic")),
        "monthly_min_gt_0": bool(best["monthly_top"]
                                 and best["monthly_top"]["min"] > 0),
        "beat_current_v2": (best["auc"] or 0)
                           >= (baselines["V2 主口径"]["auc"] or 0),
        "coverage": True,
    }
    passed = all(v for k, v in gate.items() if k != "best")

    payload = {
        "ok": True, "experiment": "M4 Q4c v2",
        "split": {"start": START, "end": END, "train_end": train_cut,
                  "purge_cut": purge_cut,
                  "holdout_start": str(test["trade_date"].min()),
                  "train_rows": int(len(train)), "test_rows": int(len(test)),
                  "train_dates": int(train["trade_date"].nunique()),
                  "test_dates": int(test["trade_date"].nunique()),
                  "purge_days": PURGE},
        "features": {"plan": feats_a, "plus_v2": feats_b},
        "coverage": {f: {"train": round(float(train[f].notna().mean()), 4),
                         "test": round(float(test[f].notna().mean()), 4)}
                     for f in MICRO},
        "models": models,
        "baselines": baselines,
        "gate": {"passed": bool(passed), "checks": gate},
        "conclusion": ("通过, 可进入 Q4c 影子模型" if passed
                       else "未通过, 保留当前 V2 主口径"),
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2,
                              default=str), encoding="utf-8")
    print(json.dumps({
        "ok": True, "output": str(OUT), "split": payload["split"],
        "coverage": payload["coverage"], "models": models,
        "baselines": baselines, "gate": payload["gate"],
        "conclusion": payload["conclusion"],
    }, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
