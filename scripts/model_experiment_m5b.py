# -*- coding: utf-8 -*-
"""P3 M5b: Q7 全市场机会实验.

Q7 的问题改为"今天哪些概念值得做", 不再只在事件日给机会。
标签: 未来 3 日超额收益 > 0 且未来 5 日最大回撤 > -8% (有收益且没有大回撤)。
特征: Q3a/Q3b/Q5a/Q5b/Q5c/Q4a/Q4b/Q4c/Q0 + 事件/点火 (事件做增强项)。
切分: 4 块滚动, 3 折, 每折 3 日 purge。
验收: 超过最强单输入 AUC +0.02 且顶部 +10%; 月度稳定; 事件子集不退化。

产物: data/model_experiment_M5b.json
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingClassifier

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from services.rotation.rotation_core import execute_query  # noqa: E402
from services.rotation_eval.event_eval import _load_close  # noqa: E402
from model_experiment_m1b import _folds  # noqa: E402
from model_experiment_m2 import _auc, _monthly_top, _top  # noqa: E402

START, END = "2026-01-26", "2026-11-16"
OUT = ROOT / "data" / "model_experiment_M5b.json"
STAGES = ("advance", "climax", "diverge", "ebb", "ferment", "ice")
Q5B_TIERS = ("burst", "rising", "steady", "fading", "dormant")
Q0_REGIMES = ("strong", "warming", "mixed", "weak")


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
    if col in ("value_text", "tier"):
        out = df[["trade_date", "concept_code", "value_text"]].copy()
        out = out.rename(columns={"value_text": "v"})
        out["v"] = out["v"].astype(str)
        return out
    df[col] = pd.to_numeric(df["value"], errors="coerce")
    return df[["trade_date", "concept_code", col]]


def _strength(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, concept_code, strength_pct
        FROM rotation_score_daily WHERE trade_date BETWEEN %s AND %s
        """, (start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["strength"] = pd.to_numeric(df["strength_pct"], errors="coerce")
    return df[["trade_date", "concept_code", "strength"]]


def _events(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, entity_key AS concept_code,
               signal_type, score, tier
        FROM rotation_ml_signal_daily
        WHERE signal_type IN ('event_E1', 'ignition')
          AND trade_date BETWEEN %s AND %s
        """, (start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["score"] = pd.to_numeric(df["score"], errors="coerce")
    df["is_e1"] = (df["signal_type"] == "event_E1").astype(float)
    df["is_t12"] = ((df["signal_type"] == "ignition")
                    & df["tier"].isin(["T1", "T2"])).astype(float)
    return df


def _labels(close: pd.DataFrame) -> pd.DataFrame:
    ret3 = close.shift(-3) / close - 1.0
    excess = ret3.sub(ret3.mean(axis=1), axis=0)
    fwd_min = (close.shift(-1).rolling(5, min_periods=1).min()
               .shift(-4))
    dd = fwd_min / close - 1.0
    ex = excess.stack().rename("excess3").reset_index()
    ex.columns = ["trade_date", "concept_code", "excess3"]
    dd = dd.stack().rename("dd5").reset_index()
    dd.columns = ["trade_date", "concept_code", "dd5"]
    m = ex.merge(dd, on=["trade_date", "concept_code"], how="inner")
    m["trade_date"] = m["trade_date"].astype(str).str[:10]
    m["concept_code"] = m["concept_code"].astype(str)
    m = m.dropna(subset=["excess3", "dd5"])
    m["label"] = ((m["excess3"] > 0) & (m["dd5"] > -0.08)).astype(int)
    return m[["trade_date", "concept_code", "label", "excess3", "dd5"]]


def _event_features(df: pd.DataFrame, ev: pd.DataFrame) -> pd.DataFrame:
    """事件日标记 + 交易日内最近事件间隔 + 3 日内事件。"""
    if ev.empty:
        df["event_e1"] = 0.0
        df["event_t12"] = 0.0
        df["event_score"] = 0.0
        df["event_recency"] = 999.0
        df["event_recent"] = 0.0
        return df
    day = (ev.groupby(["trade_date", "concept_code"])
           .agg(event_e1=("is_e1", "max"),
                event_t12=("is_t12", "max"),
                event_score=("score", "max"))
           .reset_index())
    df = df.merge(day, on=["trade_date", "concept_code"], how="left")
    for c in ("event_e1", "event_t12", "event_score"):
        df[c] = df[c].fillna(0.0)
    dates = sorted(df["trade_date"].unique())
    idx = {d: i for i, d in enumerate(dates)}
    rec = []
    for code, g in df.groupby("concept_code", sort=False):
        last = -999
        for r in g.sort_values("trade_date").itertuples():
            i = idx[r.trade_date]
            if r.event_e1 > 0 or r.event_t12 > 0:
                last = i
            rec.append((r.Index, 999.0 if last < 0 else float(i - last)))
    rec = pd.DataFrame(rec, columns=["idx", "event_recency"]).set_index("idx")
    df["event_recency"] = rec["event_recency"].reindex(df.index).values
    df["event_recent"] = (df["event_recency"] <= 3).astype(float)
    return df


def _features(df: pd.DataFrame) -> List[str]:
    feats = ["stage_days", "n3_start", "n3_ebb", "risk", "vol_crowd",
             "strength", "q5b_score", "q5c_v2", "q5c_ml",
             "q5c_ml_miss",
             "event_e1", "event_t12", "event_score", "event_recency",
             "event_recent"]
    for s in STAGES[:-1]:
        col = f"st_{s}"
        df[col] = (df["stage"] == s).astype(float)
        feats.append(col)
    for t in Q5B_TIERS[:-1]:
        col = f"q5b_{t}"
        df[col] = (df["q5b_tier"] == t).astype(float)
        feats.append(col)
    for r in Q0_REGIMES[:-1]:
        col = f"q0_{r}"
        df[col] = (df["q0_regime"] == r).astype(float)
        feats.append(col)
    return [f for f in feats if f in df.columns
            and df[f].nunique(dropna=True) > 1]


def _fit(train: pd.DataFrame, feats: List[str]) -> Dict[str, Any]:
    # 每折重新筛掉常量/全空列, 避免 HGB 在单值特征上分箱失败
    use = [f for f in feats if train[f].nunique(dropna=True) > 1]
    med = train[use].median()
    model = HistGradientBoostingClassifier(
        max_iter=200, learning_rate=0.05, max_leaf_nodes=15,
        min_samples_leaf=20, l2_regularization=1.0, random_state=42)
    model.fit(train[use].fillna(med), train["label"].to_numpy())
    return {"model": model, "median": med, "features": use}


def _predict(bundle, df):
    return bundle["model"].predict_proba(
        df[bundle["features"]].fillna(bundle["median"]))[:, 1]


def main() -> None:
    panel = _panel(START, END)
    close = _load_close(START, END)
    if panel.empty or close.empty:
        raise SystemExit("数据为空")
    df = panel.merge(_labels(close), on=["trade_date", "concept_code"],
                     how="inner")
    for key, col in (("q3b_n3_start", "n3_start"),
                     ("q4b_n3_ebb", "n3_ebb"),
                     ("q4a_risk_v2", "risk"),
                     ("q4c_vol_crowd_5d", "vol_crowd"),
                     ("q5c_burst_3d_v2", "q5c_v2"),
                     ("q5c_ml_burst_3d", "q5c_ml")):
        df = df.merge(_signal(key, col, START, END),
                      on=["trade_date", "concept_code"], how="left")
    df = df.merge(_strength(START, END), on=["trade_date", "concept_code"],
                  how="left")
    q5b = _signal("q5b_rule_day_strength", "q5b_score", START, END)
    q5b_t = _signal("q5b_rule_day_strength", "tier", START, END)
    df = df.merge(q5b, on=["trade_date", "concept_code"], how="left")
    df = df.merge(q5b_t.rename(columns={"v": "q5b_tier"}),
                  on=["trade_date", "concept_code"], how="left")
    q0 = _signal("q0_xsec_market_regime", "tier", START, END)
    df = df.merge(q0.rename(columns={"v": "q0_regime"}),
                  on=["trade_date", "concept_code"], how="left")
    df = _event_features(df, _events(START, END))
    df["q5c_ml_miss"] = df["q5c_ml"].isna().astype(float)
    df = df.dropna(subset=["n3_start", "vol_crowd"]).reset_index(drop=True)
    feats = _features(df)

    # 单输入基线
    baselines = {}
    for col in ("n3_start", "n3_ebb", "risk", "vol_crowd", "strength",
                "q5b_score", "q5c_v2", "q5c_ml", "event_score"):
        if col not in df.columns:
            continue
        sub = df.dropna(subset=[col, "label"])
        baselines[col] = {"rows": int(len(sub)),
                          "auc": _auc(sub["label"], sub[col]),
                          **_top(sub["label"], sub[col])}
    best_base = max((k for k in baselines if k != "q5c_ml"),
                    key=lambda k: baselines[k]["auc"] or 0)

    dates = sorted(df["trade_date"].unique())
    oof = []
    folds = {}
    for fold, tr_dates, te_dates in _folds(dates):
        tr = df[df["trade_date"].isin(tr_dates)]
        te = df[df["trade_date"].isin(te_dates)].copy()
        if tr.empty or te.empty or tr["label"].nunique() < 2:
            continue
        b = _fit(tr, feats)
        te["p"] = _predict(b, te)
        te["fold"] = fold
        folds[str(fold)] = {"train_rows": int(len(tr)),
                            "test_rows": int(len(te)),
                            "train_end": tr_dates[-1],
                            "test_start": te_dates[0],
                            "test_end": te_dates[-1]}
        oof.append(te[["trade_date", "concept_code", "label", "p",
                       "fold", "event_recent"]])
    if not oof:
        raise SystemExit("多折预测为空")
    pooled = pd.concat(oof, ignore_index=True)
    model = {"rows": int(len(pooled)),
             "auc": _auc(pooled["label"], pooled["p"]),
             **_top(pooled["label"], pooled["p"]),
             "monthly_top": _monthly_top(pooled, "p")}
    ev = pooled[pooled["event_recent"] > 0]
    event = {"rows": int(len(ev)),
             "auc": _auc(ev["label"], ev["p"]) if len(ev) > 30 else None,
             **_top(ev["label"], ev["p"])} if len(ev) > 0 else {}
    gate = {
        "best_single": best_base,
        "auc_plus_0_02": (model["auc"] or 0)
                         >= (baselines[best_base]["auc"] or 0) + 0.02,
        "top_plus_10pct": (model["top_precision"] or 0)
                          >= (baselines[best_base]["top_precision"] or 0) * 1.10,
        "monthly_min_ge_half_top": bool(
            model["monthly_top"] and model["top_precision"]
            and model["monthly_top"]["min"] >= 0.5 * model["top_precision"]),
        "event_subset_ok": bool(event and (event.get("auc") or 0) >= 0.60),
    }
    payload = {
        "ok": True, "experiment": "M5b Q7 全市场机会",
        "definition": {
            "question": "今天哪些概念值得做",
            "label": "未来 3 日超额 > 0 且未来 5 日最大回撤 > -8%",
            "note": "事件只做增强项, 不再作为门槛",
        },
        "split": {"start": START, "end": END, "folds": folds},
        "rows": int(len(df)), "label_base": round(float(df["label"].mean()), 4),
        "features": feats,
        "baselines": baselines,
        "model": model,
        "event_subset": event,
        "gate": {"passed": all(v for k, v in gate.items()
                               if k != "best_single"),
                 "checks": gate},
        "conclusion": ("通过, 可做 Q7 全市场影子模型"
                       if all(v for k, v in gate.items()
                              if k != "best_single")
                       else "未通过, Q7 暂保留事件门控 + 展示规则机会"),
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2,
                              default=str), encoding="utf-8")
    print(json.dumps({
        "ok": True, "output": str(OUT), "split": payload["split"],
        "rows": payload["rows"], "label_base": payload["label_base"],
        "baselines": baselines, "model": model,
        "event_subset": event, "gate": payload["gate"],
        "conclusion": payload["conclusion"],
    }, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
