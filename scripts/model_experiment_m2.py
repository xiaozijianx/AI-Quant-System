# -*- coding: utf-8 -*-
"""P3 M2: Q3b v2 实验 (3 日启动残差).

基线: n3 导出的 P(ferment)+P(advance)。
候选: n3 概率 + 阶段 + ice 结构证据 + 微观特征, HGB / 正则 logit。
切分: 训练 2026-01-26 ~ 2026-09-04 (留 3 日 purge), 留出 2026-09-07 ~ 2026-11-16。
验收: AUC >=0.86; 顶部 10% >=47%; 月度稳定; 否则保留派生。

产物: data/model_experiment_M2.json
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

START = "2026-01-26"
END = "2026-11-16"
TRAIN_END = "2026-09-04"
PURGE = 3
OUT = ROOT / "data" / "model_experiment_M2.json"
MICRO = ["touch_n", "seal_n", "seal_rate", "fail_rate",
         "first_seal_min", "open_times_med",
         "lhb_n", "lhb_net_ratio", "margin_net_ratio", "block_discount"]
STAGES = ("advance", "climax", "diverge", "ebb", "ferment", "ice")
STARTED = ("ferment", "advance")


def _panel(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, entity_key AS concept_code,
               stage, stage_days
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
    df = _panel(START, END)
    if df.empty:
        raise SystemExit("状态面板为空")
    df = df.sort_values(["concept_code", "trade_date"]).reset_index(drop=True)
    g = df.groupby("concept_code", sort=False)["stage"]
    hit = None
    for h in (1, 2, 3):
        cur = g.shift(-h).isin(STARTED)
        hit = cur if hit is None else (hit | cur)
    df["label"] = hit.fillna(False).astype(int)
    df = df[~df["stage"].isin(STARTED)].reset_index(drop=True)
    df = df.merge(_signal("q3b_n3_start", "n3_p", START, END),
                  on=["trade_date", "concept_code"], how="left")
    df = df.merge(_signal("q3b_evidence_3d", "struct_ev", START, END),
                  on=["trade_date", "concept_code"], how="left")
    df = df.merge(_micro(START, END), on=["trade_date", "concept_code"],
                  how="left")
    df = df.dropna(subset=["n3_p"]).reset_index(drop=True)

    dates = sorted(df["trade_date"].unique())
    train_cut = max(d for d in dates if d <= TRAIN_END)
    cut_i = dates.index(train_cut)
    purge_cut = dates[max(0, cut_i - PURGE)]
    train = df[df["trade_date"] <= purge_cut].copy()
    test = df[df["trade_date"] > train_cut].copy()
    if train.empty or test.empty:
        raise SystemExit("训练/留出切分为空")

    feats = ["n3_p", "n3_logit", "stage_days"]
    train["n3_logit"] = np.log(train["n3_p"].clip(1e-6, 1 - 1e-6)
                               / (1 - train["n3_p"].clip(1e-6, 1 - 1e-6)))
    test["n3_logit"] = np.log(test["n3_p"].clip(1e-6, 1 - 1e-6)
                              / (1 - test["n3_p"].clip(1e-6, 1 - 1e-6)))
    for s in STAGES[:-1]:
        col = f"st_{s}"
        train[col] = (train["stage"] == s).astype(float)
        test[col] = (test["stage"] == s).astype(float)
        feats.append(col)
    train["struct_miss"] = train["struct_ev"].isna().astype(float)
    test["struct_miss"] = test["struct_ev"].isna().astype(float)
    feats.extend(["struct_ev", "struct_miss"])
    for f in MICRO:
        if train[f].notna().mean() >= 0.5 and test[f].notna().mean() >= 0.5:
            train[f"{f}_miss"] = train[f].isna().astype(float)
            test[f"{f}_miss"] = test[f].isna().astype(float)
            feats.extend([f, f"{f}_miss"])

    baseline = {"auc": _auc(test["label"], test["n3_p"]),
                **_top(test["label"], test["n3_p"]),
                "monthly_top": _monthly_top(test, "n3_p")}
    models: Dict[str, Any] = {}
    for kind in ("hgb", "logit"):
        bundle = _fit(kind, train, feats)
        p = _predict(bundle, test, feats)
        test[f"p_{kind}"] = p
        models[kind] = {"auc": _auc(test["label"], test[f"p_{kind}"]),
                        **_top(test["label"], test[f"p_{kind}"]),
                        "monthly_top": _monthly_top(test, f"p_{kind}")}

    best_kind = max(models, key=lambda k: (models[k]["auc"] or 0))
    best = models[best_kind]
    gate = {
        "best": best_kind,
        "auc_ge_0_86": (best["auc"] or 0) >= 0.86,
        "top_ge_0_47": (best["top_precision"] or 0) >= 0.47,
        "monthly_min_ge_half_top": bool(
            best["monthly_top"] and best["top_precision"]
            and best["monthly_top"]["min"] >= 0.5 * best["top_precision"]),
        "beat_n3": (best["auc"] or 0) > (baseline["auc"] or 0),
    }
    passed = all(v for k, v in gate.items() if k != "best")

    payload = {
        "ok": True, "experiment": "M2 Q3b v2",
        "split": {"start": START, "end": END, "train_end": train_cut,
                  "purge_cut": purge_cut,
                  "holdout_start": str(test["trade_date"].min()),
                  "train_rows": int(len(train)), "test_rows": int(len(test)),
                  "train_dates": int(train["trade_date"].nunique()),
                  "test_dates": int(test["trade_date"].nunique())},
        "features": feats,
        "coverage": {f: {"train": round(float(train[f].notna().mean()), 4),
                         "test": round(float(test[f].notna().mean()), 4)}
                     for f in MICRO + ["struct_ev"]},
        "baseline_n3": baseline,
        "models": models,
        "gate": {"passed": bool(passed), "checks": gate},
        "conclusion": ("通过, 可进入 Q3b 影子模型" if passed
                       else "未通过, 保留 n3 派生"),
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2,
                              default=str), encoding="utf-8")
    print(json.dumps({
        "ok": True, "output": str(OUT), "split": payload["split"],
        "features": feats, "coverage": payload["coverage"],
        "baseline_n3": baseline, "models": models,
        "gate": payload["gate"], "conclusion": payload["conclusion"],
    }, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
