# -*- coding: utf-8 -*-
"""P3 M1e: Q2 变化门控模型对比 (LightGBM / XGBoost / HGB).

目标: 只预测 3 日后阶段是否变化, 看在单模型隐含变化 AUC 0.7642 之上还有没有增量。
做法:
- 同一份 3 折滚动切分;
- 每个模型在基础特征 / 全量特征上各训练一版;
- 变化门控 + 第二段去向模型组合成 hybrid, 与单模型同口径比较。

产物: data/model_experiment_M1e.json
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

import lightgbm as lgb
import numpy as np
import pandas as pd
import xgboost as xgb
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from services.rotation_ml.state_model import (  # noqa: E402
    STAGES,
    _feature_cols,
    _fit_temperature,
    _predict_proba,
    _temperature,
    build_dataset,
)
from model_experiment_m1b import (  # noqa: E402
    MICRO,
    Q0_REGIMES,
    Q5B_TIERS,
    _add_derived,
    _bootstrap,
    _brier,
    _ece,
    _folds,
    _load_micro,
    _logloss,
    _semantics,
    _signal,
    _top1,
)
from model_experiment_m1c import (  # noqa: E402
    _change_auc,
    _fit_binary,
    _fit_multi,
    _multi_metrics,
    _predict_binary,
)
from model_experiment_m1d import (  # noqa: E402
    _apply_platt,
    _choose_w,
    _finalize,
    _fit_platt,
    _mask_dest,
)

START = "2026-01-26"
END = "2026-11-16"
OUT = ROOT / "data" / "model_experiment_M1e.json"


def _fit_lgb(train: pd.DataFrame, feats: List[str]) -> Dict[str, Any]:
    num = train[feats].apply(pd.to_numeric, errors="coerce")
    med = num.median()
    model = lgb.LGBMClassifier(
        n_estimators=300, learning_rate=0.03, num_leaves=15,
        min_child_samples=30, subsample=0.8, colsample_bytree=0.8,
        reg_lambda=1.0, random_state=42, n_jobs=4, verbosity=-1)
    model.fit(num.fillna(med), train["change"].to_numpy())
    return {"kind": "lgb", "model": model, "median": med,
            "features": feats}


def _fit_xgb(train: pd.DataFrame, feats: List[str]) -> Dict[str, Any]:
    num = train[feats].apply(pd.to_numeric, errors="coerce")
    med = num.median()
    model = xgb.XGBClassifier(
        n_estimators=300, learning_rate=0.03, max_depth=4,
        min_child_weight=5, subsample=0.8, colsample_bytree=0.8,
        reg_lambda=1.0, random_state=42, n_jobs=4,
        eval_metric="logloss")
    model.fit(num.fillna(med), train["change"].to_numpy())
    return {"kind": "xgb", "model": model, "median": med,
            "features": feats}


def _predict_bin(bundle: Dict[str, Any], df: pd.DataFrame) -> np.ndarray:
    num = df[bundle["features"]].apply(pd.to_numeric, errors="coerce")
    return bundle["model"].predict_proba(
        num.fillna(bundle["median"]))[:, 1]


def _ece_binary(p: np.ndarray, y: np.ndarray) -> float:
    bins: Dict[int, List[Tuple[float, float]]] = {}
    for i in range(len(y)):
        b = min(9, int(p[i] * 10))
        bins.setdefault(b, []).append((p[i], float(y[i])))
    total = sum(len(v) for v in bins.values())
    return float(sum(len(v) / total * abs(np.mean([x[0] for x in v])
                                          - np.mean([x[1] for x in v]))
                     for v in bins.values()))


def _logloss_binary(y: np.ndarray, p: np.ndarray) -> float:
    p = np.clip(p, 1e-9, 1.0 - 1e-9)
    return float(-np.mean(y * np.log(p) + (1.0 - y) * np.log(1.0 - p)))


def _brier_binary(y: np.ndarray, p: np.ndarray) -> float:
    return float(np.mean((p - y) ** 2))


def _build_full_feats(base: List[str], df: pd.DataFrame) -> List[str]:
    micro = MICRO + ["touch_missing", "seal_missing", "no_touch",
                     "no_seal", "no_lhb", "no_block", "no_margin",
                     "micro_backfilled"]
    derived = [f"{c}_xrank" for c in
               ("touch_n", "seal_n", "seal_rate", "fail_rate",
                "first_seal_min", "open_times_med", "lhb_n",
                "margin_net_ratio", "block_discount")]
    derived += ["seal_rate_x_limit_up", "fail_rate_x_climax",
                "lhb_x_seal", "seal_per_member"]
    extra = (["q5b_score"] + [f"q5b_{t}" for t in Q5B_TIERS[:-1]]
             + [f"q0_{r}" for r in Q0_REGIMES[:-1]] + ["q4a_risk"])
    feats = list(dict.fromkeys(base + micro + derived + extra))
    return [f for f in feats if f in df.columns
            and df[f].nunique(dropna=True) > 1]


def main() -> None:
    data = build_dataset(START, END)
    if data.empty:
        raise SystemExit("Q2 数据集为空")
    data = data.dropna(subset=["next3"])
    data = data[data["next3"].isin(STAGES)].reset_index(drop=True)
    data = data.merge(_load_micro(START, END),
                      on=["trade_date", "concept_code"], how="left")
    _semantics(data)
    for key, col, text in (("q5b_rule_day_strength", "q5b_score", "q5b_tier"),
                           ("q0_xsec_market_regime", None, "q0_regime"),
                           ("q4a_risk_v2", "q4a_risk", None)):
        sig = _signal(key, START, END)
        keep = ["trade_date", "concept_code"]
        if col:
            sig = sig.rename(columns={"value": col})
            keep.append(col)
        if text:
            sig = sig.rename(columns={"value_text": text})
            keep.append(text)
        data = data.merge(sig[keep], on=["trade_date", "concept_code"],
                          how="left")
    for t in Q5B_TIERS[:-1]:
        data[f"q5b_{t}"] = (data["q5b_tier"] == t).astype(float)
    for r in Q0_REGIMES[:-1]:
        data[f"q0_{r}"] = (data["q0_regime"] == r).astype(float)
    data["y_idx"] = data["next3"].map({s: i for i, s in enumerate(STAGES)})
    data["stage_idx"] = data["stage"].map({s: i for i, s in enumerate(STAGES)})
    _add_derived(data)
    known = data[data["stage"].isin(STAGES)].copy()
    known["change"] = (known["next3"] != known["stage"]).astype(int)
    base_feats = _feature_cols()
    full_feats = _build_full_feats(base_feats, known)

    dates = sorted(known["trade_date"].unique())
    oof: List[pd.DataFrame] = []
    fold_report: Dict[str, Any] = {}
    gates = ("hgb_base", "hgb_full", "lgb_base", "lgb_full",
             "xgb_base", "xgb_full")
    for fold, tr_dates, te_dates in _folds(dates):
        tr = known[known["trade_date"].isin(tr_dates)].copy()
        te = known[known["trade_date"].isin(te_dates)].copy()
        if tr.empty or te.empty or tr["y_idx"].nunique() < 2:
            continue
        te_idx = te["stage_idx"].astype(int).to_numpy()
        fold_report[str(fold)] = {
            "train_dates": len(tr_dates), "test_dates": len(te_dates),
            "train_rows": int(len(tr)), "test_rows": int(len(te)),
            "change_rate": round(float(tr["change"].mean()), 4),
            "train_end": tr_dates[-1], "test_start": te_dates[0],
            "test_end": te_dates[-1],
        }
        cal_start = tr_dates[-max(1, int(len(tr_dates) * 0.2)):]
        cal = tr[tr["trade_date"].isin(cal_start)].copy()
        cal_idx = cal["stage_idx"].astype(int).to_numpy()
        changed = tr[tr["change"] == 1].copy()
        cal_changed = cal[cal["change"] == 1].copy()
        if changed.empty or cal_changed.empty:
            continue

        # 单模型: 变化门控与条件去向
        b_known = _fit_multi(tr, base_feats)
        p_known_te = _predict_proba(b_known, te)
        p_known_cal = _predict_proba(b_known, cal)
        pc_single_te = 1.0 - p_known_te[np.arange(len(te)), te_idx]
        pc_single_cal = 1.0 - p_known_cal[np.arange(len(cal)), cal_idx]
        pd_single_te = _mask_dest(p_known_te, te_idx)
        pd_single_cal = _mask_dest(p_known_cal, cal_idx)

        # 第二段去向模型
        s2 = _fit_multi(changed, base_feats)
        pd2_te = _mask_dest(_predict_proba(s2, te), te_idx)
        pd2_cal = _mask_dest(_predict_proba(s2, cal), cal_idx)
        pd2_cal_changed = _mask_dest(
            _predict_proba(s2, cal_changed),
            cal_changed["stage_idx"].astype(int).to_numpy())
        t_dest = (_fit_temperature(pd2_cal_changed,
                                   cal_changed["y_idx"].to_numpy())
                  if len(cal_changed) >= 50 else 1.0)
        pd2_te_adj = _temperature(pd2_te, t_dest)
        pd2_cal_adj = _temperature(pd2_cal, t_dest)

        onehot_te = np.zeros((len(te), len(STAGES)))
        onehot_te[np.arange(len(te)), te_idx] = 1.0
        onehot_cal = np.zeros((len(cal), len(STAGES)))
        onehot_cal[np.arange(len(cal)), cal_idx] = 1.0

        out = te[["trade_date", "concept_code", "stage", "next3",
                  "y_idx", "stage_idx", "change"]].copy()
        out["fold"] = fold
        t_single = _fit_temperature(p_known_cal, cal["y_idx"].to_numpy())
        out["p_single_known"] = _temperature(p_known_te, t_single).tolist()
        out["pc_single_known"] = pc_single_te.tolist()

        specs = {
            "hgb_base": (_fit_binary(tr, base_feats), base_feats),
            "hgb_full": (_fit_binary(tr, full_feats), full_feats),
            "lgb_base": (_fit_lgb(tr, base_feats), base_feats),
            "lgb_full": (_fit_lgb(tr, full_feats), full_feats),
            "xgb_base": (_fit_xgb(tr, base_feats), base_feats),
            "xgb_full": (_fit_xgb(tr, full_feats), full_feats),
        }
        for name, (bundle, feats) in specs.items():
            pc_te = _predict_bin(bundle, te)
            pc_cal = _predict_bin(bundle, cal)
            out[f"pc_{name}"] = pc_te.tolist()
            # hybrid: 门控 Platt + 去向温度 + 融合权重
            platt = _fit_platt(pc_cal, cal["change"].to_numpy())
            pc_te_adj = _apply_platt(platt, pc_te)
            pc_cal_adj = _apply_platt(platt, pc_cal)
            w = _choose_w(pc_cal_adj, pd2_cal_adj, pd_single_cal,
                          onehot_cal, cal["y_idx"].to_numpy())
            p_te = _finalize(pc_te_adj,
                             w * pd2_te_adj + (1.0 - w) * pd_single_te,
                             onehot_te)
            p_cal = _finalize(pc_cal_adj,
                              w * pd2_cal_adj + (1.0 - w) * pd_single_cal,
                              onehot_cal)
            t_final = _fit_temperature(p_cal, cal["y_idx"].to_numpy())
            out[f"p_hybrid_{name}"] = _temperature(p_te, t_final).tolist()
            out[f"w_{name}"] = w
        oof.append(out)

    if not oof:
        raise SystemExit("多折预测为空")
    pooled = pd.concat(oof, ignore_index=True)
    y = pooled["y_idx"].to_numpy()
    change = pooled["change"].to_numpy()
    changed_mask = change == 1

    single = {
        "rows": int(len(y)),
        **_multi_metrics(np.asarray(pooled["p_single_known"].tolist()), y),
        "change_auc": _change_auc(
            np.asarray(pooled["pc_single_known"].tolist()), change),
        "change_top1": round(_top1(
            y[changed_mask],
            np.asarray(pooled["p_single_known"].tolist())[changed_mask]), 4),
    }
    gates_out: Dict[str, Any] = {}
    for name in gates:
        pc = np.asarray(pooled[f"pc_{name}"].tolist())
        gate_metrics = {
            "change_auc": _change_auc(pc, change),
            "brier": round(_brier_binary(change, pc), 4),
            "ece": round(_ece_binary(pc, change), 4),
            "log_loss": round(_logloss_binary(change, pc), 6),
        }
        p = np.asarray(pooled[f"p_hybrid_{name}"].tolist())
        gates_out[name] = {
            "gate": gate_metrics,
            "hybrid": {**_multi_metrics(p, y),
                       "change_top1": round(_top1(
                           y[changed_mask], p[changed_mask]), 4)},
            "blend_w": round(float(pooled[f"w_{name}"].iloc[0]), 4),
        }

    best_gate = max(gates, key=lambda n: gates_out[n]["gate"]["change_auc"] or 0)
    p_best = np.asarray(pooled[f"p_hybrid_{best_gate}"].tolist())
    p_single = np.asarray(pooled["p_single_known"].tolist())
    deltas = {
        "log_loss": _bootstrap(y, p_best, p_single, _logloss),
        "brier": _bootstrap(y, p_best, p_single, _brier),
        "top1": _bootstrap(y, p_best, p_single, _top1),
    }
    fold_consistency = []
    for fold, sub in pooled.groupby("fold"):
        yy = sub["y_idx"].to_numpy()
        lb = _logloss(yy, np.asarray(sub["p_single_known"].tolist()))
        ln = _logloss(yy, np.asarray(sub[f"p_hybrid_{best_gate}"].tolist()))
        fold_consistency.append({"fold": int(fold),
                                 "single_known": round(lb, 4),
                                 "hybrid": round(ln, 4),
                                 "better": bool(ln < lb)})
    checks = {
        "best_gate": best_gate,
        "gate_auc_improved": (gates_out[best_gate]["gate"]["change_auc"] or 0)
                             >= (single["change_auc"] or 0) + 0.01,
        "log_loss_ci_below_0": deltas["log_loss"]["p95"] < 0,
        "brier_ci_below_0": deltas["brier"]["p95"] < 0,
        "top1_non_inferior": deltas["top1"]["mean"] >= -0.002,
        "change_top1_improved": (gates_out[best_gate]["hybrid"]["change_top1"] or 0)
                                > (single["change_top1"] or 0) + 0.01,
        "fold_majority": sum(x["better"] for x in fold_consistency) >= 2,
    }
    passed = all(v for k, v in checks.items() if k != "best_gate")

    payload = {
        "ok": True, "experiment": "M1e Q2 变化门控模型对比",
        "design": {
            "start": START, "end": END, "folds": fold_report,
            "models": {
                "hgb": "HGB (max_iter=100, leaves=7, lr=0.05, l2=1.0)",
                "lgb": "LGBM (300, lr=0.03, leaves=15, min_child=30, subsample=0.8, colsample=0.8, lambda=1)",
                "xgb": "XGB (300, lr=0.03, depth=4, min_child_weight=5, subsample=0.8, colsample=0.8, lambda=1)",
            },
            "gate": "变化 AUC 至少比单模型 0.7642 高 0.01; hybrid log-loss/Brier 90% 上界 <0; top1 非劣; 变化样本 top1 +1pp; 2/3 折改善",
        },
        "features": {"base": len(base_feats), "full": len(full_feats)},
        "sample": {
            "rows": int(len(known)),
            "dates": int(known["trade_date"].nunique()),
            "change_rate": round(float(known["change"].mean()), 4),
        },
        "single": single,
        "gates": gates_out,
        "deltas_vs_single": deltas,
        "fold_consistency": fold_consistency,
        "gate": {"passed": bool(passed), "checks": checks},
        "conclusion": ("通过, 可进入 Q2 影子模型" if passed
                       else "未通过, Q2 保留现行主口径"),
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2,
                              default=str), encoding="utf-8")
    print(json.dumps({
        "ok": True, "output": str(OUT), "design": payload["design"],
        "sample": payload["sample"], "single": single,
        "gates": gates_out, "deltas_vs_single": deltas,
        "fold_consistency": fold_consistency, "gate": payload["gate"],
        "conclusion": payload["conclusion"],
    }, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
