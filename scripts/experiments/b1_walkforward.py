# -*- coding: utf-8 -*-
"""B1 smooth3 的月度滚动与 point-in-time 审计 (第三批).

口径:
- B1: clean 结构 = state_v2 stage; 趋势档 = S 3 日平滑后 70/40;
  B1 标签与实验 3.10 的 smooth3 完全一致 (直接复用 b1_stability)。
- baseline: state_v2 六阶段。
- Q2 目标: 未来 3 个交易日状态; Q3b/Q4b 用结构口径;
  Q5c 目标: 未来 3 日爆发, 特征只用 lhb_n_lag1。
- 按月滚动: 每月只用 test_start 之前、且留出 3 个交易日 purge 的数据训练。
- 同一月份, baseline 与 B1 使用同一批测试行; 结构目标相同。

输出 data/experiments/b1_walkforward/summary.json。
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

from dual_state_experiment import build_labels, load_panel
from full_stack_b1 import BASE_IDX, BASE_ORDER, _jsonable, base_stage, run_days
from b1_optimize import (_auc_metrics, _feature_base, _fit_predict,
                         _multi_metrics, _onehot)
from b1_stability import (B1_LABELS, _band_from_s, _base_of, _labels,
                          _fit_temperature, _temperature)
from services.rotation_ml import q5c_model as q5c
from services.rotation_ml import state_model as sm

OUT = Path("data/experiments/b1_walkforward")
START = "2026-01-26"
DATA_END = "2026-11-16"
OOS_START = "2026-09-07"
PURGE = 3
BANDS = ("weak", "mid", "strong")


def _month_start(dates: List[str], month: str) -> str:
    ds = [d for d in dates if d[:7] == month and d >= OOS_START]
    return min(ds)


def _train_end(dates: List[str], test_start: str) -> Tuple[str, int]:
    prior = [d for d in dates if d < test_start]
    if len(prior) <= PURGE:
        return prior[-1], 0
    return prior[-(PURGE + 1)], PURGE


def _features_b1(d: pd.DataFrame) -> List[str]:
    base = _feature_base(d)
    st = _onehot(d, "lbase", "s", BASE_ORDER)
    band = _onehot(d, "band", "band", BANDS)
    lab = _onehot(d, "lab", "b1", tuple(B1_LABELS))
    return base + st + band + lab + ["days", "match"]


def _features_base(d: pd.DataFrame) -> List[str]:
    base = _feature_base(d)
    st = _onehot(d, "lbase", "s", BASE_ORDER)
    return base + st + ["days"]


def _q2_month(tr: pd.DataFrame, te: pd.DataFrame, variant: str) -> Dict:
    tr = tr.copy()
    te = te.copy()
    if variant == "baseline":
        feats = _features_base(tr)
        _features_base(te)
        p_raw, cls = _fit_predict(tr, te, feats, "next_lab")
        p = np.zeros((len(te), len(BASE_ORDER)))
        for j, c in enumerate(cls):
            p[:, BASE_IDX[str(c)]] = p_raw[:, j]
        p = p / p.sum(axis=1, keepdims=True)
        y = te["next3"].map(BASE_IDX).to_numpy()
        return {
            "features": len(feats),
            "structure": _multi_metrics(y, p),
        }
    feats = _features_b1(tr)
    _features_b1(te)
    p_raw, cls = _fit_predict(tr, te, feats, "next_lab")
    p = np.zeros((len(te), len(B1_LABELS)))
    for j, c in enumerate(cls):
        p[:, B1_LABELS.index(str(c))] = p_raw[:, j]
    p = np.clip(p, 1e-12, 1.0)
    p = p / p.sum(axis=1, keepdims=True)
    p_struct = np.zeros((len(te), len(BASE_ORDER)))
    for lab in B1_LABELS:
        p_struct[:, BASE_IDX[_base_of(lab)]] += p[:, B1_LABELS.index(lab)]
    y_lab = te["next_lab"].map({l: i for i, l in enumerate(B1_LABELS)}).to_numpy()
    y_struct = te["next3"].map(BASE_IDX).to_numpy()
    return {
        "features": len(feats),
        "composite": _multi_metrics(y_lab, p),
        "structure": _multi_metrics(y_struct, p_struct),
        "p_lab": p,
        "p_struct": p_struct,
    }


def _structure_head(tr: pd.DataFrame, te: pd.DataFrame,
                    variant: str) -> np.ndarray:
    tr = tr.copy()
    te = te.copy()
    feats = _features_b1(tr) if variant == "b1" else _features_base(tr)
    if variant == "b1":
        _features_b1(te)
    else:
        _features_base(te)
    p_raw, cls = _fit_predict(tr, te, feats, "next_struct")
    p = np.zeros((len(te), len(BASE_ORDER)))
    for j, c in enumerate(cls):
        p[:, int(c)] = p_raw[:, j]
    return p / p.sum(axis=1, keepdims=True)


def _q2_target(d: pd.DataFrame, variant: str) -> pd.DataFrame:
    d = d.copy()
    d["next_struct"] = d["next3"].map(BASE_IDX)
    if variant == "b1":
        d["next_lab"] = d["b1_next3"]
    else:
        d["next_lab"] = d["next3"]
    return d


def _downstream(p3: np.ndarray, p4: np.ndarray, te: pd.DataFrame) -> Dict:
    m3 = (~te["lbase"].isin(["ferment", "advance", "climax"])).to_numpy()
    y3 = te["next3"].isin(["ferment", "advance"]).to_numpy()
    s3 = p3[:, [BASE_IDX["ferment"], BASE_IDX["advance"]]].sum(axis=1)
    m4 = (~te["lbase"].eq("ebb")).to_numpy()
    y4 = (te["next3"] == "ebb").to_numpy()
    s4 = p4[:, BASE_IDX["ebb"]]
    return {
        "q3b": _auc_metrics(y3[m3], s3[m3]),
        "q4b": _auc_metrics(y4[m4], s4[m4]),
    }


def _q5c_month(q: pd.DataFrame, test_start: str, month: str,
               variant: str, q_dates: List[str]) -> Dict:
    q = q.copy()
    if variant == "b1":
        q["lab"] = q["b1"]
        q["lbase"] = q["b1_base"]
        q["days"] = q["b1_days"]
    else:
        q["lab"] = q["stage"]
        q["lbase"] = q["stage"]
        q["days"] = q["stage_days"]
    q = q[q["stage"].isin(BASE_ORDER) & q["lbase"].isin(BASE_ORDER)].copy()
    tr_end, _ = _train_end(q_dates, test_start)
    if variant == "b1":
        oh = _onehot(q, "lab", "b1", tuple(B1_LABELS))
        feats = oh + ["days"]
    else:
        oh = _onehot(q, "lbase", "s", BASE_ORDER)
        feats = oh + ["days"]
    tier = pd.get_dummies(q["tier"].fillna("na"), prefix="tier", dtype=float)
    q = pd.concat([q, tier], axis=1)
    feats = feats + list(tier.columns) + list(q5c.MICRO)
    feats = [f for f in feats if f in q.columns]
    tr = q[q["trade_date"] <= tr_end]
    te = q[(q["trade_date"].str[:7] == month)
           & (q["trade_date"] >= test_start)]
    if tr.empty or te.empty:
        return {}
    p, _ = _fit_predict(tr, te, feats, "label", multi=False)
    out = _auc_metrics(te["label"].to_numpy(), p)
    out["features"] = len(feats)
    return out


def _calibration_temperature(d: pd.DataFrame, train_end: str) -> float:
    """用训练期最后 30 个交易日做校准集, 拟合温度; 不碰测试月."""
    dates = sorted(x for x in d["trade_date"].unique() if x <= train_end)
    cal_dates = set(dates[-30:])
    fit = d[(d["trade_date"] <= train_end)
            & (~d["trade_date"].isin(cal_dates))].copy()
    cal = d[d["trade_date"].isin(cal_dates)].copy()
    if fit.empty or cal.empty:
        return 1.0
    feats = _features_b1(fit)
    _features_b1(cal)
    p_raw, cls = _fit_predict(fit, cal, feats, "next_lab")
    p = np.zeros((len(cal), len(B1_LABELS)))
    for j, c in enumerate(cls):
        p[:, B1_LABELS.index(str(c))] = p_raw[:, j]
    p = np.clip(p, 1e-12, 1.0)
    p = p / p.sum(axis=1, keepdims=True)
    y = cal["next_lab"].map({l: i for i, l in enumerate(B1_LABELS)}).to_numpy()
    return _fit_temperature(p, y)


def _concat(parts: Dict[str, List[np.ndarray]], key: str) -> np.ndarray:
    return np.concatenate(parts[key]) if parts.get(key) else np.array([])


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
    g = panel.groupby("concept_code", sort=False)
    panel["b1_next3"] = g["b1"].shift(-3)

    print("building features...", flush=True)
    data = sm.build_dataset(START, DATA_END)
    cols = ["trade_date", "concept_code", "b1", "b1_base", "b1_days",
            "b1_match", "b1_next3", "band"]
    data = data.merge(panel[cols], on=["trade_date", "concept_code"],
                      how="left")
    data = data.sort_values(["concept_code", "trade_date"]).reset_index(drop=True)
    data["b1_days"] = pd.to_numeric(data["b1_days"], errors="coerce").fillna(1)
    data["b1_match"] = pd.to_numeric(data["b1_match"], errors="coerce").fillna(0)

    print("building q5c...", flush=True)
    qdata = q5c.build_dataset(q5c.TRAIN_START, q5c.END)
    qdata = qdata.merge(
        panel[["trade_date", "concept_code", "b1", "b1_base",
               "b1_days", "b1_match"]],
        on=["trade_date", "concept_code"], how="left")
    qdata["label"] = pd.to_numeric(qdata["label"], errors="coerce")
    qdata = qdata.dropna(subset=["label"]).copy()
    qdata["b1_days"] = pd.to_numeric(qdata["b1_days"], errors="coerce").fillna(1)
    qdata["b1_match"] = pd.to_numeric(qdata["b1_match"], errors="coerce").fillna(0)

    dates = sorted(data["trade_date"].unique())
    months = sorted({d[:7] for d in dates if d >= OOS_START})
    q_dates = sorted(qdata["trade_date"].unique())

    monthly: Dict[str, Dict] = {}
    audit_months: List[Dict] = []
    agg: Dict[str, Dict[str, List[np.ndarray]]] = {
        "baseline": {}, "b1": {},
    }
    for month in months:
        test_start = _month_start(dates, month)
        train_end, gap = _train_end(dates, test_start)
        audit_months.append({"month": month, "train_end": train_end,
                             "test_start": test_start, "gap_days": gap})
        print("month", month, "train_end", train_end, flush=True)
        monthly[month] = {}
        for variant in ("baseline", "b1"):
            if variant == "baseline":
                d = data.copy()
                d = d[d["stage"].isin(BASE_ORDER) & d["next3"].isin(sm.STAGES)]
                d["lbase"] = d["stage"]
                d["lab"] = d["stage"]
                d["days"] = pd.to_numeric(d["stage_days"], errors="coerce").fillna(1)
                d["match"] = 0.0
            else:
                d = data.copy()
                d = d[d["stage"].isin(BASE_ORDER)
                      & d["b1_base"].isin(BASE_ORDER)
                      & d["b1_next3"].isin(B1_LABELS)
                      & d["next3"].isin(sm.STAGES)]
                d["lbase"] = d["b1_base"]
                d["lab"] = d["b1"]
                d["days"] = d["b1_days"]
                d["match"] = d["b1_match"]
            d = _q2_target(d, variant)
            tr = d[d["trade_date"] <= train_end]
            te = d[(d["trade_date"].str[:7] == month)
                   & (d["trade_date"] >= test_start)]
            if tr.empty or te.empty:
                monthly[month][variant] = {}
                continue
            q2 = _q2_month(tr, te, variant)
            p_lab = q2.pop("p_lab") if "p_lab" in q2 else None
            p_struct = q2.pop("p_struct") if "p_struct" in q2 else None
            if variant == "b1":
                y_lab = te["next_lab"].map(
                    {l: i for i, l in enumerate(B1_LABELS)}).to_numpy()
                t = _calibration_temperature(d, train_end)
                q2["composite_calibrated"] = _multi_metrics(
                    y_lab, _temperature(p_lab, t))
                q2["temperature"] = t
            if variant == "b1":
                p3 = p_struct
                p4 = _structure_head(tr, te, variant)
            else:
                p3 = _structure_head(tr, te, variant)
                p4 = p3
            down = _downstream(p3, p4, te)
            q5 = _q5c_month(qdata, test_start, month, variant, q_dates)
            monthly[month][variant] = {
                "n_test": int(len(te)),
                "q2": q2,
                **down,
                "q5c": q5,
            }
            # 累积整体指标
            a = agg[variant]
            a.setdefault("y_struct", []).append(
                te["next3"].map(BASE_IDX).to_numpy())
            a.setdefault("p3", []).append(p3)
            a.setdefault("p4", []).append(p4)
            a.setdefault("te_lbase", []).append(te["lbase"].to_numpy())
            a.setdefault("te_next3", []).append(te["next3"].to_numpy())
            if variant == "b1":
                a.setdefault("y_lab", []).append(
                    te["next_lab"].map(
                        {l: i for i, l in enumerate(B1_LABELS)}).to_numpy())
                a.setdefault("p_lab", []).append(p_lab)
        print("  done", flush=True)

    overall: Dict[str, Dict] = {}
    for variant in ("baseline", "b1"):
        a = agg[variant]
        if not a.get("p3"):
            overall[variant] = {}
            continue
        y_struct = _concat(a, "y_struct")
        p3 = _concat(a, "p3")
        p4 = _concat(a, "p4")
        lbase = np.concatenate(a["te_lbase"])
        next3 = np.concatenate(a["te_next3"])
        m3 = ~np.isin(lbase, ["ferment", "advance", "climax"])
        y3 = np.isin(next3, ["ferment", "advance"])
        s3 = p3[:, [BASE_IDX["ferment"], BASE_IDX["advance"]]].sum(axis=1)
        m4 = lbase != "ebb"
        y4 = next3 == "ebb"
        s4 = p4[:, BASE_IDX["ebb"]]
        item = {
            "q2_structure": _multi_metrics(y_struct, p3),
            "q3b": _auc_metrics(y3[m3], s3[m3]),
            "q4b": _auc_metrics(y4[m4], s4[m4]),
        }
        if variant == "b1":
            item["q2_composite"] = _multi_metrics(
                _concat(a, "y_lab"), _concat(a, "p_lab"))
        overall[variant] = item

    # 口径审计
    sample = data.copy()
    sample["lbase"] = sample["b1_base"]
    sample["lab"] = sample["b1"]
    sample["days"] = sample["b1_days"]
    sample["match"] = sample["b1_match"]
    feat_sample = _features_b1(sample)
    forbidden = [f for f in feat_sample
                 if f.startswith(("fwd_", "next", "label", "target"))
                 or f == "lhb_n"]
    q_feats = list(q5c.MICRO)
    audit = {
        "horizon_days": 3,
        "purge_days": PURGE,
        "months": audit_months,
        "feature_forbidden": forbidden,
        "q5c_micro": q_feats,
        "q5c_uses_lag1": "lhb_n_lag1" in q_feats and "lhb_n" not in q_feats,
        "structure_same": True,
        "note": "baseline 与 B1 共用同一批测试行; 结构目标同为 state_v2 next3",
    }

    result = {
        "sample": {"rows": int(len(data)), "months": months},
        "audit": audit,
        "overall": overall,
        "monthly": monthly,
        "consistency": {
            "b1_trend": "S 3 日平滑 + 70/40 + trend_state 方向",
            "b1_labels": B1_LABELS,
            "q2_target": "未来 3 个交易日复合状态 / 六阶段",
            "q3b": "结构启动, 未来结构进入发酵或主升",
            "q4b": "结构退潮, 未来结构为退潮",
            "q5c": "未来 3 日爆发, 特征含 lhb_n_lag1",
            "q7_q8_q4c": "不消费阶段, 本实验不重训",
        },
    }
    with open(OUT / "summary.json", "w", encoding="utf-8") as f:
        json.dump(_jsonable(result), f, ensure_ascii=False, indent=1)
    print(json.dumps(_jsonable(result), ensure_ascii=False, indent=1)[:16000])


if __name__ == "__main__":
    main()
