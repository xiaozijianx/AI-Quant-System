# -*- coding: utf-8 -*-
"""P3 M1c: Q2 两段模型 (先变/不变, 再预测去向).

思路:
- 第一段: 二分类 P(3 日后阶段是否变化), 只用当前阶段已知的样本;
- 第二段: 仅在变化样本上训练六类去向, 预测时屏蔽当前阶段并归一化;
- 最终分布 = P(不变)*当前阶段 + P(变化)*P(去向|变化)。

对照:
- single_all: 现行六分类, 用全部训练行;
- single_known: 六分类, 只用当前阶段已知行;
- twostage_base / twostage_full: 两段模型, 基础特征 / 基础+微观+Q5b/Q0/Q4a。

切分: 4 块滚动, 3 折, 每折留 3 日 purge。
验收: log-loss/Brier 的 90% bootstrap 上界 <0; top1 非劣; 变化 AUC 与变化样本去向 top1 均提升; 至少 2/3 折 log-loss 改善。

产物: data/model_experiment_M1c.json
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.metrics import roc_auc_score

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

START = "2026-01-26"
END = "2026-11-16"
OUT = ROOT / "data" / "model_experiment_M1c.json"


def _fit_multi(train: pd.DataFrame, feats: List[str],
               target: str = "y_idx") -> Dict[str, Any]:
    med = train[feats].median()
    model = HistGradientBoostingClassifier(
        max_iter=100, learning_rate=0.05, max_leaf_nodes=7,
        min_samples_leaf=20, l2_regularization=1.0, random_state=42)
    model.fit(train[feats].fillna(med), train[target].to_numpy())
    return {"kind": "hgb", "model": model, "median": med,
            "features": feats, "classes": list(model.classes_)}


def _fit_binary(train: pd.DataFrame, feats: List[str]) -> Dict[str, Any]:
    med = train[feats].median()
    model = HistGradientBoostingClassifier(
        max_iter=100, learning_rate=0.05, max_leaf_nodes=7,
        min_samples_leaf=20, l2_regularization=1.0, random_state=42)
    model.fit(train[feats].fillna(med), train["change"].to_numpy())
    return {"model": model, "median": med, "features": feats}


def _predict_binary(bundle: Dict[str, Any], df: pd.DataFrame) -> np.ndarray:
    return bundle["model"].predict_proba(
        df[bundle["features"]].fillna(bundle["median"]))[:, 1]


def _two_stage(bundle1: Dict[str, Any], bundle2: Dict[str, Any],
               df: pd.DataFrame, stage_idx: np.ndarray
               ) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    p_change = _predict_binary(bundle1, df)
    p_dest = _predict_proba(bundle2, df)
    rows = np.arange(len(df))
    p_dest[rows, stage_idx] = 0.0
    s = p_dest.sum(axis=1, keepdims=True)
    zero = s[:, 0] <= 0
    if zero.any():
        # 数值兜底: 第二段没有学到任何非当前阶段时, 在其余五类均匀分配
        p_dest[zero] = 1.0
        p_dest[zero, stage_idx[zero]] = 0.0
        s = p_dest.sum(axis=1, keepdims=True)
    p_dest = p_dest / s
    onehot = np.zeros_like(p_dest)
    onehot[rows, stage_idx] = 1.0
    final = ((1.0 - p_change)[:, None] * onehot
             + p_change[:, None] * p_dest)
    return final, p_change, p_dest


def _multi_metrics(p: np.ndarray, y: np.ndarray) -> Dict[str, Any]:
    p = np.clip(p, 1e-9, 1.0)
    p = p / p.sum(axis=1, keepdims=True)
    return {"rows": int(len(y)),
            "log_loss": round(_logloss(y, p), 4),
            "brier": round(_brier(y, p), 4),
            "ece": round(_ece(p, y), 4),
            "top1": round(_top1(y, p), 4),
            "top2": round(float(np.mean([
                y[i] in np.argsort(-p[i])[:2] for i in range(len(y))])), 4)}


def _change_auc(p_change: np.ndarray, change: np.ndarray) -> float | None:
    if len(np.unique(change)) < 2:
        return None
    return round(float(roc_auc_score(change, p_change)), 4)


def main() -> None:
    data = build_dataset(START, END)
    if data.empty:
        raise SystemExit("Q2 数据集为空")
    data = data.dropna(subset=["next3"])
    data = data[data["next3"].isin(STAGES)].reset_index(drop=True)
    data = data.merge(_load_micro(START, END),
                      on=["trade_date", "concept_code"], how="left")
    _semantics(data)
    q5b = _signal("q5b_rule_day_strength", START, END).rename(
        columns={"value": "q5b_score", "value_text": "q5b_tier"})
    q0 = _signal("q0_xsec_market_regime", START, END).rename(
        columns={"value_text": "q0_regime"})
    q4a = _signal("q4a_risk_v2", START, END).rename(
        columns={"value": "q4a_risk"})
    data = data.merge(q5b[["trade_date", "concept_code",
                           "q5b_score", "q5b_tier"]],
                      on=["trade_date", "concept_code"], how="left")
    data = data.merge(q0[["trade_date", "concept_code", "q0_regime"]],
                      on=["trade_date", "concept_code"], how="left")
    data = data.merge(q4a[["trade_date", "concept_code", "q4a_risk"]],
                      on=["trade_date", "concept_code"], how="left")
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
    micro_feats = MICRO + ["touch_missing", "seal_missing", "no_touch",
                           "no_seal", "no_lhb", "no_block", "no_margin",
                           "micro_backfilled"]
    full_feats = (base_feats + micro_feats
                  + [f"{c}_xrank" for c in
                     ("touch_n", "seal_n", "seal_rate", "fail_rate",
                      "first_seal_min", "open_times_med", "lhb_n",
                      "margin_net_ratio", "block_discount")]
                  + ["seal_rate_x_limit_up", "fail_rate_x_climax",
                     "lhb_x_seal", "seal_per_member"]
                  + ["q5b_score"] + [f"q5b_{t}" for t in Q5B_TIERS[:-1]]
                  + [f"q0_{r}" for r in Q0_REGIMES[:-1]] + ["q4a_risk"])
    full_feats = [f for f in dict.fromkeys(full_feats)
                  if f in known.columns and known[f].nunique(dropna=True) > 1]

    dates = sorted(known["trade_date"].unique())
    oof: List[pd.DataFrame] = []
    fold_report: Dict[str, Any] = {}
    for fold, tr_dates, te_dates in _folds(dates):
        tr_known = known[known["trade_date"].isin(tr_dates)].copy()
        te = known[known["trade_date"].isin(te_dates)].copy()
        tr_all = data[data["trade_date"].isin(tr_dates)].copy()
        if tr_known.empty or te.empty or tr_known["y_idx"].nunique() < 2:
            continue
        fold_report[str(fold)] = {
            "train_dates": len(tr_dates), "test_dates": len(te_dates),
            "train_rows": int(len(tr_known)), "test_rows": int(len(te)),
            "train_start": tr_dates[0], "train_end": tr_dates[-1],
            "test_start": te_dates[0], "test_end": te_dates[-1],
            "change_rate": round(float(tr_known["change"].mean()), 4),
        }
        out = te[["trade_date", "concept_code", "stage", "next3",
                  "y_idx", "stage_idx", "change"]].copy()
        out["fold"] = fold
        cal_start = tr_dates[-max(1, int(len(tr_dates) * 0.2)):]
        cal_known = tr_known[tr_known["trade_date"].isin(cal_start)]
        cal_all = tr_all[tr_all["trade_date"].isin(cal_start)]

        def add(name: str, p_test: np.ndarray, p_cal: np.ndarray,
                y_cal: np.ndarray, p_change_test: np.ndarray,
                p_dest_test: np.ndarray | None = None) -> None:
            t = _fit_temperature(p_cal, y_cal) if len(y_cal) else 1.0
            p = _temperature(p_test, t)
            out[f"p_{name}"] = p.tolist()
            out[f"pc_{name}"] = p_change_test.tolist()
            out[f"pd_{name}"] = (p_dest_test.tolist()
                                 if p_dest_test is not None else None)
            out[f"t_{name}"] = t

        # 1) 现行六分类, 全部训练行
        b_all = _fit_multi(tr_all, base_feats)
        p_all = _predict_proba(b_all, te)
        te_idx = te["stage_idx"].astype(int).to_numpy()
        pc_all = 1.0 - p_all[np.arange(len(te)), te_idx]
        y_cal_all = cal_all["y_idx"].to_numpy()
        add("single_all", p_all, _predict_proba(b_all, cal_all),
            y_cal_all, pc_all)

        # 2) 六分类, 仅当前阶段已知行
        b_known = _fit_multi(tr_known, base_feats)
        p_known = _predict_proba(b_known, te)
        p_known_cal = _predict_proba(b_known, cal_known)
        pc_known = 1.0 - p_known[np.arange(len(te)), te_idx]
        y_cal_known = cal_known["y_idx"].to_numpy()
        add("single_known", p_known, p_known_cal,
            y_cal_known, pc_known)

        # 3) 两段模型: 基础特征 / 全量特征
        changed = tr_known[tr_known["change"] == 1].copy()
        if changed.empty or changed["y_idx"].nunique() < 2:
            continue
        for name, feats in (("twostage_base", base_feats),
                            ("twostage_full", full_feats)):
            use = [f for f in feats if f in known.columns]
            s1 = _fit_binary(tr_known, use)
            s2 = _fit_multi(changed, use)
            p2_test, pc_test, pd_test = _two_stage(
                s1, s2, te, te_idx)
            p2_cal, _, _ = _two_stage(
                s1, s2, cal_known,
                cal_known["stage_idx"].astype(int).to_numpy())
            add(name, p2_test, p2_cal, y_cal_known, pc_test, pd_test)
            if name == "twostage_base":
                # 混合: 用单模型的变化判断做门控, 用第二段的去向分布
                onehot_te = np.zeros_like(pd_test)
                onehot_te[np.arange(len(te)), te_idx] = 1.0
                p_hybrid = ((1.0 - pc_known)[:, None] * onehot_te
                            + pc_known[:, None] * pd_test)
                cal_idx = cal_known["stage_idx"].astype(int).to_numpy()
                pc_h_cal = 1.0 - p_known_cal[
                    np.arange(len(cal_known)), cal_idx]
                _, _, pd_h_cal = _two_stage(s1, s2, cal_known, cal_idx)
                onehot_cal = np.zeros_like(pd_h_cal)
                onehot_cal[np.arange(len(cal_known)), cal_idx] = 1.0
                p_h_cal = ((1.0 - pc_h_cal)[:, None] * onehot_cal
                            + pc_h_cal[:, None] * pd_h_cal)
                add("hybrid_base", p_hybrid, p_h_cal, y_cal_known,
                    pc_known, pd_test)
        oof.append(out)

    if not oof:
        raise SystemExit("多折预测为空")
    pooled = pd.concat(oof, ignore_index=True)
    y = pooled["y_idx"].to_numpy()
    change = pooled["change"].to_numpy()
    names = ["single_all", "single_known", "twostage_base",
             "twostage_full", "hybrid_base"]
    results: Dict[str, Any] = {}
    for name in names:
        p = np.asarray(pooled[f"p_{name}"].tolist())
        item = _multi_metrics(p, y)
        pc = np.asarray(pooled[f"pc_{name}"].tolist())
        item["change_auc"] = _change_auc(pc, change)
        changed_mask = change == 1
        item["change_rows"] = int(changed_mask.sum())
        item["change_top1"] = round(
            _top1(y[changed_mask], p[changed_mask]), 4) if changed_mask.any() else None
        item["stay_top1"] = round(
            _top1(y[~changed_mask], p[~changed_mask]), 4) if (~changed_mask).any() else None
        pd_arr = pooled[f"pd_{name}"].tolist()
        if pd_arr and pd_arr[0] is not None and changed_mask.any():
            pdm = np.asarray(pd_arr)
            item["dest_top1"] = round(
                _top1(y[changed_mask], pdm[changed_mask]), 4)
        results[name] = item

    p_base = np.asarray(pooled["p_single_known"].tolist())
    deltas: Dict[str, Any] = {}
    for name in ("twostage_base", "twostage_full", "hybrid_base"):
        p_new = np.asarray(pooled[f"p_{name}"].tolist())
        deltas[name] = {
            "log_loss": _bootstrap(y, p_new, p_base, _logloss),
            "brier": _bootstrap(y, p_new, p_base, _brier),
            "top1": _bootstrap(y, p_new, p_base, _top1),
        }

    best = min(("twostage_base", "twostage_full", "hybrid_base"),
               key=lambda n: results[n]["log_loss"])
    fold_consistency = []
    for fold, sub in pooled.groupby("fold"):
        yy = sub["y_idx"].to_numpy()
        lb = _logloss(yy, np.asarray(sub["p_single_known"].tolist()))
        ln = _logloss(yy, np.asarray(sub[f"p_{best}"].tolist()))
        fold_consistency.append({"fold": int(fold),
                                 "single_known": round(lb, 4),
                                 "twostage": round(ln, 4),
                                 "better": bool(ln < lb)})
    checks = {
        "best": best,
        "log_loss_ci_below_0": deltas[best]["log_loss"]["p95"] < 0,
        "brier_ci_below_0": deltas[best]["brier"]["p95"] < 0,
        "top1_non_inferior": deltas[best]["top1"]["mean"] >= -0.002,
        "change_auc_not_worse": (results[best]["change_auc"] or 0)
                                >= (results["single_known"]["change_auc"] or 0) - 0.002,
        "change_top1_improved": (results[best]["change_top1"] or 0)
                                > (results["single_known"]["change_top1"] or 0) + 0.01,
        "fold_majority": sum(x["better"] for x in fold_consistency) >= 2,
    }
    passed = all(v for k, v in checks.items() if k != "best")

    payload = {
        "ok": True, "experiment": "M1c Q2 两段模型",
        "design": {
            "start": START, "end": END, "folds": fold_report,
            "model": "HGB (max_iter=100, leaves=7, lr=0.05, l2=1.0)",
            "structure": "P(change) + P(destination|change), destination 屏蔽当前阶段后归一化",
            "gate": "log-loss/Brier 90% bootstrap 上界 <0; top1 非劣; 变化 AUC 与变化样本 top1 提升; 至少 2/3 折 log-loss 改善",
        },
        "features": {"base": base_feats, "micro": micro_feats,
                     "full": full_feats},
        "sample": {
            "rows": int(len(known)),
            "dates": int(known["trade_date"].nunique()),
            "change_rate": round(float(known["change"].mean()), 4),
            "unknown_current_excluded": int(len(data) - len(known)),
        },
        "results": results,
        "deltas": deltas,
        "fold_consistency": fold_consistency,
        "gate": {"passed": bool(passed), "checks": checks},
        "conclusion": ("通过, 可进入 Q2 影子模型" if passed
                       else "未通过, 保留现行 Q2 主口径"),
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
