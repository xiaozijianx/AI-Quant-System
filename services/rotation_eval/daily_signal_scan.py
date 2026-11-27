# -*- coding: utf-8 -*-
"""R3.11 日线单变量潜力盘点: 只检验 I1-I4 的分档区分力与提前性.

只读评估; 不造事件、不写生产表。
"""
from __future__ import annotations

import bisect
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from services.rotation.rotation_core import concept_index_table, execute_query
from .core_ignition import (
    DIAG_WIN,
    FORMAL_WIN,
    MIN_MEMBERS,
    VAL_WIN,
    _build_events,
    _core_index,
    _flag,
    _load_core,
    _load_limits,
    _load_panel,
)
from .event_eval import _load_close

ROLL = 20
VOL_ROLL = 60
VOL_MIN_PERIODS = 30
ROLL_MIN_PERIODS = 10
PRE_DAYS = (1, 2, 3)
PRE_LIFT = 5.0
MIN_ROWS = 5000
MIN_DAYS = 40

# 指标 -> 预期方向; 1=正向, -1=负向
INDICATORS = {
    "I1_amount_share": 1,
    "I2_turnover_z": 1,
    "I2c_turnover_flat": 1,
    "I3_core_premium": 1,
    "I3a_top_premium": 1,
    "I4a_vol_pct": -1,
    "I4b_vol_expand": 1,
}


def _load_concept_extra(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        f"""
        SELECT trade_date, concept_code, change_pct, top_stock_pct, total_amount
        FROM {concept_index_table()}
        WHERE trade_date BETWEEN %s AND %s
        """,
        (start, end),
    )
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    for c in ("change_pct", "top_stock_pct", "total_amount"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df


def _load_stocks(dates: List[str], stocks: List[str]) -> Dict[str, pd.DataFrame]:
    rows = execute_query(
        """
        SELECT trade_date, stock_code, close_price, high_price, low_price,
               amount, turnover_rate
        FROM trade_stock_daily
        WHERE trade_date BETWEEN %s AND %s AND stock_code IN %s
        """,
        (dates[0], dates[-1], tuple(stocks)),
    )
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return {}
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["stock_code"] = df["stock_code"].astype(str)
    out: Dict[str, pd.DataFrame] = {}
    for name in ("close_price", "high_price", "low_price", "amount", "turnover_rate"):
        df[name] = pd.to_numeric(df[name], errors="coerce")
        out[name] = df.pivot(index="trade_date", columns="stock_code", values=name)
    return out


def _node_of_dates(nodes: List[str], dates: List[str]) -> Dict[str, Optional[str]]:
    out: Dict[str, Optional[str]] = {}
    for d in dates:
        i = bisect.bisect_right(nodes, d)
        out[d] = nodes[i - 1] if i else None
    return out


def _core_agg(dates: List[str], concepts: List[str],
              by_concept: Dict[str, Dict[str, List[str]]],
              node_of: Dict[str, Optional[str]],
              px: Dict[str, pd.DataFrame],
              field: str, how: str) -> pd.DataFrame:
    """按概念日聚合核心票字段; how=sum/mean."""
    frame = px[field]
    out = pd.DataFrame(index=dates, columns=concepts, dtype=float)
    for d in dates:
        per = by_concept.get(node_of.get(d), {}) or {}
        row = frame.loc[d] if d in frame.index else pd.Series(dtype=float)
        for c, stocks in per.items():
            if c not in out.columns:
                continue
            vals = row.reindex(stocks).dropna()
            if how == "sum":
                out.at[d, c] = float(vals.sum()) if len(vals) else np.nan
            else:
                out.at[d, c] = float(vals.mean()) if len(vals) else np.nan
    return out


def _stack(frame: pd.DataFrame, name: str) -> pd.DataFrame:
    s = frame.stack().rename(name).reset_index()
    s.columns = ["trade_date", "concept_code", name]
    return s


def _build_indicators(start: str, end: str) -> Tuple[pd.DataFrame, Dict[str, pd.DataFrame], pd.DataFrame, pd.DataFrame, List[str]]:
    history_start = "2026-05-01"
    panel = _load_panel(start, end)
    nodes, by_stock, _, by_concept = _load_core()
    close = _load_close(history_start, end)
    if panel.empty or close.empty:
        return pd.DataFrame(), {}, pd.DataFrame(), pd.DataFrame(), []

    dates = [str(d) for d in close.index]
    concepts = sorted({c for node in by_concept.values() for c in node})
    node_of = _node_of_dates(nodes, dates)

    stocks = sorted({s for node in by_concept.values()
                     for lst in node.values() for s in lst})
    px = _load_stocks(dates, stocks)
    if not px:
        return pd.DataFrame(), {}, pd.DataFrame(), pd.DataFrame(), []

    extra = _load_concept_extra(history_start, end)
    total_amount = extra.pivot(index="trade_date", columns="concept_code",
                               values="total_amount").reindex(dates)
    top_pct = extra.pivot(index="trade_date", columns="concept_code",
                          values="top_stock_pct").reindex(dates)
    chg_pct = extra.pivot(index="trade_date", columns="concept_code",
                          values="change_pct").reindex(dates)

    core_idx = _core_index(nodes, by_concept, dates)
    core_ret3 = core_idx / core_idx.shift(3) - 1.0
    concept_ret3 = close / close.shift(3) - 1.0

    core_amt = _core_agg(dates, concepts, by_concept, node_of, px, "amount", "sum")
    core_turn = _core_agg(dates, concepts, by_concept, node_of, px, "turnover_rate", "mean")

    # 核心票等权日振幅
    amp = pd.DataFrame(index=dates, columns=concepts, dtype=float)
    hi, lo, cl = px["high_price"], px["low_price"], px["close_price"]
    for d in dates:
        per = by_concept.get(node_of.get(d), {}) or {}
        for c, stocks_c in per.items():
            if c not in amp.columns:
                continue
            h = hi.loc[d].reindex(stocks_c) if d in hi.index else pd.Series(dtype=float)
            l = lo.loc[d].reindex(stocks_c) if d in lo.index else pd.Series(dtype=float)
            k = cl.loc[d].reindex(stocks_c) if d in cl.index else pd.Series(dtype=float)
            with np.errstate(invalid="ignore", divide="ignore"):
                a = ((h - l) / k).replace([np.inf, -np.inf], np.nan).dropna()
            amp.at[d, c] = float(a.mean()) if len(a) else np.nan

    share = core_amt / total_amount
    share_base = share.shift(1).rolling(ROLL, min_periods=ROLL_MIN_PERIODS).mean()
    i1 = (share / share_base - 1.0) * 100.0

    turn_mu = core_turn.shift(1).rolling(ROLL, min_periods=ROLL_MIN_PERIODS).mean()
    turn_sd = core_turn.shift(1).rolling(ROLL, min_periods=ROLL_MIN_PERIODS).std()
    with np.errstate(invalid="ignore", divide="ignore"):
        i2 = (core_turn - turn_mu) / turn_sd
    i2c = i2.where(core_ret3.abs() < 0.02)

    i3 = (core_ret3 - concept_ret3) * 100.0
    i3a = top_pct - chg_pct

    atr20 = amp.rolling(ROLL, min_periods=ROLL_MIN_PERIODS).mean()
    i4a = atr20.rolling(VOL_ROLL, min_periods=VOL_MIN_PERIODS).rank(pct=True) * 100.0
    with np.errstate(invalid="ignore", divide="ignore"):
        i4b = amp / atr20

    frames = {
        "I1_amount_share": i1,
        "I2_turnover_z": i2,
        "I2c_turnover_flat": i2c,
        "I3_core_premium": i3,
        "I3a_top_premium": i3a,
        "I4a_vol_pct": i4a,
        "I4b_vol_expand": i4b,
    }

    ret5 = close.shift(-5) / close - 1.0
    ret10 = close.shift(-10) / close - 1.0
    ex5 = ret5.sub(ret5.mean(axis=1), axis=0)
    ex10 = ret10.sub(ret10.mean(axis=1), axis=0)

    base = panel[["trade_date", "concept_code", "member_count",
                  "state_score", "unified_score"]].copy()
    long = base.merge(_stack(ex5, "fwd5"), on=["trade_date", "concept_code"], how="left")
    long = long.merge(_stack(ex10, "fwd10"), on=["trade_date", "concept_code"], how="left")
    for name, frame in frames.items():
        long = long.merge(_stack(frame, name), on=["trade_date", "concept_code"], how="left")

    return long, frames, close, panel, dates


def _decile(df: pd.DataFrame, col: str, win: Tuple[str, str]) -> Dict[str, Any]:
    d = df[(df["trade_date"] >= win[0]) & (df["trade_date"] <= win[1])]
    d = d.dropna(subset=[col, "fwd5"])
    if d.empty:
        return {"rows": 0, "days": 0, "bins": {}, "spearman": None, "top_bottom": None}
    tmp = d.copy()
    tmp["bin"] = tmp.groupby("trade_date")[col].transform(
        lambda s: pd.qcut(s.rank(method="first"), 10, labels=False, duplicates="drop"))
    tmp = tmp.dropna(subset=["bin"])
    if tmp.empty:
        return {"rows": 0, "days": 0, "bins": {}, "spearman": None, "top_bottom": None}
    per_day = tmp.groupby(["trade_date", "bin"])["fwd5"].mean().reset_index()
    means = per_day.groupby("bin")["fwd5"].mean().sort_index()
    bins = {str(int(k) + 1): round(float(v) * 100, 3) for k, v in means.items()}
    sp = None
    if len(means) >= 3:
        sp = round(float(pd.Series(means.index.to_numpy(), dtype=float)
                         .corr(pd.Series(means.to_numpy(), dtype=float),
                               method="spearman")), 4)
    top_bottom = round(float(means.iloc[-1] - means.iloc[0]) * 100, 3) if len(means) >= 2 else None
    return {
        "rows": int(len(tmp)), "days": int(tmp["trade_date"].nunique()),
        "bins": bins, "spearman": sp, "top_bottom": top_bottom,
    }


def _corr(df: pd.DataFrame, col: str, other: str, win: Tuple[str, str]) -> Optional[float]:
    d = df[(df["trade_date"] >= win[0]) & (df["trade_date"] <= win[1])]
    d = d[[col, other]].dropna()
    if len(d) < 100:
        return None
    return round(float(d.corr(method="spearman").iloc[0, 1]), 4)


def _pre_event(df: pd.DataFrame, frames: Dict[str, pd.DataFrame],
               close: pd.DataFrame, nodes: List[str],
               by_stock: Dict[str, Dict[str, List[str]]],
               start: str, end: str) -> Dict[str, Any]:
    lu = _load_limits(start, end)
    raw = _build_events(nodes, by_stock, lu)
    pos = {d: i for i, d in enumerate(close.index)}
    ev = _flag(raw, "E_core", pos)
    ev = ev[(ev["trade_date"] >= FORMAL_WIN[0]) & (ev["trade_date"] <= FORMAL_WIN[1])]

    out: Dict[str, Any] = {"events": int(len(ev))}
    for name, frame in frames.items():
        pct = frame.rank(axis=1, pct=True) * 100.0
        pre_vals: List[float] = []
        event_vals: List[float] = []
        for r in ev.itertuples():
            if r.trade_date not in pos or r.concept_code not in pct.columns:
                continue
            p = pos[r.trade_date]
            ev_v = pct.at[r.trade_date, r.concept_code]
            if pd.notna(ev_v):
                event_vals.append(float(ev_v))
            vals = []
            for k in PRE_DAYS:
                if p - k < 0:
                    continue
                v = pct.iat[p - k, pct.columns.get_loc(r.concept_code)]
                if pd.notna(v):
                    vals.append(float(v))
            if vals:
                pre_vals.append(float(np.mean(vals)))
        out[name] = {
            "pre_mean_pct": round(float(np.mean(pre_vals)), 2) if pre_vals else None,
            "event_pct": round(float(np.mean(event_vals)), 2) if event_vals else None,
            "pre_n": len(pre_vals),
        }
    return out


def _evaluate_indicators(long: pd.DataFrame, frames: Dict[str, pd.DataFrame],
                         close: pd.DataFrame, nodes: List[str],
                         by_stock: Dict[str, Dict[str, List[str]]],
                         start: str, end: str) -> Dict[str, Any]:
    pre = _pre_event(long, frames, close, nodes, by_stock, start, end)
    res: Dict[str, Any] = {}
    for name, expect in INDICATORS.items():
        diag = _decile(long, name, DIAG_WIN)
        val = _decile(long, name, VAL_WIN)
        formal = _decile(long, name, FORMAL_WIN)
        cu = _corr(long, name, "unified_score", FORMAL_WIN)
        cs = _corr(long, name, "state_score", FORMAL_WIN)
        cm = _corr(long, name, "member_count", FORMAL_WIN)
        pv = pre.get(name) or {}
        pre_mean = pv.get("pre_mean_pct")

        sp = formal.get("spearman")
        tb = formal.get("top_bottom")
        checks = {
            "spearman": sp is not None and sp * expect >= 0.40,
            "top_bottom": tb is not None and tb * expect >= 0.80,
            "both_windows": (
                diag.get("top_bottom") is not None and diag["top_bottom"] * expect > 0
                and val.get("top_bottom") is not None and val["top_bottom"] * expect > 0
            ),
            "corr_unified": cu is not None and abs(cu) < 0.70,
            "corr_state": cs is not None and abs(cs) < 0.70,
            "size": cm is not None and abs(cm) < 0.15,
            "pre_event": (pre_mean is not None
                          and (pre_mean - 50.0) * expect >= PRE_LIFT),
            "sample": (formal.get("rows") or 0) >= MIN_ROWS
                      and (formal.get("days") or 0) >= MIN_DAYS,
        }
        res[name] = {
            "expect_sign": "positive" if expect > 0 else "negative",
            "diag": diag, "val": val, "formal": formal,
            "corr_unified": cu, "corr_state": cs, "corr_member_count": cm,
            "pre_event": pv,
            "passed": all(checks.values()),
            "checks": checks,
            "failed_checks": [k for k, v in checks.items() if not v],
        }
    return res


def scan_daily_signals(start: str = FORMAL_WIN[0],
                       end: str = FORMAL_WIN[1]) -> Dict[str, Any]:
    long, frames, close, panel, dates = _build_indicators(start, end)
    if long.empty:
        return {"ok": False, "message": "窗口内无可盘点数据"}
    nodes, by_stock, _, _ = _load_core()
    results = _evaluate_indicators(long, frames, close, nodes, by_stock, start, end)

    passed = [k for k, v in results.items() if v["passed"]]
    return {
        "ok": True, "start": start, "end": end,
        "rows": int(len(long)),
        "days": int(long["trade_date"].nunique()),
        "concepts": int(long["concept_code"].nunique()),
        "min_members": MIN_MEMBERS,
        "windows": {"diag": list(DIAG_WIN), "val": list(VAL_WIN), "formal": list(FORMAL_WIN)},
        "thresholds": {
            "spearman": 0.40, "top_bottom": 0.80,
            "corr_unified": 0.70, "corr_state": 0.70, "size": 0.15,
            "pre_lift": PRE_LIFT, "min_rows": MIN_ROWS, "min_days": MIN_DAYS,
        },
        "indicators": results,
        "passed": passed,
        "note": "单变量盘点; in-sample, 不作放行依据",
    }
