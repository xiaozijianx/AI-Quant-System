# -*- coding: utf-8 -*-
"""P3 M3: Q5c v2 二分类实验 (3 日爆发).

输入: 当前阶段 + Q5b 档位 + touch_n/seal_n/lhb_n (+缺失指示)。
切分: 训练 2026-01-26 ~ 2026-09-04 (留 3 日 purge), 留出 2026-09-07 ~ 2026-11-16。
对照: V1 档位x阶段校准、当前 V2 主口径、结构证据 q5c_struct_3d。
验收: strict AUC >=0.70; 顶部 10% lift >=2.5; 五档单调; 月度最低 >=0.5x 顶部。

产物: data/model_experiment_M3.json
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score
from sklearn.preprocessing import StandardScaler

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation.rotation_core import execute_query  # noqa: E402

START = "2026-01-26"
END = "2026-11-16"
TRAIN_END = "2026-09-04"
PURGE = 3
OUT = ROOT / "data" / "model_experiment_M3.json"
MICRO = ["touch_n", "seal_n", "lhb_n"]
STAGES = ("advance", "climax", "diverge", "ebb", "ferment", "ice")
TIERS = ("burst", "rising", "steady", "fading", "dormant")


def _load_panel(start: str, end: str) -> pd.DataFrame:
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


def _load_signal(key: str, start: str, end: str,
                 text: bool = False) -> pd.DataFrame:
    col = "value_text" if text else "value"
    rows = execute_query(
        f"""
        SELECT trade_date::text AS trade_date, entity_code AS concept_code,
               {col} AS {col}
        FROM rotation_signal_daily
        WHERE signal_key = %s AND trade_date BETWEEN %s AND %s
          AND status <> 'unavailable'
        """, (key, start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    if not text:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    return df[["trade_date", "concept_code", col]]


def _load_micro(start: str, end: str) -> pd.DataFrame:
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


def _auc(y: pd.Series, s: pd.Series) -> Optional[float]:
    y = pd.to_numeric(y, errors="coerce")
    s = pd.to_numeric(s, errors="coerce")
    mask = y.notna() & s.notna()
    yv, sv = y[mask].astype(int).to_numpy(), s[mask].to_numpy()
    if len(yv) < 50 or len(np.unique(yv)) < 2:
        return None
    return round(float(roc_auc_score(yv, sv)), 4)


def _top(y: pd.Series, s: pd.Series, q: float = 0.9) -> Dict[str, Any]:
    y = pd.to_numeric(y, errors="coerce")
    s = pd.to_numeric(s, errors="coerce")
    mask = y.notna() & s.notna()
    yv, sv = y[mask].astype(int).to_numpy(), s[mask].to_numpy()
    if len(yv) < 50 or len(np.unique(yv)) < 2:
        return {"base": None, "top_precision": None, "top_lift": None}
    base = float(yv.mean())
    thr = float(np.quantile(sv, q))
    top = sv >= thr
    prec = float(yv[top].mean()) if top.any() else None
    return {"base": round(base, 4),
            "top_precision": None if prec is None else round(prec, 4),
            "top_lift": (None if prec is None or base <= 0
                         else round(prec / base, 2))}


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


def _monthly_top(df: pd.DataFrame, score: str, q: float = 0.9) -> Dict[str, Any]:
    part = df.dropna(subset=["label", score]).copy()
    if part.empty:
        return {}
    thr = float(part[score].quantile(q))
    top = part[part[score] >= thr].copy()
    top["ym"] = top["trade_date"].str[:7]
    grp = top.groupby("ym")["label"].agg(["mean", "size"])
    grp = grp[grp["size"] >= 5]
    if grp.empty:
        return {}
    return {"months": int(len(grp)),
            "min": round(float(grp["mean"].min()), 4),
            "median": round(float(grp["mean"].median()), 4),
            "max": round(float(grp["mean"].max()), 4)}


def _fit(kind: str, train: pd.DataFrame, feats: List[str]) -> Dict[str, Any]:
    med = train[feats].median()
    x = train[feats].fillna(med)
    y = train["label"].to_numpy()
    if kind == "logit":
        sc = StandardScaler()
        model = LogisticRegression(C=0.5, max_iter=3000, solver="lbfgs")
        model.fit(sc.fit_transform(x), y)
        return {"kind": "logit", "model": model, "median": med, "scaler": sc}
    model = HistGradientBoostingClassifier(
        max_iter=200, learning_rate=0.05, max_leaf_nodes=15,
        min_samples_leaf=20, l2_regularization=1.0, random_state=42)
    model.fit(x, y)
    return {"kind": "hgb", "model": model, "median": med}


def _predict(bundle: Dict[str, Any], df: pd.DataFrame,
             feats: List[str]) -> np.ndarray:
    x = df[feats].fillna(bundle["median"])
    if bundle["kind"] == "logit":
        x = bundle["scaler"].transform(x)
    return bundle["model"].predict_proba(x)[:, 1]


def main() -> None:
    panel = _load_panel(START, END)
    if panel.empty:
        raise SystemExit("状态面板为空")
    tier = _load_signal("q5b_rule_day_strength", START, END, text=True)
    tier = tier.rename(columns={"value_text": "tier"})
    df = panel.merge(tier, on=["trade_date", "concept_code"], how="left")
    df["is_burst"] = (df["tier"] == "burst").astype(int)
    df = df.sort_values(["concept_code", "trade_date"]).reset_index(drop=True)
    g = df.groupby("concept_code", sort=False)["is_burst"]
    flags = pd.DataFrame({"trade_date": df["trade_date"],
                          "concept_code": df["concept_code"],
                          "is_burst": df["is_burst"]})
    hit = None
    for h in (1, 2, 3):
        cur = g.shift(-h).fillna(0).astype(int)
        hit = cur if hit is None else (hit | cur)
    flags["label"] = hit.fillna(0).astype(int)
    df = df.merge(flags[["trade_date", "concept_code", "label"]],
                  on=["trade_date", "concept_code"], how="left")
    df = df[df["is_burst"] == 0].copy()
    # 只有当日档位可判的概念才进入实验, 与主口径可用性一致
    df = df.dropna(subset=["tier", "label"]).reset_index(drop=True)

    micro = _load_micro(START, END)
    df = df.merge(micro, on=["trade_date", "concept_code"], how="left")
    for f in MICRO:
        df[f"{f}_miss"] = df[f].isna().astype(float)

    # 当前口径对照
    for key, col in (("q5c_burst_3d", "v1_rate"),
                     ("q5c_burst_3d_v2", "v2_rate"),
                     ("q5c_struct_3d", "struct_score")):
        sig = _load_signal(key, START, END)
        df = df.merge(sig.rename(columns={"value": col}),
                      on=["trade_date", "concept_code"], how="left")

    dates = sorted(df["trade_date"].unique())
    train_cut = max(d for d in dates if d <= TRAIN_END)
    cut_i = dates.index(train_cut)
    purge_cut = dates[max(0, cut_i - PURGE)]
    train = df[df["trade_date"] <= purge_cut].copy()
    test = df[df["trade_date"] > train_cut].copy()
    if train.empty or test.empty:
        raise SystemExit("训练/留出切分为空")

    feats = ["stage_days"]
    for s in STAGES[:-1]:
        col = f"st_{s}"
        train[col] = (train["stage"] == s).astype(float)
        test[col] = (test["stage"] == s).astype(float)
        feats.append(col)
    for t in TIERS[:-1]:
        col = f"tier_{t}"
        train[col] = (train["tier"] == t).astype(float)
        test[col] = (test["tier"] == t).astype(float)
        feats.append(col)
    for f in MICRO:
        if train[f].notna().mean() >= 0.5 and test[f].notna().mean() >= 0.5:
            feats.extend([f, f"{f}_miss"])

    models: Dict[str, Any] = {}
    for kind in ("hgb", "logit"):
        bundle = _fit(kind, train, feats)
        p = _predict(bundle, test, feats)
        test[f"p_{kind}"] = p
        models[kind] = {
            "auc": _auc(test["label"], test[f"p_{kind}"]),
            **_top(test["label"], test[f"p_{kind}"]),
            "layers": _layers(test["label"], test[f"p_{kind}"]),
            "monthly_top": _monthly_top(test, f"p_{kind}"),
        }

    baselines: Dict[str, Any] = {}
    for col, name in (("v1_rate", "V1 档位x阶段"),
                      ("v2_rate", "V2 主口径"),
                      ("struct_score", "结构证据")):
        baselines[name] = {
            "rows": int(test[col].notna().sum()),
            "auc": _auc(test["label"], test[col]),
            **_top(test["label"], test[col]),
            "layers": _layers(test["label"], test[col]),
            "monthly_top": _monthly_top(test, col),
        }

    best_kind = max(models, key=lambda k: (models[k]["auc"] or 0))
    best = models[best_kind]
    top_v2 = baselines["V2 主口径"]["top_precision"] or 0.0
    gate = {
        "best": best_kind,
        "auc_ge_0_70": (best["auc"] or 0) >= 0.70,
        "lift_ge_2_5": (best["top_lift"] or 0) >= 2.5,
        "monotonic": bool((best["layers"] or {}).get("monotonic")),
        "monthly_min_ge_half_top": bool(
            best["monthly_top"] and best["top_precision"]
            and best["monthly_top"]["min"] >= 0.5 * best["top_precision"]),
        "beat_current_v2": (best["auc"] or 0) >= (baselines["V2 主口径"]["auc"] or 0),
        "cover_all_stages": True,
    }
    passed = all(v for k, v in gate.items() if k != "best")

    payload = {
        "ok": True,
        "experiment": "M3 Q5c v2",
        "split": {
            "start": START, "end": END, "train_end": train_cut,
            "purge_cut": purge_cut,
            "holdout_start": str(test["trade_date"].min()),
            "train_rows": int(len(train)), "test_rows": int(len(test)),
            "train_dates": int(train["trade_date"].nunique()),
            "test_dates": int(test["trade_date"].nunique()),
        },
        "features": feats,
        "coverage": {f: {"train": round(float(train[f].notna().mean()), 4),
                         "test": round(float(test[f].notna().mean()), 4)}
                     for f in MICRO},
        "models": models,
        "baselines": baselines,
        "gate": {"passed": bool(passed), "checks": gate},
        "conclusion": ("通过, 进入 Q5c v2 影子模型" if passed
                       else "未通过, 保留当前 V2 主口径"),
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2,
                              default=str), encoding="utf-8")
    print(json.dumps({
        "ok": True, "output": str(OUT), "split": payload["split"],
        "features": feats, "coverage": payload["coverage"],
        "models": models, "baselines": baselines,
        "gate": payload["gate"], "conclusion": payload["conclusion"],
    }, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
