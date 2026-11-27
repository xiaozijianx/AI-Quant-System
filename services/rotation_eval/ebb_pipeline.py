# -*- coding: utf-8 -*-
"""M7: 可复用退潮概率系统 (E-only).

标签: 未来 10 日自前 20 日高点回撤, 同规模桶后 20% 且 <= -10%;
特征: 只用 <=t 的换手/拥挤/广度/强度/趋势;
模型: L2 逻辑回归, 时间块 CV + 留出验证;
输出: P(未来 10 日退潮), 每日写预测表; 标签到期后评估。
"""
from __future__ import annotations

import json
from datetime import date as _date
from datetime import timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

import joblib
import numpy as np
import pandas as pd
from psycopg2.extras import Json, execute_values
from sklearn.isotonic import IsotonicRegression
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, brier_score_loss, roc_auc_score
from sklearn.preprocessing import StandardScaler

from services.rotation.rotation_core import execute_query, get_connection
from services.rotation.table_router import state_table
from .event_eval import _load_signal_panel
from .event_anchor import _load_close, _forward_drawdown
from .events import _load_panel

LABEL_VERSION = "e_v1"
LABEL_VERSION_V2 = "e_v2"   # 状态层加权重建后的回撤标签, 与 e_v1 隔离
FEATURE_VERSION = "f2"      # 状态层加权重建后的特征语义, f1 冻结保留
LABEL_TYPE = "E"
HORIZON = 10
FEATURES = ["turnover_pct", "crowding_pct", "breadth_up_chg",
            "breadth_up_ratio", "strength_pct", "trend_score"]
MODEL_ROOT = Path(__file__).resolve().parent.parent.parent / "data" / "models"


def ensure_tables() -> None:
    sql = (Path(__file__).resolve().parent.parent.parent
           / "scripts" / "sql" / "rotation_model_schema.sql").read_text(encoding="utf-8")
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(sql)
        conn.commit()
    finally:
        conn.close()


def build_labels(start: str, end: str, label_version: str = LABEL_VERSION) -> Dict[str, Any]:
    ensure_tables()
    close = _load_close(start, end)
    dd = _forward_drawdown(close, start, end)
    panel = _load_panel(start, end)
    mc = panel.pivot(index="trade_date", columns="concept_code",
                     values="member_count").reindex(index=close.index, columns=close.columns)
    bucket = pd.cut(mc.stack(), [0, 40, 80, 999],
                    labels=["small", "mid", "large"]).unstack()
    rows: List[tuple] = []
    for d in [x for x in close.index if start <= x <= end]:
        for b in ("small", "mid", "large"):
            cols = bucket.columns[bucket.loc[d] == b]
            if len(cols) < 5:
                continue
            dr = dd.loc[d, cols].rank(pct=True)
            for c in cols:
                v = dd.at[d, c]
                if pd.isna(v):
                    continue
                pos = bool(dr.get(c, 1.0) <= 0.2 and v <= -0.10)
                rows.append((label_version, LABEL_TYPE, d, str(c), HORIZON,
                             round(float(v), 6), pos))
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM rotation_outcome_label WHERE label_version=%s "
                "AND label_type=%s AND trade_date BETWEEN %s AND %s",
                (label_version, LABEL_TYPE, start, end))
            if rows:
                execute_values(cur, """
                    INSERT INTO rotation_outcome_label
                    (label_version, label_type, trade_date, concept_code, horizon,
                     outcome, is_positive)
                    VALUES %s
                """, rows, page_size=1000,
                    template="(%s, %s, %s, %s, %s, %s, %s)")
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "label_version": label_version, "rows": len(rows),
            "positives": sum(1 for r in rows if r[6])}


def _dataset(start: str, end: str, label_version: str = LABEL_VERSION) -> pd.DataFrame:
    feats = _load_signal_panel(start, end)
    rows = execute_query("""
        SELECT trade_date, concept_code, outcome, is_positive
        FROM rotation_outcome_label
        WHERE label_version=%s AND label_type=%s AND horizon=%s
          AND trade_date BETWEEN %s AND %s
    """, (label_version, LABEL_TYPE, HORIZON, start, end))
    labels = pd.DataFrame.from_records(rows)
    if labels.empty:
        return pd.DataFrame()
    labels["trade_date"] = labels["trade_date"].astype(str).str[:10]
    labels["concept_code"] = labels["concept_code"].astype(str)
    labels["y"] = labels["is_positive"].astype(int)
    df = labels.merge(feats, on=["trade_date", "concept_code"], how="inner")
    return df.dropna(subset=["y"]).reset_index(drop=True)


def _sigmoid(x: np.ndarray) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-x))


def _logit(p: float) -> float:
    eps = 1e-6
    p = min(max(p, eps), 1 - eps)
    return float(np.log(p / (1 - p)))


def _fit(train: pd.DataFrame, feats: List[str]) -> Dict[str, Any]:
    med = train[feats].median()
    xtr = train[feats].fillna(med)
    sc = StandardScaler()
    xtr = sc.fit_transform(xtr)
    model = LogisticRegression(C=1.0, max_iter=2000, solver="lbfgs", l1_ratio=0)
    model.fit(xtr, train["y"].to_numpy())
    return {"model": model, "median": med, "scaler": sc, "offset": 0.0}


def _predict_raw(bundle: Dict[str, Any], df: pd.DataFrame, feats: List[str]) -> np.ndarray:
    x = df[feats].fillna(bundle["median"])
    x = bundle["scaler"].transform(x)
    return bundle["model"].predict_proba(x)[:, 1]


def _apply_calibrator(cal: Dict[str, Any], p: np.ndarray) -> np.ndarray:
    if cal["method"] == "isotonic":
        return cal["model"].predict(p)
    x = np.log(np.clip(p, 1e-6, 1 - 1e-6) / (1 - np.clip(p, 1e-6, 1 - 1e-6))).reshape(-1, 1)
    return cal["model"].predict_proba(x)[:, 1]


def _predict(bundle: Dict[str, Any], df: pd.DataFrame, feats: List[str]) -> np.ndarray:
    p = _predict_raw(bundle, df, feats)
    cal = bundle.get("calibrator")
    if cal:
        return _apply_calibrator(cal, p)
    offset = float(bundle.get("offset") or 0.0)
    if offset:
        p = _sigmoid(np.log(np.clip(p, 1e-6, 1 - 1e-6) / (1 - np.clip(p, 1e-6, 1 - 1e-6))) + offset)
    return p


def _offset_for_date(pred_date: str, bundle: Dict[str, Any],
                     label_version: str) -> tuple:
    """用预测日之前已到期的最近 20 个标签交易日做先验校准."""
    y, m, d = (int(x) for x in pred_date.split("-"))
    cutoff = (_date(y, m, d) - timedelta(days=HORIZON)).isoformat()
    rows = execute_query(
        "SELECT DISTINCT trade_date FROM rotation_outcome_label "
        "WHERE label_version=%s AND label_type=%s AND horizon=%s "
        "AND trade_date <= %s ORDER BY trade_date DESC LIMIT 20",
        (label_version, LABEL_TYPE, HORIZON, cutoff))
    dates = [str(r["trade_date"])[:10] for r in rows]
    if len(dates) < 5:
        return 0.0, None
    start = min(dates)
    labels = execute_query(
        "SELECT trade_date, concept_code, is_positive FROM rotation_outcome_label "
        "WHERE label_version=%s AND label_type=%s AND horizon=%s "
        "AND trade_date BETWEEN %s AND %s",
        (label_version, LABEL_TYPE, HORIZON, start, cutoff))
    lab = pd.DataFrame.from_records(labels)
    if lab.empty:
        return 0.0, None
    lab["trade_date"] = lab["trade_date"].astype(str).str[:10]
    lab["concept_code"] = lab["concept_code"].astype(str)
    lab["y"] = lab["is_positive"].astype(int)
    feats = _load_signal_panel(start, cutoff)
    df = lab.merge(feats, on=["trade_date", "concept_code"], how="inner")
    if df.empty:
        return 0.0, None
    prev = float(df["y"].mean())
    mean_p = float(np.mean(_predict(bundle, df, FEATURES)))
    return _logit(prev) - _logit(mean_p), prev


def _calibration_sample(pred_date: str, bundle: Dict[str, Any],
                        label_version: str) -> tuple:
    """返回 (raw_p, y, 近期基准率), 只用预测日前已到期的最近 20 个标签日."""
    y, m, d = (int(x) for x in pred_date.split("-"))
    cutoff = (_date(y, m, d) - timedelta(days=HORIZON)).isoformat()
    rows = execute_query(
        "SELECT DISTINCT trade_date FROM rotation_outcome_label "
        "WHERE label_version=%s AND label_type=%s AND horizon=%s "
        "AND trade_date <= %s ORDER BY trade_date DESC LIMIT 20",
        (label_version, LABEL_TYPE, HORIZON, cutoff))
    dates = [str(r["trade_date"])[:10] for r in rows]
    if len(dates) < 5:
        return None, None, None
    start = min(dates)
    labels = execute_query(
        "SELECT trade_date, concept_code, is_positive FROM rotation_outcome_label "
        "WHERE label_version=%s AND label_type=%s AND horizon=%s "
        "AND trade_date BETWEEN %s AND %s",
        (label_version, LABEL_TYPE, HORIZON, start, cutoff))
    lab = pd.DataFrame.from_records(labels)
    if lab.empty:
        return None, None, None
    lab["trade_date"] = lab["trade_date"].astype(str).str[:10]
    lab["concept_code"] = lab["concept_code"].astype(str)
    lab["y"] = lab["is_positive"].astype(int)
    feats = _load_signal_panel(start, cutoff)
    df = lab.merge(feats, on=["trade_date", "concept_code"], how="inner")
    if len(df) < 50 or df["y"].nunique() < 2:
        return None, None, None
    return _predict_raw(bundle, df, FEATURES), df["y"].to_numpy(), float(df["y"].mean())


def _fit_calibrator(p: np.ndarray, y: np.ndarray, method: str) -> Dict[str, Any]:
    if method == "isotonic":
        model = IsotonicRegression(out_of_bounds="clip", y_min=0.0, y_max=1.0)
        model.fit(p, y)
    else:
        x = np.log(np.clip(p, 1e-6, 1 - 1e-6) / (1 - np.clip(p, 1e-6, 1 - 1e-6))).reshape(-1, 1)
        model = LogisticRegression(C=1.0, max_iter=1000, solver="lbfgs", l1_ratio=0)
        model.fit(x, y)
    return {"method": method, "model": model}


def _calibration_error(df: pd.DataFrame, p: np.ndarray) -> float:
    """逐日 |平均预测 - 当日实际基准率| 的平均值."""
    tmp = df[["trade_date", "y"]].copy()
    tmp["p"] = p
    g = tmp.groupby("trade_date")
    err = (g["p"].mean() - g["y"].mean()).abs()
    return float(err.mean()) if len(err) else 1.0


def _metrics(y: np.ndarray, p: np.ndarray) -> Dict[str, Any]:
    if len(np.unique(y)) < 2:
        return {"rows": int(len(y)), "positives": int(y.sum())}
    return {
        "rows": int(len(y)), "positives": int(y.sum()),
        "prevalence": round(float(y.mean()), 4),
        "pr_auc": round(float(average_precision_score(y, p)), 4),
        "roc_auc": round(float(roc_auc_score(y, p)), 4),
        "brier": round(float(brier_score_loss(y, p)), 4),
        "mean_p": round(float(np.mean(p)), 4),
    }


def _cv(train: pd.DataFrame, feats: List[str], folds: int = 3) -> Dict[str, Any]:
    dates = sorted(train["trade_date"].unique())
    if len(dates) < folds + 1:
        return {"folds": 0}
    chunks = np.array_split(np.array(dates), folds + 1)
    out = []
    for k in range(1, folds + 1):
        tr = train[train["trade_date"].isin(set(chunks[k - 1].tolist() +
                                                (chunks[k - 2].tolist() if k > 1 else [])))]
        va = train[train["trade_date"].isin(set(chunks[k].tolist()))]
        if tr.empty or va.empty or tr["y"].sum() == 0 or va["y"].sum() == 0:
            continue
        b = _fit(tr, feats)
        out.append(_metrics(va["y"].to_numpy(), _predict(b, va, feats)))
    if not out:
        return {"folds": 0}
    return {"folds": len(out),
            "pr_auc": round(float(np.mean([x["pr_auc"] for x in out])), 4),
            "brier": round(float(np.mean([x["brier"] for x in out])), 4),
            "roc_auc": round(float(np.mean([x["roc_auc"] for x in out])), 4),
            "prevalence": round(float(np.mean([x["prevalence"] for x in out])), 4)}


def train_model(model_version: str, start: str, end: str,
                label_version: str = LABEL_VERSION) -> Dict[str, Any]:
    ensure_tables()
    data = _dataset(start, end, label_version)
    if data.empty:
        return {"ok": False, "message": "训练样本为空"}
    dates = sorted(data["trade_date"].unique())
    split = int(len(dates) * 0.8)
    val_start = dates[split] if split < len(dates) else dates[-1]
    train_end = dates[max(0, split - HORIZON)]
    train = data[data["trade_date"] <= train_end]
    test = data[data["trade_date"] >= val_start]
    if train.empty or test.empty:
        return {"ok": False, "message": "训练/验证切分失败"}
    bundle = _fit(train, FEATURES)
    p_raw = _predict_raw(bundle, test, FEATURES)
    cal_p, cal_y, cal_prev = _calibration_sample(val_start, bundle, label_version)
    cal_metrics = {}
    if cal_p is not None:
        for method in ("isotonic", "platt"):
            cal = _fit_calibrator(cal_p, cal_y, method)
            p = _apply_calibrator(cal, p_raw)
            cal_metrics[method] = _metrics(test["y"].to_numpy(), p)
            cal_metrics[method]["cal_error"] = round(_calibration_error(test, p), 4)
        # 优先保留排序 (PR-AUC), Brier 作为次要条件
        best = max(cal_metrics, key=lambda k: (
            cal_metrics[k].get("pr_auc", 0), -cal_metrics[k].get("brier", 1e9)))
        bundle["calibrator"] = _fit_calibrator(cal_p, cal_y, best)
        bundle["calib_method"] = best
        bundle["recent_prevalence"] = cal_prev
        p_test = _apply_calibrator(bundle["calibrator"], p_raw)
    else:
        offset, cal_prev = _offset_for_date(val_start, bundle, label_version)
        bundle["offset"] = offset
        bundle["recent_prevalence"] = cal_prev
        p_test = _predict(bundle, test, FEATURES)
    hold = _metrics(test["y"].to_numpy(), p_test)
    hold["cal_error"] = round(_calibration_error(test, p_test), 4)
    cv = _cv(train, FEATURES)
    base_brier = float(test["y"].mean() * (1 - test["y"].mean()))
    gate = bool(hold.get("pr_auc") and hold["pr_auc"] > hold["prevalence"]
                and hold.get("brier") is not None and hold["brier"] < base_brier
                and hold.get("cal_error") is not None and hold["cal_error"] <= 0.05
                and cv.get("pr_auc") is not None and cv.get("prevalence") is not None
                and cv["pr_auc"] > cv["prevalence"])
    MODEL_ROOT.mkdir(parents=True, exist_ok=True)
    path = MODEL_ROOT / f"ebb_{model_version}.joblib"
    joblib.dump({"bundle": bundle, "features": FEATURES,
                 "label_version": label_version, "horizon": HORIZON,
                 "offset": bundle["offset"],
                 "recent_prevalence": bundle["recent_prevalence"]}, path)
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
                    status=EXCLUDED.status, train_end=EXCLUDED.train_end
            """, (model_version, "logistic", label_version, FEATURE_VERSION, HORIZON,
                  train["trade_date"].min(), train_end,
                  Json({"cv": cv, "holdout": hold, "base_brier": round(base_brier, 4),
                        "gate": gate,
                        "calibration": {"method": bundle.get("calib_method"),
                                        "candidates": cal_metrics,
                                        "recent_prevalence": (
                                            round(float(bundle["recent_prevalence"]), 4)
                                            if bundle.get("recent_prevalence") is not None else None),
                                        "offset": round(float(bundle.get("offset") or 0.0), 4)}}),
                  str(path), "active" if gate else "candidate"))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "model_version": model_version, "train_rows": len(train),
            "test_rows": len(test), "cv": cv, "holdout": hold,
            "base_brier": round(base_brier, 4), "gate": gate, "artifact": str(path)}


def predict(model_version: str, trade_date: Optional[str] = None,
            start: Optional[str] = None, end: Optional[str] = None) -> Dict[str, Any]:
    path = MODEL_ROOT / f"ebb_{model_version}.joblib"
    if not path.exists():
        return {"ok": False, "message": "模型文件不存在"}
    bundle = joblib.load(path)
    feats = bundle["features"]
    d = trade_date
    if d is None:
        rows = execute_query(f"SELECT MAX(trade_date) AS d FROM {state_table()}")
        d = str(rows[0]["d"])[:10]
    feats_df = _load_signal_panel(start or d, end or d)
    if feats_df.empty:
        return {"ok": False, "message": "预测日特征为空"}
    feats_df = feats_df[feats_df["trade_date"] == d].copy()
    b = bundle["bundle"]
    cal_p, cal_y, cal_prev = _calibration_sample(
        d, b, bundle.get("label_version", LABEL_VERSION))
    if cal_p is not None:
        method = b.get("calib_method") or "isotonic"
        b["calibrator"] = _fit_calibrator(cal_p, cal_y, method)
    else:
        offset, _ = _offset_for_date(d, b, bundle.get("label_version", LABEL_VERSION))
        b["offset"] = offset
    p = _predict(b, feats_df, feats)
    feats_df["p_ebb"] = p
    conn = get_connection()
    try:
        values = [(d, str(r.concept_code), model_version, HORIZON,
                   round(float(r.p_ebb), 6),
                   Json({f: (None if pd.isna(getattr(r, f)) else float(getattr(r, f)))
                         for f in feats}))
                  for r in feats_df.itertuples()]
        with conn.cursor() as cur:
            execute_values(cur, """
                INSERT INTO rotation_prediction_daily
                (trade_date, concept_code, model_version, horizon, p_ebb, features)
                VALUES %s
                ON CONFLICT (trade_date, concept_code, model_version, horizon)
                DO UPDATE SET p_ebb=EXCLUDED.p_ebb, features=EXCLUDED.features
            """, values, page_size=500,
                template="(%s, %s, %s, %s, %s, %s::jsonb)")
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "trade_date": d, "rows": len(values),
            "mean_p": round(float(np.mean(p)), 4)}


def evaluate(model_version: str, eval_date: Optional[str] = None,
             label_version: Optional[str] = None) -> Dict[str, Any]:
    if label_version is None:
        reg = execute_query(
            "SELECT label_version FROM rotation_model_registry WHERE model_version=%s",
            (model_version,))
        label_version = str(reg[0]["label_version"]) if reg else LABEL_VERSION
    rows = execute_query("""
        SELECT p.trade_date, p.concept_code, p.p_ebb, l.is_positive
        FROM rotation_prediction_daily p
        JOIN rotation_outcome_label l
          ON l.trade_date = p.trade_date AND l.concept_code = p.concept_code
         AND l.label_version = %s AND l.label_type = %s AND l.horizon = p.horizon
        WHERE p.model_version = %s AND p.horizon = %s
    """, (label_version, LABEL_TYPE, model_version, HORIZON))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return {"ok": False, "message": "可评估样本为空"}
    y = df["is_positive"].astype(int).to_numpy()
    df["y"] = y
    p = pd.to_numeric(df["p_ebb"], errors="coerce").fillna(0).to_numpy()
    m = _metrics(y, p)
    m["mean_p"] = round(float(np.mean(p)), 4)
    m["cal_error"] = round(_calibration_error(df, p), 4)
    eval_d = eval_date or str(df["trade_date"].max())[:10]
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                INSERT INTO rotation_model_eval_daily
                (eval_date, model_version, horizon, metrics)
                VALUES (%s, %s, %s, %s::jsonb)
                ON CONFLICT (eval_date, model_version, horizon)
                DO UPDATE SET metrics=EXCLUDED.metrics
            """, (eval_d, model_version, HORIZON, Json(m)))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "eval_date": eval_d, "metrics": m}
