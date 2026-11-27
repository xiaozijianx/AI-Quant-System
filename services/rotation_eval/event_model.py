# -*- coding: utf-8 -*-
"""M5 P4: E1 涨停加速的受约束基线模型.

约束:
- 只用权重无关特征 (拥挤/换手/广度变化/强度/趋势), 不用涨停族及其派生 (同源);
- L2 逻辑回归, 特征 <=5, 训练集内中位数填补 + 标准化;
- 时间块交叉验证 + 留出验证窗, 训练/验证之间按 horizon 留空;
- 必须同时跑赢常数基准与单特征基准才可标记通过。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import average_precision_score, brier_score_loss, log_loss, roc_auc_score
from sklearn.preprocessing import StandardScaler

from services.rotation.rotation_core import execute_query
from services.rotation.table_router import state_table
from .events import PARAM_SET, PRODUCTION_EVENT_VERSION, load_events
from .event_eval import SIGNAL_START, _load_close, _load_signal_panel, _event_window

EVENT_TYPE = "E1"
FEATURES = ["crowding_pct", "turnover_pct", "breadth_up_chg",
            "strength_pct", "trend_score"]
BASE_SINGLE = ["crowding_pct"]
HORIZONS = (5, 10, 20)


def _build_dataset(horizon: int, start: str = "2026-07-03",
                   end: Optional[str] = None) -> pd.DataFrame:
    end = end or _latest_date()
    df = _load_signal_panel(start, end)
    if df.empty:
        return pd.DataFrame()
    y, m, d = (int(x) for x in start.split("-"))
    from datetime import date as _d
    from datetime import timedelta
    close_start = (_d(y, m, d) - timedelta(days=45)).isoformat()
    close = _load_close(close_start, end)
    dates = [str(x) for x in close.index if start <= str(x) <= end]
    concepts = [str(c) for c in close.columns]
    events = load_events(PRODUCTION_EVENT_VERSION, PARAM_SET, start, end)
    events = events[events["event_type"] == EVENT_TYPE]
    win = _event_window(events, EVENT_TYPE, dates, concepts, horizon)
    # 末尾 horizon 日标签不完整, 剔除
    usable = dates[:-horizon] if horizon < len(dates) else []
    mats = {}
    for f in FEATURES:
        mats[f] = df.pivot(index="trade_date", columns="concept_code", values=f) \
                    .reindex(index=usable, columns=concepts).stack()
    out = pd.DataFrame(mats)
    out["y"] = win.reindex(index=usable, columns=concepts).stack()
    out["trade_date"] = [idx[0] for idx in out.index]
    out["concept_code"] = [idx[1] for idx in out.index]
    out = out.reset_index(drop=True)
    out = out.dropna(subset=FEATURES, how="all")
    out["y"] = out["y"].astype(int)
    return out


def _prep(train: pd.DataFrame, test: pd.DataFrame, feats: List[str]):
    med = train[feats].median()
    xtr = train[feats].fillna(med)
    xte = test[feats].fillna(med)
    sc = StandardScaler()
    xtr = sc.fit_transform(xtr)
    xte = sc.transform(xte)
    return xtr, xte


def _fit_predict(train: pd.DataFrame, test: pd.DataFrame,
                 feats: List[str]) -> np.ndarray:
    xtr, xte = _prep(train, test, feats)
    model = LogisticRegression(C=1.0, max_iter=2000, solver="lbfgs", l1_ratio=0)
    model.fit(xtr, train["y"].to_numpy())
    return model.predict_proba(xte)[:, 1]


def _metrics(test: pd.DataFrame, prob: np.ndarray) -> Dict[str, Any]:
    y = test["y"].to_numpy()
    out: Dict[str, Any] = {
        "rows": int(len(test)), "days": int(test["trade_date"].nunique()),
        "positives": int(y.sum()), "prevalence": round(float(y.mean()), 4),
    }
    if y.sum() == 0 or y.sum() == len(y):
        return out
    out["pr_auc"] = round(float(average_precision_score(y, prob)), 4)
    out["roc_auc"] = round(float(roc_auc_score(y, prob)), 4)
    out["brier"] = round(float(brier_score_loss(y, prob)), 4)
    out["log_loss"] = round(float(log_loss(y, prob, labels=[0, 1])), 4)
    tmp = test.copy()
    tmp["prob"] = prob
    hits = selected = 0
    for _, g in tmp.groupby("trade_date"):
        if len(g) < 20:
            continue
        top = g.nlargest(20, "prob")
        hits += int(top["y"].sum())
        selected += len(top)
    out["precision20"] = round(hits / selected, 4) if selected else None
    out["lift20"] = round((hits / selected) / y.mean(), 2) if selected and y.mean() > 0 else None
    return out


def _cv(train: pd.DataFrame, feats: List[str], folds: int = 3) -> Dict[str, Any]:
    dates = sorted(train["trade_date"].unique())
    if len(dates) < folds + 1:
        return {"folds": 0}
    chunks = np.array_split(np.array(dates), folds + 1)
    rows: List[Dict[str, Any]] = []
    for k in range(1, folds + 1):
        tr_dates = set(np.concatenate(chunks[:k]).tolist())
        va_dates = set(chunks[k].tolist())
        tr = train[train["trade_date"].isin(tr_dates)]
        va = train[train["trade_date"].isin(va_dates)]
        if tr["y"].sum() == 0 or va["y"].sum() == 0:
            continue
        prob = _fit_predict(tr, va, feats)
        rows.append(_metrics(va, prob))
    if not rows:
        return {"folds": 0}
    return {
        "folds": len(rows),
        "pr_auc": round(float(np.mean([r.get("pr_auc", np.nan) for r in rows])), 4),
        "roc_auc": round(float(np.mean([r.get("roc_auc", np.nan) for r in rows])), 4),
        "brier": round(float(np.mean([r.get("brier", np.nan) for r in rows])), 4),
        "log_loss": round(float(np.mean([r.get("log_loss", np.nan) for r in rows])), 4),
    }


def evaluate_model(horizon: int = 10, split_end: str = "2026-09-15",
                   validation_start: str = "2026-09-16",
                   end: Optional[str] = None) -> Dict[str, Any]:
    end = end or _latest_date()
    data = _build_dataset(horizon, end=end)
    if data.empty:
        return {"ok": False, "message": "样本为空"}
    dates = sorted(data["trade_date"].unique())
    split_idx = next((i for i, d in enumerate(dates) if d >= validation_start), None)
    if split_idx is None:
        return {"ok": False, "message": "验证窗为空"}
    train_end = dates[max(0, split_idx - horizon)]
    train = data[data["trade_date"] <= train_end]
    test = data[data["trade_date"] >= validation_start]
    if train.empty or test.empty:
        return {"ok": False, "message": "训练或验证样本为空"}

    prevalence = float(train["y"].mean())
    models = {
        "const": np.full(len(test), prevalence),
        "crowding": _fit_predict(train, test, BASE_SINGLE),
        "full": _fit_predict(train, test, FEATURES),
    }
    results = {name: _metrics(test, prob) for name, prob in models.items()}
    cv = {name: _cv(train, BASE_SINGLE if name == "crowding" else
                    ([] if name == "const" else FEATURES))
          for name in ("crowding", "full")}
    best_base_pr = max(results["const"].get("pr_auc") or 0,
                       results["crowding"].get("pr_auc") or 0)
    best_base_brier = min(results["const"].get("brier") or 1,
                          results["crowding"].get("brier") or 1)
    gate = bool(
        results["full"].get("pr_auc") is not None
        and results["full"]["pr_auc"] > best_base_pr
        and results["full"].get("brier") is not None
        and results["full"]["brier"] < best_base_brier
        and cv.get("full", {}).get("pr_auc") is not None
        and cv["full"]["pr_auc"] > max(cv.get("crowding", {}).get("pr_auc") or 0,
                                       prevalence)
    )
    return {
        "ok": True, "event_type": EVENT_TYPE, "horizon": horizon,
        "features": FEATURES, "train_end": train_end, "validation_start": validation_start,
        "train_rows": int(len(train)), "test_rows": int(len(test)),
        "train_days": int(train["trade_date"].nunique()),
        "test_days": int(test["trade_date"].nunique()),
        "prevalence_train": round(prevalence, 4),
        "models": results, "cv": cv,
        "gate_pass": gate,
    }


def _latest_date() -> str:
    rows = execute_query(f"SELECT MAX(trade_date) AS d FROM {state_table()}")
    return str(rows[0]["d"])[:10] if rows and rows[0]["d"] else SIGNAL_START
