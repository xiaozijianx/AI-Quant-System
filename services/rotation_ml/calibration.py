# -*- coding: utf-8 -*-
"""概率锚定: 用近期实际基准率修正模型概率水平, 应对 regime shift.

背景: 训练期正例率与预测期正例率会漂移 (例如 2026 年 1-7 月约 9.8%,
8-10 月约 3.6%)。模型概率水平由训练期基准率决定, 直接下发会系统性高估。
本模块只修正水平, 不改名次:
    p = p_raw * (b_recent / 当日 p_raw 均值)
其中 b_recent 为近 N 个已成熟标签交易日的实际正例率。
"""
from __future__ import annotations

from typing import Optional

import numpy as np
import pandas as pd

from services.rotation.rotation_core import execute_query

from .labeling import HORIZON, LABEL_TYPE, LABEL_VERSION

RECENT_DAYS = 20


def matured_cutoff(asof: str, horizon: int = HORIZON) -> str:
    """返回 asof 之前第 horizon 个交易日, 该日及以前的标签已成熟.

    直接用交易日历定位: asof 当日及过去 horizon 个交易日的前瞻窗口尚未走完,
    不能用其标签估计基准率。
    """
    rows = execute_query(
        "SELECT DISTINCT trade_date FROM trade_stock_daily WHERE trade_date <= %s "
        "ORDER BY trade_date DESC LIMIT %s", (asof, horizon + 1))
    dates = sorted(str(r["trade_date"])[:10] for r in rows)
    # 升序后取最早的一个: 即 asof 往前第 horizon 个交易日
    return dates[0] if dates else asof


def base_rate_from_frame(data: pd.DataFrame, asof: str,
                         days: int = RECENT_DAYS) -> Optional[float]:
    """按 asof 取近 days 个已成熟标签日的正例率.

    为避开尚未成熟的前瞻窗口, 先按交易日截断最后 HORIZON 个日期。
    data 需含 trade_date 与 y 两列。
    """
    df = data[data["trade_date"].astype(str) <= asof]
    if df.empty:
        return None
    dates = sorted(df["trade_date"].astype(str).unique())
    if len(dates) > HORIZON:
        matured = dates[:-HORIZON]
    else:
        matured = dates
    use = matured[-days:]
    if not use:
        return None
    sub = df[df["trade_date"].astype(str).isin(set(use))]
    if sub.empty:
        return None
    return float(sub["y"].mean())


def base_rate_from_db(label_version: str = LABEL_VERSION,
                      asof: Optional[str] = None,
                      label_type: str = LABEL_TYPE,
                      days: int = RECENT_DAYS) -> Optional[float]:
    """从标签表读取近 days 个已成熟标签日的正例率; asof 为空取全表最新.

    必须按交易日聚合后再排序: 每日有数百个概念行, 直接按日期倒序取行
    只会取到同一天的数据。
    """
    sql = ("SELECT trade_date, AVG(is_positive::int) AS rate "
           "FROM rotation_outcome_label "
           "WHERE label_version=%s AND label_type=%s")
    params: list = [label_version, label_type]
    if not asof:
        rows = execute_query("SELECT MAX(trade_date) AS d FROM trade_stock_daily")
        asof = str(rows[0]["d"])[:10] if rows and rows[0]["d"] else None
    cutoff = matured_cutoff(asof) if asof else None
    if cutoff:
        sql += " AND trade_date <= %s"
        params.append(cutoff)
    sql += " GROUP BY trade_date ORDER BY trade_date DESC LIMIT %s"
    params.append(days)
    rows = execute_query(sql, tuple(params))
    if not rows:
        return None
    df = pd.DataFrame.from_records(rows)
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["rate"] = pd.to_numeric(df["rate"], errors="coerce")
    dates = sorted(df["trade_date"].unique())
    use = dates[-days:]
    if not use:
        return None
    return float(df[df["trade_date"].isin(set(use))]["rate"].mean())


def anchor_probabilities(frame: pd.DataFrame, p_raw: np.ndarray,
                         base_rate: Optional[float]) -> np.ndarray:
    """按当日横截面相对水平把概率锚定到 base_rate; 名次不变."""
    p = np.asarray(p_raw, dtype=float)
    if base_rate is None or not np.isfinite(base_rate) or base_rate <= 0:
        return p
    tmp = pd.DataFrame({"trade_date": frame["trade_date"].astype(str).to_numpy(),
                        "p": p})
    daily_mean = tmp.groupby("trade_date")["p"].transform("mean").to_numpy()
    safe = np.where((daily_mean > 0) & np.isfinite(daily_mean), daily_mean, 1.0)
    out = p * (float(base_rate) / safe)
    return np.clip(out, 1e-6, 1.0 - 1e-6)
