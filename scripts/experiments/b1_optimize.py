# -*- coding: utf-8 -*-
"""B1 复合状态的下游优化实验 (第一批).

基准: B1-hard 复合状态 = 结构阶段 + 趋势条件。
结构只作为分项, 不再作为共用状态。

本批优化:
1. Q2: 结构单标签 vs 扁平 12 类 vs 分层 (结构 6 类 + 趋势合格 2 类)
2. Q3b: 结构启动口径 vs 严格启动口径
3. Q4b: 结构退潮口径 vs 严格退潮口径
4. Q5c: 仅结构 vs 结构+趋势档+匹配标记 vs 12 类 one-hot

只读生产表, 不写注册表/主口径/页面; 结果写
data/experiments/b1_optimize/summary.json。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.metrics import log_loss, roc_auc_score

from dual_state_experiment import build_labels, load_panel
from full_stack_b1 import (BASE_IDX, BASE_ORDER, _ece, _jsonable, base_stage,
                           run_days)
from services.rotation_ml import q5c_model as q5c
from services.rotation_ml import state_model as sm

OUT = Path("data/experiments/b1_optimize")
START = "2026-01-26"
DATA_END = "2026-11-16"
TRAIN_END = "2026-09-01"
OOS_START = "2026-09-07"
Q5C_TRAIN_END = "2026-09-04"

# B1 的 12 个有效标签: 每个结构阶段对应"趋势合格"和"趋势背离"两个标签
B1_LABELS = [
    "ice", "ebb", "diverge", "ferment", "advance", "climax",
    "领先未扩散", "结构退潮·趋势未弱", "弱分歧",
    "结构发酵·趋势不跟", "结构强·趋势弱", "结构高潮·趋势背离",
]
QUALIFIED = {"ice", "ebb", "diverge", "ferment", "advance", "climax"}
DEV = {
    "ice": "领先未扩散",
    "ebb": "结构退潮·趋势未弱",
    "diverge": "弱分歧",
    "ferment": "结构发酵·趋势不跟",
    "advance": "结构强·趋势弱",
    "climax": "结构高潮·趋势背离",
}
BANDS = ("weak", "mid", "strong")
LABEL_IDX = {l: i for i, l in enumerate(B1_LABELS)}


def _onehot(df: pd.DataFrame, col: str, prefix: str,
            cats: Tuple[str, ...]) -> List[str]:
    feats = []
    for c in cats:
        name = f"{prefix}_{c}"
        df[name] = (df[col] == c).astype(float)
        feats.append(name)
    return feats


def _auc_metrics(y: np.ndarray, p: np.ndarray) -> Dict:
    if len(y) == 0 or len(np.unique(y)) < 2:
        return {"n": int(len(y)), "auc": None, "base": None,
                "top10": None, "lift": None}
    base = float(y.mean())
    auc = float(roc_auc_score(y, p))
    thr = float(np.quantile(p, 0.9))
    top = float(y[p >= thr].mean())
    return {"n": int(len(y)), "auc": auc, "base": base,
            "top10": top, "lift": float(top / base) if base else None}


def _multi_metrics(y: np.ndarray, p: np.ndarray) -> Dict:
    p = np.clip(p, 1e-12, 1.0)
    p = p / p.sum(axis=1, keepdims=True)
    return {
        "n": int(len(y)),
        "log_loss": round(float(log_loss(
            y, p, labels=list(range(p.shape[1])))), 4),
        "top1": round(float((p.argmax(axis=1) == y).mean()), 4),
        "ece": round(_ece(y, p), 4),
    }


def _prepare() -> Tuple[pd.DataFrame, pd.DataFrame]:
    """面板标签 + 基线模型数据面, 只替换阶段/趋势字段."""
    panel = build_labels(load_panel())
    panel = panel.sort_values(["concept_code", "trade_date"]).reset_index(drop=True)
    panel["b1"] = panel["b1_hard"].astype(str)
    panel["b1_base"] = panel["b1"].map(base_stage)
    panel["b1_band"] = panel["band"].astype(str)
    panel["b1_match"] = panel["b1_match"].astype(float)
    panel["b1_days"] = run_days(panel, "b1")
    g = panel.groupby("concept_code", sort=False)
    panel["b1_next3"] = g["b1"].shift(-3)
    panel["b1_next3_base"] = g["b1_base"].shift(-3)
    panel["b1_next3_band"] = g["b1_band"].shift(-3)

    data = sm.build_dataset(START, DATA_END)
    cols = ["trade_date", "concept_code", "b1", "b1_base", "b1_band",
            "b1_match", "b1_days", "b1_next3", "b1_next3_base",
            "b1_next3_band"]
    data = data.merge(panel[cols], on=["trade_date", "concept_code"],
                      how="left")
    data = data.sort_values(["concept_code", "trade_date"]).reset_index(drop=True)
    data["b1_days"] = pd.to_numeric(data["b1_days"], errors="coerce").fillna(1)
    data["b1_match"] = pd.to_numeric(data["b1_match"], errors="coerce").fillna(0)
    return panel, data


def _feature_base(data: pd.DataFrame) -> List[str]:
    base = [f for f in sm._feature_cols(True)
            if f not in ("stage_days", "stage_ferment")
            and not f.startswith("st_")]
    return [f for f in base if f in data.columns]


def _fit_predict(train: pd.DataFrame, test: pd.DataFrame,
                 feats: List[str], target: str,
                 multi: bool = True) -> Tuple[np.ndarray, np.ndarray]:
    model = HistGradientBoostingClassifier(
        max_iter=200, learning_rate=0.07, max_leaf_nodes=31,
        l2_regularization=1.0, random_state=42)
    model.fit(train[feats], train[target])
    p = model.predict_proba(test[feats])
    if multi:
        return p, model.classes_
    return p[:, 1], model.classes_


def q2_experiment(data: pd.DataFrame) -> Dict:
    d = data[
        data["stage"].isin(BASE_ORDER)
        & data["b1_base"].isin(BASE_ORDER)
        & data["b1_next3"].isin(B1_LABELS)
        & data["next3"].isin(sm.STAGES)
    ].copy()
    d["next_struct"] = d["next3"].map(BASE_IDX)
    d["next_qualified"] = d["b1_next3"].isin(QUALIFIED).astype(int)
    d["y_b1"] = d["b1_next3"].map(LABEL_IDX)

    base = _feature_base(d)
    st = _onehot(d, "b1_base", "s", BASE_ORDER)
    band = _onehot(d, "b1_band", "band", BANDS)
    b1 = _onehot(d, "b1", "b1", tuple(B1_LABELS))

    tr = d[d["trade_date"] <= TRAIN_END]
    te = d[d["trade_date"] >= OOS_START]
    y_struct = te["next_struct"].to_numpy()
    y_b1 = te["y_b1"].to_numpy()
    y_qual = te["next_qualified"].to_numpy()
    out: Dict[str, Dict] = {"sample": {"n_train": int(len(tr)),
                                       "n_test": int(len(te))}}

    # 参考: 只预测结构 6 类, 不看趋势标签
    feats_struct = base + st + band + ["b1_days", "b1_match"]
    p_raw, cls = _fit_predict(tr, te, feats_struct, "next_struct")
    p = np.zeros((len(te), len(BASE_ORDER)))
    for j, c in enumerate(cls):
        p[:, int(c)] = p_raw[:, j]
    p = p / p.sum(axis=1, keepdims=True)
    out["structure_only"] = {"structure": _multi_metrics(y_struct, p)}

    # 扁平 12 类
    feats_flat = base + b1 + ["b1_days"]
    p_raw, cls = _fit_predict(tr, te, feats_flat, "b1_next3")
    p_flat = np.zeros((len(te), len(B1_LABELS)))
    for j, c in enumerate(cls):
        p_flat[:, LABEL_IDX[str(c)]] = p_raw[:, j]
    p_flat = p_flat / p_flat.sum(axis=1, keepdims=True)
    p_flat_struct = np.zeros((len(te), len(BASE_ORDER)))
    for lab in B1_LABELS:
        p_flat_struct[:, BASE_IDX[base_stage(lab)]] += p_flat[:, LABEL_IDX[lab]]
    out["flat12"] = {
        "composite": _multi_metrics(y_b1, p_flat),
        "structure": _multi_metrics(y_struct, p_flat_struct),
        "classes": len(cls),
    }

    # 分层: 结构 6 类 + 趋势合格 2 类, 再组合成 12 类
    feats_hier = base + st + band + ["b1_days", "b1_match"]
    p_s_raw, s_cls = _fit_predict(tr, te, feats_hier, "next_struct")
    p_s = np.zeros((len(te), len(BASE_ORDER)))
    for j, c in enumerate(s_cls):
        p_s[:, int(c)] = p_s_raw[:, j]
    p_q, _ = _fit_predict(tr, te, feats_hier, "next_qualified", multi=False)
    p_hier = np.zeros((len(te), len(B1_LABELS)))
    for s in BASE_ORDER:
        p_hier[:, LABEL_IDX[s]] = p_s[:, BASE_IDX[s]] * p_q
        p_hier[:, LABEL_IDX[DEV[s]]] = p_s[:, BASE_IDX[s]] * (1.0 - p_q)
    out["hierarchical"] = {
        "composite": _multi_metrics(y_b1, p_hier),
        "structure": _multi_metrics(y_struct, p_s),
        "qual_auc": float(roc_auc_score(y_qual, p_q)),
    }
    return {"q2": out, "pred": {"y_b1": y_b1, "y_struct": y_struct,
                                "y_qual": y_qual, "p_flat": p_flat,
                                "p_hier": p_hier, "p_struct": p_s,
                                "te": te}}


def _start_metrics(p_state: np.ndarray, te: pd.DataFrame,
                   strict: bool) -> Dict:
    if strict:
        cols = [LABEL_IDX["ferment"], LABEL_IDX["advance"]]
        y = te["b1_next3"].isin(["ferment", "advance"]).to_numpy()
    else:
        cols = [i for i, l in enumerate(B1_LABELS)
                if base_stage(l) in ("ferment", "advance")]
        y = te["next3"].isin(["ferment", "advance"]).to_numpy()
    m = (~te["b1_base"].isin(["ferment", "advance", "climax"])).to_numpy()
    p = p_state[:, cols].sum(axis=1)
    return _auc_metrics(y[m], p[m])


def _ebb_metrics(p_state: np.ndarray, te: pd.DataFrame,
                 strict: bool) -> Dict:
    if strict:
        cols = [LABEL_IDX["ebb"]]
        y = (te["b1_next3"] == "ebb").to_numpy()
    else:
        cols = [i for i, l in enumerate(B1_LABELS)
                if base_stage(l) == "ebb"]
        y = (te["next3"] == "ebb").to_numpy()
    m = (~te["b1_base"].eq("ebb")).to_numpy()
    p = p_state[:, cols].sum(axis=1)
    return _auc_metrics(y[m], p[m])


def _duration_summary(panel: pd.DataFrame) -> Dict:
    p = panel[panel["b1_base"].isin(BASE_ORDER)].sort_values(
        ["concept_code", "trade_date"]).copy()
    p["run"] = (p["b1"] != p.groupby("concept_code")["b1"].shift()).cumsum()
    runs = p.groupby(["concept_code", "run"]).size()
    prev = p.groupby("concept_code")["b1"].shift()
    flips = (p["b1"] != prev).where(prev.notna())
    return {
        "flip_rate": round(float(flips.mean()), 4),
        "avg_duration": round(float(runs.mean()), 2),
        "median_duration": float(runs.median()),
        "labels": int(p["b1"].nunique()),
    }


def q5c_experiment(panel: pd.DataFrame) -> Dict:
    data = q5c.build_dataset(q5c.TRAIN_START, q5c.END)
    cols = ["trade_date", "concept_code", "b1", "b1_base", "b1_band",
            "b1_match", "b1_days"]
    data = data.merge(panel[cols], on=["trade_date", "concept_code"],
                      how="left")
    data = data[
        data["stage"].isin(BASE_ORDER) & data["b1_base"].isin(BASE_ORDER)
    ].copy()
    data["label"] = pd.to_numeric(data["label"], errors="coerce")
    data = data.dropna(subset=["label"]).copy()
    data["b1_match"] = pd.to_numeric(data["b1_match"], errors="coerce").fillna(0)
    data["b1_days"] = pd.to_numeric(data["b1_days"], errors="coerce").fillna(1)
    if data.empty:
        return {}
    st = _onehot(data, "b1_base", "s", BASE_ORDER)
    band = _onehot(data, "b1_band", "band", BANDS)
    b1 = _onehot(data, "b1", "b1", tuple(B1_LABELS))
    tier = pd.get_dummies(data["tier"].fillna("na"), prefix="tier", dtype=float)
    data = pd.concat([data, tier], axis=1)
    tier_cols = list(tier.columns)

    tr = data[data["trade_date"] <= Q5C_TRAIN_END]
    te = data[data["trade_date"] >= OOS_START]
    y = te["label"].to_numpy()
    out: Dict[str, Dict] = {"sample": {"n_train": int(len(tr)),
                                       "n_test": int(len(te))}}
    reps = {
        "structure_only": st + ["b1_days"] + tier_cols + list(q5c.MICRO),
        "lowdim": st + band + ["b1_match", "b1_days"] + tier_cols
                  + list(q5c.MICRO),
        "flat12": b1 + ["b1_days"] + tier_cols + list(q5c.MICRO),
    }
    for name, feats in reps.items():
        feats = [f for f in feats if f in data.columns]
        p, _ = _fit_predict(tr, te, feats, "label", multi=False)
        out[name] = _auc_metrics(y, p)
        out[name]["features"] = len(feats)
    return out


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    print("loading panel...", flush=True)
    panel, data = _prepare()
    print("label quality...", flush=True)
    quality = _duration_summary(panel)
    print("q2...", flush=True)
    q2 = q2_experiment(data)
    te = q2["pred"]["te"]
    q3b = {}
    q4b = {}
    for name, key in (("flat12", "p_flat"), ("hierarchical", "p_hier")):
        p = q2["pred"][key]
        q3b[name] = {
            "structural": _start_metrics(p, te, strict=False),
            "strict": _start_metrics(p, te, strict=True),
        }
        q4b[name] = {
            "structural": _ebb_metrics(p, te, strict=False),
            "strict": _ebb_metrics(p, te, strict=True),
        }
    print("q5c...", flush=True)
    q5c_out = q5c_experiment(panel)

    result = {
        "sample": {
            "rows": int(len(data)),
            "train_rows": int((data["trade_date"] <= TRAIN_END).sum()),
            "q2_train": q2["q2"]["sample"]["n_train"],
            "q2_test": q2["q2"]["sample"]["n_test"],
        },
        "label_quality": _jsonable(quality),
        "q2": _jsonable(q2["q2"]),
        "q3b": _jsonable(q3b),
        "q4b": _jsonable(q4b),
        "q5c": _jsonable(q5c_out),
        "notes": {
            "structure_only": "只预测结构 6 类, 不看趋势标签, 作为复合状态的成本基准",
            "q3b_structural": "未来结构进入发酵或主升, 与旧口径一致",
            "q3b_strict": "未来 B1 标签为发酵或主升, 即结构启动且趋势确认",
            "q4b_structural": "未来结构为退潮, 含结构退潮·趋势未弱",
            "q4b_strict": "未来 B1 标签为纯退潮, 即趋势弱/下行",
            "q5c_representations": "structure_only / lowdim / flat12, 目标不变",
        },
    }
    with open(OUT / "summary.json", "w", encoding="utf-8") as f:
        json.dump(_jsonable(result), f, ensure_ascii=False, indent=1)
    print(json.dumps(_jsonable(result), ensure_ascii=False, indent=1)[:16000])


if __name__ == "__main__":
    main()
