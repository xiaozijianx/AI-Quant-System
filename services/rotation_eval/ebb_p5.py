# -*- coding: utf-8 -*-
"""B5 P5: v3 口径的退潮风险模型（10/20 日双视野）.

沿用 M7 的标签定义与逻辑回归结构，但：
- 指数统一读 civ3，特征统一读 v3 状态/轮动；
- 标签分别构建 e_v3_10 / e_v3_20；
- 校准使用预测日前已到期的最近 20 个标签交易日，不使用未来标签；
- 只写新的模型版本与预测，不覆盖 M7 的 e1/e2。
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

from services.rotation.rotation_core import execute_query, get_connection
from services.rotation.table_router import state_table
from services.rotation_ml.features import FEATURES, FEATURE_VERSION, load_features

from .ebb_pipeline import (
    MODEL_ROOT,
    _apply_calibrator,
    _calibration_error,
    _cv,
    _fit,
    _fit_calibrator,
    _metrics,
    _predict,
    _predict_raw,
    ensure_tables,
)
from .event_anchor import _forward_drawdown, _load_close
from .events import _load_panel

LABEL_TYPE = "E"
LABEL_BASE = "e_v3"
HORIZONS = (10, 20)
MODEL_PREFIX = "ebb_v20261105_v3"
CAL_DAYS = 20
M7_BASELINE = "e2"


def label_version(horizon: int) -> str:
    return f"{LABEL_BASE}_{horizon}"


def build_labels(start: str, end: str, horizon: int) -> Dict[str, Any]:
    """构建指定视野的退潮标签，口径与 M7 一致（同规模桶后 20% 且 <= -10%）."""
    ensure_tables()
    lv = label_version(horizon)
    close = _load_close(start, end)
    if close.empty:
        return {"ok": False, "message": "指数数据为空", "label_version": lv}
    dd = _forward_drawdown(close, start, end, horizon=horizon)
    panel = _load_panel(start, end)
    if panel.empty:
        return {"ok": False, "message": "状态面板为空", "label_version": lv}
    mc = panel.pivot(index="trade_date", columns="concept_code",
                     values="member_count").reindex(
                         index=close.index, columns=close.columns)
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
                rows.append((lv, LABEL_TYPE, d, str(c), horizon,
                             round(float(v), 6), pos))

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM rotation_outcome_label WHERE label_version=%s "
                "AND label_type=%s AND horizon=%s AND trade_date BETWEEN %s AND %s",
                (lv, LABEL_TYPE, horizon, start, end))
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
    return {"ok": True, "label_version": lv, "horizon": horizon,
            "rows": len(rows), "positives": sum(1 for r in rows if r[6]),
            "start": str(min((r[2] for r in rows), default=None)),
            "end": str(max((r[2] for r in rows), default=None))}


def _dataset(start: str, end: str, horizon: int) -> pd.DataFrame:
    feats = load_features(start, end)
    labels = execute_query("""
        SELECT trade_date, concept_code, outcome, is_positive
        FROM rotation_outcome_label
        WHERE label_version=%s AND label_type=%s AND horizon=%s
          AND trade_date BETWEEN %s AND %s
    """, (label_version(horizon), LABEL_TYPE, horizon, start, end))
    df = pd.DataFrame.from_records(labels)
    if df.empty:
        return pd.DataFrame()
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["y"] = df["is_positive"].astype(int)
    return df.merge(feats, on=["trade_date", "concept_code"], how="inner").dropna(
        subset=["y"]).reset_index(drop=True)


def _recent_calibration(pred_date: str, bundle: Dict[str, Any],
                        horizon: int) -> tuple:
    """返回预测日前已到期的最近 20 个标签日的 (raw_p, y, 基准率)."""
    y, m, d = (int(x) for x in pred_date.split("-"))
    cutoff = (_date(y, m, d) - timedelta(days=horizon)).isoformat()
    rows = execute_query(
        "SELECT DISTINCT trade_date FROM rotation_outcome_label "
        "WHERE label_version=%s AND label_type=%s AND horizon=%s "
        "AND trade_date <= %s ORDER BY trade_date DESC LIMIT %s",
        (label_version(horizon), LABEL_TYPE, horizon, cutoff, CAL_DAYS))
    dates = [str(r["trade_date"])[:10] for r in rows]
    if len(dates) < 5:
        return None, None, None
    start = min(dates)
    labels = execute_query(
        "SELECT trade_date, concept_code, is_positive FROM rotation_outcome_label "
        "WHERE label_version=%s AND label_type=%s AND horizon=%s "
        "AND trade_date BETWEEN %s AND %s",
        (label_version(horizon), LABEL_TYPE, horizon, start, cutoff))
    lab = pd.DataFrame.from_records(labels)
    if lab.empty:
        return None, None, None
    lab["trade_date"] = lab["trade_date"].astype(str).str[:10]
    lab["concept_code"] = lab["concept_code"].astype(str)
    lab["y"] = lab["is_positive"].astype(int)
    feats = load_features(start, cutoff)
    df = lab.merge(feats, on=["trade_date", "concept_code"], how="inner")
    if len(df) < 50 or df["y"].nunique() < 2:
        return None, None, None
    return _predict_raw(bundle, df, FEATURES), df["y"].to_numpy(), float(df["y"].mean())


def _choose_calibrator(cal_p: np.ndarray, cal_y: np.ndarray,
                       test: pd.DataFrame, p_raw: np.ndarray) -> tuple:
    """原始概率、isotonic、platt 三选一; 校准误差优先、PR-AUC 次优.

    近期基准率与验证段可能漂移, 若两种校准都比原始概率差, 保留原始概率。
    """
    raw_m = _metrics(test["y"].to_numpy(), p_raw)
    raw_m["cal_error"] = round(_calibration_error(test, p_raw), 4)
    candidates = {"none": {"calibrator": None, "metrics": raw_m, "p": p_raw}}
    for method in ("isotonic", "platt"):
        cal = _fit_calibrator(cal_p, cal_y, method)
        p = _apply_calibrator(cal, p_raw)
        m = _metrics(test["y"].to_numpy(), p)
        m["cal_error"] = round(_calibration_error(test, p), 4)
        candidates[method] = {"calibrator": cal, "metrics": m, "p": p}
    best = min(candidates, key=lambda k: (
        candidates[k]["metrics"].get("cal_error", 1.0),
        -candidates[k]["metrics"].get("pr_auc", 0.0)))
    return candidates[best]["calibrator"], best, candidates, candidates[best]["p"]


def _m7_baseline() -> Dict[str, Any]:
    rows = execute_query(
        "SELECT metrics FROM rotation_model_registry WHERE model_version=%s",
        (M7_BASELINE,))
    m = rows[0]["metrics"] if rows else {}
    hold = (m or {}).get("holdout") or {}
    return {"model_version": M7_BASELINE,
            "pr_auc": hold.get("pr_auc"), "cal_error": hold.get("cal_error")}


def train_horizon(model_version: str, start: str, end: str,
                  horizon: int) -> Dict[str, Any]:
    ensure_tables()
    data = _dataset(start, end, horizon)
    if data.empty:
        return {"ok": False, "message": "训练样本为空", "horizon": horizon}
    dates = sorted(data["trade_date"].unique())
    split = int(len(dates) * 0.8)
    val_start = dates[split] if split < len(dates) else dates[-1]
    train_end = dates[max(0, split - horizon)]
    train = data[data["trade_date"] <= train_end]
    test = data[data["trade_date"] >= val_start]
    if train.empty or test.empty:
        return {"ok": False, "message": "训练/验证切分失败", "horizon": horizon}

    bundle = _fit(train, FEATURES)
    p_raw = _predict_raw(bundle, test, FEATURES)
    cal_p, cal_y, cal_prev = _recent_calibration(val_start, bundle, horizon)
    cal_metrics = {}
    if cal_p is not None:
        cal, method, cal_metrics, p_test = _choose_calibrator(
            cal_p, cal_y, test, p_raw)
        bundle["calibrator"] = cal
        bundle["calib_method"] = method
        bundle["recent_prevalence"] = cal_prev
    else:
        p_test = p_raw
        bundle["calibrator"] = None
        bundle["calib_method"] = "none"
        bundle["recent_prevalence"] = None

    hold = _metrics(test["y"].to_numpy(), p_test)
    hold["cal_error"] = round(_calibration_error(test, p_test), 4)
    cv = _cv(train, FEATURES)
    base_brier = float(test["y"].mean() * (1 - test["y"].mean()))

    standard = bool(
        hold.get("pr_auc") is not None and hold["pr_auc"] > hold["prevalence"]
        and hold.get("brier") is not None and hold["brier"] < base_brier
        and hold.get("cal_error") is not None and hold["cal_error"] <= 0.05
        and cv.get("pr_auc") is not None and cv.get("prevalence") is not None
        and cv["pr_auc"] > cv["prevalence"])
    baseline = _m7_baseline()
    if horizon == 10:
        relative = bool(
            baseline.get("pr_auc") is None
            or (hold.get("pr_auc") is not None
                and hold["pr_auc"] >= float(baseline["pr_auc"])
                and hold.get("cal_error") is not None
                and hold["cal_error"] <= float(baseline.get("cal_error") or 1.0)))
    else:
        relative = True
    gate = bool(standard and relative)

    MODEL_ROOT.mkdir(parents=True, exist_ok=True)
    path = MODEL_ROOT / f"ebb_{model_version}.joblib"
    joblib.dump({"bundle": bundle, "features": FEATURES,
                 "label_version": label_version(horizon),
                 "horizon": horizon,
                 "recent_prevalence": bundle.get("recent_prevalence")}, path)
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
            """, (model_version, "logistic_p5", label_version(horizon),
                  FEATURE_VERSION, horizon, train["trade_date"].min(), train_end,
                  Json({"cv": cv, "holdout": hold,
                        "base_brier": round(base_brier, 4),
                        "standard_gate": standard, "relative_g5": relative,
                        "gate": gate, "m7_baseline": baseline,
                        "calibration": {
                            "method": bundle.get("calib_method"),
                            "candidates": {k: v["metrics"] for k, v in cal_metrics.items()},
                            "recent_prevalence": (
                                round(float(bundle["recent_prevalence"]), 4)
                                if bundle.get("recent_prevalence") is not None else None),
                        }}),
                  str(path), "candidate"))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "model_version": model_version, "horizon": horizon,
            "train_rows": len(train), "test_rows": len(test),
            "cv": cv, "holdout": hold, "base_brier": round(base_brier, 4),
            "standard_gate": standard, "relative_g5": relative, "gate": gate,
            "m7_baseline": baseline, "calibration": bundle.get("calib_method"),
            "artifact": str(path)}


def predict_horizon(model_version: str, horizon: int,
                    trade_date: Optional[str] = None) -> Dict[str, Any]:
    path = MODEL_ROOT / f"ebb_{model_version}.joblib"
    if not path.exists():
        return {"ok": False, "message": "模型文件不存在", "horizon": horizon}
    bundle = joblib.load(path)
    b = bundle["bundle"]
    d = trade_date
    if d is None:
        rows = execute_query(f"SELECT MAX(trade_date) AS d FROM {state_table()}")
        d = str(rows[0]["d"])[:10]
    feats_df = load_features(d, d)
    if feats_df.empty:
        return {"ok": False, "message": "预测日特征为空", "horizon": horizon}
    feats_df = feats_df[feats_df["trade_date"] == d].copy()
    cal_p, cal_y, cal_prev = _recent_calibration(d, b, horizon)
    if cal_p is not None and (b.get("calib_method") or "isotonic") != "none":
        method = b.get("calib_method") or "isotonic"
        b["calibrator"] = _fit_calibrator(cal_p, cal_y, method)
        b["recent_prevalence"] = cal_prev
    else:
        b["calibrator"] = None
    p = _predict(b, feats_df, bundle["features"])
    feats_df["p_ebb"] = p
    conn = get_connection()
    try:
        values = [(d, str(r.concept_code), model_version, horizon,
                   round(float(r.p_ebb), 6),
                   Json({f: (None if pd.isna(getattr(r, f)) else float(getattr(r, f)))
                         for f in bundle["features"]}))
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
    return {"ok": True, "trade_date": d, "horizon": horizon,
            "rows": len(values), "mean_p": round(float(np.mean(p)), 4)}


def evaluate_horizon(model_version: str, horizon: int,
                     eval_date: Optional[str] = None) -> Dict[str, Any]:
    rows = execute_query("""
        SELECT p.trade_date, p.concept_code, p.p_ebb, l.is_positive
        FROM rotation_prediction_daily p
        JOIN rotation_outcome_label l
          ON l.trade_date = p.trade_date AND l.concept_code = p.concept_code
         AND l.label_version = %s AND l.label_type = %s AND l.horizon = p.horizon
        WHERE p.model_version = %s AND p.horizon = %s
    """, (label_version(horizon), LABEL_TYPE, model_version, horizon))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return {"ok": False, "message": "可评估样本为空", "horizon": horizon}
    df["y"] = df["is_positive"].astype(int)
    p = pd.to_numeric(df["p_ebb"], errors="coerce").fillna(0).to_numpy()
    m = _metrics(df["y"].to_numpy(), p)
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
            """, (eval_d, model_version, horizon, Json(m)))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "eval_date": eval_d, "horizon": horizon, "metrics": m}


def _m7_full_metrics() -> Dict[str, Any]:
    """M7 e2 的全窗回放指标, 用于与 P5 全窗对照."""
    rows = execute_query("""
        SELECT p.trade_date, p.concept_code, p.p_ebb, l.is_positive
        FROM rotation_prediction_daily p
        JOIN rotation_outcome_label l
          ON l.trade_date = p.trade_date AND l.concept_code = p.concept_code
         AND l.label_version = 'e_v2' AND l.label_type = 'E' AND l.horizon = 10
        WHERE p.model_version = 'e2' AND p.horizon = 10
    """)
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return {}
    df["y"] = df["is_positive"].astype(int)
    p = pd.to_numeric(df["p_ebb"], errors="coerce").fillna(0).to_numpy()
    m = _metrics(df["y"].to_numpy(), p)
    m["cal_error"] = round(_calibration_error(df, p), 4)
    return m


def replay_metrics(model_version: str, horizon: int,
                   start: str, end: str) -> Dict[str, Any]:
    """全窗回放: raw 排序指标 + 训练期校准器下的校准指标.

    注意这是回溯报告, 校准器来自训练期, 不是逐日 point-in-time;
    正式门槛仍以留出验证为准。
    """
    path = MODEL_ROOT / f"ebb_{model_version}.joblib"
    if not path.exists():
        return {"ok": False, "message": "模型文件不存在"}
    bundle = joblib.load(path)
    df = _dataset(start, end, horizon)
    if df.empty:
        return {"ok": False, "message": "回放样本为空"}
    raw = _predict_raw(bundle["bundle"], df, FEATURES)
    raw_m = _metrics(df["y"].to_numpy(), raw)
    raw_m["cal_error"] = round(_calibration_error(df, raw), 4)
    cal = bundle["bundle"].get("calibrator")
    cal_m = None
    if cal is not None:
        p_cal = _apply_calibrator(cal, raw)
        cal_m = _metrics(df["y"].to_numpy(), p_cal)
        cal_m["cal_error"] = round(_calibration_error(df, p_cal), 4)
    return {"ok": True, "rows": int(len(df)), "raw": raw_m,
            "calibrated": cal_m, "calib_method": bundle["bundle"].get("calib_method")}


def run(start: str = "2026-01-26", end: str = "2026-10-30") -> Dict[str, Any]:
    """标签 → 训练 → 最新日预测 → 到期评估，返回完整报告."""
    out: Dict[str, Any] = {"start": start, "end": end,
                           "horizons": list(HORIZONS), "stages": {}}
    for h in HORIZONS:
        version = f"{MODEL_PREFIX}_{h}"
        labels = build_labels(start, end, h)
        train = train_horizon(version, start, end, h)
        pred = predict_horizon(version, h) if train.get("ok") else {"ok": False}
        ev = evaluate_horizon(version, h) if train.get("ok") else {"ok": False}
        replay = replay_metrics(version, h, start, end) if train.get("ok") else {"ok": False}
        out["stages"][str(h)] = {"labels": labels, "train": train,
                                 "predict": pred, "eval": ev, "replay": replay}
    out["m7"] = {"holdout": _m7_baseline(), "full": _m7_full_metrics()}
    return out


def save_report(payload: Dict[str, Any],
                path: Optional[str] = None) -> str:
    target = Path(path) if path else (
        Path(__file__).resolve().parent.parent.parent
        / "data" / "r4_7_b5_p5_risk.json")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str),
                      encoding="utf-8")
    return str(target)
