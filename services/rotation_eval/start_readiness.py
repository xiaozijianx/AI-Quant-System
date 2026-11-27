# -*- coding: utf-8 -*-
"""R3.5 启动准备度: C1 价量 / C2 广度 / C3 状态.

连续分数 + 分档单调性检验, 只读, 不写生产表。
"""
from __future__ import annotations

import hashlib
from datetime import date as _date
from datetime import timedelta
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from services.rotation.rotation_core import execute_query
from services.rotation.table_router import rotation_table, state_table
from .event_eval import _load_close
from .eval_scope import stage_source
from .event_validation import _outcome_panel

DIAG_WIN = ("2026-08-03", "2026-09-15")
VAL_WIN = ("2026-09-16", "2026-10-30")
FORMAL_WIN = ("2026-08-03", "2026-10-30")
DECILES = 10
MIN_MEMBERS = 10

_STATE_POS = {
    "repair": 1.0, "ferment": 0.8, "diverge": 0.4,
    "advance": 0.2, "ice": 0.1, "climax": 0.0, "ebb": 0.0,
}
_BUCKET_LABELS = ["10-19", "20-39", "40-79", "80+"]


def _rank(df: pd.DataFrame, col: str) -> pd.Series:
    """按日截面分位, 缺失按 0.5 中性."""
    r = df.groupby("trade_date")[col].rank(pct=True)
    return r.fillna(0.5)


def _load_panel(start: str, end: str) -> pd.DataFrame:
    y, m, d = (int(x) for x in start.split("-"))
    buffer_start = (_date(y, m, d) - timedelta(days=20)).isoformat()
    stage_tbl, stage_ver = stage_source()
    rows = execute_query(
        f"""
        SELECT s.trade_date, s.entity_key AS concept_code, s.entity_name,
               s.member_count, s.breadth_up_ratio, s.breadth_ma20_ratio,
               s.state_score,
               r.mom10_z, r.rs20_z, r.vol_ratio_z, r.ma20_slope,
               r.unified_score,
               v.stage AS stage_v2, v.stage_label
        FROM {state_table()} s
        JOIN {rotation_table()} r
          ON r.trade_date = s.trade_date AND r.concept_code = s.entity_key
        LEFT JOIN {stage_tbl} v
          ON v.trade_date = s.trade_date AND v.entity_key = s.entity_key
         AND v.state_version = %s
        WHERE s.entity_type = 'concept'
          AND s.trade_date >= %s AND s.trade_date <= %s
        ORDER BY s.entity_key, s.trade_date
        """,
        (stage_ver, buffer_start, end),
    )
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    for c in ("member_count", "breadth_up_ratio", "breadth_ma20_ratio",
              "state_score", "mom10_z", "rs20_z", "vol_ratio_z",
              "ma20_slope", "unified_score"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df["stage_v2"] = df["stage_v2"].fillna("none").astype(str)
    df = df.sort_values(["concept_code", "trade_date"]).reset_index(drop=True)
    g = df.groupby("concept_code", sort=False)
    df["breadth_chg3"] = df["breadth_up_ratio"] - g["breadth_up_ratio"].shift(3)
    df["ma20_chg3"] = df["breadth_ma20_ratio"] - g["breadth_ma20_ratio"].shift(3)
    df = df[(df["trade_date"] >= start)
            & (df["member_count"] >= MIN_MEMBERS)].reset_index(drop=True)
    return df


def _scores(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    out["C1"] = (_rank(out, "mom10_z") + _rank(out, "rs20_z")
                 + _rank(out, "vol_ratio_z") + _rank(out, "ma20_slope")) / 4
    out["C2"] = (_rank(out, "breadth_chg3") + _rank(out, "ma20_chg3")
                 + _rank(out, "breadth_up_ratio") + _rank(out, "mom10_z")) / 4
    pos = out["stage_v2"].map(_STATE_POS).fillna(0.2)
    out["C3"] = 0.7 * pos + 0.3 * _rank(out, "breadth_chg3")
    return out


def _attach_outcome(df: pd.DataFrame, start: str, end: str) -> pd.DataFrame:
    ex10 = _outcome_panel(start, end)
    close = _load_close(
        (pd.Timestamp(start) - pd.Timedelta(days=45)).strftime("%Y-%m-%d"), end)
    ret5 = close.shift(-5) / close - 1
    ex5 = ret5.sub(ret5.mean(axis=1), axis=0)
    out = df.copy()
    for name, ex in (("fwd10", ex10), ("fwd5", ex5)):
        m = ex.stack().rename(name).reset_index()
        m.columns = ["trade_date", "concept_code", name]
        out = out.merge(m, on=["trade_date", "concept_code"], how="left")
    return out


def _decile(df: pd.DataFrame, score_col: str) -> pd.DataFrame:
    d = df.dropna(subset=[score_col]).copy()
    r = d.groupby("trade_date")[score_col].rank(method="first", pct=True)
    d["decile"] = np.ceil(r * DECILES).clip(1, DECILES).astype(int)
    return d


def _window_metrics(d: pd.DataFrame, start: str, end: str,
                    col: str) -> Dict[str, Any]:
    sub = d[(d["trade_date"] >= start) & (d["trade_date"] <= end)].dropna(subset=[col])
    if sub.empty:
        return {"rows": 0, "spearman": None, "top_mean": None,
                "bottom_mean": None, "spread": None, "decile_mean": {}}
    per = sub.groupby(["trade_date", "decile"])[col].mean()
    decile_mean = per.groupby("decile").mean()
    vals = {int(k): round(float(v), 4) for k, v in decile_mean.items()}
    pairs = [(i, vals[i]) for i in range(1, DECILES + 1) if i in vals]
    if len(pairs) >= 3:
        spearman = float(pd.Series([v for _, v in pairs]).corr(
            pd.Series([i for i, _ in pairs]), method="spearman"))
    else:
        spearman = None
    top = vals.get(DECILES)
    bottom = vals.get(1)
    spread = round(float(top - bottom), 4) if top is not None and bottom is not None else None
    return {
        "rows": int(len(sub)),
        "spearman": round(spearman, 4) if spearman is not None else None,
        "top_mean": top,
        "bottom_mean": bottom,
        "spread": spread,
        "decile_mean": vals,
    }


def _size_metrics(d: pd.DataFrame, score_col: str) -> Dict[str, Any]:
    sub = d.dropna(subset=[score_col, "member_count"])
    corr = None
    if len(sub) >= 30 and sub["member_count"].nunique() > 1:
        corr = float(sub[[score_col, "member_count"]].corr(method="spearman").iloc[0, 1])
    top = d[d["decile"] == DECILES]
    b = pd.cut(top["member_count"], [0, 19, 39, 79, 999], labels=_BUCKET_LABELS)
    shares = (b.value_counts(normalize=True).reindex(_BUCKET_LABELS).fillna(0.0))
    return {
        "size_corr": round(corr, 4) if corr is not None else None,
        "top_decile_rows": int(len(top)),
        "top_bucket_shares": {k: round(float(v), 4) for k, v in shares.items()},
        "every_bucket_5pct": bool((shares >= 0.05).all()),
    }


def _corr_with(d: pd.DataFrame, score_col: str, other: str) -> Optional[float]:
    sub = d[[score_col, other]].dropna()
    if len(sub) < 30:
        return None
    return round(float(sub.corr(method="spearman").iloc[0, 1]), 4)


def _hash(d: pd.DataFrame) -> str:
    h = hashlib.md5()
    for r in d.sort_values(["trade_date", "concept_code"]).itertuples():
        h.update(f"{r.trade_date}|{r.concept_code}|{r.decile}".encode("utf-8"))
    return h.hexdigest()


def _evaluate_score(d: pd.DataFrame, score_col: str) -> Dict[str, Any]:
    dec = _decile(d, score_col)
    diag = _window_metrics(dec, *DIAG_WIN, "fwd10")
    val = _window_metrics(dec, *VAL_WIN, "fwd10")
    diag5 = _window_metrics(dec, *DIAG_WIN, "fwd5")
    val5 = _window_metrics(dec, *VAL_WIN, "fwd5")
    size = _size_metrics(dec, score_col)
    checks = {
        "diag_spearman": diag["spearman"] is not None and diag["spearman"] >= 0.60,
        "val_spearman": val["spearman"] is not None and val["spearman"] >= 0.60,
        "diag_top_pos": diag["top_mean"] is not None and diag["top_mean"] > 0,
        "val_top_pos": val["top_mean"] is not None and val["top_mean"] > 0,
        "diag_spread": diag["spread"] is not None and diag["spread"] >= 0.010,
        "val_spread": val["spread"] is not None and val["spread"] >= 0.010,
        "size_corr": size["size_corr"] is not None and abs(size["size_corr"]) < 0.15,
        "top_buckets": size["every_bucket_5pct"],
    }
    return {
        "rows": int(len(dec)),
        "diag": diag,
        "val": val,
        "diag_5d": diag5,
        "val_5d": val5,
        "size": size,
        "corr_state_score": _corr_with(dec, score_col, "state_score"),
        "corr_unified": _corr_with(dec, score_col, "unified_score"),
        "checks": checks,
        "passed": all(checks.values()),
        "hash": _hash(dec),
    }


def evaluate_start_readiness(start: str = FORMAL_WIN[0],
                             end: str = FORMAL_WIN[1]) -> Dict[str, Any]:
    panel = _load_panel(start, end)
    if panel.empty:
        return {"ok": False, "message": "窗口内无面板数据"}
    scored = _attach_outcome(_scores(panel), start, end)
    out = {"ok": True, "start": start, "end": end,
           "rows": int(len(scored)),
           "dates": int(scored["trade_date"].nunique()),
           "diag_window": list(DIAG_WIN), "val_window": list(VAL_WIN),
           "scores": {}}
    for name in ("C1", "C2", "C3"):
        out["scores"][name] = _evaluate_score(scored, name)

    if any(out["scores"][k]["passed"] for k in ("C1", "C2", "C3")):
        scored["C4"] = 0.4 * scored["C1"] + 0.3 * scored["C2"] + 0.3 * scored["C3"]
        out["scores"]["C4"] = _evaluate_score(scored, "C4")

    passed = [k for k, v in out["scores"].items() if v["passed"]]
    out["passed"] = bool(passed)
    out["passed_scores"] = passed
    out["note"] = "10 日超额为主判定; 5 日仅辅助; 连续分数只作观察, 不是概率"
    return out
