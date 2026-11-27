# -*- coding: utf-8 -*-
"""市场状态的横截面分位口径 (Q0 的第二格, 影子运行).

定位: 周频市场环境, 服务 5-10 个交易日的主周期, 用作仓位中枢的背景,
不承担"今天涨了还是跌了"的当日判断 (那是 Q3a/Q4a 的职责)。
目标是一段持续 5-10 天, 与当前阶段的 7.2 天同量级。

与 rule 口径的区别:
- rule 用绝对阈值 (涨停 >=95 等), 换市场阶段会失配, 需人工按季度复核;
- xsec 用 60 日滚动分位投票, 自动适应市场环境, 不需要人工定阈值;
- 维度覆盖广度 (上涨占比)、赚钱效应 (涨停家数)、风险 (跌停家数)、活跃度 (成交额)。

四个维度的 Spearman 相关最高 0.77 (上涨占比与指数涨跌), 涨停家数与跌停家数 -0.40、
成交额与其余维度接近 0, 保留独立信息。晋级率不进本口径: 它只覆盖打板生态,
且涨停明细只有 135 日, 会把区间缩短。

只读 dragon_market_sentiment_daily, 不改生产表。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from services.rotation.rotation_core import execute_query

# 维度权重仅用于保留加权分证据, 分档走投票
WEIGHTS = {
    "rise_ratio": 0.40,
    "limit_up_count": 0.25,
    "limit_down_count": 0.20,
    "total_amount": 0.15,
}
# 票数分档阈值: 六维投票范围 -6..6, 作用在 8 日平滑票上。
# 验收 2026-05-22 ~ 11-10 (116 日): 强 6.9% / 偏强 6.9% / 分化 48.3% / 弱 37.9%,
# 平均 3.62 天一段; 7 月 18 弱、10 月 13 弱、9 月 12 分化 8 弱、8 月 18 分化。
CUTS = (1.8, 0.0, -1.5)
VOTE_WINDOW = 8
# 极端反转: 当日票与平滑票差 >= 4 时直接用当日票
JUMP = 4.0
# 方向: 平滑票 5 日变化 > 0 才算"偏强", 否则归分化, 避免反弹几天就判回暖
DIR_WINDOW = 5
# 量能封顶: 成交额处于历史低分位时, 无量上涨最高只能到分化。
# 2026 年 5 月 3.18 万亿持续缩到 10 月 1.60 万亿, 8/9 月的缩量反弹
# 量分位只有 0.13/0.08, 不该判强或偏强。
VOL_CAP = 0.40
WINDOW = 60
MIN_PERIODS = 20
# 连续确认天数: 原始档位连续 N 日一致才切换, 把环境段拉长到 5-10 天。
# 2026-01-01~11-16 实测: 8 日平滑 + 2 日确认, 平均段长 8.57 天,
# 每 10 日切换 1.08 次; 不加确认时平均段长仅 3.53 天。
CONFIRM_DAYS = 2


def _load_sentiment(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, total_amount, limit_up_count,
               limit_down_count, rise_count, fall_count, rise_ratio,
               index_change_pct
        FROM dragon_market_sentiment_daily
        WHERE trade_date BETWEEN %s AND %s
        ORDER BY trade_date
        """, (start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    for c in ("total_amount", "limit_up_count", "limit_down_count",
              "rise_count", "fall_count", "rise_ratio", "index_change_pct"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df.sort_values("trade_date").reset_index(drop=True)


def _load_premium(start: str, end: str) -> pd.DataFrame:
    """涨停溢价: 前一日涨停股在次日的平均收益, 衡量打板赚钱效应.

    起点往前推 15 天, 否则区间首日的"前一日涨停股"取不到。
    """
    from datetime import date, timedelta

    begin = (date.fromisoformat(start) - timedelta(days=15)).isoformat()
    rows = execute_query(
        """
        WITH px AS (
            SELECT stock_code, trade_date, close_price,
                   LEAD(close_price) OVER (
                       PARTITION BY stock_code ORDER BY trade_date) AS next_close
            FROM trade_stock_daily
            WHERE trade_date BETWEEN %s AND %s
        )
        SELECT p.trade_date::text AS trade_date,
               AVG(p.next_close / p.close_price - 1.0) AS premium
        FROM px p
        JOIN dragon_limit_up_daily l
          ON l.stock_code = p.stock_code AND l.trade_date = p.trade_date
        WHERE l.is_strict_limit_up = TRUE
          AND p.next_close IS NOT NULL AND p.close_price > 0
        GROUP BY p.trade_date
        ORDER BY p.trade_date
        """, (begin, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["premium"] = pd.to_numeric(df["premium"], errors="coerce")
    return df[df["trade_date"] >= start].reset_index(drop=True)


def _roll_rank(s: pd.Series) -> pd.Series:
    """滚动分位: 当前值在过去 WINDOW 个样本中的相对位置 (0-1).

    当前值为空时返回空, 不能当成 0 分位, 否则缺失数据会被算成最差票。
    """
    def _f(x):
        if pd.isna(x[-1]):
            return np.nan
        vals = x[~pd.isna(x)]
        if len(vals) < 2:
            return np.nan
        return float((vals[-1] > vals[:-1]).mean())

    return s.rolling(WINDOW, min_periods=MIN_PERIODS).apply(_f, raw=True)


def _level(score: float, direction: float) -> str:
    if score >= CUTS[0]:
        return "strong"
    if score >= CUTS[1]:
        # 中上水平还要方向向上才算偏强, 缩量反弹归分化
        return "warming" if direction > 0 else "mixed"
    if score >= CUTS[2]:
        return "mixed"
    return "weak"


def _vote(s: pd.Series) -> pd.Series:
    """维度分位 -> 三档票: 1 好 / 0 中 / -1 差."""
    return s.apply(lambda x: 1.0 if x >= 0.67 else (-1.0 if x < 0.33 else 0.0))


def _confirm_levels(levels: List[Optional[str]], days: int) -> List[Optional[str]]:
    """连续 N 日同档才切换; None 不改变当前档."""
    out: List[Optional[str]] = []
    cur: Optional[str] = None
    pending: Optional[str] = None
    run = 0
    for raw in levels:
        if raw is None:
            out.append(None)
            continue
        if cur is None:
            cur = raw
        elif raw == cur:
            pending, run = None, 0
        else:
            if raw == pending:
                run += 1
            else:
                pending, run = raw, 1
            if run >= days:
                cur, pending, run = raw, None, 0
        out.append(cur)
    return out


def build_xsec(start: str, end: str) -> pd.DataFrame:
    """计算六维投票与四档; 分位 warmup 不足记 None."""
    df = _load_sentiment(start, end)
    if df.empty:
        return df
    prem = _load_premium(start, end)
    if prem.empty:
        # 溢价缺失时不能拿 0 当票, 整段标记为不可用
        df["premium"] = np.nan
    else:
        df = df.merge(prem, on="trade_date", how="left")
    # 量能趋势: 5 日均量相对 20 日均量, 与成交额绝对水平互补
    df["amt_trend"] = (df["total_amount"].rolling(5, min_periods=3).mean()
                       / df["total_amount"].rolling(20, min_periods=10).mean()
                       - 1.0)
    df["r_breadth"] = _roll_rank(df["rise_ratio"])
    df["r_lu"] = _roll_rank(df["limit_up_count"])
    df["r_ld"] = _roll_rank(df["limit_down_count"])
    df["r_amt"] = _roll_rank(df["total_amount"])
    df["r_amt_trend"] = _roll_rank(df["amt_trend"])
    df["r_premium"] = _roll_rank(df["premium"])
    # 加权分保留作证据, 分档改用投票
    df["score_weighted"] = (WEIGHTS["rise_ratio"] * df["r_breadth"]
                            + WEIGHTS["limit_up_count"] * df["r_lu"]
                            + WEIGHTS["limit_down_count"] * (1.0 - df["r_ld"])
                            + WEIGHTS["total_amount"] * df["r_amt"])
    # 六维多数表决: 单维异常不会改变档位;
    # warmup 期分位为空时不给票, 否则 0 票会伪装成"分化"
    rank_cols = ["r_breadth", "r_lu", "r_ld", "r_amt",
                 "r_amt_trend", "r_premium"]
    ready = df[rank_cols].notna().all(axis=1)
    votes = (_vote(df["r_breadth"]) + _vote(df["r_lu"])
             + _vote(1.0 - df["r_ld"]) + _vote(df["r_amt"])
             + _vote(df["r_amt_trend"]) + _vote(df["r_premium"]))
    df["vote_raw"] = [float(v) if ok else np.nan
                      for v, ok in zip(votes, ready)]
    # 8 日平滑压毛刺; 极端反转用当日票, 避免急跌被前一日强势掩盖
    df["vote"] = df["vote_raw"].rolling(VOTE_WINDOW, min_periods=1).mean()
    df["direction"] = df["vote"].diff(DIR_WINDOW)
    used = []
    for i in range(len(df)):
        x = df["vote"].iloc[i]
        if abs(df["vote_raw"].iloc[i] - x) >= JUMP:
            x = df["vote_raw"].iloc[i]
        used.append(x)
    # 最终用于分档的票: 分数与档位必须同源
    df["vote_used"] = used
    df["level"] = [
        None if pd.isna(x) else _level(
            float(x),
            float(df["direction"].iloc[i]) if not pd.isna(df["direction"].iloc[i]) else 0.0)
        for i, x in enumerate(used)]
    # 量能封顶: 缩量环境里的反弹不升级为强/偏强, 最高记分化
    capped = []
    for i, lv in enumerate(df["level"]):
        vol = df["r_amt"].iloc[i]
        if (lv in ("strong", "warming") and not pd.isna(vol)
                and float(vol) < VOL_CAP):
            capped.append("mixed")
        else:
            capped.append(lv)
    df["level"] = capped
    # 连续确认: 保留原始档位作证据, 对外档位按 CONFIRM_DAYS 粘滞
    df["level_raw"] = capped
    df["level"] = _confirm_levels(capped, CONFIRM_DAYS)
    # 对外分数统一到 0-1
    df["score"] = [None if pd.isna(x) else (float(x) + 6.0) / 12.0
                   for x in used]
    return df


def latest_state(start: str, end: str,
                 as_of: Optional[str] = None) -> Dict[str, Any]:
    """给页面用的单日结论; as_of 为空取区间内最后一个可用日."""
    df = build_xsec(start, end)
    if df.empty:
        return {"ok": False, "message": "无市场情绪数据"}
    if as_of:
        sub = df[df["trade_date"] == as_of]
        # warmup 期分数为空, 直接取用会在 round 处报错
        if sub.empty or pd.isna(sub.iloc[-1]["score"]):
            return {"ok": False, "message": f"{as_of} 数据不足"}
        row = sub.iloc[-1]
    else:
        sub = df[df["level"].notna()]
        if sub.empty:
            return {"ok": False, "message": "区间内 warmup 不足"}
        row = sub.iloc[-1]
    return {
        "ok": True,
        "trade_date": row["trade_date"],
        "score": round(float(row["score"]), 4),
        "vote": (None if pd.isna(row["vote_raw"])
                 else round(float(row["vote_raw"]), 1)),
        "direction": (None if pd.isna(row["direction"])
                      else round(float(row["direction"]), 2)),
        "score_weighted": (None if pd.isna(row["score_weighted"])
                           else round(float(row["score_weighted"]), 4)),
        "level": row["level"],
        "evidence": {
            "rise_ratio": round(float(row["rise_ratio"]), 4),
            "limit_up": int(row["limit_up_count"]),
            "limit_down": int(row["limit_down_count"]),
            "amount_yi": round(float(row["total_amount"]) / 1e8, 0),
            "premium_pct": (None if pd.isna(row["premium"])
                            else round(float(row["premium"]) * 100, 2)),
        },
    }


def persist(start: str, end: str,
            signal_key: str = "q0_xsec_market_regime",
            status: str = "shadow",
            lookback_days: int = 420) -> Dict[str, Any]:
    """影子写入长表: entity_type=market, entity_code=ALL.

    score 里的截面分位与滚动分位需要长历史, 只给 start..end 会让 level 全空
    (2026-11-27 实测: 只传 11-16~11-26 时 level 非空 0/9)。所以这里用
    start-lookback_days 起算, 但只删/写 [start, end] 区间, 不动更早历史。
    """
    from datetime import date, timedelta

    from psycopg2.extras import Json, execute_values

    from services.rotation.rotation_core import get_connection

    build_start = (date.fromisoformat(start)
                   - timedelta(days=lookback_days)).isoformat()
    df = build_xsec(build_start, end)
    if df.empty:
        return {"ok": False, "message": "无市场情绪数据"}
    df = df[df["level"].notna()]
    # 只回填请求区间, 其余历史保持原样
    df = df[df["trade_date"].astype(str) >= start]
    params = []
    for r in df.itertuples():
        ev = {
            "score": round(float(r.score), 4),
            "vote": (None if pd.isna(r.vote_raw)
                     else round(float(r.vote_raw), 1)),
            "vote_smooth": round(float(r.vote), 2),
            "direction": (None if pd.isna(r.direction)
                          else round(float(r.direction), 2)),
            "score_weighted": (None if pd.isna(r.score_weighted)
                               else round(float(r.score_weighted), 4)),
            "rise_ratio": round(float(r.rise_ratio), 4),
            "limit_up": int(r.limit_up_count),
            "limit_down": int(r.limit_down_count),
            "amt_trend": (None if pd.isna(r.amt_trend)
                          else round(float(r.amt_trend), 4)),
            "premium_pct": (None if pd.isna(r.premium)
                            else round(float(r.premium) * 100, 2)),
            "r_breadth": (None if pd.isna(r.r_breadth)
                          else round(float(r.r_breadth), 4)),
            "r_lu": (None if pd.isna(r.r_lu)
                     else round(float(r.r_lu), 4)),
            "r_ld": (None if pd.isna(r.r_ld)
                     else round(float(r.r_ld), 4)),
            "r_amt": (None if pd.isna(r.r_amt)
                      else round(float(r.r_amt), 4)),
            "r_amt_trend": (None if pd.isna(r.r_amt_trend)
                            else round(float(r.r_amt_trend), 4)),
            "r_premium": (None if pd.isna(r.r_premium)
                          else round(float(r.r_premium), 4)),
        }
        params.append((r.trade_date, "market", "ALL", signal_key,
                       round(float(r.score), 4), r.level, status, Json(ev)))
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                DELETE FROM rotation_signal_daily
                WHERE signal_key = %s AND entity_type = 'market'
                  AND trade_date BETWEEN %s AND %s
                """, (signal_key, start, end))
            execute_values(cur, """
                INSERT INTO rotation_signal_daily
                (trade_date, entity_type, entity_code, signal_key,
                 value, value_text, status, evidence)
                VALUES %s
                ON CONFLICT DO NOTHING
            """, params, page_size=500)
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "rows": len(params), "start": start, "end": end}
