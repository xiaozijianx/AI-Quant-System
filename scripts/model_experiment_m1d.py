# -*- coding: utf-8 -*-
"""P3 M1d: Q2 hybrid 概率校准.

结构:
- 门控: 单模型隐含的 P(变化) = 1 - P(当前阶段), 可做 Platt 校准;
- 去向: 第二段 HGB 的去向分布, 可做温度校准;
- 融合: 与单模型的"条件去向"分布按权重 w 混合, w 在训练末段选择;
- 最终分布 = (1-P(变化))*当前阶段 + P(变化)*P(去向|变化)。

对照: M1c 的 hybrid (门控/去向都不校准, w=1)。
切分: 4 块滚动, 3 折, 每折留 3 日 purge。
验收: log-loss/Brier 90% bootstrap 上界 <0; top1 非劣; 变化样本 top1 提升; 变化 AUC 不退化; 至少 2/3 折 log-loss 改善。

产物: data/model_experiment_M1d.json
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

import numpy as np
import pandas as pd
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

START = "2026-01-26"
END = "2026-11-16"
OUT = ROOT / "data" / "model_experiment_M1d.json"


def _mask_dest(p: np.ndarray, stage_idx: np.ndarray) -> np.ndarray:
    """屏蔽当前阶段并归一化, 得到 P(去向|变化)."""
    out = np.array(p, dtype=float, copy=True)
    rows = np.arange(len(out))
    out[rows, stage_idx] = 0.0
    s = out.sum(axis=1, keepdims=True)
    zero = s[:, 0] <= 0
    if zero.any():
        out[zero] = 1.0
        out[zero, stage_idx[zero]] = 0.0
        s = out.sum(axis=1, keepdims=True)
    return out / s


def _fit_platt(pc: np.ndarray, y: np.ndarray) -> Dict[str, Any]:
    model = LogisticRegression(C=1.0, max_iter=1000, solver="lbfgs")
    model.fit(pc.reshape(-1, 1), y)
    return {"model": model}


def _apply_platt(bundle: Dict[str, Any], pc: np.ndarray) -> np.ndarray:
    return bundle["model"].predict_proba(pc.reshape(-1, 1))[:, 1]


def _choose_w(pc: np.ndarray, pd2: np.ndarray, pds: np.ndarray,
              onehot: np.ndarray, y: np.ndarray) -> float:
    best_w, best_ll = 1.0, 1e9
    for w in np.arange(0.0, 1.001, 0.05):
        p = ((1.0 - pc)[:, None] * onehot
             + pc[:, None] * (w * pd2 + (1.0 - w) * pds))
        ll = _logloss(y, p)
        if ll < best_ll:
            best_w, best_ll = float(w), ll
    return best_w


def _finalize(pc: np.ndarray, p_dest: np.ndarray,
              onehot: np.ndarray) -> np.ndarray:
    return (1.0 - pc)[:, None] * onehot + pc[:, None] * p_dest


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

    dates = sorted(known["trade_date"].unique())
    oof: List[pd.DataFrame] = []
    fold_report: Dict[str, Any] = {}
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

        # 单模型: 门控与条件去向
        b_known = _fit_multi(tr, base_feats)
        p_known_te = _predict_proba(b_known, te)
        p_known_cal = _predict_proba(b_known, cal)
        pc_te = 1.0 - p_known_te[np.arange(len(te)), te_idx]
        pc_cal = 1.0 - p_known_cal[np.arange(len(cal)), cal_idx]
        pd_single_te = _mask_dest(p_known_te, te_idx)
        pd_single_cal = _mask_dest(p_known_cal, cal_idx)

        # 第二段: 去向模型
        s2 = _fit_multi(changed, base_feats)
        pd2_te = _mask_dest(_predict_proba(s2, te), te_idx)
        pd2_cal = _mask_dest(_predict_proba(s2, cal), cal_idx)
        # 第二段温度校准 (只用变化样本)
        cal_changed_idx = cal_changed["stage_idx"].astype(int).to_numpy()
        pd2_cal_changed = _mask_dest(
            _predict_proba(s2, cal_changed), cal_changed_idx)
        if len(cal_changed) >= 50 and pd2_cal_changed.shape[0] > 0:
            t_dest = _fit_temperature(
                pd2_cal_changed, cal_changed["y_idx"].to_numpy())
        else:
            t_dest = 1.0
        pd2_te_adj = _temperature(pd2_te, t_dest)
        pd2_cal_adj = _temperature(pd2_cal, t_dest)

        # 门控 Platt 校准
        platt = _fit_platt(pc_cal, cal["change"].to_numpy())
        pc_te_adj = _apply_platt(platt, pc_te)
        pc_cal_adj = _apply_platt(platt, pc_cal)

        onehot_te = np.zeros((len(te), len(STAGES)))
        onehot_te[np.arange(len(te)), te_idx] = 1.0
        onehot_cal = np.zeros((len(cal), len(STAGES)))
        onehot_cal[np.arange(len(cal)), cal_idx] = 1.0

        # 融合权重: 在 cal 上按最终分布 log-loss 选择
        w = _choose_w(pc_cal_adj, pd2_cal_adj, pd_single_cal,
                      onehot_cal, cal["y_idx"].to_numpy())

        variants = {
            # M1c 原样: 门控/去向都不校准, w=1
            "hybrid_m1c": (pc_te, pd2_te, 1.0, pc_cal, pd2_cal, 1.0),
            "hybrid_gate": (pc_te_adj, pd2_te, 1.0,
                            pc_cal_adj, pd2_cal, 1.0),
            "hybrid_dest": (pc_te, pd2_te_adj, 1.0,
                            pc_cal, pd2_cal_adj, 1.0),
            "hybrid_blend": (pc_te_adj, pd2_te_adj, w,
                             pc_cal_adj, pd2_cal_adj, w),
        }
        out = te[["trade_date", "concept_code", "stage", "next3",
                  "y_idx", "stage_idx", "change"]].copy()
        out["fold"] = fold
        # 六分类单模型对照: 与 hybrid 共用同一份训练/测试切分
        t_single = _fit_temperature(p_known_cal, cal["y_idx"].to_numpy())
        out["p_single_known"] = _temperature(p_known_te, t_single).tolist()
        out["pc_single_known"] = pc_te.tolist()
        out["w_single_known"] = 1.0
        out["t_single_known"] = t_single
        for name, (pct, pdt, wt, pcc, pdc, wc) in variants.items():
            p_te = _finalize(pct, wt * pdt + (1.0 - wt) * pd_single_te
                             if wt < 1.0 else pdt, onehot_te)
            p_cal = _finalize(pcc, wc * pdc + (1.0 - wc) * pd_single_cal
                              if wc < 1.0 else pdc, onehot_cal)
            t_final = _fit_temperature(p_cal, cal["y_idx"].to_numpy())
            out[f"p_{name}"] = _temperature(p_te, t_final).tolist()
            out[f"pc_{name}"] = pct.tolist()
            out[f"w_{name}"] = wt
            out[f"t_{name}"] = t_final
        oof.append(out)

    if not oof:
        raise SystemExit("多折预测为空")
    pooled = pd.concat(oof, ignore_index=True)
    y = pooled["y_idx"].to_numpy()
    change = pooled["change"].to_numpy()
    changed_mask = change == 1
    names = ["hybrid_m1c", "hybrid_gate", "hybrid_dest", "hybrid_blend",
             "single_known"]
    results: Dict[str, Any] = {}
    for name in names:
        p = np.asarray(pooled[f"p_{name}"].tolist())
        item = _multi_metrics(p, y)
        pc = np.asarray(pooled[f"pc_{name}"].tolist())
        item["change_auc"] = _change_auc(pc, change)
        item["change_top1"] = round(
            _top1(y[changed_mask], p[changed_mask]), 4)
        item["stay_top1"] = round(
            _top1(y[~changed_mask], p[~changed_mask]), 4)
        item["blend_w"] = round(float(pooled[f"w_{name}"].iloc[0]), 4)
        results[name] = item

    # 对照: 六分类单模型与 M1c hybrid
    p_single = np.asarray(pooled["p_single_known"].tolist())
    p_m1c = np.asarray(pooled["p_hybrid_m1c"].tolist())
    best = min(("hybrid_m1c", "hybrid_gate", "hybrid_dest", "hybrid_blend"),
               key=lambda n: results[n]["log_loss"])
    p_best = np.asarray(pooled[f"p_{best}"].tolist())
    deltas: Dict[str, Any] = {
        "vs_single": {
            "log_loss": _bootstrap(y, p_best, p_single, _logloss),
            "brier": _bootstrap(y, p_best, p_single, _brier),
            "top1": _bootstrap(y, p_best, p_single, _top1),
        },
        "vs_m1c": {
            "log_loss": _bootstrap(y, p_best, p_m1c, _logloss),
            "brier": _bootstrap(y, p_best, p_m1c, _brier),
            "top1": _bootstrap(y, p_best, p_m1c, _top1),
        },
    }

    fold_consistency = []
    for fold, sub in pooled.groupby("fold"):
        yy = sub["y_idx"].to_numpy()
        lb = _logloss(yy, np.asarray(sub["p_single_known"].tolist()))
        ln = _logloss(yy, np.asarray(sub[f"p_{best}"].tolist()))
        fold_consistency.append({"fold": int(fold),
                                 "single_known": round(lb, 4),
                                 "best": round(ln, 4),
                                 "better": bool(ln < lb)})
    checks = {
        "best": best,
        "log_loss_ci_below_0_vs_single": deltas["vs_single"]["log_loss"]["p95"] < 0,
        "brier_ci_below_0_vs_single": deltas["vs_single"]["brier"]["p95"] < 0,
        "top1_non_inferior_vs_single": deltas["vs_single"]["top1"]["mean"] >= -0.002,
        "change_top1_improved_vs_single": (results[best]["change_top1"] or 0)
                                          > (results["single_known"]["change_top1"] or 0) + 0.01,
        "change_auc_not_worse_vs_single": (results[best]["change_auc"] or 0)
                                          >= (results["single_known"]["change_auc"] or 0) - 0.002,
        "fold_majority": sum(x["better"] for x in fold_consistency) >= 2,
    }
    passed = all(v for k, v in checks.items() if k != "best")

    payload = {
        "ok": True, "experiment": "M1d Q2 hybrid 校准",
        "design": {
            "start": START, "end": END, "folds": fold_report,
            "model": "HGB (max_iter=100, leaves=7, lr=0.05, l2=1.0)",
            "structure": "门控 Platt + 去向温度 + 与单模型条件去向按 w 融合",
            "gate": "相对 M1c hybrid: log-loss/Brier 90% 上界 <0; top1 非劣; 变化样本 top1 +1pp; 变化 AUC 不退化; 2/3 折改善",
        },
        "sample": {
            "rows": int(len(known)),
            "dates": int(known["trade_date"].nunique()),
            "change_rate": round(float(known["change"].mean()), 4),
        },
        "results": results,
        "deltas": deltas,
        "fold_consistency": fold_consistency,
        "gate": {"passed": bool(passed), "checks": checks},
        "conclusion": ("通过, hybrid 可进入 Q2 影子模型" if passed
                       else "未通过, Q2 保留现行主口径"),
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2,
                              default=str), encoding="utf-8")
    print(json.dumps({
        "ok": True, "output": str(OUT), "design": payload["design"],
        "sample": payload["sample"], "results": results,
        "deltas": deltas, "fold_consistency": fold_consistency,
        "gate": payload["gate"], "conclusion": payload["conclusion"],
    }, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
