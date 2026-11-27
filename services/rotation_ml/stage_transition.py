# -*- coding: utf-8 -*-
"""B4 P4: 阶段转移模型（→ebb / →ferment，次日与 3 日双视野）.

标签来自 v3 状态表：只在“当前不在目标阶段”且未来窗口完整时记正例。
特征用 f4；模型用 logit/HGB 对照，时间块 CV + 留出。
输出写 rotation_ml_signal_daily，signal_type=stage_ebb / stage_ferment，
只做 shadow 观察，不进入统一分、三轴排序或交易指令。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List, Optional

import joblib
import numpy as np
import pandas as pd
from psycopg2.extras import Json, execute_values
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler

from services.rotation.rotation_core import execute_query, get_connection
from services.rotation.table_router import state_table
from services.rotation_eval.ebb_pipeline import ensure_tables, _metrics

from .calibration import matured_cutoff
from .features import FEATURES, FEATURE_VERSION, load_features
from .predict import ensure_signal_table

MODEL_ROOT = Path(__file__).resolve().parent.parent.parent / "data" / "models"
MODEL_PREFIX = "stage_v20261105"
TARGETS = ("ebb", "ferment")
HORIZONS = (1, 3)
TOP_FRAC = {1: 0.05, 3: 0.10}
G4_RECALL = 0.5
G4_PRECISION = 0.4
MIN_ROWS = 500
MIN_CLASS = 30


def _label_version(target: str, horizon: int) -> str:
    code = "e" if target == "ebb" else "f"
    return f"st_v3_{code}_{horizon}d"


def _model_version(target: str, horizon: int) -> str:
    return f"{MODEL_PREFIX}_{target}_{horizon}d"


def _signal_type(target: str) -> str:
    return f"stage_{target}"


def build_dataset(start: str, end: str) -> pd.DataFrame:
    """状态行 + 未来转移标签 + f4 特征."""
    rows = execute_query(
        f"""
        SELECT trade_date, entity_key AS concept_code, stage
        FROM {state_table()}
        WHERE entity_type = 'concept' AND trade_date BETWEEN %s AND %s
        ORDER BY entity_key, trade_date
        """, (start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["stage"] = df["stage"].astype(str)

    g = df.groupby("concept_code", sort=False)
    df["next1"] = g["stage"].shift(-1)
    df["next2"] = g["stage"].shift(-2)
    df["next3"] = g["stage"].shift(-3)
    df["future"] = g.cumcount(ascending=False)
    for target in TARGETS:
        for h in HORIZONS:
            if h == 1:
                nxt = df["next1"].eq(target)
            else:
                nxt = (df["next1"].eq(target) | df["next2"].eq(target)
                       | df["next3"].eq(target))
            df[f"y_{target}_{h}d"] = (
                nxt & df["stage"].ne(target) & (df["future"] >= h)).astype(int)

    feats = load_features(start, end)
    if feats.empty:
        return pd.DataFrame()
    feats = feats[["trade_date", "concept_code"] + FEATURES].copy()
    out = df[["trade_date", "concept_code", "stage",
              "y_ebb_1d", "y_ebb_3d", "y_ferment_1d", "y_ferment_3d"]] \
        .merge(feats, on=["trade_date", "concept_code"], how="inner")
    return out.reset_index(drop=True)


def _fit(kind: str, train: pd.DataFrame, feats: List[str],
         label: str) -> Dict[str, Any]:
    med = train[feats].median()
    x = train[feats].fillna(med)
    y = train[label].to_numpy()
    if kind == "logit":
        sc = StandardScaler()
        model = LogisticRegression(C=0.5, max_iter=3000, solver="lbfgs")
        model.fit(sc.fit_transform(x), y)
        return {"kind": "logit", "model": model, "median": med, "scaler": sc,
                "features": feats}
    model = HistGradientBoostingClassifier(
        max_iter=120, learning_rate=0.05, max_leaf_nodes=7,
        min_samples_leaf=10, l2_regularization=1.0, random_state=42)
    model.fit(x, y)
    return {"kind": "hgb", "model": model, "median": med, "features": feats}


def _predict(bundle: Dict[str, Any], df: pd.DataFrame) -> np.ndarray:
    x = df[bundle["features"]].fillna(bundle["median"])
    if bundle["kind"] == "logit":
        x = bundle["scaler"].transform(x)
    return bundle["model"].predict_proba(x)[:, 1]


def _time_cv(train: pd.DataFrame, feats: List[str], kind: str,
             label: str, horizon: int, folds: int = 3) -> Dict[str, Any]:
    dates = sorted(train["trade_date"].unique())
    if len(dates) < folds + 2:
        return {"folds": 0}
    chunk = max(1, len(dates) // (folds + 1))
    out = []
    for k in range(1, folds + 1):
        tr_cut = matured_cutoff(dates[k * chunk], horizon)
        tr = train[train["trade_date"] <= tr_cut]
        va = train[train["trade_date"].isin(set(dates[k * chunk:(k + 1) * chunk]))]
        if tr.empty or va.empty or tr[label].nunique() < 2 or va[label].nunique() < 2:
            continue
        b = _fit(kind, tr, feats, label)
        out.append(_metrics(va[label].to_numpy(), _predict(b, va)))
    if not out:
        return {"folds": 0}
    return {
        "folds": len(out),
        "auc": round(float(np.mean([x["roc_auc"] for x in out])), 4),
        "pr_auc": round(float(np.mean([x["pr_auc"] for x in out])), 4),
        "prevalence": round(float(np.mean([x["prevalence"] for x in out])), 4),
    }


def _topk(test: pd.DataFrame, p: np.ndarray, frac: float,
          label: str) -> Dict[str, Any]:
    tmp = test[["trade_date"]].copy()
    tmp["y"] = test[label].astype(int).to_numpy()
    tmp["p"] = p
    tmp["rank_pct"] = tmp.groupby("trade_date")["p"].rank(pct=True)
    pred = tmp["rank_pct"] >= (1.0 - frac)
    tp = int(((pred) & (tmp["y"] == 1)).sum())
    fp = int(((pred) & (tmp["y"] == 0)).sum())
    fn = int(((~pred) & (tmp["y"] == 1)).sum())
    recall = tp / (tp + fn) if (tp + fn) else None
    precision = tp / (tp + fp) if (tp + fp) else None
    return {"top_frac": frac, "tp": tp, "fp": fp, "fn": fn,
            "predicted": int(pred.sum()), "positives": int(tmp["y"].sum()),
            "recall": round(recall, 4) if recall is not None else None,
            "precision": round(precision, 4) if precision is not None else None}


def train_target(data: pd.DataFrame, target: str, horizon: int,
                 holdout_ratio: float = 0.2) -> Dict[str, Any]:
    label = f"y_{target}_{horizon}d"
    version = _model_version(target, horizon)
    n = len(data)
    pos = int(data[label].sum()) if n else 0
    if n < MIN_ROWS or pos < MIN_CLASS or (n - pos) < MIN_CLASS:
        return {"ok": False, "target": target, "horizon": horizon,
                "message": "样本或类别不足", "rows": n, "positives": pos}

    dates = sorted(data["trade_date"].unique())
    cut = max(1, int(len(dates) * (1 - holdout_ratio)))
    hold_dates = dates[cut:]
    train_cut = matured_cutoff(hold_dates[0], horizon)
    train = data[data["trade_date"] <= train_cut]
    test = data[data["trade_date"].isin(set(hold_dates))]
    if (train.empty or test.empty or train[label].nunique() < 2
            or test[label].nunique() < 2):
        return {"ok": False, "target": target, "horizon": horizon,
                "message": "训练/留出类别缺失"}
    best: Dict[str, Any] = {"ok": False, "target": target, "horizon": horizon,
                            "message": "训练/留出为空"}
    candidates: Dict[str, Any] = {}
    for kind in ("logit", "hgb"):
        cv = _time_cv(train, FEATURES, kind, label, horizon)
        bundle = _fit(kind, train, FEATURES, label)
        p = _predict(bundle, test)
        hold = _metrics(test[label].to_numpy(), p)
        topk = _topk(test, p, TOP_FRAC[horizon], label)
        candidates[kind] = {"cv": cv, "bundle": bundle, "holdout": hold,
                            "topk": topk, "p": p}

    best_kind = max(candidates, key=lambda k: (candidates[k]["cv"].get("auc") or 0))
    best = candidates[best_kind]
    hold = dict(best["holdout"])
    topk = best["topk"]
    gate = bool(
        horizon == 3
        and topk.get("recall") is not None and topk["recall"] >= G4_RECALL
        and topk.get("precision") is not None and topk["precision"] >= G4_PRECISION)

    MODEL_ROOT.mkdir(parents=True, exist_ok=True)
    path = MODEL_ROOT / f"stage_{version}.joblib"
    joblib.dump({"bundle": best["bundle"], "features": FEATURES,
                 "target": target, "horizon": horizon, "label": label},
                path)
    ensure_tables()
    metrics = {"cv": best["cv"], "holdout": hold, "topk": topk,
               "gate": gate, "gate_recall": G4_RECALL,
               "gate_precision": G4_PRECISION,
               "candidates": {k: {"cv": v["cv"], "holdout": v["holdout"],
                                  "topk": v["topk"]}
                              for k, v in candidates.items()},
               "train": {"rows": int(len(train)),
                         "positives": int(train[label].sum()),
                         "start": str(train["trade_date"].min()),
                         "end": str(train["trade_date"].max())},
               "holdout_period": {"start": hold_dates[0], "end": hold_dates[-1]},
               "data_mode": "v3"}
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO rotation_model_registry
                (model_version, model_type, label_version, feature_version, horizon,
                 train_start, train_end, metrics, artifact_path, status)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s)
                ON CONFLICT (model_version) DO UPDATE SET
                    metrics=EXCLUDED.metrics, artifact_path=EXCLUDED.artifact_path,
                    status=EXCLUDED.status, train_end=EXCLUDED.train_end,
                    feature_version=EXCLUDED.feature_version,
                    label_version=EXCLUDED.label_version, horizon=EXCLUDED.horizon
            """, (version, f"stage_{target}", _label_version(target, horizon),
                  FEATURE_VERSION, horizon, train["trade_date"].min(), train_cut,
                  Json(metrics), str(path), "candidate" if gate else "shadow"))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "target": target, "horizon": horizon,
            "version": version, "model": best_kind,
            "train_rows": int(len(train)), "test_rows": int(len(test)),
            "train_prevalence": round(float(train[label].mean()), 4),
            "holdout": hold, "topk": topk, "gate": gate,
            "candidates": {k: {"cv": v["cv"], "holdout": v["holdout"],
                               "topk": v["topk"]} for k, v in candidates.items()},
            "artifact": str(path)}


def write_latest_signals(data: pd.DataFrame, results: Dict[str, Dict[str, Any]],
                         trade_date: Optional[str] = None) -> Dict[str, Any]:
    """用 3 日模型给最新交易日打分，写 stage_ebb / stage_ferment."""
    d = trade_date
    if d is None:
        d = str(data["trade_date"].max())[:10]
    feats = load_features(d, d)
    if feats.empty:
        return {"ok": False, "message": "预测日特征为空"}
    feats = feats[feats["trade_date"] == d].copy()
    ensure_signal_table()
    out: Dict[str, Any] = {"ok": True, "trade_date": d, "targets": {}}
    for target in TARGETS:
        res = results.get(f"{target}_3d")
        if not res or not res.get("ok"):
            continue
        path = MODEL_ROOT / f"stage_{res['version']}.joblib"
        bundle = joblib.load(path)
        p = _predict(bundle["bundle"], feats)
        feats["score"] = p
        feats["rank_pct"] = feats["score"].rank(pct=True)
        signal_type = _signal_type(target)
        values = [(d, str(r.concept_code), signal_type, res["version"],
                   round(float(r.score), 6), round(float(r.rank_pct), 6))
                  for r in feats.itertuples()]
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM rotation_ml_signal_daily WHERE trade_date=%s "
                    "AND signal_type=%s AND model_version=%s",
                    (d, signal_type, res["version"]))
                execute_values(cur, """
                    INSERT INTO rotation_ml_signal_daily
                    (trade_date, entity_key, signal_type, model_version,
                     score, rank_pct)
                    VALUES %s
                """, values, page_size=500,
                    template="(%s, %s, %s, %s, %s, %s)")
            conn.commit()
        finally:
            conn.close()
        top = feats.sort_values("score", ascending=False).head(10)
        out["targets"][target] = {
            "version": res["version"], "rows": len(values),
            "mean_p": round(float(np.mean(p)), 4),
            "top": [{"concept_code": str(r.concept_code),
                     "score": round(float(r.score), 4),
                     "rank_pct": round(float(r.rank_pct), 4)}
                    for r in top.itertuples()],
        }
    return out


def predict_latest(trade_date: Optional[str] = None) -> Dict[str, Any]:
    """每日 shadow: 用已训练的 3 日模型给最新交易日打分并写信号."""
    d = trade_date
    if d is None:
        rows = execute_query(
            f"SELECT MAX(trade_date) AS d FROM {state_table()} "
            "WHERE entity_type = 'concept'")
        d = str(rows[0]["d"])[:10] if rows and rows[0]["d"] else None
    if not d:
        return {"ok": False, "message": "无状态日期"}
    results: Dict[str, Dict[str, Any]] = {}
    for target in TARGETS:
        version = _model_version(target, 3)
        if (MODEL_ROOT / f"stage_{version}.joblib").exists():
            results[f"{target}_3d"] = {"ok": True, "version": version}
    if not results:
        return {"ok": False, "message": "3 日模型文件不存在"}
    return write_latest_signals(pd.DataFrame({"trade_date": [d]}), results, d)


def run(start: str = "2026-01-26", end: str = "2026-10-30") -> Dict[str, Any]:
    data = build_dataset(start, end)
    if data.empty:
        return {"ok": False, "message": "阶段数据为空"}
    results: Dict[str, Dict[str, Any]] = {}
    for target in TARGETS:
        for h in HORIZONS:
            res = train_target(data, target, h)
            results[f"{target}_{h}d"] = res
    gate = bool(
        results.get("ebb_3d", {}).get("gate")
        and results.get("ferment_3d", {}).get("gate"))
    latest = write_latest_signals(data, results)
    return {"ok": True, "start": start, "end": end,
            "rows": int(len(data)), "results": results,
            "gate": gate, "status": "candidate" if gate else "shadow",
            "latest": latest}


def save_report(payload: Dict[str, Any], path: Optional[str] = None) -> str:
    target = Path(path) if path else (
        Path(__file__).resolve().parent.parent.parent
        / "data" / "r4_7_b4_stage_transition.json")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8")
    return str(target)
