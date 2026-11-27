# -*- coding: utf-8 -*-
"""M5 事件基线评估: 区分度、提前天数、误报、事件后超额/回撤.

评估单位是 episode; 事件前 h 日用信号区分"会事件"与"不会事件"的概念。
同源字段不进入对应事件的主结论 (见 EXCLUDE), 避免循环论证。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional, Tuple

from datetime import date as _date
from datetime import timedelta

import numpy as np
import pandas as pd

from services.rotation.rotation_core import (
    concept_index_table,
    execute_query,
    member_set_eval_start,
)
from services.rotation.table_router import rotation_table, state_table
from .eval_scope import stage_expr, state_source
from .events import (EVENT_FAMILY, PARAM_SET, PRODUCTION_EVENT_VERSION, SIGNAL_START,
                     load_events)

HORIZONS = (5, 10, 20)
TOP_N = 20
MIN_AUC_POS = 5
MIN_AUC_NEG = 5
MAX_ABS_RET = 0.5

# 口径统一后全部事件族共用同一评估起点 (member_set_eval_start, 默认 2026-08-03):
# 2026-07-31 之前为 M3 权重回溯段, 只展示不评估。
_EVAL_START = member_set_eval_start()
EVAL_START_BY_TYPE = {
    "E1": _EVAL_START, "B2": _EVAL_START, "B3": _EVAL_START,
    "E2": _EVAL_START, "E3": _EVAL_START, "E4": _EVAL_START,
    "B1a": _EVAL_START, "B1b": _EVAL_START,
}

SIGNAL_FIELDS = [
    "unified_score", "strength_pct", "trend_score",
    "breadth_up_ratio", "breadth_ma20_ratio", "breadth_up_chg",
    "limit_up_count", "new_first_board", "crowding_pct",
    "sentiment_score", "turnover_pct", "stage_ferment", "trend_up",
]

# 事件定义用到的字段及其派生来源不能用于预测该事件:
# - 涨停族: 涨停/首板/连板 -> 情绪分
# - 阶段由 情绪(涨停族) + 广度 + 拥挤 + 趋势 + 断板 合成, 因此阶段类事件不能再用这些输入做预测
_LIMIT_FAMILY = {"limit_up_count", "new_first_board", "sentiment_score"}
_STAGE_INPUTS = {"stage_ferment", "sentiment_score", "breadth_up_ratio",
                 "breadth_ma20_ratio", "breadth_up_chg", "crowding_pct",
                 "trend_up", "limit_up_count", "new_first_board"}
EXCLUDE: Dict[str, set] = {
    "E1": _LIMIT_FAMILY | {"stage_ferment", "unified_score"},
    "E2": _STAGE_INPUTS | {"unified_score"},
    "E3": {"trend_up", "breadth_up_ratio", "breadth_ma20_ratio",
           "breadth_up_chg", "stage_ferment", "unified_score"},
    "E4": set(),
    "B1a": _STAGE_INPUTS | {"unified_score"},
    "B1b": _STAGE_INPUTS | {"unified_score"},
    "B2": {"crowding_pct", "sentiment_score", "breadth_up_ratio",
           "breadth_ma20_ratio", "breadth_up_chg", "limit_up_count",
           "new_first_board", "stage_ferment", "unified_score"},
    "B3": {"limit_up_count", "new_first_board", "sentiment_score",
           "stage_ferment", "unified_score"},
}


# ============================================================
# 数据加载
# ============================================================

def _load_signal_panel(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        f"""
        SELECT s.trade_date, s.entity_key AS concept_code,
               s.breadth_up_ratio, s.breadth_ma20_ratio, s.crowding_pct,
               s.sentiment_score, s.turnover_pct, {stage_expr('s')} AS stage,
               r.unified_score, r.strength_pct, r.trend_score, r.trend_state,
               s.limit_up_count, s.new_first_board
        FROM {state_source('s')}
        JOIN {rotation_table()} r
          ON r.trade_date = s.trade_date AND r.concept_code = s.entity_key
        WHERE s.trade_date BETWEEN %s AND %s AND s.entity_type = 'concept'
        ORDER BY s.entity_key, s.trade_date
        """,
        (start, end),
    )
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    num = ["breadth_up_ratio", "breadth_ma20_ratio", "crowding_pct",
           "sentiment_score", "turnover_pct", "unified_score", "strength_pct",
           "trend_score", "limit_up_count", "new_first_board"]
    for c in num:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df["stage_ferment"] = (df["stage"].astype(str) == "ferment").astype(float)
    df["trend_up"] = df["trend_state"].astype(str).isin(["leading", "improving"]).astype(float)
    df["breadth_up_chg"] = df.groupby("concept_code")["breadth_up_ratio"].diff()
    return df


def _load_close(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        f"""
        SELECT trade_date, concept_code, close_idx
        FROM {concept_index_table()}
        WHERE trade_date BETWEEN %s AND %s AND close_idx > 0
        """,
        (start, end),
    )
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return pd.DataFrame()
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["close_idx"] = pd.to_numeric(df["close_idx"], errors="coerce")
    return df.pivot(index="trade_date", columns="concept_code", values="close_idx").sort_index()


# ============================================================
# 指标
# ============================================================

def _auc(y: pd.Series, s: pd.Series) -> Optional[float]:
    df = pd.DataFrame({"y": y, "s": s}).dropna()
    n_pos = int(df["y"].sum())
    n_neg = len(df) - n_pos
    if n_pos < MIN_AUC_POS or n_neg < MIN_AUC_NEG:
        return None
    ranks = df["s"].rank()
    return float((ranks[df["y"] == 1].mean() - (n_pos + 1) / 2.0) / n_neg)


def _bootstrap_ci(values: List[float], fn=np.median, iters: int = 1000) -> Optional[List[float]]:
    vals = [v for v in values if v is not None and np.isfinite(v)]
    if len(vals) < 5:
        return None
    rng = np.random.default_rng(42)
    arr = np.asarray(vals, dtype=float)
    out = [fn(rng.choice(arr, size=len(arr), replace=True)) for _ in range(iters)]
    return [round(float(np.percentile(out, 2.5)), 4),
            round(float(np.percentile(out, 97.5)), 4)]


def _event_window(events: pd.DataFrame, etype: str, dates: List[str],
                  concepts: List[str], horizon: int) -> pd.DataFrame:
    m = pd.DataFrame(False, index=dates, columns=concepts)
    sub = events[events["event_type"] == etype]
    for r in sub.itertuples():
        d = str(r.trade_date)
        if d in m.index and str(r.concept_code) in m.columns:
            m.at[d, str(r.concept_code)] = True
    win = m.astype(int).rolling(horizon, min_periods=horizon).sum().shift(-horizon)
    return win.fillna(0) > 0


def _signal_matrices(df: pd.DataFrame, dates: List[str], concepts: List[str]) -> Dict[str, pd.DataFrame]:
    out: Dict[str, pd.DataFrame] = {}
    for sig in SIGNAL_FIELDS:
        out[sig] = df.pivot(index="trade_date", columns="concept_code", values=sig) \
                     .reindex(index=dates, columns=concepts)
    return out


def _post_event(etype: str, events: pd.DataFrame, excess: pd.DataFrame,
                close: pd.DataFrame, horizon: int) -> Dict[str, Any]:
    vals: List[float] = []
    draws: List[float] = []
    for r in events[events["event_type"] == etype].itertuples():
        d, c = str(r.trade_date), str(r.concept_code)
        if d not in excess.index or c not in excess.columns:
            continue
        v = excess.at[d, c]
        if pd.notna(v) and abs(v) <= MAX_ABS_RET:
            vals.append(float(v))
        if close.empty or d not in close.index or c not in close.columns:
            continue
        pos = close.index.get_loc(d)
        if pos < 20 or pos + horizon >= len(close.index):
            continue
        peak = float(close.iloc[pos - 20:pos + 1][c].max())
        trough = float(close.iloc[pos + 1:pos + horizon + 1][c].min())
        if peak > 0:
            draws.append(trough / peak - 1.0)
    out: Dict[str, Any] = {"post_n": len(vals)}
    if vals:
        arr = np.asarray(vals)
        out["post_mean"] = round(float(arr.mean()) * 100, 2)
        out["post_median"] = round(float(np.median(arr)) * 100, 2)
        out["success_rate"] = round(float((arr > 0).mean()), 4)
        out["success_strong"] = round(float((arr > 0.03).mean()), 4)
    if draws:
        arr = np.asarray(draws)
        out["drawdown_mean"] = round(float(arr.mean()) * 100, 2)
        out["drawdown_median"] = round(float(np.median(arr)) * 100, 2)
        out["ebb_success"] = round(float((arr <= -0.10).mean()), 4)
    return out


# ============================================================
# 单事件类型评估
# ============================================================

def _evaluate_type(etype: str, events: pd.DataFrame, horizon: int,
                   dates: List[str], concepts: List[str],
                   signals: Dict[str, pd.DataFrame],
                   excess: pd.DataFrame, close: pd.DataFrame,
                   eval_start: str = SIGNAL_START,
                   family_map: Optional[Dict[str, str]] = None) -> List[Dict[str, Any]]:
    sub_events = events[(events["event_type"] == etype)
                        & (events["trade_date"] >= eval_start)]
    win = _event_window(sub_events, etype, dates, concepts, horizon)
    window_idx = {d: i for i, d in enumerate(dates)}
    eval_idx0 = next((i for i, d in enumerate(dates) if d >= eval_start), 0)
    dates_eval = dates[eval_idx0:]
    rows: List[Dict[str, Any]] = []
    for sig, mat in signals.items():
        if sig in EXCLUDE.get(etype, set()):
            continue
        auc_days: List[float] = []
        hits = selected = positives = universe = 0
        top = (mat.rank(axis=1, ascending=False, method="first") <= TOP_N)
        lead_vals: List[float] = []
        recall_num = recall_den = 0
        for t in dates_eval:
            y = win.loc[t]
            s = mat.loc[t]
            yv = y.dropna()
            sv = s.dropna()
            idx = yv.index.intersection(sv.index)
            if len(idx) < TOP_N:
                continue
            y2 = yv.reindex(idx)
            a = _auc(y2, sv.reindex(idx))
            if a is not None:
                auc_days.append(a)
            top_idx = sv.reindex(idx).sort_values(ascending=False).head(TOP_N).index
            h = int(y2.reindex(top_idx).sum())
            hits += h
            selected += len(top_idx)
            positives += int(y2.sum())
            universe += len(idx)
        # 召回/提前天数: 事件前 h 日是否进过 Top20
        for r in sub_events.itertuples():
            d, c = str(r.trade_date), str(r.concept_code)
            if d not in window_idx or c not in top.columns:
                continue
            j = window_idx[d]
            lo = max(eval_idx0, j - horizon)
            seen = False
            valid = False
            first = None
            for k in range(lo, j):
                if not np.isfinite(mat.iloc[k][c]):
                    continue
                valid = True
                if bool(top.iloc[k][c]):
                    seen = True
                    if first is None:
                        first = k
            if not valid:
                continue
            recall_den += 1
            if seen:
                recall_num += 1
                lead_vals.append(j - first)
        post = _post_event(etype, events[(events["event_type"] == etype)
                                         & (events["trade_date"] >= SIGNAL_START)],
                           excess, close, horizon)
        rec = {
            "event_type": etype,
            "event_family": (family_map or EVENT_FAMILY).get(etype, EVENT_FAMILY.get(etype)),
            "signal": sig, "horizon": horizon,
            "n_events": int(len(sub_events)),
            "n_events_eval": recall_den,
            "auc": round(float(np.mean(auc_days)), 4) if auc_days else None,
            "auc_ci": _bootstrap_ci(auc_days, np.mean),
            "auc_days": len(auc_days),
            "precision20": round(hits / selected, 4) if selected else None,
            "base_rate": round(positives / universe, 4) if universe else None,
            "lift": round((hits / selected) / (positives / universe), 2) if selected and positives else None,
            "recall20": round(recall_num / recall_den, 4) if recall_den else None,
            "lead_median": round(float(np.median(lead_vals)), 1) if lead_vals else None,
            "lead_ci": _bootstrap_ci(lead_vals),
            "lead_n": len(lead_vals),
            "post_n": post.get("post_n"),
            "post_mean": post.get("post_mean"),
            "post_median": post.get("post_median"),
            "success_rate": post.get("success_rate"),
            "success_strong": post.get("success_strong"),
            "drawdown_mean": post.get("drawdown_mean"),
            "drawdown_median": post.get("drawdown_median"),
            "ebb_success": post.get("ebb_success"),
        }
        rows.append(rec)
    return rows


# ============================================================
# 主入口
# ============================================================

def evaluate_baseline(signal_start: str = SIGNAL_START, signal_end: Optional[str] = None,
                      end: Optional[str] = None,
                      horizons: Tuple[int, ...] = HORIZONS,
                      version: str = PRODUCTION_EVENT_VERSION, param_set: str = PARAM_SET,
                      events: Optional[pd.DataFrame] = None,
                      event_family: Optional[Dict[str, str]] = None,
                      eval_starts: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    end = end or _latest_date()
    signal_end = signal_end or end
    family = event_family or EVENT_FAMILY
    starts = eval_starts or EVAL_START_BY_TYPE
    min_start = min(starts.get(k, signal_start) for k in family)
    events = events if events is not None else load_events(version, param_set, min_start, signal_end)
    if events.empty:
        return {"ok": False, "message": "事件标签为空, 请先构建"}
    df = _load_signal_panel(min_start, signal_end)
    if df.empty:
        return {"ok": False, "message": "信号数据为空"}
    # 指数多取 45 天, 供事件前 20 日高点与冷区判定使用
    y, m, d = (int(x) for x in min_start.split("-"))
    close_start = (_date(y, m, d) - timedelta(days=45)).isoformat()
    close = _load_close(close_start, end)
    if close.empty:
        return {"ok": False, "message": "指数数据为空"}
    dates = [str(x) for x in close.index if min_start <= str(x) <= signal_end]
    concepts = [str(c) for c in close.columns]
    signals = _signal_matrices(df, dates, concepts)
    ret = {h: close.shift(-h) / close - 1.0 for h in horizons}
    excess = {h: ret[h].sub(ret[h].mean(axis=1), axis=0) for h in horizons}

    results: List[Dict[str, Any]] = []
    for h in horizons:
        for etype in family:
            est = starts.get(etype, signal_start)
            if (events[(events["event_type"] == etype)
                       & (events["trade_date"] >= est)].empty):
                continue
            results.extend(_evaluate_type(etype, events, h, dates, concepts,
                                          signals, excess[h], close, eval_start=est,
                                          family_map=family))
    counts: List[Dict[str, Any]] = []
    for etype in family:
        est = starts.get(etype, signal_start)
        sub = events[(events["event_type"] == etype) & (events["trade_date"] >= est)]
        counts.append({"event_type": etype, "episodes": int(len(sub)),
                       "concepts": int(sub["concept_code"].nunique())})
    return {
        "ok": True, "version": version, "param_set": param_set,
        "signal_start": min_start, "signal_start_by_type": starts,
        "end": end,
        "event_counts": counts,
        "event_version": version,
        "independence_excludes": {k: sorted(v) for k, v in EXCLUDE.items()},
        "results": results,
    }


def _latest_date() -> str:
    rows = execute_query(f"SELECT MAX(trade_date) AS d FROM {state_table()}")
    return str(rows[0]["d"])[:10] if rows and rows[0]["d"] else SIGNAL_START


def evaluate_split(diagnosis_start: str, split_end: str,
                   validation_start: str, data_end: str,
                   horizons: Tuple[int, ...] = HORIZONS,
                   version: str = PRODUCTION_EVENT_VERSION,
                   param_set: str = PARAM_SET,
                   event_family: Optional[Dict[str, str]] = None,
                   eval_starts: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """诊断窗/验证窗分别评估, 并给出方向一致性."""
    diag = evaluate_baseline(diagnosis_start, signal_end=split_end, end=data_end,
                             horizons=horizons, version=version, param_set=param_set,
                             event_family=event_family, eval_starts=eval_starts)
    val = evaluate_baseline(validation_start, signal_end=data_end, end=data_end,
                            horizons=horizons, version=version, param_set=param_set,
                            event_family=event_family, eval_starts=eval_starts)
    if not diag.get("ok") or not val.get("ok"):
        return {"ok": False, "message": "诊断或验证窗数据为空"}
    vmap = {(r["event_type"], r["signal"], r["horizon"]): r for r in val["results"]}
    consistency: List[Dict[str, Any]] = []
    for d in diag["results"]:
        key = (d["event_type"], d["signal"], d["horizon"])
        v = vmap.get(key)
        if not v:
            continue
        direction_same = None
        if d["auc"] is not None and v["auc"] is not None:
            direction_same = (d["auc"] >= 0.5) == (v["auc"] >= 0.5)
        consistency.append({
            "event_type": d["event_type"], "signal": d["signal"],
            "horizon": d["horizon"],
            "auc_diag": d["auc"], "auc_val": v["auc"],
            "lead_diag": d["lead_median"], "lead_val": v["lead_median"],
            "direction_same": direction_same,
            "pass_diag": _pass_gate(d, v["event_type"]),
            "pass_val": _pass_gate(v, v["event_type"]),
        })
    return {
        "ok": True, "diagnosis_start": diagnosis_start, "diagnosis_end": split_end,
        "validation_start": validation_start, "validation_end": data_end,
        "diagnosis": diag, "validation": val, "consistency": consistency,
    }


def _pass_gate(row: Dict[str, Any], etype: str) -> bool:
    """启动门槛: AUC>=0.60 且 CI 下限>0.50; 同时要求提前天数中位>=2 (有值)."""
    ci = row.get("auc_ci") or [None, None]
    if row.get("auc") is None or ci[0] is None:
        return False
    if row["auc"] < 0.60 or ci[0] <= 0.50:
        return False
    lead = row.get("lead_median")
    return lead is not None and lead >= 2


def _drawdown_matrix(close: pd.DataFrame, dates: List[str],
                     horizon: int = 10, lookback: int = 20) -> pd.DataFrame:
    """事件前 lookback 日高点 -> 事件后 horizon 日最低点的回撤."""
    idx = close.index
    dd = pd.DataFrame(index=dates, columns=close.columns, dtype=float)
    for d in dates:
        pos = idx.get_loc(d)
        if pos < lookback or pos + horizon >= len(idx):
            continue
        peak = close.iloc[pos - lookback:pos + 1].max()
        trough = close.iloc[pos + 1:pos + 1 + horizon].min()
        dd.loc[d] = (trough / peak - 1.0).values
    return dd


def ebb_drawdown_avoidance(signal_start: str = SIGNAL_START,
                           signal_end: Optional[str] = None,
                           end: Optional[str] = None,
                           horizon: int = 10) -> Dict[str, Any]:
    """退潮预警: Top20 信号组的回撤是否比全样本更深(更深=预警有效)."""
    end = end or _latest_date()
    signal_end = signal_end or end
    df = _load_signal_panel(signal_start, signal_end)
    if df.empty:
        return {"ok": False, "message": "信号数据为空"}
    y, m, d = (int(x) for x in signal_start.split("-"))
    close = _load_close((_date(y, m, d) - timedelta(days=45)).isoformat(), end)
    dates = [str(x) for x in close.index if signal_start <= str(x) <= signal_end]
    dd = _drawdown_matrix(close, dates, horizon=horizon)
    signals = _signal_matrices(df, dates, [str(c) for c in close.columns])
    rows: List[Dict[str, Any]] = []
    for sig, mat in signals.items():
        vals: List[float] = []
        top_means: List[float] = []
        uni_means: List[float] = []
        for d in dates:
            ddv = dd.loc[d].dropna()
            sv = mat.loc[d].dropna()
            idx = ddv.index.intersection(sv.index)
            if len(idx) < TOP_N:
                continue
            top = sv.reindex(idx).sort_values(ascending=False).head(TOP_N).index
            top_dd = float(ddv.reindex(top).mean())
            uni_dd = float(ddv.reindex(idx).mean())
            top_means.append(top_dd)
            uni_means.append(uni_dd)
            vals.append(uni_dd - top_dd)
        if not vals:
            continue
        rows.append({
            "signal": sig, "horizon": horizon, "days": len(vals),
            "top_dd_mean": round(float(np.mean(top_means)) * 100, 2),
            "universe_dd_mean": round(float(np.mean(uni_means)) * 100, 2),
            "avoidance_pp": round(float(np.mean(vals)) * 100, 2),
            "avoidance_ci": _bootstrap_ci(vals, np.mean),
            "pass": bool(np.mean(vals) * 100 >= 5.0),
        })
    rows.sort(key=lambda r: r["avoidance_pp"], reverse=True)
    return {"ok": True, "signal_start": signal_start, "signal_end": signal_end,
            "horizon": horizon, "results": rows}
