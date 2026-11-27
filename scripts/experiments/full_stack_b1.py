# -*- coding: utf-8 -*-
"""B1-hard 全链路替换实验 (第一批).

与上一版代理实验的区别:
- 不是把 B1 标签当额外特征, 而是用 B1 标签替换阶段定义;
- Q2 n3 多分类重新训练;
- Q3b 从新 n3 概率重新导出;
- Q5c 用 B1 阶段特征重新训练;
- 同一训练/留出切分, 同时跑 baseline 和 B1-hard.

只读生产表, 结果写 data/experiments/full_stack, 不写注册表/主口径/页面。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Dict, List, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.metrics import log_loss, roc_auc_score

from dual_state_experiment import build_labels, load_panel
from services.rotation_ml import q5c_model as q5c
from services.rotation_ml import state_model as sm

OUT = Path("data/experiments/full_stack")
TRAIN_END = "2026-09-01"
OOS_START = "2026-09-07"
B1_LABELS = [
    "ice", "ebb", "diverge", "ferment", "advance", "climax",
    "领先未扩散", "结构退潮·趋势未弱", "弱分歧",
    "结构发酵·趋势不跟", "结构强·趋势弱", "结构高潮·趋势背离",
]
BASE_ORDER = list(sm.STAGES)
BASE_IDX = {s: i for i, s in enumerate(BASE_ORDER)}


def _jsonable(v):
    if isinstance(v, dict):
        return {str(k): _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    if isinstance(v, (np.integer,)):
        return int(v)
    if isinstance(v, (np.floating,)):
        return None if not np.isfinite(v) else float(v)
    if isinstance(v, float) and not np.isfinite(v):
        return None
    return v


def base_stage(label: str) -> str:
    if label in ("ice", "ebb", "diverge", "ferment", "advance", "climax"):
        return label
    if label == "领先未扩散":
        return "ice"
    if label == "结构退潮·趋势未弱":
        return "ebb"
    if label == "弱分歧":
        return "diverge"
    if label == "结构发酵·趋势不跟":
        return "ferment"
    if label == "结构强·趋势弱":
        return "advance"
    if label == "结构高潮·趋势背离":
        return "climax"
    return "unknown"


def run_days(df: pd.DataFrame, col: str) -> pd.Series:
    x = df.sort_values(["concept_code", "trade_date"]).copy()
    run = x.groupby("concept_code")[col].transform(
        lambda s: s.ne(s.shift()).cumsum())
    x["_run"] = run
    return x.groupby(["concept_code", "_run"]).cumcount() + 1


def _stage_features(df: pd.DataFrame, col: str, prefix: str,
                    days_col: str) -> Tuple[pd.DataFrame, List[str]]:
    labels = [c for c in sorted(df[col].dropna().unique())
              if c not in ("unknown",)]
    out = df.copy()
    feats = [days_col]
    for lab in labels:
        name = f"{prefix}_{lab}"
        out[name] = (out[col] == lab).astype(float)
        feats.append(name)
    return out, feats


def _ece(y: np.ndarray, p: np.ndarray, bins: int = 10) -> float:
    conf = p.max(axis=1)
    pred = p.argmax(axis=1)
    correct = (pred == y).astype(float)
    edges = np.linspace(0, 1, bins + 1)
    e = 0.0
    for i in range(bins):
        m = (conf >= edges[i]) & (conf < edges[i + 1] if i < bins - 1
                                  else conf <= 1.0)
        if m.sum():
            e += m.mean() * abs(correct[m].mean() - conf[m].mean())
    return float(e)


def _to_base_proba(classes: List[str], p: np.ndarray) -> np.ndarray:
    """把不同粒度的阶段概率加总回 6 个基础阶段, 用于可比评估."""
    out = np.zeros((p.shape[0], len(BASE_ORDER)))
    for i, c in enumerate(classes):
        b = base_stage(c)
        if b in BASE_IDX:
            out[:, BASE_IDX[b]] += p[:, i]
    return out


def q2_experiment(panel: pd.DataFrame) -> Dict:
    data = sm.build_dataset("2026-01-26", "2026-11-16")
    data = data.merge(
        panel[["trade_date", "concept_code", "b1_hard"]],
        on=["trade_date", "concept_code"], how="left")
    data["vstage"] = data["b1_hard"].fillna("unknown")
    data = data.sort_values(["concept_code", "trade_date"]).reset_index(drop=True)
    data["vstage_days"] = run_days(data, "vstage")
    data["vnext3"] = data.groupby("concept_code")["vstage"].shift(-3)
    data["vnext1"] = data.groupby("concept_code")["vstage"].shift(-1)

    # baseline 与 variant 都用同一套基础特征和同一批样本, 只替换阶段 one-hot
    base = [f for f in sm._feature_cols(True)
            if f not in ("stage_days", "stage_ferment")
            and not f.startswith("st_")]
    base = [f for f in base if f in data.columns]
    for col in ("pending_up", "pending_down", "pending_unknown"):
        if col not in data.columns:
            data[col] = 0.0
    # 共同样本: 两套标签的当前/未来阶段都已知, 避免测试集不同导致不可比
    common = data[
        data["stage"].isin(sm.STAGES)
        & data["next3"].isin(sm.STAGES)
        & data["vstage"].isin(B1_LABELS)
        & data["vnext3"].isin(B1_LABELS)
    ].copy()
    common["base_cur"] = common["stage"].map(base_stage)
    common["base_next_b"] = common["vstage"].map(base_stage)

    results = {}
    for name, stage_col, next_col, prefix in (
        ("baseline", "stage", "next3", "st"),
        ("b1_hard", "vstage", "vnext3", "b1"),
    ):
        d = common.copy()
        d["target_base"] = d[next_col].map(base_stage)
        d, stage_feats = _stage_features(d, stage_col, prefix,
                                         "stage_days" if name == "baseline"
                                         else "vstage_days")
        feats = base + stage_feats
        feats = [f for f in feats if f in d.columns
                 and d[f].notna().sum() >= max(20, int(len(d) * 0.5))
                 and d[f].nunique(dropna=True) > 1]
        tr = d[d["trade_date"] <= TRAIN_END]
        te = d[d["trade_date"] >= OOS_START]
        classes = sorted(tr[next_col].unique())
        tr = tr[tr[next_col].isin(classes)]
        te = te[te[next_col].isin(classes)]
        if not len(tr) or not len(te):
            continue
        model = HistGradientBoostingClassifier(
            max_iter=220, learning_rate=0.06, max_leaf_nodes=31,
            l2_regularization=1.0, random_state=42)
        model.fit(tr[feats], tr[next_col])
        p = model.predict_proba(te[feats])
        cls = list(model.classes_)
        y = te[next_col].map({c: i for i, c in enumerate(cls)}).to_numpy()
        raw_logloss = float(log_loss(y, p, labels=list(range(len(cls)))))
        raw_top1 = float((p.argmax(axis=1) == y).mean())
        raw_ece = _ece(y, p)

        # 加总回 6 个基础阶段, 做与 baseline 可比的阶段预测评估
        p_base = _to_base_proba(cls, p)
        y_base = te["target_base"].map(BASE_IDX).to_numpy()
        base_logloss = float(log_loss(y_base, p_base,
                                      labels=list(range(len(BASE_ORDER)))))
        base_top1 = float((p_base.argmax(axis=1) == y_base).mean())
        base_ece = _ece(y_base, p_base)

        # Q3b: 从基础阶段概率导出启动概率, 同一批 OOS 样本
        mask = ~te["base_cur"].isin(
            ["ferment", "advance", "climax"]).to_numpy()
        start_idx = [BASE_IDX["ferment"], BASE_IDX["advance"]]
        p_start = p_base[:, start_idx].sum(axis=1)
        y_start = np.isin(y_base, start_idx)
        if mask.sum() > 0 and len(np.unique(y_start[mask])) > 1:
            auc = float(roc_auc_score(y_start[mask], p_start[mask]))
            base_rate = float(y_start[mask].mean())
            thr = float(np.quantile(p_start[mask], 0.9))
            top = p_start[mask] >= thr
            prec = float(y_start[mask][top].mean())
            lift = float(prec / base_rate) if base_rate else None
        else:
            auc = base_rate = prec = lift = None
        results[name] = {
            "classes": cls, "n_train": len(tr), "n_test": len(te),
            "raw_log_loss": raw_logloss, "raw_top1": raw_top1,
            "raw_ece": raw_ece,
            "base_log_loss": base_logloss, "base_top1": base_top1,
            "base_ece": base_ece,
            "q3b_auc": auc, "q3b_base": base_rate,
            "q3b_top10": prec, "q3b_lift": lift,
            "features": len(feats),
        }
    return results


def q5c_experiment(panel: pd.DataFrame) -> Dict:
    data = q5c.build_dataset(q5c.TRAIN_START, q5c.END)
    data = data.merge(
        panel[["trade_date", "concept_code", "b1_hard"]],
        on=["trade_date", "concept_code"], how="left")
    data["vstage"] = data["b1_hard"].fillna("unknown")
    data = data.sort_values(["concept_code", "trade_date"]).reset_index(drop=True)
    data["vstage_days"] = run_days(data, "vstage")
    data["label"] = pd.to_numeric(data["label"], errors="coerce")
    data = data.dropna(subset=["label"]).copy()

    results = {}
    for name, stage_col, days_col, prefix in (
        ("baseline", "stage", "stage_days", "st"),
        ("b1_hard", "vstage", "vstage_days", "b1"),
    ):
        d, stage_feats = _stage_features(data, stage_col, prefix, days_col)
        tier = pd.get_dummies(d["tier"].fillna("na"), prefix="tier",
                              dtype=float)
        d = pd.concat([d, tier], axis=1)
        feats = list(stage_feats) + list(tier.columns) + list(q5c.MICRO)
        feats = [f for f in feats if f in d.columns]
        tr = d[d["trade_date"] <= "2026-09-04"]
        te = d[d["trade_date"] >= "2026-09-07"]
        if not len(tr) or not len(te):
            continue
        model = HistGradientBoostingClassifier(
            max_iter=220, learning_rate=0.06, max_leaf_nodes=31,
            l2_regularization=1.0, random_state=42)
        model.fit(tr[feats], tr["label"])
        p = model.predict_proba(te[feats])[:, 1]
        y = te["label"].to_numpy()
        auc = float(roc_auc_score(y, p)) if len(np.unique(y)) > 1 else None
        base_rate = float(y.mean())
        thr = float(np.quantile(p, 0.9))
        top = p >= thr
        prec = float(y[top].mean())
        results[name] = {
            "n_train": len(tr), "n_test": len(te),
            "auc": auc, "base": base_rate, "top10": prec,
            "lift": float(prec / base_rate) if base_rate else None,
            "features": len(feats),
        }
    return results


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    print("loading labels...", flush=True)
    panel = build_labels(load_panel())
    print("Q2 experiment...", flush=True)
    q2 = q2_experiment(panel)
    print("Q5c experiment...", flush=True)
    q5 = q5c_experiment(panel)
    out = {"q2": q2, "q5c": q5}
    with open(OUT / "b1_hard_full_stack.json", "w", encoding="utf-8") as f:
        json.dump(_jsonable(out), f, ensure_ascii=False, indent=1)
    print(json.dumps(_jsonable(out), ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
