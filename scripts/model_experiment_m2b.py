# -*- coding: utf-8 -*-
"""P3 M2b: Q3b v2 复跑 (覆盖语义 + 完整 Q2 分布 + offset 残差).

相对 M2 首跑的修正:
- 10 个微观特征全部保留, 用 no_touch/no_seal/no_lhb/no_block 区分事件缺失;
- 不再用 50% 覆盖率淘汰 first_seal_min/open_times_med/block_discount;
- 加入 Q2 完整六类分布、熵、top2 间隔;
- 加入 Q5b 档位/分数、Q0 市场状态、Q4a 风险;
- struct_ev 只在 2026-08-03 之后有值, 因此分两个窗口:
  * full: 2026-01-26 ~ 11-16, 不含 struct_ev;
  * strict: 2026-08-03 ~ 11-16, 含 struct_ev;
- 真正的残差 logit: 以 logit(n3) 为 offset, 只学增量;
- 3 折滚动切分, 不再单窗口。

产物: data/model_experiment_M2b.json
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Tuple

import numpy as np
import pandas as pd
from scipy.optimize import minimize
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.preprocessing import StandardScaler

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from services.rotation.rotation_core import execute_query  # noqa: E402
from model_experiment_m1b import (  # noqa: E402
    MICRO,
    Q0_REGIMES,
    Q5B_TIERS,
    _folds,
    _load_micro,
    _semantics,
    _signal,
)
from model_experiment_m2 import _auc, _monthly_top, _top  # noqa: E402

START = "2026-01-26"
END = "2026-11-16"
STRICT_START = "2026-08-03"
OUT = ROOT / "data" / "model_experiment_M2b.json"
STAGES = ("advance", "climax", "diverge", "ebb", "ferment", "ice")
STARTED = ("ferment", "advance")


def _panel(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, entity_key AS concept_code,
               stage, stage_days
        FROM trade_rotation_state_stage_v2
        WHERE state_version = 'state_v2' AND entity_type = 'concept'
          AND trade_date BETWEEN %s AND %s
        """, (start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    return df


def _q2_dist(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, concept_code,
               p_next3_advance, p_next3_climax, p_next3_diverge,
               p_next3_ebb, p_next3_ferment, p_next3_ice
        FROM rotation_state_card_daily
        WHERE trade_date BETWEEN %s AND %s
        """, (start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    cols = ["p_next3_advance", "p_next3_climax", "p_next3_diverge",
            "p_next3_ebb", "p_next3_ferment", "p_next3_ice"]
    for c in cols:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    p = df[cols].to_numpy(dtype=float)
    p = np.clip(p, 1e-9, 1.0)
    total = p / p.sum(axis=1, keepdims=True)
    df["q2_entropy"] = -np.sum(total * np.log(total), axis=1)
    srt = np.sort(total, axis=1)
    df["q2_top2_margin"] = srt[:, -1] - srt[:, -2]
    return df


def _stage_onehot(df: pd.DataFrame) -> List[str]:
    feats = ["stage_days"]
    for s in STAGES[:-1]:
        col = f"st_{s}"
        df[col] = (df["stage"] == s).astype(float)
        feats.append(col)
    return feats


def _layers(y: pd.Series, s: pd.Series) -> Dict[str, Any]:
    mask = y.notna() & s.notna()
    yv = y[mask].astype(int)
    sv = s[mask]
    try:
        bins = pd.qcut(sv.rank(method="first"), 5, labels=False,
                       duplicates="drop")
    except ValueError:
        return {"rates": [], "monotonic": None}
    rates = yv.groupby(bins).mean().tolist()
    return {"rates": [round(float(v), 4) for v in rates],
            "monotonic": all(rates[i] <= rates[i + 1]
                             for i in range(len(rates) - 1))}


def _fit_hgb(train: pd.DataFrame, feats: List[str],
             y: pd.Series) -> Dict[str, Any]:
    med = train[feats].median()
    model = HistGradientBoostingClassifier(
        max_iter=200, learning_rate=0.05, max_leaf_nodes=15,
        min_samples_leaf=20, l2_regularization=1.0, random_state=42)
    model.fit(train[feats].fillna(med), y.to_numpy())
    return {"kind": "hgb", "model": model, "median": med,
            "features": feats}


def _fit_logit(train: pd.DataFrame, feats: List[str],
               y: pd.Series) -> Dict[str, Any]:
    med = train[feats].median()
    sc = StandardScaler()
    model = LogisticRegression(C=0.5, max_iter=3000, solver="lbfgs")
    model.fit(sc.fit_transform(train[feats].fillna(med).fillna(0.0)),
              y.to_numpy())
    return {"kind": "logit", "model": model, "median": med,
            "scaler": sc, "features": feats}


def _predict(bundle: Dict[str, Any], df: pd.DataFrame) -> np.ndarray:
    x = df[bundle["features"]].fillna(bundle["median"])
    if bundle["kind"] == "logit":
        x = bundle["scaler"].transform(x.fillna(0.0))
    return bundle["model"].predict_proba(x)[:, 1]


def _fit_offset(train: pd.DataFrame, feats: List[str], y: pd.Series,
                offset: np.ndarray, alpha: float = 1.0) -> Dict[str, Any]:
    x = train[feats].apply(pd.to_numeric, errors="coerce")
    med = x.median()
    x = x.fillna(med).fillna(0.0).to_numpy(dtype=float)
    sc = StandardScaler()
    xs = sc.fit_transform(x)
    yv = y.to_numpy(dtype=float)
    off = np.asarray(offset, dtype=float)

    def obj(b):
        z = off + xs @ b
        nll = np.sum(yv * np.logaddexp(0.0, -z)
                     + (1.0 - yv) * np.logaddexp(0.0, z))
        return float(nll + 0.5 * alpha * np.sum(b * b))

    def grad(b):
        z = off + xs @ b
        p = 1.0 / (1.0 + np.exp(-z))
        return xs.T @ (p - yv) + alpha * b

    res = minimize(obj, np.zeros(xs.shape[1]), jac=grad,
                   method="L-BFGS-B", options={"maxiter": 500})
    return {"kind": "offset", "beta": res.x, "median": med, "scaler": sc,
            "features": feats, "ok": bool(res.success)}


def _predict_offset(bundle: Dict[str, Any], df: pd.DataFrame,
                    offset: np.ndarray) -> np.ndarray:
    x = df[bundle["features"]].apply(pd.to_numeric, errors="coerce")
    x = x.fillna(bundle["median"]).fillna(0.0).to_numpy(dtype=float)
    z = np.asarray(offset, dtype=float) + bundle["scaler"].transform(x) @ bundle["beta"]
    return 1.0 / (1.0 + np.exp(-z))


def _build_data(start: str, end: str) -> Tuple[pd.DataFrame, Dict[str, Any]]:
    df = _panel(start, end)
    if df.empty:
        return df, {}
    df = df.sort_values(["concept_code", "trade_date"]).reset_index(drop=True)
    g = df.groupby("concept_code", sort=False)["stage"]
    hit = None
    for h in (1, 2, 3):
        cur = g.shift(-h).isin(STARTED)
        hit = cur if hit is None else (hit | cur)
    df["label"] = hit.fillna(False).astype(int)
    df = df[~df["stage"].isin(STARTED)].reset_index(drop=True)
    df = df.merge(_signal("q3b_n3_start", start, end)
                  .rename(columns={"value": "n3_p"})
                  [["trade_date", "concept_code", "n3_p"]],
                  on=["trade_date", "concept_code"], how="left")
    df = df.merge(_signal("q3b_evidence_3d", start, end)
                  .rename(columns={"value": "struct_ev"})
                  [["trade_date", "concept_code", "struct_ev"]],
                  on=["trade_date", "concept_code"], how="left")
    df = df.merge(_load_micro(start, end),
                  on=["trade_date", "concept_code"], how="left")
    # 原始覆盖率必须在事件语义填充之前记录, 否则会被填成 100%
    raw_coverage = {f: round(float(df[f].notna().mean()), 4) for f in MICRO}
    _semantics(df)
    event_rates = {
        k: round(float(df[k].mean()), 4)
        for k in ("no_touch", "no_seal", "no_lhb", "no_block",
                  "no_margin", "micro_backfilled")
    }
    df = df.merge(_q2_dist(start, end),
                  on=["trade_date", "concept_code"], how="left")
    q5b = _signal("q5b_rule_day_strength", start, end).rename(
        columns={"value": "q5b_score", "value_text": "q5b_tier"})
    q0 = _signal("q0_xsec_market_regime", start, end).rename(
        columns={"value_text": "q0_regime"})
    q4a = _signal("q4a_risk_v2", start, end).rename(
        columns={"value": "q4a_risk"})
    df = df.merge(q5b[["trade_date", "concept_code",
                       "q5b_score", "q5b_tier"]],
                  on=["trade_date", "concept_code"], how="left")
    df = df.merge(q0[["trade_date", "concept_code", "q0_regime"]],
                  on=["trade_date", "concept_code"], how="left")
    df = df.merge(q4a[["trade_date", "concept_code", "q4a_risk"]],
                  on=["trade_date", "concept_code"], how="left")
    for t in Q5B_TIERS[:-1]:
        df[f"q5b_{t}"] = (df["q5b_tier"] == t).astype(float)
    for r in Q0_REGIMES[:-1]:
        df[f"q0_{r}"] = (df["q0_regime"] == r).astype(float)
    df["struct_available"] = df["struct_ev"].notna().astype(float)
    df["n3_logit"] = np.log(df["n3_p"].clip(1e-6, 1 - 1e-6)
                            / (1 - df["n3_p"].clip(1e-6, 1 - 1e-6)))
    df = df.dropna(subset=["n3_p", "label"]).reset_index(drop=True)
    return df, {"raw_coverage": raw_coverage, "event_rates": event_rates}


def _features(df: pd.DataFrame, include_struct: bool) -> Dict[str, List[str]]:
    stage = _stage_onehot(df)
    q2 = ["p_next3_advance", "p_next3_climax", "p_next3_diverge",
          "p_next3_ebb", "p_next3_ferment", "p_next3_ice",
          "q2_entropy", "q2_top2_margin"]
    micro = MICRO + ["touch_missing", "seal_missing", "no_touch",
                     "no_seal", "no_lhb", "no_block", "no_margin",
                     "micro_backfilled"]
    q5b = ["q5b_score"] + [f"q5b_{t}" for t in Q5B_TIERS[:-1]]
    q0 = [f"q0_{r}" for r in Q0_REGIMES[:-1]]
    extra = q2 + micro + q5b + q0 + ["q4a_risk"]
    if include_struct:
        extra += ["struct_ev", "struct_available"]
    # 全量: n3 作为普通特征; 残差: n3 只做 offset, 不进 X
    full = ["n3_p", "n3_logit"] + stage + extra
    residual = stage + extra
    def clean(cols):
        return [c for c in dict.fromkeys(cols)
                if c in df.columns and df[c].nunique(dropna=True) > 1]
    return {"full": clean(full), "residual": clean(residual)}


def _run_window(data: pd.DataFrame, tag: str,
                include_struct: bool) -> Dict[str, Any]:
    feats = _features(data, include_struct)
    dates = sorted(data["trade_date"].unique())
    oof: List[pd.DataFrame] = []
    folds: Dict[str, Any] = {}
    for fold, tr_dates, te_dates in _folds(dates):
        tr = data[data["trade_date"].isin(tr_dates)].copy()
        te = data[data["trade_date"].isin(te_dates)].copy()
        if tr.empty or te.empty or tr["label"].nunique() < 2:
            continue
        folds[str(fold)] = {
            "train_dates": len(tr_dates), "test_dates": len(te_dates),
            "train_rows": int(len(tr)), "test_rows": int(len(te)),
            "train_end": tr_dates[-1], "test_start": te_dates[0],
            "test_end": te_dates[-1],
        }
        out = te[["trade_date", "concept_code", "label", "n3_p"]].copy()
        out["fold"] = fold
        # 基线
        out["p_n3"] = te["n3_p"].to_numpy()
        # HGB / logit, 含 n3
        b_hgb = _fit_hgb(tr, feats["full"], tr["label"])
        out["p_hgb"] = _predict(b_hgb, te)
        b_logit = _fit_logit(tr, feats["full"], tr["label"])
        out["p_logit"] = _predict(b_logit, te)
        # 残差 logit: offset = logit(n3)
        b_off = _fit_offset(tr, feats["residual"], tr["label"],
                            tr["n3_logit"].to_numpy(), alpha=1.0)
        out["p_offset"] = _predict_offset(
            b_off, te, te["n3_logit"].to_numpy())
        oof.append(out)
    pooled = pd.concat(oof, ignore_index=True)
    results: Dict[str, Any] = {}
    for name in ("n3", "hgb", "logit", "offset"):
        col = f"p_{name}"
        results[name] = {
            "rows": int(len(pooled)),
            "auc": _auc(pooled["label"], pooled[col]),
            **_top(pooled["label"], pooled[col]),
            "layers": _layers(pooled["label"], pooled[col]),
            "monthly_top": _monthly_top(pooled, col),
        }
    best = max(("hgb", "logit", "offset"),
               key=lambda n: results[n]["auc"] or 0)
    base_auc = results["n3"]["auc"] or 0
    best_m = results[best]
    checks = {
        "best": best,
        "auc_ge_0_86": (best_m["auc"] or 0) >= 0.86,
        "top_ge_0_47": (best_m["top_precision"] or 0) >= 0.47,
        "monthly_min_ge_half_top": bool(
            best_m["monthly_top"] and best_m["top_precision"]
            and best_m["monthly_top"]["min"] >= 0.5 * best_m["top_precision"]),
        "beat_n3": (best_m["auc"] or 0) > base_auc,
    }
    return {
        "window": tag, "include_struct": include_struct,
        "features": {k: len(v) for k, v in feats.items()},
        "folds": folds, "results": results,
        "gate": {"passed": all(v for k, v in checks.items() if k != "best"),
                 "checks": checks},
    }


def main() -> None:
    full, coverage = _build_data(START, END)
    if full.empty:
        raise SystemExit("M2b 数据集为空")
    strict = full[full["trade_date"] >= STRICT_START].copy()
    out = {
        "ok": True, "experiment": "M2b Q3b v2 复跑",
        "split": {
            "full": {"start": START, "end": END,
                     "rows": int(len(full)),
                     "dates": int(full["trade_date"].nunique())},
            "strict": {"start": STRICT_START, "end": END,
                       "rows": int(len(strict)),
                       "dates": int(strict["trade_date"].nunique())},
        },
        "coverage": coverage,
        "full": _run_window(full, "full", include_struct=False),
        "strict": _run_window(strict, "strict", include_struct=True),
    }
    full_pass = out["full"]["gate"]["passed"]
    strict_pass = out["strict"]["gate"]["passed"]
    out["conclusion"] = (
        "full 或 strict 通过, 可进入 Q3b 影子模型"
        if (full_pass or strict_pass) else
        "两个窗口均未通过, Q3b 保留 n3 派生")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=2,
                              default=str), encoding="utf-8")
    print(json.dumps({
        "ok": True, "output": str(OUT), "split": out["split"],
        "coverage": out["coverage"],
        "full": out["full"], "strict": out["strict"],
        "conclusion": out["conclusion"],
    }, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
