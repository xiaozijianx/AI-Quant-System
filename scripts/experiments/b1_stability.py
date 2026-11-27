# -*- coding: utf-8 -*-
"""B1 稳定性与阈值敏感性实验 (第二批).

对比 B1 趋势档的四种定义:
- base: S 固定阈值 70/40 + 现有 trend_state 方向
- smooth3: S 3 日平滑后取 70/40
- confirm2: 趋势档变化需连续 2 日确认 (滞回)
- pct: 当日截面分位, 强 >= 80%, 弱 < 40%
另测稀疏标签合并:
- merge_ferment: 把 ferment 与 结构发酵·趋势不跟 合并为 发酵

每个变体重算:
- 标签翻转率/持续天数/与 base 的一致率
- Q2 扁平分类 (复合 + 折回结构)
- Q3b 结构启动 / Q4b 结构退潮
- Q5c 爆发

同时输出 B1 raw/pending 分布, 以及 Q2 base 的温度校准结果。
只读, 结果写 data/experiments/b1_stability/summary.json。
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

from dual_state_experiment import build_labels, load_panel
from full_stack_b1 import (BASE_IDX, BASE_ORDER, _ece, _jsonable, base_stage,
                           run_days)
from b1_optimize import (_auc_metrics, _feature_base, _fit_predict,
                         _multi_metrics, _onehot)
from services.rotation_ml import q5c_model as q5c
from services.rotation_ml import state_model as sm

OUT = Path("data/experiments/b1_stability")
START = "2026-01-26"
DATA_END = "2026-11-16"
TRAIN_END = "2026-09-01"
OOS_START = "2026-09-07"
Q5C_TRAIN_END = "2026-09-04"

B1_LABELS = [
    "ice", "ebb", "diverge", "ferment", "advance", "climax",
    "领先未扩散", "结构退潮·趋势未弱", "弱分歧",
    "结构发酵·趋势不跟", "结构强·趋势弱", "结构高潮·趋势背离",
]
MERGE_LABELS = [
    "ice", "ebb", "diverge", "发酵", "advance", "climax",
    "领先未扩散", "结构退潮·趋势未弱", "弱分歧",
    "结构强·趋势弱", "结构高潮·趋势背离",
]
DEV = {
    "ice": "领先未扩散",
    "ebb": "结构退潮·趋势未弱",
    "diverge": "弱分歧",
    "ferment": "结构发酵·趋势不跟",
    "advance": "结构强·趋势弱",
    "climax": "结构高潮·趋势背离",
}


def _b1_label(stage: str, band: str, tdir: str) -> str:
    """单行 B1 标签, 与 dual_state_experiment.b1_hard 同逻辑."""
    if stage not in BASE_ORDER:
        return "unknown"
    if stage == "ice":
        return "ice" if band == "weak" else "领先未扩散"
    if stage == "ebb":
        return "ebb" if (band == "weak" or tdir == "down") else "结构退潮·趋势未弱"
    if stage == "diverge":
        return "弱分歧" if band == "weak" else "diverge"
    if stage == "ferment":
        return "ferment" if (band in ("mid", "strong") and tdir == "up") else "结构发酵·趋势不跟"
    if stage == "advance":
        return "advance" if band == "strong" else "结构强·趋势弱"
    if stage == "climax":
        return "climax" if band == "strong" else "结构高潮·趋势背离"
    return "unknown"


def _base_of(label: str) -> str:
    if label == "发酵":
        return "ferment"
    return base_stage(label)


def _band_from_s(s: pd.Series) -> pd.Series:
    out = pd.Series("mid", index=s.index, dtype=object)
    out[s < 40] = "weak"
    out[s >= 70] = "strong"
    out[s.isna()] = "unknown"
    return out


def _confirm_band(panel: pd.DataFrame) -> pd.Series:
    """趋势档变化需连续 2 日确认, 降低日频抖动."""
    out = pd.Series("unknown", index=panel.index, dtype=object)
    for _, g in panel.groupby("concept_code", sort=False):
        cur: Optional[str] = None
        cand: Optional[str] = None
        n = 0
        for idx, v in zip(g.index, g["band"].tolist()):
            if cur is None:
                cur = v
            elif v == cur:
                cand = None
                n = 0
            else:
                if v == cand:
                    n += 1
                else:
                    cand = v
                    n = 1
                if n >= 2:
                    cur = v
                    cand = None
                    n = 0
            out.loc[idx] = cur
    return out


def _pct_band(panel: pd.DataFrame) -> pd.Series:
    """当日截面分位: 强 >= 80%, 弱 < 40%, 其余为中."""
    pct = panel.groupby("trade_date")["s"].rank(pct=True)
    out = pd.Series("mid", index=panel.index, dtype=object)
    out[pct >= 0.8] = "strong"
    out[pct < 0.4] = "weak"
    out[panel["s"].isna()] = "unknown"
    return out


def _labels(panel: pd.DataFrame, band: pd.Series) -> pd.Series:
    return pd.Series(
        [_b1_label(s, b, d) for s, b, d in
         zip(panel["stage"], band, panel["tdir"])],
        index=panel.index, dtype=object)


def _quality(p: pd.DataFrame, col: str) -> Dict:
    p = p[p["lbase"].isin(BASE_ORDER)].copy()
    prev = p.groupby("concept_code")[col].shift()
    flips = (p[col] != prev).where(prev.notna())
    p["run"] = (p[col] != p.groupby("concept_code")[col].shift()).cumsum()
    runs = p.groupby(["concept_code", "run"]).size()
    dist = p[col].value_counts()
    return {
        "flip_rate": round(float(flips.mean()), 4),
        "avg_duration": round(float(runs.mean()), 2),
        "median_duration": float(runs.median()),
        "labels": int(p[col].nunique()),
        "dist": _jsonable(dist.head(20).to_dict()),
    }


def _prepare_variant(panel: pd.DataFrame, data: pd.DataFrame,
                     col: str, labels: List[str]) -> Tuple[pd.DataFrame, pd.DataFrame]:
    p = panel.sort_values(["concept_code", "trade_date"]).copy()
    p["lab"] = p[col]
    p["lbase"] = p["lab"].map(_base_of)
    p["days"] = run_days(p, "lab")
    g = p.groupby("concept_code", sort=False)
    p["next_lab"] = g["lab"].shift(-3)
    p["next_base"] = g["lbase"].shift(-3)
    d = data.merge(
        p[["trade_date", "concept_code", "lab", "lbase", "days",
           "next_lab", "next_base"]],
        on=["trade_date", "concept_code"], how="left")
    d = d[
        d["stage"].isin(BASE_ORDER)
        & d["lbase"].isin(BASE_ORDER)
        & d["next_lab"].isin(labels)
        & d["next3"].isin(sm.STAGES)
    ].copy()
    d["y_lab"] = d["next_lab"].map({l: i for i, l in enumerate(labels)})
    d["y_struct"] = d["next3"].map(BASE_IDX)
    d["days"] = pd.to_numeric(d["days"], errors="coerce").fillna(1)
    return p, d


def _fit_q2(d: pd.DataFrame, labels: List[str]) -> Tuple[Dict, pd.DataFrame, np.ndarray]:
    base = _feature_base(d)
    oh = _onehot(d, "lab", "b1", tuple(labels))
    feats = base + oh + ["days"]
    tr = d[d["trade_date"] <= TRAIN_END]
    te = d[d["trade_date"] >= OOS_START].copy()
    p_raw, cls = _fit_predict(tr, te, feats, "next_lab")
    p = np.zeros((len(te), len(labels)))
    for j, c in enumerate(cls):
        p[:, labels.index(str(c))] = p_raw[:, j]
    p = np.clip(p, 1e-12, 1.0)
    p = p / p.sum(axis=1, keepdims=True)
    p_struct = np.zeros((len(te), len(BASE_ORDER)))
    for lab in labels:
        p_struct[:, BASE_IDX[_base_of(lab)]] += p[:, labels.index(lab)]
    out = {
        "sample": {"n_train": int(len(tr)), "n_test": int(len(te))},
        "composite": _multi_metrics(te["y_lab"].to_numpy(), p),
        "structure": _multi_metrics(te["y_struct"].to_numpy(), p_struct),
        "classes": len(cls),
    }
    return out, te, p_struct


def _downstream(p_struct: np.ndarray, te: pd.DataFrame) -> Dict:
    m3 = (~te["lbase"].isin(["ferment", "advance", "climax"])).to_numpy()
    y3 = te["next3"].isin(["ferment", "advance"]).to_numpy()
    p3 = p_struct[:, [BASE_IDX["ferment"], BASE_IDX["advance"]]].sum(axis=1)
    m4 = (~te["lbase"].eq("ebb")).to_numpy()
    y4 = (te["next3"] == "ebb").to_numpy()
    p4 = p_struct[:, BASE_IDX["ebb"]]
    return {
        "q3b_structural": _auc_metrics(y3[m3], p3[m3]),
        "q4b_structural": _auc_metrics(y4[m4], p4[m4]),
    }


def _q5c(panel: pd.DataFrame, q5c_data: pd.DataFrame, col: str,
         labels: List[str]) -> Dict:
    p = panel.sort_values(["concept_code", "trade_date"]).copy()
    p["lab"] = p[col]
    p["lbase"] = p["lab"].map(_base_of)
    p["days"] = run_days(p, "lab")
    q = q5c_data.merge(
        p[["trade_date", "concept_code", "lab", "lbase", "days"]],
        on=["trade_date", "concept_code"], how="left")
    q = q[q["stage"].isin(BASE_ORDER) & q["lbase"].isin(BASE_ORDER)].copy()
    q["label"] = pd.to_numeric(q["label"], errors="coerce")
    q = q.dropna(subset=["label"]).copy()
    q["days"] = pd.to_numeric(q["days"], errors="coerce").fillna(1)
    oh = _onehot(q, "lab", "b1", tuple(labels))
    tier = pd.get_dummies(q["tier"].fillna("na"), prefix="tier", dtype=float)
    q = pd.concat([q, tier], axis=1)
    feats = oh + ["days"] + list(tier.columns) + list(q5c.MICRO)
    feats = [f for f in feats if f in q.columns]
    tr = q[q["trade_date"] <= Q5C_TRAIN_END]
    te = q[q["trade_date"] >= OOS_START]
    p_label, _ = _fit_predict(tr, te, feats, "label", multi=False)
    out = _auc_metrics(te["label"].to_numpy(), p_label)
    out["features"] = len(feats)
    return out


def _temperature(p: np.ndarray, t: float) -> np.ndarray:
    logits = np.log(np.clip(p, 1e-9, 1.0))
    z = logits / t
    z -= z.max(axis=1, keepdims=True)
    e = np.exp(z)
    return e / e.sum(axis=1, keepdims=True)


def _fit_temperature(p: np.ndarray, y: np.ndarray) -> float:
    best_t, best_ll = 1.0, 1e9
    for t in np.arange(0.5, 5.01, 0.1):
        q = _temperature(p, float(t))
        ll = -np.mean(np.log(np.clip(q[np.arange(len(y)), y], 1e-9, 1.0)))
        if ll < best_ll:
            best_t, best_ll = float(t), float(ll)
    return round(best_t, 2)


def _calibrate(d: pd.DataFrame, labels: List[str]) -> Dict:
    base = _feature_base(d)
    oh = _onehot(d, "lab", "b1", tuple(labels))
    feats = base + oh + ["days"]
    tr = d[d["trade_date"] <= TRAIN_END]
    te = d[d["trade_date"] >= OOS_START].copy()
    dates = sorted(tr["trade_date"].unique())
    cal_dates = set(dates[-30:])
    fit = tr[~tr["trade_date"].isin(cal_dates)]
    cal = tr[tr["trade_date"].isin(cal_dates)]
    model = HistGradientBoostingClassifier(
        max_iter=200, learning_rate=0.07, max_leaf_nodes=31,
        l2_regularization=1.0, random_state=42)
    model.fit(fit[feats], fit["next_lab"])
    p_cal = model.predict_proba(cal[feats])
    cls = list(model.classes_)
    y_cal = cal["next_lab"].map({c: i for i, c in enumerate(cls)}).to_numpy()
    t = _fit_temperature(p_cal, y_cal)

    full = HistGradientBoostingClassifier(
        max_iter=200, learning_rate=0.07, max_leaf_nodes=31,
        l2_regularization=1.0, random_state=42)
    full.fit(tr[feats], tr["next_lab"])
    raw = full.predict_proba(te[feats])
    cls = list(full.classes_)
    p = np.zeros((len(te), len(labels)))
    for j, c in enumerate(cls):
        p[:, labels.index(str(c))] = raw[:, j]
    p = np.clip(p, 1e-12, 1.0)
    p = p / p.sum(axis=1, keepdims=True)
    y = te["y_lab"].to_numpy()
    q = _temperature(p, t)
    return {
        "temperature": t,
        "ece_before": round(_ece(y, p), 4),
        "ece_after": round(_ece(y, q), 4),
        "log_loss_before": round(float(-np.mean(np.log(
            np.clip(p[np.arange(len(y)), y], 1e-9, 1.0)))), 4),
        "log_loss_after": round(float(-np.mean(np.log(
            np.clip(q[np.arange(len(y)), y], 1e-9, 1.0)))), 4),
        "top1_before": round(float((p.argmax(axis=1) == y).mean()), 4),
        "top1_after": round(float((q.argmax(axis=1) == y).mean()), 4),
    }


def _pending(panel: pd.DataFrame, base_col: str) -> Dict:
    raw = pd.Series(
        [_b1_label(s, b, d) for s, b, d in
         zip(panel["stage_raw"], panel["band"], panel["tdir"])],
        index=panel.index, dtype=object)
    pend = pd.Series(
        [_b1_label(s, b, d) if s in BASE_ORDER else None
         for s, b, d in zip(panel["stage_pending"], panel["band"],
                            panel["tdir"])],
        index=panel.index, dtype=object)
    valid = pend.notna() & panel["stage_pending"].notna() \
        & (panel["stage_pending"].astype(str) != "unknown")
    cur = panel[base_col]
    diff = valid & (pend != cur)
    return {
        "raw_dist": _jsonable(raw.value_counts().head(20).to_dict()),
        "pending_share": round(float(valid.mean()), 4),
        "pending_diff_share": round(float(diff.mean()), 4),
        "pending_dist": _jsonable(pend[valid].value_counts().head(20).to_dict()),
    }


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    print("loading panel...", flush=True)
    panel = build_labels(load_panel())
    print("building features...", flush=True)
    data = sm.build_dataset(START, DATA_END)
    print("building q5c...", flush=True)
    q5c_data = q5c.build_dataset(q5c.TRAIN_START, q5c.END)

    panel = panel.sort_values(["concept_code", "trade_date"]).reset_index(drop=True)
    base = _labels(panel, panel["band"])
    s3 = panel.groupby("concept_code", sort=False)["s"].transform(
        lambda x: x.rolling(3, min_periods=1).mean())
    band_s3 = _band_from_s(s3)
    band_c2 = _confirm_band(panel)
    band_pct = _pct_band(panel)

    cols = {
        "base": base,
        "smooth3": _labels(panel, band_s3),
        "confirm2": _labels(panel, band_c2),
        "pct": _labels(panel, band_pct),
    }
    cols["merge_ferment"] = base.map(
        lambda x: "发酵" if x in ("ferment", "结构发酵·趋势不跟") else x)
    cols["smooth3_merge"] = cols["smooth3"].map(
        lambda x: "发酵" if x in ("ferment", "结构发酵·趋势不跟") else x)
    cols["confirm2_merge"] = cols["confirm2"].map(
        lambda x: "发酵" if x in ("ferment", "结构发酵·趋势不跟") else x)
    label_sets = {
        "base": B1_LABELS, "smooth3": B1_LABELS, "confirm2": B1_LABELS,
        "pct": B1_LABELS, "merge_ferment": MERGE_LABELS,
        "smooth3_merge": MERGE_LABELS, "confirm2_merge": MERGE_LABELS,
    }

    out: Dict[str, Dict] = {}
    for name, series in cols.items():
        print("variant", name, flush=True)
        panel[name] = series
        labels = label_sets[name]
        p, d = _prepare_variant(panel, data, name, labels)
        q2, te, p_struct = _fit_q2(d, labels)
        valid = p["lbase"].isin(BASE_ORDER) & p["lab"].isin(labels)
        item = {
            "label_quality": _quality(p, "lab"),
            "agreement_vs_base": round(float(
                (p.loc[valid, "lab"] == base[valid]).mean()), 4),
            "agreement_structure_vs_base": round(float(
                (p.loc[valid, "lab"].map(_base_of)
                 == base[valid].map(_base_of)).mean()), 4),
            "q2": q2,
            **_downstream(p_struct, te),
            "q5c": _q5c(panel, q5c_data, name, labels),
        }
        out[name] = item

    print("calibration...", flush=True)
    _, d_base = _prepare_variant(panel, data, "base", B1_LABELS)
    out["calibration_base"] = _calibrate(d_base, B1_LABELS)
    print("pending...", flush=True)
    out["pending"] = _pending(panel, "base")

    result = {
        "sample": {
            "rows": int(len(data)),
            "train_rows": int((data["trade_date"] <= TRAIN_END).sum()),
        },
        "variants": out,
        "notes": {
            "base": "S 固定阈值 70/40 + 现有 trend_state 方向",
            "smooth3": "S 3 日平滑后取 70/40, 方向不变",
            "confirm2": "趋势档变化连续 2 日确认, 方向不变",
            "pct": "当日截面分位, 强 >= 80%, 弱 < 40%",
            "merge_ferment": "ferment 与 结构发酵·趋势不跟 合并为 发酵",
            "smooth3_merge": "smooth3 趋势档 + 发酵合并",
            "confirm2_merge": "confirm2 趋势档 + 发酵合并",
            "q3b": "结构启动口径, 未来结构进入发酵或主升",
            "q4b": "结构退潮口径, 未来结构为退潮",
            "q5c": "12 类或 11 类 one-hot, 目标仍为未来 3 日爆发",
        },
    }
    with open(OUT / "summary.json", "w", encoding="utf-8") as f:
        json.dump(_jsonable(result), f, ensure_ascii=False, indent=1)
    print(json.dumps(_jsonable(result), ensure_ascii=False, indent=1)[:20000])


if __name__ == "__main__":
    main()
