# -*- coding: utf-8 -*-
"""Q5c 状态表示混合实验.

对比:
- stage_only: state_v2 六阶段 + stage_days (同口径 baseline)
- b1_12: B1 12 类 + b1_days
- b1_struct: B1 12 类 + 结构 6 类
- b1_struct_days: B1 12 类 + 结构 6 类 + stage_days
- b1_raw_pending: B1 12 类 + stage_raw 6 类 + stage_pending 6 类 + pending_flag
- b1_all: B1 + 结构 + raw + pending + stage_days

目标不变: 未来 3 日爆发; 特征只用 lhb_n_lag1。
静态切分: 训练 <= 2026-09-04, 测试 >= 2026-09-07。
输出 data/experiments/q5c_hybrid/summary.json。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import pandas as pd

from dual_state_experiment import build_labels, load_panel
from full_stack_b1 import BASE_ORDER, _jsonable, run_days
from b1_optimize import _auc_metrics, _fit_predict, _onehot
from b1_stability import B1_LABELS, _band_from_s, _base_of, _labels
from services.rotation_ml import q5c_model as q5c

OUT = Path("data/experiments/q5c_hybrid")
START = "2026-01-26"
END = "2026-11-16"
TRAIN_END = "2026-09-04"
OOS_START = "2026-09-07"


def _features(q: pd.DataFrame, name: str) -> List[str]:
    b1 = [f"b1_{l}" for l in B1_LABELS]
    st = [f"s_{s}" for s in BASE_ORDER]
    raw = [f"raw_{s}" for s in BASE_ORDER]
    pend = [f"pend_{s}" for s in BASE_ORDER]
    tier = [c for c in q.columns if c.startswith("tier_")]
    micro = list(q5c.MICRO)
    sets = {
        "stage_only": st + ["stage_days"],
        "b1_12": b1 + ["b1_days"],
        "b1_struct": b1 + st + ["b1_days"],
        "b1_struct_days": b1 + st + ["stage_days", "b1_days"],
        "b1_raw_pending": b1 + raw + pend + ["pending_flag", "b1_days"],
        "b1_all": b1 + st + raw + pend + [
            "pending_flag", "b1_days", "stage_days"],
    }
    feats = sets[name] + tier + micro
    return [f for f in feats if f in q.columns]


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    print("loading panel...", flush=True)
    panel = build_labels(load_panel())
    panel = panel.sort_values(["concept_code", "trade_date"]).reset_index(drop=True)
    s3 = panel.groupby("concept_code", sort=False)["s"].transform(
        lambda x: x.rolling(3, min_periods=1).mean())
    panel["band_s3"] = _band_from_s(s3)
    panel["b1"] = _labels(panel, panel["band_s3"])
    panel["b1_base"] = panel["b1"].map(_base_of)
    panel["b1_days"] = run_days(panel, "b1")
    panel["b1_match"] = panel["b1_match"].astype(float)
    panel["pending_flag"] = (
        panel["stage_pending"].notna()
        & (~panel["stage_pending"].astype(str).isin(["", "unknown", "nan"]))
    ).astype(float)

    print("building q5c...", flush=True)
    q = q5c.build_dataset(q5c.TRAIN_START, q5c.END)
    cols = ["trade_date", "concept_code", "b1", "b1_base", "b1_days",
            "b1_match", "stage_raw", "stage_pending", "pending_flag"]
    q = q.merge(panel[cols], on=["trade_date", "concept_code"], how="left")
    q = q[q["b1_base"].isin(BASE_ORDER) & q["stage"].isin(BASE_ORDER)].copy()
    q["label"] = pd.to_numeric(q["label"], errors="coerce")
    q = q.dropna(subset=["label"]).copy()
    q["b1_days"] = pd.to_numeric(q["b1_days"], errors="coerce").fillna(1)
    q["b1_match"] = pd.to_numeric(q["b1_match"], errors="coerce").fillna(0)
    q["pending_flag"] = pd.to_numeric(q["pending_flag"], errors="coerce").fillna(0)
    q["stage_days"] = pd.to_numeric(q["stage_days"], errors="coerce")

    _onehot(q, "b1", "b1", tuple(B1_LABELS))
    _onehot(q, "stage", "s", BASE_ORDER)
    _onehot(q, "stage_raw", "raw", BASE_ORDER)
    _onehot(q, "stage_pending", "pend", BASE_ORDER)
    tier = pd.get_dummies(q["tier"].fillna("na"), prefix="tier", dtype=float)
    q = pd.concat([q, tier], axis=1)

    tr = q[q["trade_date"] <= TRAIN_END]
    te = q[q["trade_date"] >= OOS_START]
    y = te["label"].to_numpy()
    out: Dict[str, Dict] = {
        "sample": {"n_train": int(len(tr)), "n_test": int(len(te)),
                   "rows": int(len(q))}
    }
    for name in ("stage_only", "b1_12", "b1_struct", "b1_struct_days",
                 "b1_raw_pending", "b1_all"):
        feats = _features(q, name)
        p, _ = _fit_predict(tr, te, feats, "label", multi=False)
        item = _auc_metrics(y, p)
        item["features"] = len(feats)
        out[name] = item
        print(name, item, flush=True)

    # 月度对照: 只跑 baseline / b1_12 / 推荐混合
    q_dates = sorted(q["trade_date"].unique())
    months = sorted({d[:7] for d in q_dates if d >= OOS_START})
    monthly: Dict[str, Dict] = {}
    for month in months:
        test_start = min(d for d in q_dates
                         if d[:7] == month and d >= OOS_START)
        prior = [d for d in q_dates if d < test_start]
        train_end = prior[-4]
        mtr = q[q["trade_date"] <= train_end]
        mte = q[(q["trade_date"].str[:7] == month)
                & (q["trade_date"] >= test_start)]
        monthly[month] = {}
        for name in ("stage_only", "b1_12", "b1_struct_days"):
            feats = _features(q, name)
            p, _ = _fit_predict(mtr, mte, feats, "label", multi=False)
            monthly[month][name] = _auc_metrics(mte["label"].to_numpy(), p)
        print("month", month, monthly[month], flush=True)
    out["monthly"] = monthly

    with open(OUT / "summary.json", "w", encoding="utf-8") as f:
        json.dump(_jsonable(out), f, ensure_ascii=False, indent=1)
    print(json.dumps(_jsonable(out), ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
