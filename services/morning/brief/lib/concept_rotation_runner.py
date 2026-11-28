# -*- coding: utf-8 -*-
# 概念轮动运行器（晨会内嵌）
"""
ConceptRotationRunner -- 整合"静态强度排名 + 一二阶导拐点检测", 给 graph.py 用

复制源: CASE-B2-概念轮动分析-PostgreSQL
主接口:
    rank_concepts_with_phase(lookback_days=40, top_n=5) -> pd.DataFrame
    get_concept_member_codes(concept_code) -> List[str]
"""
from __future__ import annotations
from typing import Dict, List, Optional

import numpy as np
import pandas as pd

from services.rotation.rotation_core import concept_index_table, member_set_table
from services.rotation.table_router import rotation_table, state_table
from services.rotation_state.stage_hmm import (
    STAGE_KEYS as _HMM_KEYS, STAGE_LABELS as _HMM_LABELS,
)

from .db_config import execute_query


def _morning_member_mode() -> str:
    """晨会成员口径固定 v1 (member_set_v1); tag 回滚已下线."""
    return "v1"


# ============================================================
# 概念清单 + 成分股
# ============================================================

def list_concepts() -> List[Dict]:
    """列出所有已筛选的活跃概念"""
    if _morning_member_mode() == "v1":
        from services.rotation.member_canon import load_members, snapshot_dates
        snaps = snapshot_dates()
        counts: Dict[str, int] = {}
        if snaps:
            members = load_members(snaps[-1])
            if not members.empty:
                counts = (members.groupby("concept_code")["stock_code"]
                          .nunique().to_dict())
        rows = execute_query(
            """
            SELECT concept_code, concept_name, source_prefix
            FROM concept_meta
            WHERE is_active = TRUE AND is_curated = TRUE
            ORDER BY concept_code
            """
        )
        return [{**r, "member_count": int(counts.get(str(r["concept_code"]), 0))}
                for r in rows]

    sql = """
        SELECT cm.concept_code, cm.concept_name, cm.source_prefix,
               COALESCE(tag_counts.cnt, 0) AS member_count
        FROM concept_meta cm
        LEFT JOIN (
            SELECT concept_code, COUNT(*) AS cnt
            FROM concept_stock_tag
            WHERE trade_date = (SELECT MAX(trade_date) FROM concept_stock_tag)
            GROUP BY concept_code
        ) tag_counts ON cm.concept_code = tag_counts.concept_code
        WHERE cm.is_active = TRUE AND cm.is_curated = TRUE
        ORDER BY cm.concept_code
    """
    return execute_query(sql)


def get_concept_member_codes(concept_code: str) -> List[str]:
    """取某概念最新交易日的成分股代码列表"""
    if _morning_member_mode() == "v1":
        from services.rotation.member_canon import load_members, snapshot_dates
        snaps = snapshot_dates()
        if not snaps:
            return []
        members = load_members(snaps[-1])
        if members.empty:
            return []
        return sorted(members[members["concept_code"] == concept_code]["stock_code"].tolist())

    rows = execute_query(
        "SELECT stock_code FROM concept_stock_tag "
        "WHERE concept_code = %s "
        "  AND trade_date = (SELECT MAX(trade_date) FROM concept_stock_tag "
        "                     WHERE concept_code = %s) "
        "ORDER BY stock_code",
        (concept_code, concept_code))
    return [r["stock_code"] for r in rows]


def load_concept_index(concept_code: str,
                        end_date: Optional[str] = None) -> pd.DataFrame:
    """按生产口径加载单概念的合成指数 K 线"""
    conditions = ["concept_code = %s"]
    params: list = [concept_code]
    if end_date:
        conditions.append("trade_date <= %s")
        params.append(end_date)

    sql = f"""
        SELECT trade_date, concept_name,
               open_idx, high_idx, low_idx, close_idx,
               total_volume, total_amount, change_pct, stock_count
        FROM {concept_index_table()}
        WHERE {' AND '.join(conditions)}
        ORDER BY trade_date ASC
    """
    rows = execute_query(sql, params)
    if not rows:
        return pd.DataFrame()

    df = pd.DataFrame(rows)
    df["trade_date"] = pd.to_datetime(df["trade_date"])
    df.set_index("trade_date", inplace=True)
    df.rename(columns={
        "open_idx": "open", "high_idx": "high",
        "low_idx": "low",   "close_idx": "close",
        "total_volume": "volume", "total_amount": "amount",
    }, inplace=True)
    for col in ["open", "high", "low", "close", "amount", "change_pct"]:
        df[col] = pd.to_numeric(df[col], errors="coerce")
    return df


def load_all_concepts(end_date: Optional[str] = None,
                       min_days: int = 20) -> Dict[str, pd.DataFrame]:
    result = {}
    for c in list_concepts():
        df = load_concept_index(c["concept_code"], end_date=end_date)
        if not df.empty and len(df) >= min_days:
            result[c["concept_code"]] = df
    return result


def build_market_benchmark(concept_panel: Dict[str, pd.DataFrame]) -> pd.DataFrame:
    """全部概念等权 -> 市场基准"""
    if not concept_panel:
        return pd.DataFrame()
    closes  = pd.DataFrame()
    amounts = pd.DataFrame()
    for code, df in concept_panel.items():
        if df["close"].iloc[0] > 0:
            closes[code] = df["close"] / df["close"].iloc[0]
        amounts[code] = df["amount"]
    return pd.DataFrame({
        "close":  closes.mean(axis=1) * 1000,
        "amount": amounts.sum(axis=1),
    })


# ============================================================
# 静态强度因子
# ============================================================

def calc_strength_indicators(concept_kline: pd.DataFrame,
                              market_kline: pd.DataFrame) -> Dict[str, float]:
    if len(concept_kline) < 22 or len(market_kline) < 22:
        return {}
    close = concept_kline["close"]
    amount = concept_kline["amount"]

    mom_10 = float(close.iloc[-1] / close.iloc[-11] - 1) if len(close) >= 11 else np.nan

    s_ret = close.pct_change(20).iloc[-1]
    m_ret = market_kline["close"].pct_change(20).iloc[-1]
    rs_20 = float(s_ret - m_ret) if pd.notna(s_ret) and pd.notna(m_ret) else np.nan

    avg_amt_5  = amount.tail(5).mean()
    avg_amt_20 = amount.tail(20).mean()
    vol_ratio = float(avg_amt_5 / avg_amt_20) if avg_amt_20 > 0 else np.nan

    return {"MOM_10": mom_10, "RS_20": rs_20, "VOL_RATIO": vol_ratio}


def _zscore(s: pd.Series) -> pd.Series:
    mu = s.mean()
    sd = s.std()
    if sd == 0 or pd.isna(sd):
        return pd.Series(0.0, index=s.index)
    return (s - mu) / sd


# ============================================================
# 一阶导 + 二阶导
# ============================================================

def _ema(s: pd.Series, span: int) -> pd.Series:
    return s.ewm(span=span, adjust=False).mean()


def _ma_slope(close: pd.Series, ma_window: int = 20, slope_window: int = 10) -> pd.Series:
    """对 MA(close, ma_window) 做最小二乘线性回归, 斜率年化为 % / 年."""
    ma = close.rolling(ma_window).mean()

    def _fit(window: np.ndarray) -> float:
        if np.isnan(window).any():
            return np.nan
        y = window
        x = np.arange(len(y), dtype=float)
        x_mean = x.mean()
        y_mean = y.mean()
        denom = ((x - x_mean) ** 2).sum()
        if denom == 0:
            return np.nan
        slope = ((x - x_mean) * (y - y_mean)).sum() / denom
        if y_mean == 0:
            return np.nan
        return slope * 252.0 / abs(y_mean) * 100

    return ma.rolling(slope_window).apply(_fit, raw=True)


def calc_all_derivatives(close: pd.Series) -> Dict[str, float]:
    """计算概念一阶导/二阶导指标, 与 concept_rotation/rotation_core.py 口径对齐.

    概念数据周期短, 最小长度从板块的 60 天放宽到 35 天。
    """
    if len(close) < 35:
        return {}

    roc_20 = float(close.iloc[-1] / close.iloc[-21] - 1) * 100 if len(close) >= 21 else np.nan

    slope_series = _ma_slope(close, 20, 10)
    ma20_slope = float(slope_series.iloc[-1]) if len(slope_series) > 0 else np.nan
    ma20_accel = float(slope_series.iloc[-1] - slope_series.iloc[-6]) if len(slope_series) >= 6 else np.nan

    ema12 = _ema(close, 12)
    ema26 = _ema(close, 26)
    dif = ema12 - ema26
    dea = _ema(dif, 9)
    macd_hist = float((dif.iloc[-1] - dea.iloc[-1]) * 2)
    hist_prev = float((dif.iloc[-2] - dea.iloc[-2]) * 2) if len(dif) >= 2 else macd_hist
    hist_delta = macd_hist - hist_prev

    return {
        "ROC_20":     roc_20,
        "MA20_SLOPE": ma20_slope,
        "MACD_HIST":  macd_hist,
        "HIST_DELTA": hist_delta,
        "MA20_ACCEL": ma20_accel,
    }


PHASE_DESC = {
    "accel_up":   "主升加速",
    "decel_up":   "高位钝化",
    "accel_down": "主跌",
    "decel_down": "左侧抄底",
    "neutral":    "中性",
}


def _sign(x: float, threshold: float = 0.0) -> int:
    """返回 +1 / -1 / 0, 与 concept_rotation/rotation_core.py 对齐."""
    if pd.isna(x):
        return 0
    if x > threshold:
        return 1
    if x < -threshold:
        return -1
    return 0


def detect_phase(d: Dict[str, float]) -> Dict[str, object]:
    """概念轮动象限判定: 速度/加速度两组信号投票多数决.

    与 concept_rotation/rotation_core.py 保持完全一致。
    """
    if not d:
        return {"phase": "neutral", "phase_desc": PHASE_DESC["neutral"],
                "vote_velocity": 0, "vote_accel": 0}

    roc_20 = d.get("ROC_20", 0)
    ma20_slope = d.get("MA20_SLOPE", 0)
    ma20_accel = d.get("MA20_ACCEL", 0)
    hist_delta = d.get("HIST_DELTA", 0)

    roc_threshold = 0.5    # 0.5%
    accel_threshold = 0.0

    # 速度组投票: ROC_20 占 2 票, MA20_SLOPE 占 1 票
    v_score = _sign(roc_20, roc_threshold) * 2 + _sign(ma20_slope, accel_threshold) * 1
    velocity_dir = 1 if v_score > 0 else (-1 if v_score < 0 else 0)

    # 加速度组投票: MA20_ACCEL 占 1 票, MACD_HIST 变化方向占 1 票
    a_score = _sign(ma20_accel, accel_threshold) * 1 + _sign(hist_delta, accel_threshold) * 1
    accel_dir = 1 if a_score > 0 else (-1 if a_score < 0 else 0)

    if velocity_dir > 0 and accel_dir > 0:
        phase = "accel_up"
    elif velocity_dir > 0 and accel_dir < 0:
        phase = "decel_up"
    elif velocity_dir < 0 and accel_dir < 0:
        phase = "accel_down"
    elif velocity_dir < 0 and accel_dir > 0:
        phase = "decel_down"
    else:
        phase = "neutral"

    return {
        "phase":         phase,
        "phase_desc":    PHASE_DESC[phase],
        "vote_velocity": velocity_dir,
        "vote_accel":    accel_dir,
    }


# ============================================================
# 综合视图
# ============================================================

PHASE_BONUS = {
    "accel_up":   3.0,
    "decel_down": 2.0,
    "decel_up":   0.5,
    "accel_down": -2.0,
    "neutral":    0.0,
}


_TREND_LABELS = {
    "leading": "领先",
    "weakening": "疲软",
    "improving": "改善",
    "lagging": "滞后",
}
# 阶段名以 11 档 HMM 为准(stage_hmm 的键是 0..10, 页面/库里的键是英文档名)
_STAGE_LABELS = {_HMM_KEYS[k]: _HMM_LABELS[k] for k in _HMM_KEYS}


def _safe_num(v):
    if v is None:
        return 0.0
    try:
        x = float(v)
    except (TypeError, ValueError):
        return 0.0
    return 0.0 if pd.isna(x) else x


def rank_concepts_with_phase(end_date: Optional[str] = None,
                              lookback_days: int = 40,
                              top_n: int = 10) -> pd.DataFrame:
    """
    M3: 直接读概念统一快照, 不再复制旧强度 + phase_bonus 计算.

    返回列保持 graph.py 兼容:
        concept_name, composite_score, composite_rank, score, rank,
        MOM_10, RS_20, VOL_RATIO, phase, phase_desc, ROC_20,
        MA20_SLOPE, MACD_HIST, MA20_ACCEL, member_count
    其中 MOM_10/RS_20/VOL_RATIO 取统一快照的截面 Z-score, ROC_20 为百分比。
    另附 lifecycle_stage / lifecycle_stage_desc / confidence(阶段为 11 档 HMM, 字段名沿用 graph.py 的旧键)。
    """
    if not end_date:
        latest = execute_query(f"SELECT MAX(trade_date) AS d FROM {rotation_table()}")
        if not latest or not latest[0].get("d"):
            return pd.DataFrame()
        end_date = str(latest[0]["d"])

    rows = execute_query(
        f"""
        SELECT r.concept_code, r.concept_name, r.member_count,
               r.strength_score, r.unified_score, r.unified_rank,
               r.mom10_z, r.rs20_z, r.vol_ratio_z, r.roc_20,
               r.ma20_slope, r.ma20_accel, r.macd_hist, r.hist_delta,
               r.trend_state, r.phase,
               s.stage, s.stage_reason, s.confidence
        FROM {rotation_table()} r
        LEFT JOIN {state_table()} s
          ON s.trade_date = r.trade_date
         AND s.entity_key = r.concept_code
         AND s.entity_type = 'concept'
         AND s.calc_source = 'strict'
        WHERE r.trade_date = %s
          AND r.unified_rank IS NOT NULL
        ORDER BY r.unified_rank ASC
        LIMIT %s
        """,
        (end_date, int(top_n or 10)),
    )
    if not rows:
        return pd.DataFrame()

    data = {}
    for r in rows:
        code = str(r["concept_code"])
        trend = r.get("trend_state")
        stage = r.get("stage")
        trend_label = _TREND_LABELS.get(trend, trend or "未知")
        stage_label = _STAGE_LABELS.get(stage, stage or "")
        phase_desc = trend_label + (f"·{stage_label}" if stage_label else "")
        data[code] = {
            "concept_name": r.get("concept_name") or code,
            "composite_score": _safe_num(r.get("unified_score")),
            "composite_rank": int(r.get("unified_rank") or 0),
            "score": _safe_num(r.get("strength_score")),
            "rank": int(r.get("unified_rank") or 0),
            # MOM_10 / RS_20 / VOL_RATIO 为截面 Z-score (0=全部概念均值)
            "MOM_10": _safe_num(r.get("mom10_z")),
            "RS_20": _safe_num(r.get("rs20_z")),
            "VOL_RATIO": _safe_num(r.get("vol_ratio_z")),
            "phase": r.get("phase") or "neutral",
            "phase_desc": phase_desc,
            "ROC_20": _safe_num(r.get("roc_20")),
            "MA20_SLOPE": _safe_num(r.get("ma20_slope")),
            "MACD_HIST": _safe_num(r.get("macd_hist")),
            "HIST_DELTA": _safe_num(r.get("hist_delta")),
            "MA20_ACCEL": _safe_num(r.get("ma20_accel")),
            "member_count": int(r.get("member_count") or 0),
            "lifecycle_stage": stage,
            "lifecycle_stage_desc": stage_label,
            "confidence": _safe_num(r.get("confidence")),
            "stage_reason": r.get("stage_reason"),
        }
    return pd.DataFrame.from_dict(data, orient="index")
