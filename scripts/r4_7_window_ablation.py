# -*- coding: utf-8 -*-
"""R4.7 C4 复核: 训练窗口 × 模型 × 时间衰减权重 的受控对照.

C4 首轮的问题: 长/短窗口模型各自用不同验证区间, 且模型类型由窗口内自动选择,
三个变量混在一起, 无法判断"窗口长好还是短好"、"数据多了该不该换模型"。

本脚本固定同一验证集 (最后 20 个已成熟标签交易日), 训练截止日统一留出
HORIZON 日标签隔离带, 只改变以下三个维度:
- 训练窗口: 59 / 183 / 204 个标签交易日 (不足时取全部可用)
- 模型类型: logit / hgb
- 时间衰减半衰期: None / 40 / 60 / 90 天

指标口径 (关键):
- 排序指标 (PR-AUC / ROC-AUC / 每日 Top20 命中) 一律用未校准的原始概率;
- 校准指标 (Brier / 校准误差 / 预测均值 vs 基准率) 用 isotonic 校准后的概率;
- 原因: isotonic 是分段常数映射, 会把大量原始概率压成并列值, 若用校准后概率
  计算排序指标, 名次会被并列关系抹平 (ROC 会退化到 0.5), 无法反映真实排序能力。
- CV 指标按折计算后取均值, 不跨折汇总 (各折基准率不同, 汇合会产生辛普森式失真)。
"""
from __future__ import annotations

import json
import os
import sys
from datetime import date as _date
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 必须在导入服务层之前设定 v3 口径
os.environ.setdefault("CONCEPT_INDEX_MODE", "corrected_v3")
os.environ.setdefault("ROTATION_TABLE_MODE", "v3")

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.isotonic import IsotonicRegression
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler

from services.rotation_eval.ebb_pipeline import _calibration_error, _metrics
from services.rotation_ml.calibration import (anchor_probabilities,
                                              base_rate_from_frame)
from services.rotation_ml.features import FEATURES, FEATURE_VERSION, load_features
from services.rotation_ml.labeling import HORIZON, load_label_dataset
from services.rotation_ml.train import GATE_AUC, GATE_CAL_ERR, GATE_PR_MULT

OUT_PATH = ROOT / "data" / "r4_7_c4_window_ablation.json"
DATA_START = "2026-01-26"
DATA_END = "2026-10-30"
LABEL_VERSION = "s_v2"
VAL_DAYS = 20          # 固定验证集: 最后 20 个标签交易日
RECENT_DAYS = 10       # 次级观察切片: 最后 10 个标签交易日
WINDOWS = (59, 183, 204)
HALFLIVES = (None, 40, 60, 90)
TOP_N = 20


def _weights(train: pd.DataFrame, halflife: Optional[int],
             ref: str) -> Optional[np.ndarray]:
    """按交易日距参考日的时间衰减; halflife 为 None 时等权."""
    if halflife is None:
        return None
    ref_d = _date.fromisoformat(ref)
    age = np.array([(ref_d - _date.fromisoformat(str(d))).days
                    for d in train["trade_date"]], dtype=float)
    age = np.clip(age, 0.0, None)
    w = 0.5 ** (age / float(halflife))
    return w / w.mean()


def _fit(kind: str, train: pd.DataFrame, feats: List[str],
         w: Optional[np.ndarray]) -> Dict[str, Any]:
    med = train[feats].median()
    x = train[feats].fillna(med)
    y = train["y"].to_numpy()
    if kind == "logit":
        sc = StandardScaler()
        model = LogisticRegression(C=0.5, max_iter=3000, solver="lbfgs")
        model.fit(sc.fit_transform(x), y, sample_weight=w)
        return {"kind": "logit", "model": model, "median": med, "scaler": sc}
    model = HistGradientBoostingClassifier(
        max_iter=200, learning_rate=0.05, max_leaf_nodes=15,
        min_samples_leaf=20, l2_regularization=1.0, random_state=42)
    model.fit(x, y, sample_weight=w)
    return {"kind": "hgb", "model": model, "median": med}


def _predict(b: Dict[str, Any], df: pd.DataFrame) -> np.ndarray:
    x = df[FEATURES].fillna(b["median"])
    if b["kind"] == "logit":
        x = b["scaler"].transform(x)
    return b["model"].predict_proba(x)[:, 1]


def _time_cv(train: pd.DataFrame, kind: str, halflife: Optional[int],
             folds: int = 3) -> Tuple[Dict[str, Any], Optional[pd.DataFrame]]:
    """训练窗内时间块 CV: 训练块在前, 验证块在后, 中间留 HORIZON 日隔离带.

    CV 指标按折计算后取均值; 同时返回 OOF 预测供 isotonic 拟合。
    """
    dates = sorted(train["trade_date"].unique())
    if len(dates) < folds + 3:
        return {"folds": 0}, None
    chunk = max(1, len(dates) // (folds + 1))
    rows: List[Dict[str, Any]] = []
    outs: List[pd.DataFrame] = []
    for k in range(1, folds + 1):
        tr_dates = dates[:max(1, k * chunk - HORIZON)]
        va_dates = dates[k * chunk:(k + 1) * chunk]
        tr = train[train["trade_date"].isin(tr_dates)]
        va = train[train["trade_date"].isin(va_dates)]
        if tr.empty or va.empty or tr["y"].sum() == 0 or va["y"].sum() == 0:
            continue
        w = _weights(tr, halflife, va_dates[0])
        b = _fit(kind, tr, FEATURES, w)
        p = _predict(b, va)
        rows.append(_metrics(va["y"].to_numpy(), p))
        outs.append(pd.DataFrame({
            "p": p, "y": va["y"].to_numpy(),
            "w": _weights(va, halflife, va_dates[0]) if halflife else np.nan,
        }))
    if not rows:
        return {"folds": 0}, None
    cv = {
        "folds": len(rows),
        "pr_auc": round(float(np.mean([x["pr_auc"] for x in rows]), ), 4),
        "roc_auc": round(float(np.mean([x["roc_auc"] for x in rows]), ), 4),
        "brier": round(float(np.mean([x["brier"] for x in rows]), ), 4),
        "prevalence": round(float(np.mean([x["prevalence"] for x in rows]), ), 4),
    }
    return cv, pd.concat(outs, ignore_index=True)


def _fit_cal(oof: Optional[pd.DataFrame]) -> Optional[Dict[str, Any]]:
    if oof is None or len(oof) < 50 or oof["y"].nunique() < 2:
        return None
    model = IsotonicRegression(out_of_bounds="clip", y_min=0.0, y_max=1.0)
    w = oof["w"].to_numpy() if oof["w"].notna().all() else None
    model.fit(oof["p"].to_numpy(), oof["y"].to_numpy(), sample_weight=w)
    return {"method": "isotonic", "model": model}


def _apply_cal(cal: Optional[Dict[str, Any]], p: np.ndarray) -> np.ndarray:
    if not cal:
        return p
    return cal["model"].predict(p)


def _top_precision(df: pd.DataFrame, p: np.ndarray) -> Dict[str, Any]:
    tmp = df[["trade_date", "y"]].copy()
    tmp["p"] = p
    daily = []
    for _, g in tmp.groupby("trade_date"):
        n = min(TOP_N, len(g))
        daily.append(g.nlargest(n, "p")["y"].mean())
    return {
        "top20_precision": round(float(np.mean(daily)), 4) if daily else None,
        "top20_days": len(daily),
    }


def _slice_metrics(df: pd.DataFrame, p_raw: np.ndarray,
                   p_cal: np.ndarray) -> Dict[str, Any]:
    """排序用原始概率, 校准用校准概率."""
    out: Dict[str, Any] = {}
    rank = _metrics(df["y"].to_numpy(), p_raw)
    out["rows"] = rank["rows"]
    out["positives"] = rank["positives"]
    out["prevalence"] = rank.get("prevalence")
    out["pr_auc"] = rank.get("pr_auc")
    out["roc_auc"] = rank.get("roc_auc")
    out.update(_top_precision(df, p_raw))
    out["brier"] = round(float(np.mean((p_cal - df["y"].to_numpy()) ** 2)), 4)
    out["cal_error"] = round(_calibration_error(df, p_cal), 4)
    out["mean_p"] = round(float(np.mean(p_cal)), 4)
    return out


def _gate(rank: Dict[str, Any], cal: Dict[str, Any],
          cv: Dict[str, Any], base_brier: float) -> Tuple[bool, List[str]]:
    checks = {
        "roc_auc": bool(rank.get("roc_auc") and rank["roc_auc"] >= GATE_AUC),
        "pr_auc": bool(rank.get("pr_auc") and rank.get("prevalence")
                       and rank["pr_auc"] > rank["prevalence"] * GATE_PR_MULT),
        "brier": bool(cal.get("brier") is not None and cal["brier"] < base_brier),
        "cal_error": bool(cal.get("cal_error") is not None
                          and cal["cal_error"] <= GATE_CAL_ERR),
        "cv_same_direction": bool(cv.get("pr_auc") and cv.get("prevalence")
                                  and cv["pr_auc"] > cv["prevalence"]),
    }
    return all(checks.values()), [k for k, v in checks.items() if not v]


def _run_combo(data: pd.DataFrame, val: pd.DataFrame, val_dates: List[str],
               recent_dates: List[str], window: int, kind: str,
               halflife: Optional[int], val_start: str,
               embargo_dates: List[str]) -> Dict[str, Any]:
    train_pool = data[~data["trade_date"].isin(set(val_dates + embargo_dates))]
    all_dates = sorted(train_pool["trade_date"].unique())
    used = all_dates[-window:]
    train = train_pool[train_pool["trade_date"].isin(set(used))]
    if train.empty or train["y"].sum() < 10 or train["y"].nunique() < 2:
        return {"window": window, "kind": kind, "halflife": halflife,
                "ok": False, "message": "训练样本不足"}

    w = _weights(train, halflife, val_start)
    cv, oof = _time_cv(train, kind, halflife)
    cal = _fit_cal(oof)
    bundle = _fit(kind, train, FEATURES, w)

    p_raw = _predict(bundle, val)
    anchor_base = base_rate_from_frame(train, str(used[-1]))
    p_prob = anchor_probabilities(val, p_raw, anchor_base)
    p_iso = _apply_cal(cal, p_raw)
    hold = _slice_metrics(val, p_raw, p_prob)
    hold["brier_isotonic"] = round(float(np.mean((p_iso - val["y"].to_numpy()) ** 2)), 4)
    hold["anchor_base_rate"] = None if anchor_base is None else round(anchor_base, 4)
    base_brier = round(float(val["y"].mean() * (1 - val["y"].mean())), 4)
    gate, failed = _gate(hold, hold, cv, base_brier)

    recent_mask = val["trade_date"].isin(set(recent_dates)).to_numpy()
    recent = _slice_metrics(val[recent_mask], p_raw[recent_mask],
                            p_prob[recent_mask])

    return {
        "window": window, "window_actual": len(used),
        "kind": kind, "halflife": halflife, "ok": True,
        "train_start": str(used[0]), "train_end": str(used[-1]),
        "train_dates": len(used), "train_rows": int(len(train)),
        "train_prevalence": round(float(train["y"].mean()), 4),
        "cv": cv, "calibration": (cal or {}).get("method"),
        "ranking": {"pr_auc": hold.get("pr_auc"), "roc_auc": hold.get("roc_auc"),
                    "top20_precision": hold.get("top20_precision")},
        "probability": {"brier": hold.get("brier"),
                        "brier_isotonic": hold.get("brier_isotonic"),
                        "cal_error": hold.get("cal_error"),
                        "mean_p": hold.get("mean_p"),
                        "anchor_base_rate": hold.get("anchor_base_rate"),
                        "prevalence": hold.get("prevalence")},
        "base_brier": base_brier, "gate": gate, "failed_checks": failed,
        "recent": recent,
    }


def main() -> None:
    labels = load_label_dataset(DATA_START, DATA_END, LABEL_VERSION)
    if labels.empty:
        print(json.dumps({"ok": False, "message": "s_v2 标签为空"}, ensure_ascii=False))
        return
    feats = load_features(DATA_START, DATA_END)
    if feats.empty:
        print(json.dumps({"ok": False, "message": "f4 特征为空"}, ensure_ascii=False))
        return
    data = labels.merge(feats, on=["trade_date", "concept_code"], how="inner")
    data = data.dropna(subset=["y"]).reset_index(drop=True)

    dates = sorted(data["trade_date"].unique())
    if len(dates) < VAL_DAYS + HORIZON + 40:
        print(json.dumps({"ok": False, "message": "样本日期不足"}, ensure_ascii=False))
        return
    val_dates = dates[-VAL_DAYS:]
    recent_dates = dates[-RECENT_DAYS:]
    val_start = val_dates[0]
    # 训练截止与验证起点之间留 HORIZON 日标签隔离带
    embargo_dates = dates[-(VAL_DAYS + HORIZON):-VAL_DAYS]
    val = data[data["trade_date"].isin(set(val_dates))].reset_index(drop=True)
    base_brier = round(float(val["y"].mean() * (1 - val["y"].mean())), 4)

    results: List[Dict[str, Any]] = []
    for window in WINDOWS:
        for kind in ("logit", "hgb"):
            for hl in HALFLIVES:
                r = _run_combo(data, val, val_dates, recent_dates, window,
                               kind, hl, val_start, embargo_dates)
                results.append(r)
                print(f"[done] window={window} kind={kind} halflife={hl} "
                      f"gate={r.get('gate')} "
                      f"pr={r.get('ranking', {}).get('pr_auc')} "
                      f"roc={r.get('ranking', {}).get('roc_auc')} "
                      f"brier={r.get('probability', {}).get('brier')}", flush=True)

    ok = [r for r in results if r.get("ok")]
    ranked = sorted(ok, key=lambda r: (r["ranking"].get("pr_auc") or 0), reverse=True)
    best_rank = ranked[0] if ranked else None
    cal_sorted = sorted(ok, key=lambda r: (r["probability"].get("cal_error")
                                          if r["probability"].get("cal_error") is not None else 9))
    best_cal = cal_sorted[0] if cal_sorted else None

    summary = {
        "best_ranking": {k: best_rank[k] for k in
                         ("window", "window_actual", "kind", "halflife", "ranking")}
        if best_rank else None,
        "best_calibration": {k: best_cal[k] for k in
                             ("window", "window_actual", "kind", "halflife", "probability")}
        if best_cal else None,
        "gate_pass": [
            {"window": r["window"], "kind": r["kind"], "halflife": r["halflife"]}
            for r in ok if r["gate"]
        ],
    }

    out = {
        "version": "r4_7_c4_window_ablation",
        "date": _date.today().isoformat(),
        "data_mode": "v3",
        "label_version": LABEL_VERSION,
        "feature_version": FEATURE_VERSION,
        "horizon": HORIZON,
        "metric_policy": {
            "ranking": "原始概率 (未校准)",
            "probability": "锚定到近 20 个已成熟标签日的实际基准率",
            "cv": "逐折均值, 不跨折汇总",
        },
        "design": {
            "validation_days": VAL_DAYS, "recent_days": RECENT_DAYS,
            "windows": list(WINDOWS), "halflives": list(HALFLIVES),
            "embargo_days": HORIZON, "top_n": TOP_N,
            "gate": {"auc": GATE_AUC, "pr_mult": GATE_PR_MULT, "cal_err": GATE_CAL_ERR},
        },
        "validation": {
            "start": val_start, "end": val_dates[-1], "dates": len(val_dates),
            "embargo": [embargo_dates[0], embargo_dates[-1]],
            "rows": int(len(val)), "positives": int(val["y"].sum()),
            "prevalence": round(float(val["y"].mean()), 4), "base_brier": base_brier,
        },
        "recent_slice": {"start": recent_dates[0], "end": recent_dates[-1],
                         "dates": len(recent_dates)},
        "results": results,
        "summary": summary,
    }
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"ok": True, "report": str(OUT_PATH), "summary": summary},
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
