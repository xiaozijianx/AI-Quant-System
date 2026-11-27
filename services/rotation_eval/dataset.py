# -*- coding: utf-8 -*-
"""M4 评估数据集: 信号 + 前瞻收益 + 生命周期/置信度.

口径 (与用户确认一致):
- 信号取 t 日收盘后落库的轮动/状态/快照结果;
- 买入按 t+1 开盘, 卖出按 t+h 收盘, 收益全部由概念指数计算;
- 只读, 不改动 v3 轮动/状态生产表。
"""
from __future__ import annotations

import json
from typing import Any, Dict, Optional, Tuple

import pandas as pd

from services.rotation.rotation_core import concept_index_table, execute_query
from services.rotation.table_router import rotation_table, state_table
from services.rotation_state.versions import HMM_VERSION, is_hmm

# 前瞻窗口: 5 日为主, 10 日辅助, 20 日只看趋势
HORIZONS = (5, 10, 20)

# 评估用信号清单 (顺序即报告展示顺序)
SIGNALS = [
    ("legacy_composite_score", "旧综合分"),
    ("score", "旧强度分"),
    ("strength_pct", "新强度分位"),
    ("trend_score", "趋势分"),
    ("unified_no_risk", "趋势+情绪"),
    ("unified_score", "统一综合分"),
    ("unified_no_breadth", "统一(无广度)"),
]


def _to_date_str(v: Any) -> Optional[str]:
    if v is None:
        return None
    return str(v)[:10]


def _parse_detail(detail: Any) -> Dict[str, Any]:
    """兼容 dict / JSON 字符串, 抽出 components 里的分项."""
    if detail is None:
        return {}
    if isinstance(detail, str):
        try:
            detail = json.loads(detail)
        except Exception:
            return {}
    if not isinstance(detail, dict):
        return {}
    comps = detail.get("components") or {}
    return {
        "c_strength_pct": comps.get("strength_pct"),
        "c_trend_state_pct": comps.get("trend_state_pct"),
        "c_trend_score": comps.get("trend_score"),
        "c_heat_pct": comps.get("heat_pct"),
        "c_breadth_pct": comps.get("breadth_pct"),
        "c_leader_pct": comps.get("leader_pct"),
        "c_sentiment_score": comps.get("sentiment_score"),
        "breadth_used": bool((detail.get("weights") or {}).get("breadth_used")),
    }


def _load_calendar(start: str) -> list:
    rows = execute_query(
        f"""
        SELECT DISTINCT trade_date
        FROM {concept_index_table()}
        WHERE trade_date >= %s AND close_idx > 0 AND open_idx > 0
        ORDER BY trade_date ASC
        """,
        (start,),
    )
    return [str(r["trade_date"]) for r in rows]


def _load_forward_returns(start: str) -> pd.DataFrame:
    """按概念指数计算 t+1 开盘买入、t+h 收盘卖出的收益."""
    rows = execute_query(
        f"""
        SELECT trade_date, concept_code, open_idx, close_idx
        FROM {concept_index_table()}
        WHERE trade_date >= %s AND close_idx > 0 AND open_idx > 0
        ORDER BY trade_date ASC
        """,
        (start,),
    )
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    df["trade_date"] = df["trade_date"].map(_to_date_str)
    df["open_idx"] = pd.to_numeric(df["open_idx"], errors="coerce")
    df["close_idx"] = pd.to_numeric(df["close_idx"], errors="coerce")
    df = (df.groupby(["trade_date", "concept_code"], as_index=False)
            [["open_idx", "close_idx"]].mean())
    open_m = df.pivot(index="trade_date", columns="concept_code", values="open_idx").sort_index()
    close_m = df.pivot(index="trade_date", columns="concept_code", values="close_idx").sort_index()
    dates = open_m.index.tolist()
    entry = open_m.shift(-1)
    out: Optional[pd.DataFrame] = None
    for h in HORIZONS:
        ret = close_m.shift(-h) / entry - 1.0
        ret = ret.where(ret.abs() < 5.0)  # 过滤异常值, 指数换算导致的极端跳变
        long = ret.reset_index().melt(
            id_vars="trade_date", var_name="concept_code", value_name=f"fwd_{h}"
        )
        out = long if out is None else out.merge(
            long, on=["trade_date", "concept_code"], how="outer"
        )
    out = out.dropna(subset=["trade_date", "concept_code"])
    out["concept_code"] = out["concept_code"].astype(str)
    return out.reset_index(drop=True)


def _load_signals(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        f"""
        SELECT trade_date, concept_code, concept_name, member_count,
               score, composite_score, strength_score, strength_pct,
               trend_state, trend_state_pct, trend_filter, trend_score,
               unified_score, unified_rank, legacy_composite_score,
               mom10_z, rs20_z, vol_ratio_z, roc_20, ma20_slope, ma20_accel,
               macd_hist, hist_delta, snapshot_detail
        FROM {rotation_table()}
        WHERE trade_date >= %s AND trade_date <= %s
        ORDER BY trade_date ASC, concept_code ASC
        """,
        (start, end),
    )
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows)
    df["trade_date"] = df["trade_date"].map(_to_date_str)
    df["concept_code"] = df["concept_code"].astype(str)
    detail = df["snapshot_detail"].map(_parse_detail)
    comp = pd.DataFrame(list(detail.values), index=df.index)
    df = pd.concat([df.drop(columns=["snapshot_detail"]), comp], axis=1)
    return df


def _load_states(start: str, end: str) -> pd.DataFrame:
    if is_hmm():
        # 11 档: 数值/截面特征仍在 base, 但"阶段"必须取 stage_v2 的 hmm11 版本,
        # 否则评估页会拿人工规则的六档去分组, 与状态卡/行体检的口径打架。
        rows = execute_query(
            f"""
            SELECT b.trade_date, b.entity_key, s.stage, s.stage_reason, s.stage_days,
                   s.stage_label,
                   b.confidence, b.crowding_pct, b.sentiment_score,
                   b.breadth_up_ratio, b.breadth_ma20_ratio, b.breadth_coverage,
                   b.limit_up_count, b.highest_board, b.new_first_board,
                   b.leader_code, b.leader_name, b.leader_board,
                   b.amount_ratio, b.data_quality
            FROM {state_table()} b
            JOIN trade_rotation_state_stage_v2 s
              ON s.trade_date = b.trade_date
             AND s.entity_type = b.entity_type
             AND s.entity_key = b.entity_key
             AND s.state_version = %s
            WHERE b.entity_type = 'concept' AND b.calc_source = 'strict'
              AND b.trade_date >= %s AND b.trade_date <= %s
            """,
            (HMM_VERSION, start, end),
        )
        if not rows:
            return pd.DataFrame(columns=["trade_date", "concept_code"])
        df = pd.DataFrame(rows)
        df["trade_date"] = df["trade_date"].map(_to_date_str)
        df = df.rename(columns={"entity_key": "concept_code"})
        df["concept_code"] = df["concept_code"].astype(str)
        return df

    rows = execute_query(
        f"""
        SELECT trade_date, entity_key, stage, stage_reason, stage_days,
               confidence, crowding_pct, sentiment_score,
               breadth_up_ratio, breadth_ma20_ratio, breadth_coverage,
               limit_up_count, highest_board, new_first_board,
               leader_code, leader_name, leader_board,
               amount_ratio, data_quality
        FROM {state_table()}
        WHERE entity_type = 'concept' AND calc_source = 'strict'
          AND trade_date >= %s AND trade_date <= %s
        """,
        (start, end),
    )
    if not rows:
        return pd.DataFrame(columns=["trade_date", "concept_code"])
    df = pd.DataFrame(rows)
    df["trade_date"] = df["trade_date"].map(_to_date_str)
    df = df.rename(columns={"entity_key": "concept_code"})
    df["concept_code"] = df["concept_code"].astype(str)
    return df


def _numeric(df: pd.DataFrame, cols) -> None:
    for c in cols:
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")


def _add_derived_signals(df: pd.DataFrame) -> pd.DataFrame:
    """补充消融信号与风险分量.

    risk_pct 与快照同口径: crowding_pct * 100, 统一分按 0.10 乘以风险分;
    unified_no_risk 是去掉风险惩罚的纯趋势+情绪;
    unified_no_breadth 用 M1 的无广度情绪权重 (热度 0.70 / 龙头 0.30) 重算。
    """
    trend = pd.to_numeric(df.get("c_trend_score"), errors="coerce")
    senti = pd.to_numeric(df.get("c_sentiment_score"), errors="coerce")
    heat = pd.to_numeric(df.get("c_heat_pct"), errors="coerce")
    leader = pd.to_numeric(df.get("c_leader_pct"), errors="coerce")
    crowd = pd.to_numeric(df.get("crowding_pct"), errors="coerce")
    risk_pct = crowd * 100.0

    df["risk_pct"] = risk_pct
    df["unified_no_risk"] = 0.55 * trend + 0.45 * senti

    avail = pd.DataFrame({"heat": heat, "leader": leader})
    w = pd.Series({"heat": 0.70, "leader": 0.30})
    weighted = avail.mul(w, axis=1).sum(axis=1, min_count=1)
    wsum = avail.notna().mul(w, axis=1).sum(axis=1)
    senti_nb = weighted / wsum.where(wsum > 0)
    df["sentiment_no_breadth"] = senti_nb
    df["unified_no_breadth"] = (0.55 * trend + 0.45 * senti_nb
                                - 0.10 * risk_pct).clip(lower=0, upper=100)
    return df


def load_dataset(start: Optional[str] = None, end: Optional[str] = None) -> Dict[str, Any]:
    """加载评估数据集.

    返回: {"df": DataFrame, "start": 信号起点, "end": 信号终点,
           "calendar": 交易日历, "usable_end": 前瞻收益可计算终点}
    """
    if not start:
        rows = execute_query(
            f"SELECT MIN(trade_date) AS d FROM {rotation_table()}"
        )
        start = _to_date_str(rows[0]["d"]) if rows and rows[0]["d"] else None
    if not end:
        rows = execute_query(
            f"SELECT MAX(trade_date) AS d FROM {rotation_table()}"
        )
        end = _to_date_str(rows[0]["d"]) if rows and rows[0]["d"] else None
    if not start or not end:
        return {"df": pd.DataFrame(), "start": None, "end": None,
                "calendar": [], "usable_end": None}

    calendar = _load_calendar(start)
    fwd = _load_forward_returns(start)
    signals = _load_signals(start, end)
    if signals.empty or fwd.empty:
        return {"df": pd.DataFrame(), "start": start, "end": end,
                "calendar": calendar, "usable_end": None}

    states = _load_states(start, end)
    df = signals.merge(fwd, on=["trade_date", "concept_code"], how="left")
    if not states.empty:
        df = df.merge(states, on=["trade_date", "concept_code"], how="left",
                      suffixes=("", "_state"))
    # 统一分缺失时, 用快照分项重算备份, 不改变已落库字段
    num_cols = [
        "score", "composite_score", "strength_score", "strength_pct",
        "trend_score", "unified_score", "legacy_composite_score",
        "mom10_z", "rs20_z", "vol_ratio_z", "roc_20", "ma20_slope",
        "ma20_accel", "macd_hist", "hist_delta", "member_count",
        "fwd_5", "fwd_10", "fwd_20", "confidence", "crowding_pct",
        "sentiment_score", "breadth_coverage", "amount_ratio",
        "limit_up_count", "highest_board", "stage_days",
        "new_first_board", "leader_board",
    ]
    _numeric(df, num_cols)
    df = _add_derived_signals(df)

    usable = df.dropna(subset=["fwd_5"])
    usable_end = usable["trade_date"].max() if not usable.empty else None
    order = ["trade_date", "concept_code"]
    df = df.sort_values(order).reset_index(drop=True)
    return {"df": df, "start": start, "end": end,
            "calendar": calendar, "usable_end": usable_end}


def signal_coverage(df: pd.DataFrame, signal: str, ret: str = "fwd_5") -> Dict[str, Any]:
    """信号可用区间与样本量 (按自身可用窗口, 不强行统一起点)."""
    if df.empty or signal not in df.columns:
        return {"first_date": None, "last_date": None, "days": 0, "rows": 0}
    sub = df[[signal, ret, "trade_date"]].dropna()
    if sub.empty:
        return {"first_date": None, "last_date": None, "days": 0, "rows": 0}
    return {
        "first_date": sub["trade_date"].min(),
        "last_date": sub["trade_date"].max(),
        "days": int(sub["trade_date"].nunique()),
        "rows": int(len(sub)),
    }


def split_by_date(df: pd.DataFrame, train_ratio: float = 0.7) -> Tuple[pd.DataFrame, pd.DataFrame, Optional[str]]:
    """按交易日切分训练/验证集, 返回 (train, valid, 切分日)."""
    dates = sorted(df["trade_date"].dropna().unique().tolist())
    if len(dates) < 10:
        return df, df.iloc[0:0], None
    cut = max(1, min(len(dates) - 1, int(len(dates) * train_ratio)))
    split_date = dates[cut]
    train = df[df["trade_date"] < split_date]
    valid = df[df["trade_date"] >= split_date]
    return train, valid, split_date
