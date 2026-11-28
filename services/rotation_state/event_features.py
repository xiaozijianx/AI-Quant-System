# -*- coding: utf-8 -*-
"""事件层特征构造（原 define_v2 的只读部分）.

六档状态定义已随旧口径删除，但事件需要同一套价格/广度/热度特征。
本模块只做只读聚合，不写任何表；状态列直接取自 11 档视图
（``v_rotation_state_current.stage``）。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from services.rotation.rotation_core import concept_index_table, execute_query
from services.rotation.table_router import rotation_table, state_table


def _f(v: Any, default: float = 0.0) -> float:
    try:
        if v is None or (isinstance(v, float) and np.isnan(v)):
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def _load(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        f"""
        SELECT s.trade_date, s.entity_key AS concept_code, s.stage,
               s.limit_up_count, s.new_first_board, s.lianban_count,
               s.highest_board, s.promotion_rate, s.break_count,
               s.break_ratio,
               s.breadth_up_ratio, s.breadth_ma20_ratio, s.sentiment_score,
               s.crowding_pct, s.turnover_pct, s.inputs, r.trend_state
        FROM {state_table()} s
        LEFT JOIN {rotation_table()} r
          ON r.trade_date = s.trade_date AND r.concept_code = s.entity_key
        WHERE s.entity_type = 'concept' AND s.trade_date BETWEEN %s AND %s
        ORDER BY s.entity_key, s.trade_date
        """, (start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    idx = execute_query(
        f"""
        SELECT trade_date, concept_code, close_idx, high_idx
        FROM {concept_index_table()}
        WHERE trade_date BETWEEN %s AND %s
        """, (start, end))
    ix = pd.DataFrame.from_records(idx)
    if not ix.empty:
        ix["trade_date"] = ix["trade_date"].astype(str).str[:10]
        ix["concept_code"] = ix["concept_code"].astype(str)
        df = df.merge(ix, on=["trade_date", "concept_code"], how="left")
    # 数据库 numeric 返回 Decimal, 统一转 float 后再参与计算
    for c in ("limit_up_count", "new_first_board", "lianban_count",
              "highest_board", "promotion_rate", "break_count",
              "break_ratio",
              "breadth_up_ratio", "breadth_ma20_ratio", "sentiment_score",
              "crowding_pct", "close_idx", "high_idx"):
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")
    return df


def _features(df: pd.DataFrame) -> pd.DataFrame:
    """按概念补 5 日均值、10 日高点回撤、热度/广度环比."""
    df = df.sort_values(["concept_code", "trade_date"]).copy()
    g = df.groupby("concept_code", sort=False)
    df["lu_avg5"] = g["limit_up_count"].transform(
        lambda s: s.shift(1).rolling(5, min_periods=1).mean())
    df["high10"] = g["high_idx"].transform(
        lambda s: s.rolling(10, min_periods=1).max())
    df["dd10"] = np.where(df["high10"] > 0,
                          1.0 - df["close_idx"] / df["high10"], np.nan)
    df["heat"] = df["inputs"].apply(
        lambda x: _f((x or {}).get("heat_pct"), _f(df["sentiment_score"].mean())))
    df["crowd"] = df["inputs"].apply(
        lambda x: _f((x or {}).get("crowding_pct")))
    df["break_pct"] = df["inputs"].apply(
        lambda x: _f((x or {}).get("break_pct")))
    df["heat_prev"] = g["heat"].shift(1)
    df["breadth_prev"] = g["breadth_up_ratio"].shift(1)
    df["heat_peak10"] = g["heat"].transform(
        lambda s: s.rolling(10, min_periods=1).max())
    # 六维证据: 价格位置、5 日速度、加速度; 热度/广度/结构另算
    df["low20"] = g["close_idx"].transform(
        lambda s: s.rolling(20, min_periods=5).min())
    df["high20"] = g["close_idx"].transform(
        lambda s: s.rolling(20, min_periods=5).max())
    span = (df["high20"] - df["low20"]).replace(0, np.nan)
    df["ppos"] = ((df["close_idx"] - df["low20"]) / span).clip(0, 1)
    df["v5"] = g["close_idx"].transform(lambda s: s / s.shift(5) - 1.0)
    df["v5_prev"] = g["v5"].shift(3)
    df["accel"] = df["v5"] - df["v5_prev"]
    # 平滑速度: 3 日均值, 用于判断趋势方向, 避免单日毛刺改变主升
    df["v5_s"] = g["v5"].transform(lambda s: s.rolling(3, min_periods=1).mean())
    df["v5_s_prev"] = g["v5_s"].shift(3)
    df["accel_s"] = df["v5_s"] - df["v5_s_prev"]
    # 热度 v2: 去掉涨停结构, 改用价格速度 + 广度 + 换手率
    df["turn"] = df["turnover_pct"]
    df["turn_rank"] = df.groupby("trade_date")["turn"].rank(pct=True)
    df["v5_rank"] = df.groupby("trade_date")["v5"].rank(pct=True)
    df["heat_v2"] = (0.40 * df["v5_rank"].fillna(0.5)
                     + 0.30 * df["breadth_up_ratio"].fillna(0.5)
                     + 0.30 * df["turn_rank"].fillna(0.5))
    df["heat_v2_prev"] = g["heat_v2"].shift(1)
    # 活跃度: 20 日内至少 5 天换手率 >= 2.5% 或 5 日波动 >= 3%
    # 注意 turnover_pct 是百分数 (2.34 表示 2.34%), 不是小数
    df["active_day"] = ((df["turn"] >= 2.5) | (df["v5"].abs() >= 0.03)).astype(int)
    df["active_20"] = (df.groupby("concept_code", sort=False)["active_day"]
                       .transform(lambda s: s.rolling(20, min_periods=5).sum()) >= 5)
    return df


def _stage_series(df: pd.DataFrame) -> pd.DataFrame:
    """事件验证用的"状态序列"：直接返回 11 档视图里的 stage.

    旧实现会按六档规则重新判定（classify -> confirm -> pending），
    六档定义已删除；事件层只把状态当作"迁移标签"来对照，因此直接用
    生产 11 档标签，语义等价且与线上一致。
    """
    cols = ["trade_date", "concept_code"]
    part = df[cols + ["stage"]].copy() if "stage" in df.columns else df[cols].copy()
    if "stage" not in part.columns:
        part["stage"] = None
    part["stage_raw"] = part["stage"]
    part["stage_pending"] = part["stage"]
    part["stage_v2"] = part["stage"]
    return part
