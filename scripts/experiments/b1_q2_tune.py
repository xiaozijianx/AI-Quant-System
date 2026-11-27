# -*- coding: utf-8 -*-
"""B1 Q2 超参对齐实验.

生产 n3: HGB max_iter=100, lr=0.05, max_leaf_nodes=7, min_samples_leaf=20。
对比当前 shadow 的 200/0.07/31 与几组中间设置, 同一训练/测试切分。
输出 data/experiments/b1_q2_tune/summary.json。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier

from services.rotation_ml.b1_shadow import (
    B1_LABELS, LABEL_STRUCTURE, STAGES, _auc_metrics, _feats_flat,
    _feats_struct, _fit_temperature, _multi_metrics, _proba, _q2_data,
    _temperature,
)
from full_stack_b1 import _jsonable

OUT = Path("data/experiments/b1_q2_tune")
TRAIN_END = "2026-09-01"
OOS_START = "2026-09-07"
END = "2026-11-16"

CONFIGS: Dict[str, Dict] = {
    "current_200_007_31": {"max_iter": 200, "lr": 0.07, "leaf": 31,
                           "min_leaf": 20},
    "prod_100_005_7": {"max_iter": 100, "lr": 0.05, "leaf": 7,
                       "min_leaf": 20},
    "mid_150_006_15": {"max_iter": 150, "lr": 0.06, "leaf": 15,
                       "min_leaf": 20},
    "prod_100_005_15": {"max_iter": 100, "lr": 0.05, "leaf": 15,
                        "min_leaf": 20},
}


def _fit(tr: pd.DataFrame, feats: List[str], target: str, cfg: Dict):
    model = HistGradientBoostingClassifier(
        max_iter=cfg["max_iter"], learning_rate=cfg["lr"],
        max_leaf_nodes=cfg["leaf"], min_samples_leaf=cfg["min_leaf"],
        l2_regularization=1.0, random_state=42)
    model.fit(tr[feats], tr[target])
    return model


def _eval(data: pd.DataFrame, cfg: Dict) -> Dict:
    tr = data[data["trade_date"] <= TRAIN_END].copy()
    te = data[data["trade_date"] >= OOS_START].copy()
    ff = _feats_flat(tr)
    _feats_flat(te)
    fs = _feats_struct(tr)
    _feats_struct(te)
    flat = _fit(tr, ff, "y", cfg)
    struct = _fit(tr, fs, "ys", cfg)

    dates = sorted(tr["trade_date"].unique())
    cal_dates = set(dates[-30:])
    fit = tr[~tr["trade_date"].isin(cal_dates)].copy()
    cal = tr[tr["trade_date"].isin(cal_dates)].copy()
    ff_cal = _feats_flat(fit)
    _feats_flat(cal)
    m_cal = _fit(fit, ff_cal, "y", cfg)
    p_cal = _proba(m_cal, cal, ff_cal, list(B1_LABELS))
    t = _fit_temperature(p_cal, cal["y"].to_numpy())

    p_flat = _temperature(_proba(flat, te, ff, list(B1_LABELS)), t)
    p_struct = _proba(struct, te, fs, list(STAGES))
    p_fold = np.zeros((len(te), len(STAGES)))
    for i, lab in enumerate(B1_LABELS):
        p_fold[:, STAGES.index(LABEL_STRUCTURE[lab])] += p_flat[:, i]
    y = te["y"].to_numpy()
    ys = te["ys"].to_numpy()
    p3 = p_fold[:, [STAGES.index("ferment"),
                    STAGES.index("advance")]].sum(axis=1)
    y3 = te["next_structure"].isin(["ferment", "advance"]).to_numpy()
    m3 = (~te["structure_of"].isin(
        ["ferment", "advance", "climax"])).to_numpy()
    p4 = p_struct[:, STAGES.index("ebb")]
    y4 = (te["next_structure"] == "ebb").to_numpy()
    m4 = (~te["structure_of"].eq("ebb")).to_numpy()
    return {
        "temperature": t,
        "composite": _multi_metrics(y, p_flat),
        "structure_head": _multi_metrics(ys, p_struct),
        "structure_flat": _multi_metrics(ys, p_fold),
        "q3b": _auc_metrics(y3[m3], p3[m3]),
        "q4b": _auc_metrics(y4[m4], p4[m4]),
        "features_flat": len(ff),
        "features_struct": len(fs),
    }


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    print("loading B1 Q2 data...", flush=True)
    data = _q2_data("2026-01-26", END)
    if data.empty:
        print("empty")
        return
    out = {"sample": {"rows": int(len(data))}}
    for name, cfg in CONFIGS.items():
        print(name, flush=True)
        out[name] = _eval(data, cfg)
        print(json.dumps(out[name], ensure_ascii=False, default=str), flush=True)
    with open(OUT / "summary.json", "w", encoding="utf-8") as f:
        json.dump(_jsonable(out), f, ensure_ascii=False, indent=1)
    print(json.dumps(_jsonable(out), ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
