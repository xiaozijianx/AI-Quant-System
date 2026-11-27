# -*- coding: utf-8 -*-
"""P3 M1: Q2 v2 模型实验 (微观结构特征 + 残差).

对比:
- base: 现行 f4 + 阶段 one-hot 的 HGB;
- base+micro: 加微观结构特征与缺失指示;
- residual: 在 base+micro 之上, 把 base 的时间块 OOF 概率作为残差特征;
- logit: base+micro 的正则逻辑回归对照。

切分: 训练 2026-01-26 ~ 2026-09-04 (留 3 日 purge), 留出 2026-09-05 ~ 2026-11-16。
验收: 留出 log-loss/Brier/ECE 不退化, top1 至少 +0.005, 下游 Q3b/Q4b/Q5c 不退化。

产物: data/model_experiment_M1.json
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from sklearn.metrics import roc_auc_score

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation.rotation_core import execute_query  # noqa: E402
from services.rotation_ml.state_model import (  # noqa: E402
    STAGES,
    _feature_cols,
    _fit,
    _fit_temperature,
    _predict_proba,
    _score,
    _temperature,
    build_dataset,
)

START = "2026-01-26"
END = "2026-11-16"
TRAIN_END = "2026-09-04"
PURGE = 3
OUT = ROOT / "data" / "model_experiment_M1.json"

# 方案指定的微观结构组
MICRO = [
    "touch_n", "seal_n", "seal_rate", "fail_rate",
    "first_seal_min", "open_times_med",
    "lhb_n", "lhb_net_ratio", "margin_net_ratio", "block_discount",
]
GROUPS = {
    "structure": ["touch_n", "seal_n", "seal_rate", "fail_rate",
                  "first_seal_min", "open_times_med"],
    "lhb": ["lhb_n", "lhb_net_ratio"],
    "block": ["block_discount"],
    "margin": ["margin_net_ratio"],
}
STARTED = ("ferment", "advance")


def _load_micro(start: str, end: str) -> pd.DataFrame:
    """长表转宽表, 保留缺失, 由模型侧统一填中位数."""
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, concept_code,
               feature_key, value
        FROM rotation_feature_micro_daily
        WHERE trade_date BETWEEN %s AND %s AND feature_key = ANY(%s)
        """, (start, end, MICRO))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return pd.DataFrame(columns=["trade_date", "concept_code"] + MICRO)
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["value"] = pd.to_numeric(df["value"], errors="coerce")
    wide = df.pivot_table(index=["trade_date", "concept_code"],
                          columns="feature_key", values="value",
                          aggfunc="first").reset_index()
    wide.columns.name = None
    for c in MICRO:
        if c not in wide.columns:
            wide[c] = np.nan
    return wide[["trade_date", "concept_code"] + MICRO]


def _available(df: pd.DataFrame, feats: List[str], min_cov: float = 0.5) -> List[str]:
    return [f for f in feats
            if f in df.columns and df[f].notna().mean() >= min_cov
            and df[f].nunique(dropna=True) > 1]


def _auc(y: pd.Series, s: np.ndarray) -> Optional[float]:
    y = pd.to_numeric(y, errors="coerce")
    mask = y.notna()
    yv = y[mask].astype(int).to_numpy()
    sv = np.asarray(s)[mask.to_numpy()]
    if len(yv) < 30 or len(np.unique(yv)) < 2:
        return None
    return round(float(roc_auc_score(yv, sv)), 4)


def _top(y: pd.Series, s: np.ndarray, q: float = 0.9) -> Dict[str, Any]:
    y = pd.to_numeric(y, errors="coerce")
    mask = y.notna().to_numpy()
    yv = y[mask].astype(int).to_numpy()
    sv = np.asarray(s)[mask]
    if len(yv) < 30 or len(np.unique(yv)) < 2:
        return {"base": None, "top_precision": None, "top_lift": None}
    base = float(yv.mean())
    thr = float(np.quantile(sv, q))
    top = sv >= thr
    prec = float(yv[top].mean()) if top.any() else None
    return {"base": round(base, 4),
            "top_precision": None if prec is None else round(prec, 4),
            "top_lift": (None if prec is None or base <= 0
                         else round(prec / base, 2))}


def _oof(train: pd.DataFrame, feats: List[str], label: str,
         folds: int = 3) -> pd.DataFrame:
    """时间块 OOF: 只给残差模型提供训练行, 避免用全量训练概率泄漏."""
    dates = sorted(train["trade_date"].unique())
    chunk = max(1, len(dates) // (folds + 1))
    out = pd.DataFrame(index=train.index, columns=list(STAGES), dtype=float)
    for k in range(1, folds + 1):
        va_dates = dates[k * chunk:(k + 1) * chunk]
        cut = dates[max(0, k * chunk - PURGE)]
        tr = train[train["trade_date"] <= cut]
        va = train[train["trade_date"].isin(va_dates)]
        if tr.empty or va.empty or tr[label].nunique() < 2:
            continue
        bundle = _fit("hgb", tr, feats, label)
        out.loc[va.index, :] = _predict_proba(bundle, va)
    return out.dropna(how="any")


def _prob_cols() -> List[str]:
    return [f"base_p_{s}" for s in STAGES]


def _fit_residual(train: pd.DataFrame, feats: List[str], label: str,
                  base_bundle: Dict[str, Any]) -> Tuple[Dict[str, Any], pd.DataFrame]:
    """残差模型: 训练行用 OOF 概率, 防止 base 在全量训练上过拟合."""
    oof = _oof(train, feats, label)
    sub = train.loc[oof.index].copy()
    for j, s in enumerate(STAGES):
        sub[f"base_p_{s}"] = oof.iloc[:, j].to_numpy()
    bundle = _fit("hgb", sub, feats + _prob_cols(), label)
    return bundle, sub


def _predict_residual(bundle: Dict[str, Any], base_bundle: Dict[str, Any],
                      df: pd.DataFrame, feats: List[str]) -> np.ndarray:
    p_base = _predict_proba(base_bundle, df)
    work = df.copy()
    for j, s in enumerate(STAGES):
        work[f"base_p_{s}"] = p_base[:, j]
    return _predict_proba(bundle, work)


def _calibrate(p_train: np.ndarray, y_train: np.ndarray,
               p_test: np.ndarray) -> Tuple[np.ndarray, float]:
    t = _fit_temperature(p_train, y_train)
    return _temperature(p_test, t), t


def _burst_label(panel: pd.DataFrame, start: str, end: str) -> pd.DataFrame:
    """Q5c 佐证输入的下游标签: 未来 3 日内出现 burst 档, 排除当日已 burst."""
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, entity_code AS concept_code,
               value_text
        FROM rotation_signal_daily
        WHERE signal_key = 'q5b_rule_day_strength'
          AND trade_date BETWEEN %s AND %s AND status <> 'unavailable'
        """, (start, end))
    sig = pd.DataFrame.from_records(rows)
    if sig.empty:
        return pd.DataFrame()
    sig["trade_date"] = sig["trade_date"].astype(str).str[:10]
    sig["concept_code"] = sig["concept_code"].astype(str)
    sig["is_burst"] = (sig["value_text"] == "burst").astype(int)
    base = panel[["trade_date", "concept_code"]].merge(
        sig[["trade_date", "concept_code", "is_burst"]],
        on=["trade_date", "concept_code"], how="left")
    base["is_burst"] = base["is_burst"].fillna(0).astype(int)
    base = base.sort_values(["concept_code", "trade_date"]).reset_index(drop=True)
    g = base.groupby("concept_code", sort=False)["is_burst"]
    flags = pd.DataFrame({"trade_date": base["trade_date"],
                          "concept_code": base["concept_code"],
                          "is_burst": base["is_burst"]})
    hit = None
    for h in (1, 2, 3):
        cur = g.shift(-h).fillna(0).astype(int)
        hit = cur if hit is None else (hit | cur)
    flags["label"] = hit.fillna(0).astype(int)
    return flags[flags["is_burst"] == 0][["trade_date", "concept_code", "label"]]


def _downstream(test: pd.DataFrame, probs: Dict[str, np.ndarray],
                burst: pd.DataFrame) -> Dict[str, Any]:
    """Q3b/Q4b/Q5c 佐证输入的下游对比; Q7 通过 Q3b/Q5c 间接覆盖."""
    idx = {s: j for j, s in enumerate(STAGES)}
    out: Dict[str, Any] = {}
    # Q3b: 未启动子集的 3 日启动概率
    mask3 = ~test["stage"].isin(STARTED).to_numpy()
    y3 = test["next3"].isin(STARTED).astype(int)
    # Q4b: 未退潮子集的 3 日退潮概率
    mask4 = (test["stage"] != "ebb").to_numpy()
    y4 = (test["next3"] == "ebb").astype(int)
    # Q5c 佐证: Q2 高潮概率对未来 3 日 burst 的排序
    merged = test[["trade_date", "concept_code"]].merge(
        burst, on=["trade_date", "concept_code"], how="left")
    mask5 = merged["label"].notna().to_numpy()
    y5 = merged["label"].fillna(0).astype(int)
    for name, p in probs.items():
        q3 = _top(y3[mask3], (p[:, idx["ferment"]] + p[:, idx["advance"]])[mask3])
        q4 = _top(y4[mask4], p[:, idx["ebb"]][mask4])
        q5 = _top(y5[mask5], p[:, idx["climax"]][mask5])
        out[name] = {
            "Q3b": {"auc": _auc(y3[mask3],
                                (p[:, idx["ferment"]] + p[:, idx["advance"]])[mask3]),
                    **q3},
            "Q4b": {"auc": _auc(y4[mask4], p[:, idx["ebb"]][mask4]), **q4},
            "Q5c_ignite": {"auc": _auc(y5[mask5], p[:, idx["climax"]][mask5]), **q5},
        }
    return out


def main() -> None:
    data = build_dataset(START, END)
    if data.empty:
        raise SystemExit("Q2 数据集为空")
    label = "next3"
    data = data.dropna(subset=[label])
    data = data[data[label].isin(STAGES)].reset_index(drop=True)
    micro = _load_micro(START, END)
    data = data.merge(micro, on=["trade_date", "concept_code"], how="left")

    dates = sorted(data["trade_date"].unique())
    train_cut = max(d for d in dates if d <= TRAIN_END)
    cut_i = dates.index(train_cut)
    purge_cut = dates[max(0, cut_i - PURGE)]
    train = data[data["trade_date"] <= purge_cut].copy()
    test = data[data["trade_date"] > train_cut].copy()
    if train.empty or test.empty:
        raise SystemExit("训练/留出切分为空")

    base_feats = _available(train, _feature_cols())
    micro_feats = _available(train, MICRO)
    micro_feats = [f for f in micro_feats
                   if f in test.columns and test[f].notna().mean() >= 0.5]
    miss_feats = [f"{f}_miss" for f in micro_feats]
    for f in micro_feats:
        train[f"{f}_miss"] = train[f].isna().astype(float)
        test[f"{f}_miss"] = test[f].isna().astype(float)
    feats_micro = base_feats + micro_feats + miss_feats

    y_test = test[label].map({s: i for i, s in enumerate(STAGES)}).to_numpy()
    y_train = train[label].map({s: i for i, s in enumerate(STAGES)}).to_numpy()
    # 校准集: 训练段最后 20% 日期
    train_dates = sorted(train["trade_date"].unique())
    cal_start = train_dates[-max(1, int(len(train_dates) * 0.2))]
    cal = train[train["trade_date"] >= cal_start]
    y_cal = cal[label].map({s: i for i, s in enumerate(STAGES)}).to_numpy()

    probs: Dict[str, np.ndarray] = {}
    candidates: Dict[str, Any] = {}

    def add(name: str, p_cal: np.ndarray, p_raw: np.ndarray,
            temperature: float, note: str) -> None:
        probs[name] = p_cal
        candidates[name] = {
            "note": note,
            "temperature": temperature,
            "holdout": _score(p_cal, y_test),
            "holdout_raw": _score(p_raw, y_test),
        }

    # 基线
    base_bundle = _fit("hgb", train, base_feats, label)
    p_base = _predict_proba(base_bundle, test)
    p_base_cal, t_base = _calibrate(_predict_proba(base_bundle, cal), y_cal, p_base)
    add("base", p_base_cal, p_base, t_base, "现行 f4 + 阶段")

    # 加微观特征
    micro_bundle = _fit("hgb", train, feats_micro, label)
    p_micro = _predict_proba(micro_bundle, test)
    p_micro_cal, t_micro = _calibrate(
        _predict_proba(micro_bundle, cal), y_cal, p_micro)
    add("base_micro", p_micro_cal, p_micro, t_micro,
        "f4 + 微观特征 + 缺失指示")

    # 残差: base 概率作为特征
    resid_bundle, _ = _fit_residual(train, feats_micro, label, base_bundle)
    p_resid = _predict_residual(resid_bundle, base_bundle, test, feats_micro)
    # 残差校准: 用训练末段, 但 base 概率由全量 base 产生
    cal_resid = cal.copy()
    p_cal_base = _predict_proba(base_bundle, cal_resid)
    for j, s in enumerate(STAGES):
        cal_resid[f"base_p_{s}"] = p_cal_base[:, j]
    p_resid_cal, t_resid = _calibrate(
        _predict_proba(resid_bundle, cal_resid), y_cal, p_resid)
    add("base_micro_residual", p_resid_cal, p_resid, t_resid,
        "f4 + 微观 + base OOF 概率残差")

    # 正则 logit 对照
    logit_bundle = _fit("logit", train, feats_micro, label)
    p_logit = _predict_proba(logit_bundle, test)
    p_logit_cal, t_logit = _calibrate(
        _predict_proba(logit_bundle, cal), y_cal, p_logit)
    add("base_micro_logit", p_logit_cal, p_logit, t_logit,
        "f4 + 微观, L2 逻辑回归")

    # 分组消融: 只跑 HGB, 看每组增量
    ablation: Dict[str, Any] = {}
    for group, gfeats in GROUPS.items():
        use = [f for f in gfeats if f in micro_feats]
        if not use:
            ablation[group] = {"skipped": "覆盖率或方差不足"}
            continue
        use_miss = [f"{f}_miss" for f in use]
        bundle = _fit("hgb", train, base_feats + use + use_miss, label)
        p = _predict_proba(bundle, test)
        p_c, t = _calibrate(_predict_proba(bundle, cal), y_cal, p)
        ablation[group] = {"features": use, "temperature": t,
                           "holdout": _score(p_c, y_test)}

    burst = _burst_label(test, START, END)
    downstream = _downstream(test, probs, burst)

    base_m = candidates["base"]["holdout"]
    best_name = min(candidates, key=lambda k: candidates[k]["holdout"]["log_loss"])
    best = candidates[best_name]["holdout"]
    gate_detail = {
        "best_candidate": best_name,
        "log_loss_not_worse": best["log_loss"] <= base_m["log_loss"],
        "brier_not_worse": best["brier"] <= base_m["brier"],
        "ece_not_worse": best["ece"] <= base_m["ece"],
        "top1_plus_0_005": best["top1"] >= base_m["top1"] + 0.005,
        "q3b_not_worse": (downstream[best_name]["Q3b"]["auc"] or 0)
                          >= (downstream["base"]["Q3b"]["auc"] or 0) - 0.005,
        "q4b_not_worse": (downstream[best_name]["Q4b"]["auc"] or 0)
                          >= (downstream["base"]["Q4b"]["auc"] or 0) - 0.005,
        "q5c_not_worse": (downstream[best_name]["Q5c_ignite"]["auc"] or 0)
                          >= (downstream["base"]["Q5c_ignite"]["auc"] or 0) - 0.005,
    }
    passed = all(gate_detail[k] for k in gate_detail if k != "best_candidate")

    payload = {
        "ok": True,
        "experiment": "M1 Q2 v2",
        "split": {
            "start": START, "end": END, "train_end": train_cut,
            "purge_cut": purge_cut, "holdout_start": str(test["trade_date"].min()),
            "purge_days": PURGE,
            "train_rows": int(len(train)), "test_rows": int(len(test)),
            "train_dates": int(train["trade_date"].nunique()),
            "test_dates": int(test["trade_date"].nunique()),
        },
        "features": {
            "base": base_feats,
            "micro": micro_feats,
            "micro_missing": miss_feats,
            "micro_dropped": [f for f in MICRO if f not in micro_feats],
        },
        "coverage": {
            f: {"train": round(float(train[f].notna().mean()), 4),
                "test": round(float(test[f].notna().mean()), 4)}
            for f in micro_feats
        },
        "label_dist": {
            "train": {k: round(float(v), 4) for k, v in
                      train[label].value_counts(normalize=True).items()},
            "test": {k: round(float(v), 4) for k, v in
                     test[label].value_counts(normalize=True).items()},
        },
        "candidates": candidates,
        "ablation": ablation,
        "downstream": downstream,
        "gate": {"passed": bool(passed), "checks": gate_detail},
        "conclusion": ("通过, 可进入影子模型" if passed
                       else "未通过, 保留现行 Q2 主口径"),
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2,
                              default=str), encoding="utf-8")
    print(json.dumps({
        "ok": True, "output": str(OUT), "split": payload["split"],
        "features": payload["features"],
        "candidates": {k: v["holdout"] for k, v in candidates.items()},
        "ablation": {k: v.get("holdout") for k, v in ablation.items()},
        "downstream": downstream,
        "gate": payload["gate"], "conclusion": payload["conclusion"],
    }, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
