# -*- coding: utf-8 -*-
"""Q4c 长视野退潮先验: 未来 10/20 日最大回撤的历史频率.

只做历史统计, 不训练模型, 输出 0-1 概率, 可信度标 heuristic。
样本必须已到期 (t + horizon <= as_of), 不使用未来标签。
按 (阶段, 拥挤度分档) 分组; 分组样本不足时退到阶段级, 再不足返回 None 并标注缺因。
"""
from __future__ import annotations

from typing import Any, Dict, Optional, Tuple

import pandas as pd

from services.rotation.rotation_core import concept_index_table, execute_query
from services.rotation.table_router import state_table

THRESHOLD = -0.10        # 回撤阈值: 未来最大回撤 <= -10%
CROWD_HIGH = 0.70        # 拥挤度高分界
MIN_GROUP = 30           # 阶段+拥挤分组最小样本
MIN_STAGE = 30           # 阶段级最小样本
MIN_GLOBAL = 50          # 全样本最小样本
DEFAULT_HORIZONS = (10, 20)

# 按 (as_of, horizons) 缓存整块面板, 避免同一日期重复加载
_CACHE: Dict[Tuple[str, Tuple[int, ...]], Dict[str, Any]] = {}


def _load_close(as_of: str) -> pd.DataFrame:
    rows = execute_query(
        f"""
        SELECT trade_date, concept_code, close_idx
        FROM {concept_index_table()}
        WHERE trade_date <= %s AND close_idx > 0
        """, (as_of,))
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame.from_records(rows)
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["close_idx"] = pd.to_numeric(df["close_idx"], errors="coerce")
    return df.pivot(index="trade_date", columns="concept_code",
                    values="close_idx").sort_index()


def _load_state(as_of: str) -> pd.DataFrame:
    rows = execute_query(
        f"""
        SELECT trade_date, entity_key AS concept_code, stage, crowding_pct
        FROM {state_table()}
        WHERE entity_type = 'concept' AND calc_source = 'strict'
          AND trade_date <= %s
        """, (as_of,))
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame.from_records(rows)
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["stage"] = df["stage"].astype(str)
    df["crowd_bucket"] = [
        "high" if (c is not None and float(c) >= CROWD_HIGH) else "normal"
        for c in df["crowding_pct"]
    ]
    return df


def _forward_drawdown(panel: pd.DataFrame, horizon: int) -> pd.DataFrame:
    """t 日收盘到 t+1..t+h 最低收盘的最大回撤; 最后 horizon 行不可用."""
    fwd_min = (panel.iloc[::-1].rolling(horizon, min_periods=1).min()
               .iloc[::-1].shift(-1))
    return fwd_min / panel - 1.0


def _stats(labels: pd.DataFrame, key: str) -> Dict[Any, Dict[str, Any]]:
    out: Dict[Any, Dict[str, Any]] = {}
    for k, g in labels.groupby(key):
        out[k] = {"n": int(len(g)), "rate": round(float(g["is_dd"].mean()), 4)}
    return out


def _build_one(panel: pd.DataFrame, state: pd.DataFrame,
               horizon: int) -> Dict[str, Any]:
    dd = _forward_drawdown(panel, horizon)
    # 只保留标签已到期的日期, 最后 horizon 行不参与统计
    if len(dd) <= horizon:
        return {"ok": False, "horizon": horizon, "message": "历史长度不足以计算回撤标签"}
    dd = dd.iloc[:len(dd) - horizon]

    s = dd.stack().rename("drawdown").reset_index()
    s.columns = ["trade_date", "concept_code", "drawdown"]
    merged = s.merge(state, on=["trade_date", "concept_code"], how="inner")
    if merged.empty:
        return {"ok": False, "horizon": horizon, "message": "回撤与状态无交集"}
    merged["is_dd"] = (merged["drawdown"] <= THRESHOLD).astype(int)

    return {
        "ok": True,
        "horizon": horizon,
        "target": f"ebb_drawdown_{horizon}d",
        "status": "heuristic",
        "samples": int(len(merged)),
        "groups": _stats(merged, ["stage", "crowd_bucket"]),
        "by_stage": _stats(merged, "stage"),
        "global": {"n": int(len(merged)),
                   "rate": round(float(merged["is_dd"].mean()), 4)},
    }


def build_many(as_of: str, horizons: Tuple[int, ...] = DEFAULT_HORIZONS
               ) -> Dict[str, Any]:
    """一次加载面板, 返回多个视野的先验; 结果按日期缓存."""
    key = (as_of, tuple(horizons))
    if key in _CACHE:
        return _CACHE[key]
    panel = _load_close(as_of)
    state = _load_state(as_of)
    if panel.empty or state.empty:
        result = {"ok": False, "as_of": as_of, "message": "指数或状态数据为空",
                  "prior": {}}
        _CACHE[key] = result
        return result
    result = {
        "ok": True, "as_of": as_of, "threshold": THRESHOLD,
        "prior": {h: _build_one(panel, state, h) for h in horizons},
    }
    _CACHE[key] = result
    return result


def lookup(prior: Dict[str, Any], stage: str, crowd: Optional[float]
           ) -> Tuple[Optional[float], str, int]:
    """按 阶段+拥挤 -> 阶段 -> 全局 依次取概率; 不足时返回 (None, 缺因, 样本数)."""
    if not prior or not prior.get("ok"):
        return None, "no_prior", 0
    bucket = "high" if (crowd is not None and float(crowd) >= CROWD_HIGH) else "normal"
    g = prior.get("groups", {}).get((stage, bucket))
    if g and g["n"] >= MIN_GROUP:
        return g["rate"], "stage_crowd", g["n"]
    s = prior.get("by_stage", {}).get(stage)
    if s and s["n"] >= MIN_STAGE:
        return s["rate"], "stage", s["n"]
    gl = prior.get("global") or {}
    if gl.get("n", 0) >= MIN_GLOBAL:
        return gl["rate"], "global", gl["n"]
    return None, "insufficient_samples", int(gl.get("n", 0))


__all__ = ["build_many", "lookup", "DEFAULT_HORIZONS", "THRESHOLD"]
