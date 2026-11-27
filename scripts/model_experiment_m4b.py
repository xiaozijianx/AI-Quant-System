# -*- coding: utf-8 -*-
"""P3 M4b: Q4c 残差实验 (V2 logit 作 offset).

目的: 不重新训练一个完整分类器, 只测微观特征 (fail_rate/first_seal_min/
block_discount) 在 V2 概率之上有没有增量。
切分: 4 块滚动, 3 折, 5 日 purge。
验收: AUC 高于 V2 至少 0.005; 顶部不低; Brier 不退化; 月度稳定; 2/3 折改善。

产物: data/model_experiment_M4b.json
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from services.rotation.rotation_core import execute_query  # noqa: E402
from services.rotation_eval.event_eval import _load_close  # noqa: E402
from model_experiment_m1b import _load_micro, _semantics  # noqa: E402
from model_experiment_m2 import _auc, _monthly_top, _top  # noqa: E402
from model_experiment_m2b import _fit_offset, _predict_offset  # noqa: E402

START, END = "2026-01-26", "2026-11-16"
HORIZON = 5
THRESHOLD = -0.08
OUT = ROOT / "data" / "model_experiment_M4b.json"
STAGES = ("advance", "climax", "diverge", "ebb", "ferment", "ice")
Q5B_TIERS = ("burst", "rising", "steady", "fading", "dormant")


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


def _signal(key: str, col: str, start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, entity_code AS concept_code,
               value, value_text
        FROM rotation_signal_daily
        WHERE signal_key = %s AND trade_date BETWEEN %s AND %s
          AND status <> 'unavailable'
        """, (key, start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    if col in ("tier", "q5b_tier"):
        out = df[["trade_date", "concept_code", "value_text"]].copy()
        out = out.rename(columns={"value_text": col})
        return out
    df[col] = pd.to_numeric(df["value"], errors="coerce")
    return df[["trade_date", "concept_code", col]]


def _label(close: pd.DataFrame) -> pd.DataFrame:
    trough = (close.shift(-1).rolling(HORIZON, min_periods=1).min()
              .shift(-(HORIZON - 1)))
    dd = trough / close - 1.0
    flat = dd.stack().rename("dd").reset_index()
    flat.columns = ["trade_date", "concept_code", "dd"]
    flat["trade_date"] = flat["trade_date"].astype(str).str[:10]
    flat["concept_code"] = flat["concept_code"].astype(str)
    flat = flat.dropna(subset=["dd"])
    flat["label"] = (flat["dd"] <= THRESHOLD).astype(int)
    return flat[["trade_date", "concept_code", "label"]]


def _folds5(dates: List[str], blocks: int = 4, purge: int = 5):
    n = len(dates)
    bounds = [round(i * n / blocks) for i in range(blocks + 1)]
    for k in range(blocks - 1):
        tr = dates[:max(1, bounds[k + 1] - purge)]
        te = dates[bounds[k + 1]:bounds[k + 2]]
        if tr and te:
            yield k + 1, tr, te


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


def _brier(y, s):
    m = y.notna() & s.notna()
    return round(float(np.mean((s[m] - y[m]) ** 2)), 4)


def _ece(y, s):
    m = y.notna() & s.notna()
    yv, sv = y[m].to_numpy(), s[m].to_numpy()
    bins = {}
    for p, label in zip(sv, yv):
        b = min(9, int(p * 10))
        bins.setdefault(b, []).append((p, label))
    total = sum(len(v) for v in bins.values())
    return round(float(sum(len(v) / total * abs(np.mean([x[0] for x in v])
                                                - np.mean([x[1] for x in v]))
                          for v in bins.values())), 4)


def main() -> None:
    panel = _panel(START, END)
    close = _load_close(START, END)
    if panel.empty or close.empty:
        raise SystemExit("数据为空")
    df = panel.merge(_label(close), on=["trade_date", "concept_code"],
                     how="inner")
    df = df.merge(_signal("q4c_vol_crowd_5d", "v2", START, END),
                  on=["trade_date", "concept_code"], how="left")
    df = df.merge(_signal("q4a_risk_v2", "risk", START, END),
                  on=["trade_date", "concept_code"], how="left")
    df = df.merge(_load_micro(START, END),
                  on=["trade_date", "concept_code"], how="left")
    _semantics(df)
    q5b = _signal("q5b_rule_day_strength", "q5b_score", START, END)
    q5bt = _signal("q5b_rule_day_strength", "q5b_tier", START, END)
    df = df.merge(q5b, on=["trade_date", "concept_code"], how="left")
    df = df.merge(q5bt, on=["trade_date", "concept_code"], how="left")
    df = df.dropna(subset=["v2", "risk", "label"]).reset_index(drop=True)
    df["v2_logit"] = np.log(df["v2"].clip(1e-6, 1 - 1e-6)
                            / (1 - df["v2"].clip(1e-6, 1 - 1e-6)))
    for s in STAGES[:-1]:
        df[f"st_{s}"] = (df["stage"] == s).astype(float)
    for t in Q5B_TIERS[:-1]:
        df[f"q5b_{t}"] = (df["q5b_tier"] == t).astype(float)

    micro = ["fail_rate", "first_seal_min", "block_discount",
             "no_seal", "no_block", "no_lhb", "no_margin",
             "micro_backfilled"]
    stage = ["stage_days"] + [f"st_{s}" for s in STAGES[:-1]]
    q5b_feats = ["q5b_score"] + [f"q5b_{t}" for t in Q5B_TIERS[:-1]]
    variants = {
        "risk_only": ["risk"],
        "micro": ["risk"] + micro,
        "context": ["risk"] + micro + stage + q5b_feats,
    }
    dates = sorted(df["trade_date"].unique())
    oof = []
    folds = {}
    for fold, tr_dates, te_dates in _folds5(dates):
        tr = df[df["trade_date"].isin(tr_dates)]
        te = df[df["trade_date"].isin(te_dates)].copy()
        if tr.empty or te.empty or tr["label"].nunique() < 2:
            continue
        folds[str(fold)] = {"train_rows": int(len(tr)),
                            "test_rows": int(len(te)),
                            "train_end": tr_dates[-1],
                            "test_start": te_dates[0],
                            "test_end": te_dates[-1]}
        te["p_v2"] = te["v2"].to_numpy()
        for name, feats in variants.items():
            use = [f for f in feats if f in df.columns
                   and tr[f].nunique(dropna=True) > 1]
            b = _fit_offset(tr, use, tr["label"],
                            tr["v2_logit"].to_numpy(), alpha=1.0)
            te[f"p_{name}"] = _predict_offset(
                b, te, te["v2_logit"].to_numpy())
        te["fold"] = fold
        oof.append(te[["trade_date", "concept_code", "label", "fold",
                       "p_v2", "p_risk_only", "p_micro", "p_context"]])
    if not oof:
        raise SystemExit("多折预测为空")
    pooled = pd.concat(oof, ignore_index=True)
    results = {}
    for name in ("v2", "risk_only", "micro", "context"):
        col = f"p_{name}"
        results[name] = {
            "rows": int(pooled[col].notna().sum()),
            "auc": _auc(pooled["label"], pooled[col]),
            **_top(pooled["label"], pooled[col]),
            "layers": _layers(pooled["label"], pooled[col]),
            "monthly_top": _monthly_top(pooled, col),
            "brier": _brier(pooled["label"], pooled[col]),
            "ece": _ece(pooled["label"], pooled[col]),
        }
    best = max(("risk_only", "micro", "context"),
               key=lambda n: results[n]["auc"] or 0)
    v2 = results["v2"]
    fold_consistency = []
    for fold, sub in pooled.groupby("fold"):
        a = _auc(sub["label"], sub[f"p_{best}"]) or 0
        b = _auc(sub["label"], sub["p_v2"]) or 0
        fold_consistency.append({"fold": int(fold), "v2": round(b, 4),
                                 "best": round(a, 4),
                                 "better": bool(a > b)})
    checks = {
        "best": best,
        "auc_ge_v2_plus_0_005": (results[best]["auc"] or 0)
                               >= (v2["auc"] or 0) + 0.005,
        "top_not_worse": (results[best]["top_precision"] or 0)
                         >= (v2["top_precision"] or 0),
        "brier_not_worse": (results[best]["brier"] or 1)
                           <= (v2["brier"] or 1) + 0.001,
        "monthly_min_ge_half_top": bool(
            results[best]["monthly_top"] and results[best]["top_precision"]
            and results[best]["monthly_top"]["min"]
            >= 0.5 * results[best]["top_precision"]),
        "fold_majority": sum(x["better"] for x in fold_consistency) >= 2,
    }
    payload = {
        "ok": True, "experiment": "M4b Q4c 残差",
        "split": {"start": START, "end": END, "folds": folds},
        "rows": int(len(df)),
        "label_base": round(float(df["label"].mean()), 4),
        "variants": variants,
        "results": results,
        "fold_consistency": fold_consistency,
        "gate": {"passed": all(v for k, v in checks.items()
                               if k != "best"),
                 "checks": checks},
        "conclusion": ("通过, 微观增量可叠加到 Q4c V2"
                       if all(v for k, v in checks.items()
                              if k != "best")
                       else "未通过, Q4c 保留 V2"),
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2,
                              default=str), encoding="utf-8")
    print(json.dumps({
        "ok": True, "output": str(OUT), "split": payload["split"],
        "rows": payload["rows"], "label_base": payload["label_base"],
        "results": results, "fold_consistency": fold_consistency,
        "gate": payload["gate"], "conclusion": payload["conclusion"],
    }, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
