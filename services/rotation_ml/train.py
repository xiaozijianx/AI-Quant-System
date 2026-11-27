# -*- coding: utf-8 -*-
"""R4.5 启动模型训练: 逻辑回归 / 直方图梯度提升.

流程: 时间块 CV -> 留出验证 -> isotonic 校准 -> gate 判定 -> 写模型注册表。
gate 不通过只产生 candidate, 默认 shadow 使用; 激活必须人工。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import joblib
import numpy as np
import pandas as pd
from psycopg2.extras import Json
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.isotonic import IsotonicRegression
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler

from services.rotation.rotation_core import get_connection
from services.rotation.table_router import rotation_v3_mode
from services.rotation_eval.ebb_pipeline import _calibration_error, _metrics

from .calibration import anchor_probabilities, base_rate_from_frame
from .features import FEATURES, FEATURE_VERSION, load_features
from .labeling import HORIZON, LABEL_VERSION, load_label_dataset

MODEL_ROOT = Path(__file__).resolve().parent.parent.parent / "data" / "models"
GATE_AUC = 0.60
GATE_PR_MULT = 1.20
GATE_CAL_ERR = 0.05


def _fit_logit(train: pd.DataFrame, feats: List[str]) -> Dict[str, Any]:
    med = train[feats].median()
    sc = StandardScaler()
    x = sc.fit_transform(train[feats].fillna(med))
    model = LogisticRegression(C=0.5, max_iter=3000, solver="lbfgs")
    model.fit(x, train["y"].to_numpy())
    return {"kind": "logit", "model": model, "median": med, "scaler": sc}


def _fit_hgb(train: pd.DataFrame, feats: List[str]) -> Dict[str, Any]:
    med = train[feats].median()
    model = HistGradientBoostingClassifier(
        max_iter=200, learning_rate=0.05, max_leaf_nodes=15,
        min_samples_leaf=20, l2_regularization=1.0, random_state=42)
    model.fit(train[feats].fillna(med), train["y"].to_numpy())
    return {"kind": "hgb", "model": model, "median": med}


def _predict(bundle: Dict[str, Any], df: pd.DataFrame, feats: List[str]) -> np.ndarray:
    x = df[feats].fillna(bundle["median"])
    if bundle["kind"] == "logit":
        x = bundle["scaler"].transform(x)
    return bundle["model"].predict_proba(x)[:, 1]


def _time_cv(data: pd.DataFrame, feats: List[str],
             fit_fn: Callable[[pd.DataFrame, List[str]], Dict[str, Any]],
             folds: int = 3) -> Tuple[Dict[str, Any], Optional[pd.DataFrame]]:
    """时间块 CV: 训练块在前, 验证块在后, 中间留 HORIZON 日标签隔离带."""
    dates = sorted(data["trade_date"].unique())
    if len(dates) < folds + 2:
        return {"folds": 0}, None
    chunk = max(1, len(dates) // (folds + 1))
    rows: List[Dict[str, Any]] = []
    oof: List[pd.DataFrame] = []
    for k in range(1, folds + 1):
        tr_end = k * chunk - HORIZON
        tr_dates = dates[:max(1, tr_end)]
        va_dates = dates[k * chunk:(k + 1) * chunk]
        tr = data[data["trade_date"].isin(tr_dates)]
        va = data[data["trade_date"].isin(va_dates)]
        if tr.empty or va.empty or tr["y"].sum() == 0 or va["y"].sum() == 0:
            continue
        b = fit_fn(tr, feats)
        p = _predict(b, va, feats)
        rows.append(_metrics(va["y"].to_numpy(), p))
        oof.append(pd.DataFrame({"p": p, "y": va["y"].to_numpy()}))
    if not rows:
        return {"folds": 0}, None
    cv = {
        "folds": len(rows),
        "pr_auc": round(float(np.mean([x["pr_auc"] for x in rows])), 4),
        "roc_auc": round(float(np.mean([x["roc_auc"] for x in rows])), 4),
        "brier": round(float(np.mean([x["brier"] for x in rows])), 4),
        "prevalence": round(float(np.mean([x["prevalence"] for x in rows])), 4),
    }
    return cv, (pd.concat(oof, ignore_index=True) if oof else None)


def _fit_calibrator(oof: Optional[pd.DataFrame]) -> Optional[Dict[str, Any]]:
    if oof is None or len(oof) < 50 or oof["y"].nunique() < 2:
        return None
    model = IsotonicRegression(out_of_bounds="clip", y_min=0.0, y_max=1.0)
    model.fit(oof["p"].to_numpy(), oof["y"].to_numpy())
    return {"method": "isotonic", "model": model}


def _apply_calibrator(cal: Optional[Dict[str, Any]], p: np.ndarray) -> np.ndarray:
    if not cal:
        return p
    return cal["model"].predict(p)


def _gate(hold: Dict[str, Any], cv: Dict[str, Any],
          base_brier: float) -> Tuple[bool, List[str]]:
    checks = {
        "roc_auc": bool(hold.get("roc_auc") and hold["roc_auc"] >= GATE_AUC),
        "pr_auc": bool(hold.get("pr_auc") and hold.get("prevalence")
                       and hold["pr_auc"] > hold["prevalence"] * GATE_PR_MULT),
        "brier": bool(hold.get("brier") is not None and hold["brier"] < base_brier),
        "cal_error": bool(hold.get("cal_error") is not None
                          and hold["cal_error"] <= GATE_CAL_ERR),
        "cv_same_direction": bool(cv.get("pr_auc") and cv.get("prevalence")
                                  and cv["pr_auc"] > cv["prevalence"]),
    }
    return all(checks.values()), [k for k, v in checks.items() if not v]


def _save_registry(version: str, kind: str, train: pd.DataFrame, train_end: str,
                   metrics: Dict[str, Any], path: Path, status: str) -> None:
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
            """, (version, f"{kind}_start", LABEL_VERSION, FEATURE_VERSION, HORIZON,
                  train["trade_date"].min(), train_end, Json(metrics),
                  str(path), status))
        conn.commit()
    finally:
        conn.close()


def train_model(version: str, start: str, end: str,
                label_version: str = LABEL_VERSION,
                kinds: Tuple[str, ...] = ("logit", "hgb")) -> Dict[str, Any]:
    """训练并选择留出表现最好的候选; 返回指标与 gate 结论."""
    labels = load_label_dataset(start, end, label_version)
    if labels.empty:
        return {"ok": False, "message": "启动标签为空, 请先构建标签"}
    feats_df = load_features(start, end)
    if feats_df.empty:
        return {"ok": False, "message": "特征面板为空"}
    data = labels.merge(feats_df, on=["trade_date", "concept_code"], how="inner")
    data = data.dropna(subset=["y"]).reset_index(drop=True)
    if data["y"].sum() < 10 or data["y"].nunique() < 2:
        return {"ok": False, "message": "正例不足, 暂不训练"}

    dates = sorted(data["trade_date"].unique())
    split = int(len(dates) * 0.8)
    val_start = dates[split] if split < len(dates) else dates[-1]
    train_end = dates[max(0, split - HORIZON)]
    train = data[data["trade_date"] <= train_end]
    test = data[data["trade_date"] >= val_start]
    if train.empty or test.empty:
        return {"ok": False, "message": "训练/验证切分失败"}

    fit_map = {"logit": _fit_logit, "hgb": _fit_hgb}
    candidates: Dict[str, Any] = {}
    for kind in kinds:
        fit_fn = fit_map[kind]
        bundle = fit_fn(train, FEATURES)
        cv, oof = _time_cv(data[data["trade_date"] <= train_end], FEATURES, fit_fn)
        cal = _fit_calibrator(oof)
        p_raw = _predict(bundle, test, FEATURES)
        p_cal = _apply_calibrator(cal, p_raw)
        # 排序指标用原始概率; 概率水平锚定到近 20 个已成熟标签日的基准率
        anchor_base = base_rate_from_frame(train, train_end)
        p_prob = anchor_probabilities(test, p_raw, anchor_base)
        y_test = test["y"].to_numpy()
        hold = _metrics(y_test, p_raw)
        hold["brier_raw"] = hold.get("brier")
        hold["brier"] = round(float(np.mean((p_prob - y_test) ** 2)), 4)
        hold["mean_p"] = round(float(np.mean(p_prob)), 4)
        hold["cal_error"] = round(_calibration_error(test, p_prob), 4)
        hold["anchor_base_rate"] = (None if anchor_base is None
                                    else round(anchor_base, 4))
        hold["brier_isotonic"] = round(float(np.mean((p_cal - y_test) ** 2)), 4)
        base_brier = round(float(y_test.mean() * (1 - y_test.mean())), 4)
        gate, failed = _gate(hold, cv, base_brier)
        candidates[kind] = {
            "bundle": bundle, "calibrator": cal, "cv": cv, "holdout": hold,
            "base_brier": base_brier, "gate": gate, "failed_checks": failed,
        }

    best_kind = max(candidates, key=lambda k: (candidates[k]["holdout"].get("pr_auc") or 0))
    best = candidates[best_kind]
    MODEL_ROOT.mkdir(parents=True, exist_ok=True)
    path = MODEL_ROOT / f"{version}.joblib"
    joblib.dump({
        "bundle": best["bundle"], "calibrator": best["calibrator"],
        "features": FEATURES, "feature_version": FEATURE_VERSION,
        "label_version": label_version, "horizon": HORIZON,
        "signal_type": "start", "kind": best_kind,
    }, path)
    metrics = {
        "candidate": best_kind,
        "data_mode": "v3" if rotation_v3_mode() else "prod",
        "cv": best["cv"], "holdout": best["holdout"],
        "base_brier": best["base_brier"], "gate": best["gate"],
        "failed_checks": best["failed_checks"],
        "calibration": {"method": (best["calibrator"] or {}).get("method")},
        "candidates": {k: {"cv": v["cv"], "holdout": v["holdout"],
                           "gate": v["gate"], "failed_checks": v["failed_checks"]}
                       for k, v in candidates.items()},
    }
    _save_registry(version, best_kind, train, train_end, metrics, path, "candidate")
    return {
        "ok": True, "model_version": version, "kind": best_kind,
        "train_rows": len(train), "test_rows": len(test),
        "positives": int(data["y"].sum()), "cv": best["cv"],
        "holdout": best["holdout"], "gate": best["gate"],
        "failed_checks": best["failed_checks"], "artifact": str(path),
    }
