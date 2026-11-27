# -*- coding: utf-8 -*-
"""M4 评估指标: Rank IC / Newey-West / 分组收益 / TopN 超额与成本.

所有指标都是横截面每日计算后再汇总, 不把不同日期的绝对收益混在一起。
重叠窗口 (h>1) 的 IC 序列用 Newey-West(lag=h) 修正 t 值。
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional

import numpy as np
import pandas as pd

MIN_UNIVERSE = 30


def _clean(x: Any) -> Optional[float]:
    if x is None:
        return None
    try:
        v = float(x)
    except Exception:
        return None
    if np.isnan(v) or np.isinf(v):
        return None
    return v


def _daily_rows(df: pd.DataFrame, signal: str, ret: str,
                min_n: int = MIN_UNIVERSE) -> List[tuple]:
    """按日切出有效样本, 返回 [(date, DataFrame)]."""
    if df.empty or signal not in df.columns or ret not in df.columns:
        return []
    sub = df[["trade_date", "concept_code", signal, ret]].dropna()
    if sub.empty:
        return []
    out = []
    for d, g in sub.groupby("trade_date", sort=True):
        if len(g) < min_n:
            continue
        if g[signal].nunique() < 2:
            continue
        out.append((d, g))
    return out


def ic_series(df: pd.DataFrame, signal: str, ret: str,
              min_n: int = MIN_UNIVERSE) -> pd.Series:
    """每日 Rank IC (Spearman), index = 交易日."""
    values: Dict[str, float] = {}
    for d, g in _daily_rows(df, signal, ret, min_n):
        ic = g[signal].rank().corr(g[ret].rank())
        v = _clean(ic)
        if v is not None:
            values[d] = v
    return pd.Series(values, dtype=float).sort_index()


def newey_west_t(values: Iterable[float], lag: int = 5) -> Optional[float]:
    """Newey-West 修正后的均值 t 值."""
    x = pd.Series(list(values), dtype=float).dropna().to_numpy()
    n = len(x)
    if n < 3:
        return None
    mean = float(x.mean())
    e = x - mean
    gamma0 = float(np.dot(e, e) / n)
    var = gamma0
    lags = max(0, min(int(lag), n - 1))
    for l in range(1, lags + 1):
        gamma = float(np.dot(e[l:], e[:-l]) / n)
        var += 2.0 * (1.0 - l / (lags + 1.0)) * gamma
    if var <= 0:
        return None
    se = np.sqrt(var / n)
    if se == 0:
        return None
    return mean / se


def ic_stats(series: pd.Series, lag: int = 5) -> Dict[str, Any]:
    x = pd.Series(series, dtype=float).dropna()
    if x.empty:
        return {"days": 0, "mean_ic": None, "ic_std": None, "icir": None,
                "ic_pos_ratio": None, "nw_t": None}
    mean = float(x.mean())
    std = float(x.std(ddof=1)) if len(x) > 1 else None
    icir = (mean / std) if std and std > 0 else None
    return {
        "days": int(len(x)),
        "mean_ic": _clean(mean),
        "ic_std": _clean(std),
        "icir": _clean(icir),
        "ic_pos_ratio": _clean((x > 0).mean()),
        "nw_t": _clean(newey_west_t(x, lag=lag)),
    }


def quintile_table(df: pd.DataFrame, signal: str, ret: str,
                   min_n: int = MIN_UNIVERSE, groups: int = 5) -> Dict[str, Any]:
    """每日按信号分 5 组, 汇总各组平均收益与多空价差."""
    per_day: List[pd.Series] = []
    for _, g in _daily_rows(df, signal, ret, min_n):
        ranks = g[signal].rank(method="first")
        try:
            q = pd.qcut(ranks, groups, labels=False)
        except Exception:
            continue
        per_day.append(g.groupby(q)[ret].mean())
    if not per_day:
        return {"groups": [], "spread": None, "spread_ic": None, "days": 0}
    mat = pd.DataFrame(per_day)
    means = mat.mean(numeric_only=True)
    groups_out = []
    for i in range(groups):
        v = _clean(means.get(i))
        groups_out.append({"group": i + 1, "mean_return": v})
    spread = None
    spread_ic = None
    if groups - 1 in mat.columns and 0 in mat.columns:
        s = (mat[groups - 1] - mat[0]).dropna()
        spread = _clean(s.mean())
        # 价差 t 与 IC 一致: 重叠窗口按 h 做 Newey-West 修正, 非 fwd 列回退 lag=5
        lag = 5
        if isinstance(ret, str) and ret.startswith("fwd_"):
            try:
                lag = int(ret.split("_")[-1])
            except ValueError:
                lag = 5
        spread_ic = ic_stats(s, lag=lag)
    return {"groups": groups_out, "spread": spread,
            "spread_stats": spread_ic, "days": int(len(mat))}


def topn_table(df: pd.DataFrame, signal: str, ret: str,
               min_n: int = MIN_UNIVERSE, top_n: int = 20,
               cost_bps: Iterable[int] = (0, 5, 10, 20)) -> Dict[str, Any]:
    """每日取信号前 N, 记录超额、换手与成本敏感度.

    换手按相邻信号日 TopN 名单变化比例计算; 成本按买卖双边计。
    """
    rows = []
    prev_names: Optional[set] = None
    turns: List[float] = []
    for _, g in _daily_rows(df, signal, ret, min_n):
        g = g.sort_values(signal, ascending=False)
        top = g.head(top_n)
        names = set(top["concept_code"].astype(str))
        if prev_names is not None and len(names):
            turns.append(1.0 - len(names & prev_names) / max(1, len(names)))
        prev_names = names
        rows.append({
            "date": g["trade_date"].iloc[0],
            "top": float(top[ret].mean()),
            "universe": float(g[ret].mean()),
        })
    if not rows:
        return {"top_n": top_n, "days": 0}
    frame = pd.DataFrame(rows)
    excess = frame["top"] - frame["universe"]
    turnover = float(np.mean(turns)) if turns else 0.0
    costs = []
    for bp in cost_bps:
        net = excess.mean() - 2.0 * turnover * (bp / 10000.0)
        costs.append({"cost_bps": bp, "net_excess": _clean(net)})
    return {
        "top_n": top_n,
        "days": int(len(frame)),
        "top_return": _clean(frame["top"].mean()),
        "universe_return": _clean(frame["universe"].mean()),
        "excess": _clean(excess.mean()),
        "excess_pos_ratio": _clean((excess > 0).mean()),
        "avg_turnover": _clean(turnover),
        "costs": costs,
    }


def evaluate_signal(df: pd.DataFrame, signal: str, label: str, ret: str,
                    horizon: int, min_n: int = MIN_UNIVERSE,
                    top_n: int = 20) -> Dict[str, Any]:
    ic = ic_series(df, signal, ret, min_n)
    stats = ic_stats(ic, lag=horizon)
    return {
        "signal": signal,
        "label": label,
        "horizon": horizon,
        "ic": stats,
        "quintiles": quintile_table(df, signal, ret, min_n),
        "top": topn_table(df, signal, ret, min_n, top_n=top_n),
    }


def group_returns(df: pd.DataFrame, by: str, ret_cols: Iterable[str],
                  min_rows: int = 50) -> List[Dict[str, Any]]:
    """按阶段/置信度/成员数分层统计前瞻收益."""
    if df.empty or by not in df.columns:
        return []
    cols = [c for c in ret_cols if c in df.columns]
    if not cols:
        return []
    out = []
    for key, g in df.groupby(by, dropna=True, sort=True):
        n = int(g[cols].dropna(how="all").shape[0])
        if n < min_rows:
            continue
        item = {"group": str(key), "rows": n, "days": int(g["trade_date"].nunique())}
        for c in cols:
            item[c] = _clean(pd.to_numeric(g[c], errors="coerce").mean())
        out.append(item)
    return out


def confidence_buckets(df: pd.DataFrame, ret_cols: Iterable[str]) -> List[Dict[str, Any]]:
    """置信度三分位分桶 (低/中/高)."""
    if df.empty or "confidence" not in df.columns:
        return []
    cols = [c for c in ret_cols if c in df.columns]
    sub = df.dropna(subset=["confidence"])
    if sub.empty or sub["confidence"].nunique() < 3:
        return []
    try:
        q = pd.qcut(sub["confidence"].rank(method="first"), 3, labels=False)
    except Exception:
        return []
    sub = sub.assign(_bucket=q.map({0: "低", 1: "中", 2: "高"}))
    return group_returns(sub, "_bucket", cols, min_rows=1)


def member_buckets(df: pd.DataFrame, ret_cols: Iterable[str]) -> List[Dict[str, Any]]:
    """按成分股数量分层."""
    if df.empty or "member_count" not in df.columns:
        return []
    bins = [0, 10, 20, 40, 80, 100000]
    labels = ["<=10", "11-20", "21-40", "41-80", ">80"]
    sub = df.dropna(subset=["member_count"]).copy()
    if sub.empty:
        return []
    sub["_bucket"] = pd.cut(pd.to_numeric(sub["member_count"], errors="coerce"),
                            bins=bins, labels=labels)
    return group_returns(sub, "_bucket", ret_cols, min_rows=30)


def factor_ic_table(df: pd.DataFrame, factors: Iterable[tuple], ret: str,
                    horizon: int, min_n: int = MIN_UNIVERSE) -> List[Dict[str, Any]]:
    """单因子 IC 诊断, 用同一套 IC/ICIR 口径."""
    out = []
    for key, label in factors:
        if key not in df.columns:
            continue
        ic = ic_series(df, key, ret, min_n)
        st = ic_stats(ic, lag=horizon)
        if st["days"] == 0:
            continue
        out.append({"factor": key, "label": label, **st})
    return out
