# -*- coding: utf-8 -*-
"""R4-E: 市场广度 (唯一股票口径).

股票池 = member_set_v1 当日在册股票并集, 同一股票只计一次。
只读, 不回写状态表, 不改概念广度。
回滚: MARKET_BREADTH_MODE=off。
"""
from __future__ import annotations

import os
import time
from datetime import date as _date, timedelta
from typing import Any, Dict, List, Optional

import pandas as pd

from services.rotation.member_canon import MIN_MEMBERS, TAU, load_members
from services.rotation.rotation_core import execute_query

MA_WINDOW = 20
# MA20 只需要最近 20 个交易日; 30 行留出停牌/缺失缓冲, 避免拉 60 日全量.
LOOKBACK_ROWS = 30
# 用自然日回看, 省掉一次独立的交易日查询; 60 个自然日约 40 个交易日.
LOOKBACK_DAYS = 60
# 市场广度按日期缓存; 采集子进程无法清主进程缓存, 用 TTL 保证能自动换新.
_CACHE: Dict[str, Dict[str, Any]] = {}
_CACHE_TS: Dict[str, float] = {}
_CACHE_TTL = 300.0
_ON_VALUES = ("on", "1", "true", "yes")


def market_breadth_enabled() -> bool:
    raw = (os.environ.get("MARKET_BREADTH_MODE") or "on").strip().lower()
    return raw in _ON_VALUES


def invalidate_market_breadth_cache() -> None:
    """刷新/重建后清空广度缓存, 避免页面继续读旧成员口径."""
    _CACHE.clear()
    _CACHE_TS.clear()



def _load_prices(codes: List[str], date: str) -> pd.DataFrame:
    # 自然日回看: 不额外查询交易日历, 60 天足够覆盖 MA20 + 前一日
    start = (_date.fromisoformat(str(date)[:10])
             - timedelta(days=LOOKBACK_DAYS)).isoformat()
    rows = execute_query(
        """
        SELECT trade_date, stock_code, close_price
        FROM trade_stock_daily
        WHERE trade_date BETWEEN %s AND %s AND stock_code IN %s
        ORDER BY trade_date
        """,
        (start, date, tuple(codes)),
    )
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["stock_code"] = df["stock_code"].astype(str)
    df["close_price"] = pd.to_numeric(df["close_price"], errors="coerce")
    panel = df.pivot(index="trade_date", columns="stock_code", values="close_price")
    return panel.sort_index().tail(LOOKBACK_ROWS)


def compute_market_breadth(date: str) -> Dict[str, Any]:
    """计算指定日期的市场广度; 结果缓存 5 分钟."""
    if not market_breadth_enabled():
        return {"ok": False, "enabled": False}
    now = time.time()
    if date in _CACHE and now - _CACHE_TS.get(date, 0.0) < _CACHE_TTL:
        return _CACHE[date]

    members = load_members(date)
    if members.empty:
        return {"ok": False, "message": "无成员集合数据"}
    codes = sorted(set(members["stock_code"].astype(str)))
    member_date = str(members["snapshot_date"].iloc[0])
    is_backfilled = bool(members["is_backfilled"].iloc[0])
    if not codes:
        return {"ok": False, "message": "成员集合为空"}

    panel = _load_prices(codes, date)
    if panel.empty or date not in panel.index:
        return {"ok": False, "message": "无行情数据"}
    if len(panel) < 2:
        return {"ok": False, "message": "行情历史不足"}

    close = panel.loc[date]
    ma20 = panel.tail(MA_WINDOW).mean()
    valid = close.notna() & ma20.notna()
    above = ((close > ma20) & valid).sum()
    total = int(valid.sum())
    ma20_ratio = float(above / total) if total else None

    prev = panel.iloc[-2]
    up_valid = close.notna() & prev.notna() & (prev > 0)
    up = ((close > prev) & up_valid).sum()
    up_total = int(up_valid.sum())
    up_ratio = float(up / up_total) if up_total else None

    out = {
        "ok": True,
        "enabled": True,
        "date": date,
        "member_date": member_date,
        "member_view": "m3_v1",
        "is_backfilled": is_backfilled,
        "stocks": len(codes),
        "valid": total,
        "coverage": round(total / len(codes), 4) if codes else None,
        "ma20_ratio": round(ma20_ratio, 4) if ma20_ratio is not None else None,
        "ma20_pct": round(ma20_ratio * 100, 2) if ma20_ratio is not None else None,
        "up_ratio": round(up_ratio, 4) if up_ratio is not None else None,
        "up_pct": round(up_ratio * 100, 2) if up_ratio is not None else None,
        "note": f"m3_v1 唯一股票口径 (weight>={TAU}, 成员数>={MIN_MEMBERS}); 未回写状态表",
    }
    # 保留最近 8 个交易日, 历史日期切回时不再重复拉全市场行情
    while len(_CACHE) >= 8:
        k = next(iter(_CACHE))
        _CACHE.pop(k, None)
        _CACHE_TS.pop(k, None)
    _CACHE[date] = out
    _CACHE_TS[date] = time.time()
    return out
