# -*- coding: utf-8 -*-
"""环境可信度: 只读展示近期因子是否仍然有效.

不用开关控制信号, 只给出事实与标签:
- ic: 近 N 个已成熟标签日, 统一分与 5 日收益的日均 rank IC;
- base_rate: 同期实际正例率;
- state: 有效 / 中性 / 失效 (仅按 IC 符号与幅度分档).

信号始终展示, 该标签只提示"当前的参考价值", 不改变分数、排序与事件。
"""
from __future__ import annotations

from typing import Any, Dict, Optional

import numpy as np
import pandas as pd

from services.rotation.rotation_core import execute_query
from services.rotation.table_router import rotation_table

from .calibration import matured_cutoff
from .labeling import LABEL_TYPE

RECENT_DAYS = 20
SHORT_DAYS = 10
IC_EFFECTIVE = 0.05
IC_FAIL = -0.05


def _daily_ic(df: pd.DataFrame, dates: list) -> list:
    """按交易日计算统一分与 5 日收益的 rank IC, 返回逐日列表."""
    sub = df[df["trade_date"].isin(set(dates))]
    ics: list = []
    for _, g in sub.groupby("trade_date"):
        g = g[["unified_score", "outcome"]].dropna()
        if len(g) < 30 or g["unified_score"].nunique() < 2 or g["outcome"].nunique() < 2:
            continue
        ics.append(float(g["unified_score"].rank().corr(g["outcome"].rank())))
    return ics


def _label_version() -> str:
    """环境代理使用最新版本的启动标签 (s_v2 > s_v1)."""
    rows = execute_query(
        "SELECT label_version FROM rotation_outcome_label "
        "WHERE label_type=%s GROUP BY label_version "
        "ORDER BY label_version DESC LIMIT 1", (LABEL_TYPE,))
    return str(rows[0]["label_version"]) if rows else "s_v1"


def build_regime_report(asof: Optional[str] = None,
                        days: int = RECENT_DAYS,
                        label_version: Optional[str] = None) -> Dict[str, Any]:
    """返回近 days 个已成熟标签日的 IC、基准率与环境状态."""
    version = label_version or _label_version()
    if not asof:
        rows = execute_query("SELECT MAX(trade_date) AS d FROM trade_stock_daily")
        asof = str(rows[0]["d"])[:10] if rows and rows[0]["d"] else None
    cutoff = matured_cutoff(asof) if asof else None
    dsql = ("SELECT DISTINCT trade_date FROM rotation_outcome_label "
            "WHERE label_version=%s AND label_type=%s")
    dparams: list = [version, LABEL_TYPE]
    if cutoff:
        dsql += " AND trade_date <= %s"
        dparams.append(cutoff)
    dsql += " ORDER BY trade_date DESC LIMIT %s"
    dparams.append(days)
    drows = execute_query(dsql, tuple(dparams))
    dates = sorted(str(r["trade_date"])[:10] for r in drows)
    if not dates:
        return {"ok": False, "state": "无数据", "asof": asof,
                "note": "暂无已成熟标签, 无法判断近期环境"}
    use = dates[-days:]
    if not use:
        return {"ok": False, "state": "无数据", "asof": asof,
                "note": "已成熟标签不足, 无法判断近期环境"}
    rows = execute_query(
        "SELECT trade_date, concept_code, outcome, is_positive "
        "FROM rotation_outcome_label WHERE label_version=%s AND label_type=%s "
        "AND trade_date BETWEEN %s AND %s",
        (version, LABEL_TYPE, use[0], use[-1]))
    lab = pd.DataFrame.from_records(rows)
    lab["trade_date"] = lab["trade_date"].astype(str).str[:10]
    lab["concept_code"] = lab["concept_code"].astype(str)
    lab["outcome"] = pd.to_numeric(lab["outcome"], errors="coerce")
    lab["y"] = lab["is_positive"].astype(int)
    sub = lab

    rot_rows = execute_query(
        f"SELECT trade_date, concept_code, unified_score FROM {rotation_table()} "
        "WHERE trade_date BETWEEN %s AND %s",
        (use[0], use[-1]))
    rot = pd.DataFrame.from_records(rot_rows)
    if rot.empty:
        return {"ok": False, "state": "无数据", "asof": asof,
                "note": "轮动分数据为空, 无法判断近期环境"}
    rot["trade_date"] = rot["trade_date"].astype(str).str[:10]
    rot["concept_code"] = rot["concept_code"].astype(str)
    rot["unified_score"] = pd.to_numeric(rot["unified_score"], errors="coerce")

    df = sub.merge(rot, on=["trade_date", "concept_code"], how="inner")
    ics = _daily_ic(df, use)
    if not ics:
        return {"ok": False, "state": "无数据", "asof": asof,
                "note": "有效截面不足, 无法判断近期环境"}

    short_dates = use[-SHORT_DAYS:]
    ics_short = _daily_ic(df, short_dates)
    ic = float(np.mean(ics))
    base = float(df["y"].mean())
    if ic >= IC_EFFECTIVE:
        state, note = "有效", "近期因子方向与 5 日收益一致, 信号可正常参考"
    elif ic <= IC_FAIL:
        state, note = "失效", "近期因子方向与 5 日收益相反, 信号参考价值下降"
    else:
        state, note = "中性", "近期因子接近随机, 信号参考价值有限"
    return {
        "ok": True, "state": state, "asof": asof, "label_version": version,
        "days": len(ics), "start": use[0], "end": use[-1],
        "ic": round(ic, 3),
        "ic_positive_share": round(float(np.mean([x > 0 for x in ics])), 3),
        "base_rate": round(base, 4),
        "short_days": len(ics_short),
        "short_start": short_dates[0], "short_end": short_dates[-1],
        "short_ic": round(float(np.mean(ics_short)), 3) if ics_short else None,
        "short_base_rate": round(float(df[df["trade_date"].isin(set(short_dates))]["y"].mean()), 4),
        "short_note": "短窗 10 日重叠样本少, 噪声较大, 仅看方向",
        "note": note,
    }
