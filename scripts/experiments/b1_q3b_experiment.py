# -*- coding: utf-8 -*-
"""B1 趋势语义对 Q3b 启动排序的增量实验.

只读, 不写模型注册表. 目标仍是现有的 Q3b:
从非启动结构进入 发酵/主升 的 3 日转移概率。
对比:
- 现有特征
- 现有特征 + B1-hard 标签 one-hot
- 现有特征 + B1-soft 趋势匹配标记
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.metrics import brier_score_loss, roc_auc_score

from dual_state_experiment import build_labels, load_panel
from services.rotation_ml import state_model as sm

OUT = Path("data/experiments/dual_state")
TRAIN_END = "2026-09-01"
OOS_START = "2026-09-07"


def _metrics(y: np.ndarray, p: np.ndarray) -> dict:
    base = float(y.mean()) if len(y) else None
    auc = float(roc_auc_score(y, p)) if len(y) and len(np.unique(y)) > 1 else None
    thr = float(np.quantile(p, 0.9)) if len(p) else 0.0
    top = p >= thr
    prec = float(y[top].mean()) if top.any() else None
    return {
        "n": int(len(y)),
        "base": base,
        "auc": auc,
        "top10": prec,
        "lift": float(prec / base) if base and prec is not None else None,
        "brier": float(brier_score_loss(y, p)) if len(y) else None,
    }


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    print("loading panel...", flush=True)
    panel = build_labels(load_panel())
    b1 = panel[["trade_date", "concept_code", "b1_hard", "b1_match"]].copy()

    print("building state features...", flush=True)
    data = sm.build_dataset("2026-01-26", "2026-11-16")
    data = data.merge(b1, on=["trade_date", "concept_code"], how="left")
    data = data.dropna(subset=["next3"]).reset_index(drop=True)
    data = data[data["next3"].isin(sm.STAGES)].reset_index(drop=True)
    # Q3b 只对尚未处于启动/主升/高潮的概念有意义
    data = data[~data["stage"].isin(["ferment", "advance", "climax"])].copy()
    data["y"] = data["next3"].isin(["ferment", "advance"]).astype(int)

    # B1-hard one-hot
    dummies = pd.get_dummies(data["b1_hard"].fillna("unknown"),
                             prefix="b1", dtype=float)
    data = pd.concat([data, dummies], axis=1)
    b1_feats = list(dummies.columns)
    # B1-soft: 只加一个趋势匹配标记
    data["b1_match_flag"] = data["b1_match"].map(
        {True: 1.0, False: 0.0}).fillna(-1.0)
    soft_feats = ["b1_match_flag"]

    train = data[data["trade_date"] <= TRAIN_END].copy()
    test = data[data["trade_date"] >= OOS_START].copy()
    print("train", len(train), "test", len(test), flush=True)

    base_feats = [f for f in sm._feature_cols(True) if f in data.columns]
    base_feats = [f for f in base_feats
                  if train[f].notna().sum() >= max(20, int(len(train) * 0.5))
                  and train[f].nunique(dropna=True) > 1]

    results = {}
    for name, feats in (
        ("baseline", base_feats),
        ("b1_hard", base_feats + b1_feats),
        ("b1_soft", base_feats + soft_feats),
    ):
        tr = train.dropna(subset=["y"])
        te = test.dropna(subset=["y"])
        model = HistGradientBoostingClassifier(
            max_iter=220, learning_rate=0.06, max_leaf_nodes=31,
            l2_regularization=1.0, random_state=42)
        model.fit(tr[feats], tr["y"])
        p = model.predict_proba(te[feats])[:, 1]
        results[name] = _metrics(te["y"].to_numpy(), p)
        results[name]["features"] = len(feats)
        print(name, results[name], flush=True)

    with open(OUT / "b1_q3b_experiment.json", "w", encoding="utf-8") as f:
        json.dump(results, f, ensure_ascii=False, indent=1)


if __name__ == "__main__":
    main()
