# -*- coding: utf-8 -*-
"""Q3a 当期启动: 口径优化与补格的离线试算.

只读状态/事件/点火/指数表, 不写任何生产表。
统一指标: 覆盖、语义纯度(当日未启动占比)、5 日启动率、对照增量、收益参考、稳定。
"""
from __future__ import annotations

from typing import Any, Dict, List, Tuple

import numpy as np
import pandas as pd

from services.rotation.rotation_core import execute_query
from .row_audit import (
    EARLY_STAGES, STARTED_STAGES, _load_events, _load_ignition, _load_index,
    _load_state,
)

SEED = 20261112


def _panel(start: str, end: str) -> pd.DataFrame:
    """构造逐概念日面板: 状态证据 + 点火 + 事件 + 未来 5 日阶段 + 收益."""
    st = _load_state(start, end)
    if st.empty:
        return st
    st = st.sort_values(["concept_code", "trade_date"]).reset_index(drop=True)
    ev = pd.json_normalize(st["evidence"]).add_prefix("ev_")
    df = pd.concat([st[["trade_date", "concept_code", "stage", "stage_days"]], ev], axis=1)

    ig = _load_ignition(start, end)
    if not ig.empty:
        ig = ig.rename(columns={"tier": "ig_tier"})
        df = df.merge(ig[["trade_date", "concept_code", "ig_tier", "core_ret5"]],
                      on=["trade_date", "concept_code"], how="left")
    else:
        df["ig_tier"] = None
        df["core_ret5"] = np.nan

    events = _load_events(start, end, "evt_v6")
    for et in ("E1", "E4"):
        sub = events[events["event_type"] == et] if not events.empty else events
        keys = set(zip(sub["trade_date"], sub["concept_code"])) \
            if not sub.empty else set()
        df[et.lower()] = [((r.trade_date, r.concept_code) in keys)
                          for r in df.itertuples()]

    ix = _load_index(start, end).sort_values(["concept_code", "trade_date"])
    gix = ix.groupby("concept_code", sort=False)
    ix["fwd5"] = gix["close_idx"].transform(lambda s: s.shift(-5) / s - 1.0)
    ix["fwd10"] = gix["close_idx"].transform(lambda s: s.shift(-10) / s - 1.0)
    ix["mkt5"] = ix.groupby("trade_date")["fwd5"].transform("mean")
    ix["mkt10"] = ix.groupby("trade_date")["fwd10"].transform("mean")
    ix["ex5"] = ix["fwd5"] - ix["mkt5"]
    ix["ex10"] = ix["fwd10"] - ix["mkt10"]
    df = df.merge(ix[["trade_date", "concept_code", "fwd5", "fwd10", "ex5", "ex10"]],
                  on=["trade_date", "concept_code"], how="left")

    # 未来 5 日是否进入 ferment/advance (不含当日)
    g = df.groupby("concept_code", sort=False)
    future = []
    for h in range(1, 6):
        future.append(g["stage"].shift(-h))
    fut = pd.concat(future, axis=1)
    df["started_5d"] = fut.apply(
        lambda r: bool({x for x in r if isinstance(x, str)} & {"ferment", "advance"}),
        axis=1)
    # 前一交易日的状态与热度变化, 供先验与 ML 使用 (只用 t-1 及之前)
    df["prev_stage"] = g["stage"].shift(1)
    df["prev_stage_days"] = g["stage_days"].shift(1)
    for c in ("ev_v5", "ev_v5_s", "ev_accel_s", "ev_breadth_up_ratio",
              "ev_heat_v2", "ev_turn_rank", "ev_crowd", "ev_ppos"):
        if c in df.columns:
            df[f"prev_{c}"] = g[c].shift(1)
            df[f"prev_{c}_diff"] = df[f"prev_{c}"] - g[c].shift(2)
    df["prev_ig"] = g["ig_tier"].shift(1).notna()
    df["prev_e1"] = g["e1"].shift(1).astype(bool)
    return df


def _eval(df: pd.DataFrame, mask: pd.Series, name: str) -> Dict[str, Any]:
    """统一指标: 语义纯度 / 5 日启动率 / 同日同阶段对照增量 / 收益参考 / 稳定."""
    sig = df[mask.fillna(False)]
    if sig.empty:
        return {"name": name, "n": 0}
    keys = sig[["trade_date", "stage"]].drop_duplicates()
    ctrl = df[~mask.fillna(False)].merge(keys, on=["trade_date", "stage"], how="inner")
    rate = float(sig["started_5d"].mean())
    ctrl_rate = float(ctrl["started_5d"].mean()) if len(ctrl) else None
    f5 = sig["fwd5"].dropna()
    f10 = sig["fwd10"].dropna()
    monthly = sig.groupby(sig["trade_date"].str[:7]).size()
    return {
        "name": name,
        "n": int(len(sig)),
        "days": int(sig["trade_date"].nunique()),
        "concepts": int(sig["concept_code"].nunique()),
        "pure_share": round(float(sig["stage"].isin(EARLY_STAGES).mean()), 4),
        "started_5d": round(rate, 4),
        "ctrl_started_5d": None if ctrl_rate is None else round(ctrl_rate, 4),
        "lift": None if ctrl_rate is None else round(rate - ctrl_rate, 4),
        "fwd5_mean": round(float(f5.mean()) * 100, 2) if len(f5) else None,
        "fwd5_pos": round(float((f5 > 0).mean()), 4) if len(f5) else None,
        "fwd10_mean": round(float(f10.mean()) * 100, 2) if len(f10) else None,
        "month_min": int(monthly.min()) if len(monthly) else None,
        "month_max": int(monthly.max()) if len(monthly) else None,
    }


def run_rule(df: pd.DataFrame) -> Dict[str, Any]:
    """RULE 点火: R1 低位点火 / R2 位置分型 / R3 概率校准."""
    out: Dict[str, Any] = {}
    ig = df["ig_tier"].notna()
    out["R0_全量点火"] = _eval(df, ig, "全量点火")
    for t in ("T1", "T2", "T3"):
        out[f"R0_{t}"] = _eval(df, ig & (df["ig_tier"] == t), t)
    # R1: 只保留触发日未启动的点火
    out["R1_低位点火"] = _eval(df, ig & df["stage"].isin(EARLY_STAGES), "低位点火")
    # R2: 按位置分型, 启动型 < 0.40, 加速型 >= 0.40
    out["R2_启动型"] = _eval(df, ig & (df["ev_ppos"] < 0.40), "启动型")
    out["R2_加速型"] = _eval(df, ig & (df["ev_ppos"] >= 0.40), "加速型")
    return out


def run_event(df: pd.DataFrame) -> Dict[str, Any]:
    """EVENT: E1 分级 / E1+E4 组合 / E1 与点火交集."""
    out: Dict[str, Any] = {}
    e1 = df["e1"]
    out["E1_全量"] = _eval(df, e1, "E1 全量")
    out["E1a_低位"] = _eval(df, e1 & (df["ev_ppos"] < 0.35), "E1 低位")
    out["E1a_中位"] = _eval(df, e1 & df["ev_ppos"].between(0.35, 0.60),
                            "E1 中位")
    out["E1a_高位"] = _eval(df, e1 & (df["ev_ppos"] > 0.60), "E1 高位")
    out["E1b_E4"] = _eval(df, df["e4"], "E4 单独")
    out["E1b_组合"] = _eval(df, e1 | df["e4"], "E1+E4")
    out["E1c_交集"] = _eval(df, e1 & df["ig_tier"].notna(), "E1 且点火")
    return out


def _stage_bucket(days) -> str:
    if pd.isna(days):
        return "na"
    d = int(days)
    if d <= 2:
        return "1-2"
    if d <= 5:
        return "3-5"
    if d <= 10:
        return "6-10"
    return "11+"


def run_prior(df: pd.DataFrame) -> Dict[str, Any]:
    """PRIOR: P(当日启动 | 昨日阶段, 阶段天数桶), 扩展窗口只用历史."""
    d = df.copy()
    d["bucket"] = d["prev_stage_days"].apply(_stage_bucket)
    d = d.sort_values(["trade_date", "concept_code"]).reset_index(drop=True)
    # 扩展窗口: 逐日累积 (阶段, 桶) 的启动次数与样本数
    hist: Dict[Tuple[str, str], List[int]] = {}
    prior = np.full(len(d), np.nan)
    dates = d["trade_date"].values
    keys = list(zip(d["prev_stage"].values, d["bucket"].values))
    ys = d["e1"].astype(float).values
    cur_date = None
    day_start = 0
    pending: List[Tuple[int, Tuple[str, str], float]] = []
    for i in range(len(d)):
        if dates[i] != cur_date:
            # 先结算上一日, 保证只用 t-1 及之前
            for j, k, y in pending:
                s, n = hist.get(k, [0.0, 0])
                hist[k] = [s + y, n + 1]
            pending = []
            cur_date = dates[i]
        k = keys[i]
        s, n = hist.get(k, [0.0, 0])
        if n >= 30:
            prior[i] = (s + 1.0) / (n + 2.0)
        pending.append((i, k, ys[i]))
    d["prior"] = prior
    # 不足样本时退到昨日阶段级, 再退到全局
    stage_stat = d.groupby("prev_stage")["e1"].agg(["sum", "count"]).to_dict("index")
    glob = float(d["e1"].mean())
    def _fill(r):
        if not pd.isna(r["prior"]):
            return r["prior"]
        st = stage_stat.get(r["prev_stage"])
        if st and st["count"] >= 30:
            return (st["sum"] + 1.0) / (st["count"] + 2.0)
        return glob
    d["prior"] = d.apply(_fill, axis=1)
    y = d["e1"].astype(float)
    brier = float(np.mean((d["prior"] - y) ** 2))
    base = float(np.mean((glob - y) ** 2))
    by_stage = {}
    for s, g in d.groupby("prev_stage"):
        by_stage[str(s)] = {
            "n": int(len(g)),
            "prior_mean": round(float(g["prior"].mean()), 4),
            "actual": round(float(g["e1"].mean()), 4),
        }
    return {
        "name": "PRIOR 阶段先验", "n": int(len(d)),
        "brier": round(brier, 6), "brier_base": round(base, 6),
        "global_rate": round(glob, 4),
        "top10_rate": round(float(d.nlargest(int(len(d) * 0.1), "prior")["e1"].mean()), 4),
        "by_stage": by_stage,
    }


def run_xsec(df: pd.DataFrame) -> Dict[str, Any]:
    """XSEC: 当日启动候选分的截面分位 (连续量, 非二值)."""
    d = df.copy()
    d["rk_v5s"] = d.groupby("trade_date")["ev_v5_s"].rank(pct=True)
    d["rk_acc"] = d.groupby("trade_date")["ev_accel_s"].rank(pct=True)
    d["rk_breadth"] = d.groupby("trade_date")["ev_breadth_up_ratio"].rank(pct=True)
    d["rk_pos"] = d.groupby("trade_date")["ev_ppos"].rank(pct=True)
    d["raw"] = (0.30 * (1.0 - d["rk_pos"]) + 0.25 * d["rk_v5s"]
                + 0.20 * d["rk_acc"] + 0.25 * d["rk_breadth"])
    d["xsec"] = d.groupby("trade_date")["raw"].rank(pct=True)
    out: Dict[str, Any] = {}
    for lo, hi, name in ((0.0, 0.1, "Bottom10"), (0.1, 0.2, "Bottom20"),
                         (0.8, 0.9, "Top20"), (0.9, 1.0, "Top10")):
        m = d["xsec"].between(lo, hi, inclusive="left") if hi < 1 else d["xsec"].between(lo, hi)
        sig = d[m]
        out[name] = {
            "n": int(len(sig)),
            "e1_rate": round(float(sig["e1"].mean()), 4),
            "started_5d": round(float(sig["started_5d"].mean()), 4),
            "fwd5_mean": round(float(sig["fwd5"].dropna().mean()) * 100, 2)
            if sig["fwd5"].notna().any() else None,
        }
    return {"name": "XSEC 启动候选分", "bands": out}


def run_ml(df: pd.DataFrame) -> Dict[str, Any]:
    """ML: 标签当日 E1, 特征只用 t-1 及之前; 按日期前 70/30 切分."""
    from sklearn.ensemble import GradientBoostingClassifier
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import roc_auc_score, brier_score_loss

    d = df.sort_values(["trade_date", "concept_code"]).reset_index(drop=True)
    feat = [c for c in ("prev_ev_v5", "prev_ev_v5_s", "prev_ev_accel_s",
                        "prev_ev_breadth_up_ratio", "prev_ev_heat_v2",
                        "prev_ev_turn_rank", "prev_ev_crowd", "prev_ev_ppos",
                        "prev_stage_days", "prev_ev_v5_s_diff",
                        "prev_ev_breadth_up_ratio_diff", "prev_ev_heat_v2_diff")
            if c in d.columns]
    stage_d = pd.get_dummies(d["prev_stage"].fillna("na"), prefix="st").astype(float)
    X = pd.concat([d[feat], stage_d,
                   d[["prev_ig", "prev_e1"]].astype(float)], axis=1)
    X = X.replace([np.inf, -np.inf], np.nan).fillna(0.0)
    y = d["e1"].astype(int)
    dates = sorted(d["trade_date"].unique())
    cut = dates[int(len(dates) * 0.7)]
    tr = d["trade_date"] < cut
    va = ~tr
    res: Dict[str, Any] = {"name": "ML 当日启动", "cut": cut,
                           "train": int(tr.sum()), "valid": int(va.sum())}
    if y[tr].sum() < 50 or y[va].sum() < 20:
        res["ok"] = False
        return res
    models = {
        "logit": LogisticRegression(max_iter=2000, class_weight="balanced"),
        "gbdt": GradientBoostingClassifier(n_estimators=120, max_depth=3,
                                           learning_rate=0.05, subsample=0.8,
                                           random_state=SEED),
    }
    for name, model in models.items():
        model.fit(X[tr], y[tr])
        p = model.predict_proba(X[va])[:, 1]
        base = float(y[tr].mean())
        res[name] = {
            "auc": round(float(roc_auc_score(y[va], p)), 4),
            "brier": round(float(brier_score_loss(y[va], p)), 6),
            "brier_base": round(float(np.mean((base - y[va]) ** 2)), 6),
            "top1_share": round(float((p >= 0.9).mean()), 4),
            "top10_rate": round(float(y[va][p >= np.quantile(p, 0.9)].mean()), 4),
            "valid_pos": int(y[va].sum()),
        }
    return res


def run_all(start: str = "2026-01-26", end: str = "2026-11-11") -> Dict[str, Any]:
    df = _panel(start, end)
    if df.empty:
        return {"ok": False, "message": "区间无面板数据"}
    return {
        "ok": True, "start": start, "end": end,
        "rows": int(len(df)), "e1_rows": int(df["e1"].sum()),
        "rule": run_rule(df),
        "event": run_event(df),
        "prior": run_prior(df),
        "xsec": run_xsec(df),
        "ml": run_ml(df),
    }
