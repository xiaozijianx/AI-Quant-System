# -*- coding: utf-8 -*-
"""M4 权重校准: 分层网格 + 训练/验证 + 换手约束.

只生成建议, 不自动写入线上权重; 是否采用由用户确认。
分层顺序: 趋势/情绪 -> 情绪子权重 -> 风险惩罚, 每层用训练段 5 日 IC 选优,
再用验证段 5/10 日 IC 与 Top20 换手做采用判断。
"""
from __future__ import annotations

import time
from collections import OrderedDict
from typing import Any, Dict, Iterable, List, Optional

import pandas as pd

from . import dataset as ds
from . import metrics as mt

# 与线上快照 (M2) 一致的基准权重
BASE_WEIGHTS = {
    "trend": 0.55,
    "sentiment": 0.45,
    "risk": 0.10,
    "heat": 0.50,
    "breadth": 0.30,
    "leader": 0.20,
}
TREND_SPLIT = {"strength": 0.60, "trend_state": 0.40}

TREND_GRID = [0.45, 0.50, 0.55, 0.60, 0.65]
SENTIMENT_GRID = [
    # (heat, breadth, leader), 广度缺失时按热度/龙头重新归一
    (0.40, 0.30, 0.30),
    (0.40, 0.40, 0.20),
    (0.50, 0.20, 0.30),
    (0.50, 0.30, 0.20),
    (0.50, 0.40, 0.10),
    (0.60, 0.20, 0.20),
    (0.60, 0.30, 0.10),
]
RISK_GRID = [0.05, 0.10, 0.15]

_CACHE: "OrderedDict[tuple, tuple]" = OrderedDict()
_CACHE_MAX = 4
_CACHE_TTL = 300.0


def _r(v: Any, digits: int = 4) -> Optional[float]:
    if v is None:
        return None
    try:
        x = float(v)
    except Exception:
        return None
    if pd.isna(x):
        return None
    return round(x, digits)


def _num(df: pd.DataFrame, col: str) -> pd.Series:
    if col not in df.columns:
        return pd.Series(pd.NA, index=df.index, dtype="float64")
    return pd.to_numeric(df[col], errors="coerce")


def _trend_score(df: pd.DataFrame) -> pd.Series:
    """与快照同口径: 强度 0.60 + 趋势状态 0.40, 缺一维时用另一维."""
    strength = _num(df, "c_strength_pct")
    state = _num(df, "c_trend_state_pct")
    full = TREND_SPLIT["strength"] * strength + TREND_SPLIT["trend_state"] * state
    return full.where(strength.notna() & state.notna(), strength.fillna(state))


def _sentiment_score(df: pd.DataFrame, w: Dict[str, float]) -> pd.Series:
    """情绪分: 仅对可用维度归一再加权, 与线上 M1/M2 行为一致."""
    comps = {
        "heat": _num(df, "c_heat_pct"),
        "breadth": _num(df, "c_breadth_pct"),
        "leader": _num(df, "c_leader_pct"),
    }
    num = pd.Series(0.0, index=df.index)
    den = pd.Series(0.0, index=df.index)
    for key, values in comps.items():
        wv = float(w.get(key, 0.0))
        mask = values.notna() & (wv > 0)
        num = num.add(values.where(mask, 0.0) * wv)
        den = den.add(mask.astype(float) * wv)
    return num / den.where(den > 0)


def unified_score(df: pd.DataFrame, w: Dict[str, float]) -> pd.Series:
    trend = _trend_score(df)
    senti = _sentiment_score(df, w)
    risk_pct = _num(df, "risk_pct")
    score = (w["trend"] * trend + w["sentiment"] * senti
             - float(w.get("risk", 0.0)) * risk_pct)
    return score.clip(lower=0.0, upper=100.0)


def _score_ic(df: pd.DataFrame, score: pd.Series, ret: str,
              min_n: int) -> Dict[str, Any]:
    if df.empty:
        return {"days": 0, "mean_ic": None}
    frame = df.assign(_score=score)
    ic = mt.ic_series(frame, "_score", ret, min_n)
    st = mt.ic_stats(ic, lag=int(ret.split("_")[-1]))
    return {"days": st["days"], "mean_ic": st["mean_ic"],
            "icir": st["icir"], "nw_t": st["nw_t"]}


def _turnover(df: pd.DataFrame, score: pd.Series, top_n: int,
              min_n: int) -> Optional[float]:
    frame = df.assign(_score=score)[["trade_date", "concept_code", "_score"]].dropna()
    if frame.empty:
        return None
    prev = None
    turns = []
    for _, g in frame.groupby("trade_date", sort=True):
        if len(g) < min_n:
            continue
        names = set(g.sort_values("_score", ascending=False)
                    .head(top_n)["concept_code"].astype(str))
        if prev is not None and names:
            turns.append(1.0 - len(names & prev) / max(1, len(names)))
        prev = names
    return float(pd.Series(turns).mean()) if turns else None


def _weights_out(w: Dict[str, float]) -> Dict[str, float]:
    return {k: round(float(v), 2) for k, v in w.items()}


def _evaluate(df: pd.DataFrame, w: Dict[str, float], top_n: int,
              min_n: int) -> Dict[str, Any]:
    score = unified_score(df, w)
    return {
        "weights": _weights_out(w),
        "ic_5": _score_ic(df, score, "fwd_5", min_n),
        "ic_10": _score_ic(df, score, "fwd_10", min_n),
        "turnover": _turnover(df, score, top_n, min_n),
    }


def _candidate(train: pd.DataFrame, valid: pd.DataFrame, w: Dict[str, float],
               top_n: int, min_n: int) -> Dict[str, Any]:
    score_train = unified_score(train, w)
    score_valid = unified_score(valid, w)
    return {
        "weights": _weights_out(w),
        "train_5d_ic": _r(_score_ic(train, score_train, "fwd_5", min_n).get("mean_ic")),
        "train_10d_ic": _r(_score_ic(train, score_train, "fwd_10", min_n).get("mean_ic")),
        "valid_5d_ic": _r(_score_ic(valid, score_valid, "fwd_5", min_n).get("mean_ic")),
        "valid_10d_ic": _r(_score_ic(valid, score_valid, "fwd_10", min_n).get("mean_ic")),
    }


def _merge(base: Dict[str, float], **updates) -> Dict[str, float]:
    out = dict(base)
    out.update(updates)
    return out


def build_calibration(start: Optional[str] = None, end: Optional[str] = None,
                      top_n: int = 20, min_n: int = 30,
                      train_ratio: float = 0.7, force: bool = False) -> Dict[str, Any]:
    key = (start, end, int(top_n), int(min_n), float(train_ratio))
    if not force and key in _CACHE:
        ts, cached = _CACHE[key]
        if time.time() - ts <= _CACHE_TTL:
            _CACHE.move_to_end(key)
            return cached
    result = _build(start, end, top_n, min_n, train_ratio)
    _CACHE[key] = (time.time(), result)
    while len(_CACHE) > _CACHE_MAX:
        _CACHE.popitem(last=False)
    return result


def _build(start: Optional[str], end: Optional[str], top_n: int,
           min_n: int, train_ratio: float) -> Dict[str, Any]:
    data = ds.load_dataset(start=start, end=end)
    df = data.get("df")
    if df is None or df.empty:
        return {"ok": False, "message": "评估数据集为空"}
    df = df.dropna(subset=["fwd_5"])
    if df.empty:
        return {"ok": False, "message": "5 日前瞻收益不可用"}
    train, valid, split_date = ds.split_by_date(df, train_ratio)
    if split_date is None:
        return {"ok": False, "message": "有效交易日不足, 无法做训练/验证切分"}

    base_eval = _evaluate(df.assign(_split="all"), BASE_WEIGHTS, top_n, min_n)
    base_valid = _evaluate(valid, BASE_WEIGHTS, top_n, min_n)
    base_train = _evaluate(train, BASE_WEIGHTS, top_n, min_n)

    layers: List[Dict[str, Any]] = []

    # 第一层: 趋势/情绪权重
    layer1 = []
    best1 = (BASE_WEIGHTS["trend"], -1e9)
    for trend in TREND_GRID:
        w = _merge(BASE_WEIGHTS, trend=trend, sentiment=round(1.0 - trend, 2))
        row = _candidate(train, valid, w, top_n, min_n)
        layer1.append(row)
        if row["train_5d_ic"] is not None and row["train_5d_ic"] > best1[1]:
            best1 = (trend, row["train_5d_ic"])
    trend_best = best1[0]
    layers.append({"layer": "trend_sentiment", "selected_trend": trend_best,
                   "candidates": layer1})

    # 第二层: 情绪子权重
    layer2 = []
    best2 = None
    for heat, breadth, leader in SENTIMENT_GRID:
        w = _merge(BASE_WEIGHTS, trend=trend_best, sentiment=round(1.0 - trend_best, 2),
                   heat=heat, breadth=breadth, leader=leader)
        row = _candidate(train, valid, w, top_n, min_n)
        layer2.append(row)
        if row["train_5d_ic"] is not None and (best2 is None or row["train_5d_ic"] > best2[1]):
            best2 = ((heat, breadth, leader), row["train_5d_ic"])
    if best2 is None:
        best2 = ((BASE_WEIGHTS["heat"], BASE_WEIGHTS["breadth"], BASE_WEIGHTS["leader"]), None)
    sub = best2[0]
    layers.append({"layer": "sentiment_components",
                   "selected": {"heat": sub[0], "breadth": sub[1], "leader": sub[2]},
                   "candidates": layer2})

    # 第三层: 风险惩罚
    layer3 = []
    best3 = None
    for risk in RISK_GRID:
        w = _merge(BASE_WEIGHTS, trend=trend_best, sentiment=round(1.0 - trend_best, 2),
                   heat=sub[0], breadth=sub[1], leader=sub[2], risk=risk)
        row = _candidate(train, valid, w, top_n, min_n)
        layer3.append(row)
        if row["train_5d_ic"] is not None and (best3 is None or row["train_5d_ic"] > best3[1]):
            best3 = (risk, row["train_5d_ic"])
    risk_best = best3[0] if best3 else BASE_WEIGHTS["risk"]
    layers.append({"layer": "risk_penalty", "selected_risk": risk_best,
                   "candidates": layer3})

    best_w = _merge(BASE_WEIGHTS, trend=trend_best, sentiment=round(1.0 - trend_best, 2),
                    heat=sub[0], breadth=sub[1], leader=sub[2], risk=risk_best)
    best_full = _evaluate(df, best_w, top_n, min_n)
    best_valid = _evaluate(valid, best_w, top_n, min_n)
    best_train = _evaluate(train, best_w, top_n, min_n)

    # 采用判断: 验证段 5/10 日 IC 同升, 或一升一稳; 换手不能明显恶化
    b5 = base_valid["ic_5"]["mean_ic"]
    b10 = base_valid["ic_10"]["mean_ic"]
    c5 = best_valid["ic_5"]["mean_ic"]
    c10 = best_valid["ic_10"]["mean_ic"]
    deltas = None
    if None not in (b5, b10, c5, c10):
        d5, d10 = c5 - b5, c10 - b10
        deltas = {"valid_5d_delta": _r(d5), "valid_10d_delta": _r(d10)}
        ic_ok = (d5 >= 0.02 and d10 >= 0.02) or (max(d5, d10) >= 0.03 and min(d5, d10) >= -0.01)
    else:
        ic_ok = False
    tb, tc = base_valid["turnover"], best_valid["turnover"]
    if tb and tc is not None:
        turn_ratio = tc / tb - 1.0
        turn_ok = turn_ratio <= 0.20
    else:
        turn_ratio = None
        turn_ok = True
    accepted = bool(ic_ok and turn_ok)

    if accepted:
        decision = "建议采用新权重（需人工确认后写入快照）"
        reason = "验证段 5/10 日 IC 同时改善且换手未明显上升"
    elif not ic_ok:
        decision = "保持现有权重"
        reason = "验证段 IC 未达到采用条件, 本轮候选视为过拟合"
    else:
        decision = "保持现有权重"
        reason = f"换手上升 {turn_ratio * 100:.1f}% 超过 20% 约束"

    return {
        "ok": True,
        "split_date": split_date,
        "base": {
            "weights": _weights_out(BASE_WEIGHTS),
            "full": base_eval,
            "train": base_train,
            "valid": base_valid,
        },
        "best": {
            "weights": _weights_out(best_w),
            "full": best_full,
            "train": best_train,
            "valid": best_valid,
        },
        "deltas": deltas,
        "turnover_change": _r(turn_ratio, 3),
        "accepted": accepted,
        "decision": decision,
        "reason": reason,
        "layers": layers,
        "notes": [
            "训练/验证按交易日切分, 训练段选权重, 验证段做采用判断。",
            "采用条件: 验证段 5 日与 10 日 IC 同升 >= 0.02, 或一升 >= 0.03 且另一个不低于 -0.01; 换手升幅 <= 20%。",
            "本接口只产生建议, 不写库、不改线上快照; 写入需人工确认后单独执行重建。",
            "强度内部权重 (MOM/RS/VOL) 本轮不参与网格, 避免样本不足时过度拟合。",
        ],
    }
