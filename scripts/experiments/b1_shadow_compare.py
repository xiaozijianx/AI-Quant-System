# -*- coding: utf-8 -*-
"""B1 shadow 与生产信号的逐日对比.

对比:
- Q1: B1 结构 vs 生产 current_stage 一致率
- Q2: 生产 p_next3_* vs B1 p_structure, 对真实 next3 的 top1/logloss
- Q3b: 生产 p_next3_ferment+p_next3_advance vs B1 p_start_structural
- Q4b: 生产 p_next3_ebb vs B1 p_ebb_structural
- Q5c: 生产 q5c_v3_lag1 vs B1 q5c_b1, AUC/Top10/重合度/rank IC

只读, 结果写 data/experiments/b1_shadow_compare/summary.json。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Dict, List

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import numpy as np
import pandas as pd
from scipy.stats import spearmanr

from services.rotation.rotation_core import execute_query
from services.rotation_ml.b1_shadow import (LABEL_STRUCTURE, _auc_metrics,
                                            _multi_metrics)
from services.rotation_ml import q5c_model as q5c
from full_stack_b1 import _jsonable

OUT = Path("data/experiments/b1_shadow_compare")
STAGES = ("ice", "ebb", "diverge", "ferment", "advance", "climax")
OOS_START = "2026-09-07"
END = "2026-11-16"
B1_Q2_VERSION = "state_b1_20261118_n3"
B1_Q5C_VERSION = "q5c_b1_20261118"
PROD_Q5C_VERSION = "q5c_v3_20261117_lag1"


def _num(df: pd.DataFrame, cols: List[str]) -> None:
    for c in cols:
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")


def _card() -> pd.DataFrame:
    cols = ["trade_date::text AS trade_date", "concept_code",
            "current_stage", "stage_days"]
    cols += [f"p_next3_{s}" for s in STAGES]
    rows = execute_query(
        f"SELECT {', '.join(cols)} FROM rotation_state_card_daily "
        "WHERE trade_date BETWEEN %s AND %s", (OOS_START, END))
    df = pd.DataFrame.from_records(rows)
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    _num(df, [f"p_next3_{s}" for s in STAGES] + ["stage_days"])
    return df


def _shadow_q2() -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, concept_code,
               top_state, p_state, p_structure, p_start_structural,
               p_ebb_structural
        FROM rotation_state_b1_shadow
        WHERE model_version = %s AND trade_date BETWEEN %s AND %s
        """, (B1_Q2_VERSION, OOS_START, END))
    df = pd.DataFrame.from_records(rows)
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    ps = pd.json_normalize(df["p_structure"]).reindex(columns=list(STAGES))
    ps = ps.fillna(0.0)
    ps.columns = [f"b1_p_{s}" for s in STAGES]
    st = pd.json_normalize(df["p_state"])
    flat = np.zeros((len(df), len(STAGES)))
    for lab, s in LABEL_STRUCTURE.items():
        if lab in st.columns:
            flat[:, STAGES.index(s)] += st[lab].fillna(0.0).to_numpy()
    for i, s in enumerate(STAGES):
        df[f"b1_flat_{s}"] = flat[:, i]
    df = pd.concat([df.drop(columns=["p_state", "p_structure"]), ps], axis=1)
    _num(df, [f"b1_p_{s}" for s in STAGES]
         + [f"b1_flat_{s}" for s in STAGES]
         + ["p_start_structural", "p_ebb_structural"])
    return df


def _next3() -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, entity_key AS concept_code, stage
        FROM trade_rotation_state_stage_v2
        WHERE state_version = 'state_v2' AND entity_type = 'concept'
          AND trade_date BETWEEN %s AND %s
        ORDER BY entity_key, trade_date
        """, (OOS_START, "2026-11-17"))
    df = pd.DataFrame.from_records(rows)
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df = df.sort_values(["concept_code", "trade_date"])
    df["next3_stage"] = df.groupby("concept_code", sort=False)["stage"].shift(-3)
    return df[["trade_date", "concept_code", "next3_stage"]]


def _b1_q1() -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, entity_key AS concept_code,
               structure, state_b1, state_b1_pending
        FROM trade_rotation_state_b1
        WHERE state_version = 'state_b1' AND entity_type = 'concept'
          AND trade_date BETWEEN %s AND %s
        """, (OOS_START, END))
    df = pd.DataFrame.from_records(rows)
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    return df


def _q5c(prod: pd.DataFrame, shadow: pd.DataFrame) -> Dict:
    data = q5c.build_dataset(q5c.TRAIN_START, q5c.END)
    data = data[["trade_date", "concept_code", "label"]].copy()
    data["label"] = pd.to_numeric(data["label"], errors="coerce")
    data = data.dropna(subset=["label"])
    dates = sorted(data["trade_date"].unique())
    if len(dates) > 3:
        data = data[data["trade_date"] <= dates[-4]]
    df = data.merge(prod, on=["trade_date", "concept_code"], how="inner")
    df = df.merge(shadow, on=["trade_date", "concept_code"], how="inner",
                  suffixes=("_prod", "_b1"))
    if df.empty:
        return {}
    df["month"] = df["trade_date"].str[:7]
    out = {
        "sample": {"rows": int(len(df)),
                   "dates": int(df["trade_date"].nunique())},
        "production": _auc_metrics(df["label"].to_numpy(),
                                   df["score_prod"].to_numpy()),
        "shadow": _auc_metrics(df["label"].to_numpy(),
                               df["score_b1"].to_numpy()),
        "top10_overlap": _overlap(df, "score_prod", "score_b1", 10),
        "top20_overlap": _overlap(df, "score_prod", "score_b1", 20),
        "rank_ic": _rank_ic(df, "score_prod", "score_b1"),
        "monthly": {},
    }
    for m, g in df.groupby("month"):
        out["monthly"][m] = {
            "production": _auc_metrics(g["label"].to_numpy(),
                                       g["score_prod"].to_numpy()),
            "shadow": _auc_metrics(g["label"].to_numpy(),
                                   g["score_b1"].to_numpy()),
            "top10_overlap": _overlap(g, "score_prod", "score_b1", 10),
        }
    return out


def _overlap(df: pd.DataFrame, a: str, b: str, n: int) -> float:
    vals = []
    for _, g in df.groupby("trade_date"):
        if len(g) < n:
            continue
        sa = set(g.nlargest(n, a)["concept_code"])
        sb = set(g.nlargest(n, b)["concept_code"])
        vals.append(len(sa & sb) / n)
    return round(float(np.mean(vals)), 4) if vals else None


def _rank_ic(df: pd.DataFrame, a: str, b: str) -> Dict:
    vals = []
    for _, g in df.groupby("trade_date"):
        if len(g) < 20 or g[a].nunique() < 2 or g[b].nunique() < 2:
            continue
        r = spearmanr(g[a], g[b]).correlation
        if np.isfinite(r):
            vals.append(float(r))
    if not vals:
        return {"mean": None, "median": None}
    return {"mean": round(float(np.mean(vals)), 4),
            "median": round(float(np.median(vals)), 4)}


def _binary_eval(df: pd.DataFrame, score: str, mask: pd.Series,
                 target: pd.Series) -> Dict:
    m = mask.to_numpy()
    return _auc_metrics(target.to_numpy()[m], df[score].to_numpy()[m])


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    print("loading...", flush=True)
    card = _card()
    b1q2 = _shadow_q2()
    n3 = _next3()
    b1q1 = _b1_q1()
    df = card.merge(b1q2, on=["trade_date", "concept_code"], how="inner")
    df = df.merge(n3, on=["trade_date", "concept_code"], how="inner")
    df = df[df["next3_stage"].isin(STAGES)].copy()
    df["month"] = df["trade_date"].str[:7]
    df["y"] = df["next3_stage"].map({s: i for i, s in enumerate(STAGES)})
    prod_cols = [f"p_next3_{s}" for s in STAGES]
    b1_cols = [f"b1_p_{s}" for s in STAGES]
    flat_cols = [f"b1_flat_{s}" for s in STAGES]
    df = df.dropna(subset=prod_cols + b1_cols + flat_cols + ["y"]).copy()
    prod_p = df[prod_cols].to_numpy()
    b1_p = df[b1_cols].to_numpy()
    b1_flat = df[flat_cols].to_numpy()
    prod_p = prod_p / prod_p.sum(axis=1, keepdims=True)
    b1_p = b1_p / b1_p.sum(axis=1, keepdims=True)
    b1_flat = b1_flat / b1_flat.sum(axis=1, keepdims=True)

    q2 = {
        "sample": {"rows": int(len(df)),
                   "dates": int(df["trade_date"].nunique())},
        "production": _multi_metrics(df["y"].to_numpy(), prod_p),
        "shadow_structure_head": _multi_metrics(df["y"].to_numpy(), b1_p),
        "shadow_flat_folded": _multi_metrics(df["y"].to_numpy(), b1_flat),
        "top1_agreement_structure_head": round(float(
            (prod_p.argmax(axis=1) == b1_p.argmax(axis=1)).mean()), 4),
        "top1_agreement_flat_folded": round(float(
            (prod_p.argmax(axis=1) == b1_flat.argmax(axis=1)).mean()), 4),
    }

    df["prod_start"] = df["p_next3_ferment"] + df["p_next3_advance"]
    df["b1_start"] = df["p_start_structural"]
    mask3 = ~df["current_stage"].isin(["ferment", "advance", "climax"])
    target3 = df["next3_stage"].isin(["ferment", "advance"])
    q3b = {
        "sample": {"rows": int(mask3.sum())},
        "production": _binary_eval(df, "prod_start", mask3, target3),
        "shadow": _binary_eval(df, "b1_start", mask3, target3),
        "top10_overlap": _overlap(df[mask3], "prod_start", "b1_start", 10),
        "monthly": {},
    }
    df["prod_ebb"] = df["p_next3_ebb"]
    df["b1_ebb"] = df["p_ebb_structural"]
    mask4 = ~df["current_stage"].eq("ebb")
    target4 = df["next3_stage"] == "ebb"
    q4b = {
        "sample": {"rows": int(mask4.sum())},
        "production": _binary_eval(df, "prod_ebb", mask4, target4),
        "shadow": _binary_eval(df, "b1_ebb", mask4, target4),
        "top10_overlap": _overlap(df[mask4], "prod_ebb", "b1_ebb", 10),
        "monthly": {},
    }
    for m, g in df.groupby("month"):
        gm3 = ~g["current_stage"].isin(["ferment", "advance", "climax"])
        gm4 = ~g["current_stage"].eq("ebb")
        q3b["monthly"][m] = {
            "production": _binary_eval(
                g, "prod_start", gm3,
                g["next3_stage"].isin(["ferment", "advance"])),
            "shadow": _binary_eval(
                g, "b1_start", gm3,
                g["next3_stage"].isin(["ferment", "advance"])),
        }
        q4b["monthly"][m] = {
            "production": _binary_eval(
                g, "prod_ebb", gm4, g["next3_stage"] == "ebb"),
            "shadow": _binary_eval(
                g, "b1_ebb", gm4, g["next3_stage"] == "ebb"),
        }

    print("q5c...", flush=True)
    prod5 = pd.DataFrame(execute_query(
        """
        SELECT trade_date::text AS trade_date, entity_key AS concept_code,
               score AS score_prod
        FROM rotation_ml_signal_daily
        WHERE signal_type = 'q5c_burst' AND model_version = %s
          AND trade_date BETWEEN %s AND %s
        """, (PROD_Q5C_VERSION, OOS_START, END)))
    shadow5 = pd.DataFrame(execute_query(
        """
        SELECT trade_date::text AS trade_date, concept_code, score AS score_b1
        FROM rotation_q5c_b1_shadow
        WHERE model_version = %s AND trade_date BETWEEN %s AND %s
        """, (B1_Q5C_VERSION, OOS_START, END)))
    for x, col in ((prod5, "score_prod"), (shadow5, "score_b1")):
        x["trade_date"] = x["trade_date"].astype(str).str[:10]
        x["concept_code"] = x["concept_code"].astype(str)
        x[col] = pd.to_numeric(x[col], errors="coerce")
    q5 = _q5c(prod5, shadow5)

    q1m = b1q1.merge(
        card[["trade_date", "concept_code", "current_stage"]],
        on=["trade_date", "concept_code"], how="inner")
    q1 = {
        "rows": int(len(q1m)),
        "structure_agreement": round(float(
            (q1m["structure"] == q1m["current_stage"]).mean()), 4),
        "pending_share": round(float(
            b1q1["state_b1_pending"].notna().mean()), 4),
        "b1_dist": _jsonable(
            b1q1["state_b1"].value_counts().head(20).to_dict()),
    }

    out = {
        "sample": {"start": OOS_START, "end": END,
                   "b1_q2_version": B1_Q2_VERSION,
                   "b1_q5c_version": B1_Q5C_VERSION,
                   "prod_q5c_version": PROD_Q5C_VERSION},
        "q1": q1,
        "q2": _jsonable(q2),
        "q3b": _jsonable(q3b),
        "q4b": _jsonable(q4b),
        "q5c": _jsonable(q5),
        "note": "生产 Q3b 用 p_next3_ferment+p_next3_advance; 生产 Q4b 用 p_next3_ebb; Q5c 标签来自 q5c.build_dataset",
    }
    with open(OUT / "summary.json", "w", encoding="utf-8") as f:
        json.dump(_jsonable(out), f, ensure_ascii=False, indent=1)
    print(json.dumps(_jsonable(out), ensure_ascii=False, indent=1)[:16000])


if __name__ == "__main__":
    main()
