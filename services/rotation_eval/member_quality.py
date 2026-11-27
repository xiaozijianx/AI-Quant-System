# -*- coding: utf-8 -*-
"""M3 概念成员质量层: 给每个"概念-股票"对计算成员资格证据.

只读: 不写生产表, 不改评分/权重/阈值。

口径:
- 共动: 个股收益与留一法(LOO)概念收益的相关, 两边收益都先减全市场等权均值,
  再截断在 ±15% 后计算, 防止 20cm 板单日暴动主导; 新股上市前 5 个交易日不参与;
- 涨停参与: 概念热度用成员涨停数的二项尾概率判定, 消除概念规模偏置;
  个股贡献 = 概念支撑度(共振日记满, 孤板日按概念剔除自己后的当日涨幅给分) + lift,
  概念热度计算时剔除该股自己; 参与权重随证据强度连续变化(0.30~0.50);
- 标签持续性不进权重: 快照审计显示标签几乎静态(日变动 0.02%~0.15%,
  118 天存活 99.3%), 没有区分度, 只保留"新标签"标记;
- membership 是"概念-股票"对级别; reliability 衡量数据质量(存续期内有行情的天数占比),
  与窗口长短无关, 避免滚动节点前期被系统性压低。
"""
from __future__ import annotations

import time
from collections import OrderedDict
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd
from psycopg2.extras import Json, execute_values
from scipy.stats import binom

from services.rotation.rotation_core import execute_query, get_connection

DEFAULT_START = "2026-07-03"  # 成员快照可用起点
MIN_MEMBERS = 10              # 概念有效成员下限(与 M2 排名池一致)
MIN_LOO_MEMBERS = 5           # 留一法后概念剩余成员下限
MIN_VALID_DAYS = 20           # 共动最少有效天数
HOT_P = 0.10                  # 概念热度二项尾概率阈值
LU_MIN_COUNT = 2              # 概念热度要求至少 2 家其他成员涨停
LU_MIN_SAMPLES = 3            # 个股涨停样本下限, 低于此取中性
HOT_MIN_DAYS = 6              # 概念热/不热两侧最少天数
LU_NEUTRAL = 0.5              # 无涨停证据时的中性参与分
LU_SHRINK_K = 2.0             # 涨停参与先验强度(伪天数)
LU_SHRINK_PRIOR = 0.30        # 涨停参与先验均值
IPO_SKIP_DAYS = 5             # 新股上市前 5 个交易日无涨跌幅限制, 不参与共动与涨停统计
PART_WEIGHT_BASE = 0.30       # 涨停参与基础权重
PART_WEIGHT_BONUS = 0.20      # 证据充分时额外增加的参与权重
EVIDENCE_FULL_LU = 6.0        # 个股涨停达到该天数时证据强度记满
EVIDENCE_FULL_DAYS = 12.0     # 概念冷热两侧合计达到该天数时证据强度记满

COMOVE_ANCHORS = (0.0, 0.65)
COMOVE_WINSOR = 0.15          # 共动计算前把超额收益截断在 ±15%, 只削 20cm 板与极端日, 不动主板 10% 涨停
LIFT_ANCHORS = (1.0, 10.0)
LIFT_CAP = 10.0
SUPPORT_LOW = -0.005          # 涨停日概念(剔除自己)跌幅 -0.5% 记 0 分
SUPPORT_HIGH = 0.010          # 涨停日概念(剔除自己)涨幅 +1.0% 记 1 分
ATTACH_WEIGHT = 0.70          # 涨停参与中"概念支撑"占比, 其余给 lift
FILTER_MEMBERSHIP = 0.25
FILTER_RELIABILITY = 0.70
M3_VERSION = "m3_v1"          # 成员质量表版本, 口径变更时递增

_CACHE: "OrderedDict[tuple, tuple]" = OrderedDict()
_CACHE_MAX = 4
_CACHE_TTL = 600.0


def _r(v: Any, digits: int = 4) -> Optional[float]:
    """安全取整: NaN/Inf 返回 None."""
    if v is None:
        return None
    try:
        x = float(v)
    except Exception:
        return None
    if pd.isna(x) or x in (float("inf"), float("-inf")):
        return None
    return round(x, digits)


def _pct(values: List[Optional[float]], q: float) -> Optional[float]:
    """分位数, 屏蔽空值."""
    v = pd.Series([float(x) for x in values if x is not None and not pd.isna(x)])
    if v.empty:
        return None
    return _r(v.quantile(q))


def _clip01(v: np.ndarray) -> np.ndarray:
    return np.clip(v, 0.0, 1.0)


def _norm_anchor(v: np.ndarray, low: float, high: float) -> np.ndarray:
    """按锚点线性归一化到 0~1."""
    with np.errstate(invalid="ignore", divide="ignore"):
        return _clip01((v - low) / (high - low))


def _corr_cols(x: np.ndarray, y: np.ndarray, mask: np.ndarray) -> tuple:
    """按列计算相关系数, mask 标记有效单元. 返回 (corr, 有效天数)."""
    n = mask.sum(axis=0).astype(float)
    sx = np.where(mask, x, 0.0).sum(axis=0)
    sy = np.where(mask, y, 0.0).sum(axis=0)
    with np.errstate(invalid="ignore", divide="ignore"):
        mx = np.where(n > 0, sx / n, 0.0)
        my = np.where(n > 0, sy / n, 0.0)
    dx = np.where(mask, x - mx, 0.0)
    dy = np.where(mask, y - my, 0.0)
    cov = (dx * dy).sum(axis=0)
    vx = (dx * dx).sum(axis=0)
    vy = (dy * dy).sum(axis=0)
    with np.errstate(invalid="ignore", divide="ignore"):
        corr = cov / np.sqrt(vx * vy)
    corr[(n < MIN_VALID_DAYS) | (vx <= 0) | (vy <= 0)] = np.nan
    return corr, n


def _load_pairs(start: str, end: str) -> pd.DataFrame:
    """成员对 + 快照存活区间. 快照日变动极小, 用首末日期表示存续区间."""
    rows = execute_query(
        """
        SELECT concept_code, stock_code,
               MIN(trade_date) AS first_seen, MAX(trade_date) AS last_seen,
               COUNT(*) AS snap_days
        FROM concept_stock_tag
        WHERE trade_date >= %s AND trade_date <= %s
        GROUP BY concept_code, stock_code
        """,
        (start, end),
    )
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["concept_code"] = df["concept_code"].astype(str)
    df["stock_code"] = df["stock_code"].astype(str)
    df["first_seen"] = df["first_seen"].astype(str).str[:10]
    df["last_seen"] = df["last_seen"].astype(str).str[:10]
    df["snap_days"] = pd.to_numeric(df["snap_days"], errors="coerce")
    return df


def _load_concepts() -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT concept_code, concept_name, is_curated, is_active
        FROM concept_meta
        """
    )
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["concept_code"] = df["concept_code"].astype(str)
    return df


def _load_returns(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date, stock_code, close_price
        FROM trade_stock_daily
        WHERE trade_date >= %s AND trade_date <= %s
        """,
        (start, end),
    )
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["stock_code"] = df["stock_code"].astype(str)
    df["close_price"] = pd.to_numeric(df["close_price"], errors="coerce")
    close = df.pivot(index="trade_date", columns="stock_code", values="close_price").sort_index()
    ret = close.pct_change()
    return ret


def _load_limit_up(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date, stock_code
        FROM dragon_limit_up_daily
        WHERE trade_date >= %s AND trade_date <= %s
          AND is_strict_limit_up = TRUE
        """,
        (start, end),
    )
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["stock_code"] = df["stock_code"].astype(str)
    return df


def _load_stock_first_dates() -> Dict[str, str]:
    """每只股票在行情表里的首个交易日, 用于排除新股上市初期的无涨跌幅限制日."""
    rows = execute_query(
        """
        SELECT stock_code, MIN(trade_date) AS first_date
        FROM trade_stock_daily
        GROUP BY stock_code
        """
    )
    return {str(r["stock_code"]): str(r["first_date"])[:10] for r in rows}


def _compute_pairs(
    dates: List[str],
    pairs: pd.DataFrame,
    excess: np.ndarray,
    lu: np.ndarray,
    stock_pos: Dict[str, int],
    hot_p: float,
    stock_eligible: Optional[Dict[str, str]] = None,
) -> tuple:
    """逐概念向量化计算共动与涨停参与证据, 返回 (成员对表, 概念诊断表)."""
    d = len(dates)
    day_pos = {dt: i for i, dt in enumerate(dates)}
    rows_pos = np.arange(d)[:, None]
    out: List[pd.DataFrame] = []
    diag: List[Dict[str, Any]] = []

    for concept_code, sub in pairs.groupby("concept_code", sort=False):
        codes = sub["stock_code"].tolist()
        cols = np.array([stock_pos.get(c, -1) for c in codes], dtype=int)
        ok = cols >= 0
        if not ok.any():
            continue
        sub = sub[ok].reset_index(drop=True)
        codes = sub["stock_code"].tolist()
        cols = cols[ok]

        x = excess[:, cols]
        lu_c = lu[:, cols]

        fs = np.array([day_pos.get(v, -1) for v in sub["first_seen"]], dtype=int)
        ls = np.array([day_pos.get(v, d - 1) for v in sub["last_seen"]], dtype=int)
        active = (rows_pos >= fs[None, :]) & (rows_pos <= ls[None, :])
        if stock_eligible:
            st = np.array([
                -1 if (c not in stock_eligible or stock_eligible[c] < dates[0])
                else day_pos.get(stock_eligible[c], d)
                for c in codes
            ], dtype=int)
            active = active & (rows_pos >= st[None, :])

        n = active.sum(axis=1).astype(float)
        xv = np.where(active, x, np.nan)
        s = np.nansum(xv, axis=1)
        row_ok = n >= MIN_MEMBERS

        with np.errstate(invalid="ignore", divide="ignore"):
            loo = (s[:, None] - np.where(active, x, 0.0)) / (n[:, None] - 1.0)
        loo = np.where((n[:, None] - 1.0) < MIN_LOO_MEMBERS, np.nan, loo)
        loo = np.where(active, loo, np.nan)

        mask = active & np.isfinite(x) & np.isfinite(loo) & row_ok[:, None]
        corr, valid_days = _corr_cols(x, loo, mask)

        # 数据质量用"存续期内有行情的天数占比"衡量, 与窗口长短无关;
        # 这样早期节点不会因为回看天数少而系统性低权重
        span_days = active.sum(axis=0)
        data_days = (active & np.isfinite(x)).sum(axis=0)

        # 共动缩尾: 把日收益截断在 ±COMOVE_WINSOR 后再算相关, 防止单日暴动主导
        xw = np.clip(x, -COMOVE_WINSOR, COMOVE_WINSOR)
        tot_w = np.nansum(np.where(active, xw, np.nan), axis=1)
        with np.errstate(invalid="ignore", divide="ignore"):
            loo_w = (tot_w[:, None] - np.where(active, xw, 0.0)) / (n[:, None] - 1.0)
        loo_w = np.where((n[:, None] - 1.0) < MIN_LOO_MEMBERS, np.nan, loo_w)
        loo_w = np.where(active, loo_w, np.nan)
        mask_w = active & np.isfinite(xw) & np.isfinite(loo_w) & row_ok[:, None]
        corr_w, _ = _corr_cols(xw, loo_w, mask_w)
        hit_days = ((np.abs(x) > COMOVE_WINSOR) & active).sum(axis=0)

        # 涨停参与: 概念热度用"剔除本股后"的成员涨停数做二项检验
        lu_v = np.where(active, lu_c, 0.0)
        n_lu = lu_v.sum(axis=1)
        n_lu_other = n_lu[:, None] - lu_v
        n_other = n[:, None] - active.astype(float)
        base_rate = n_lu.sum() / max(n.sum(), 1.0)
        pval = binom.sf(n_lu_other - 1.0, n_other, base_rate)
        lu_valid = active & (n_other >= MIN_MEMBERS)
        hot = lu_valid & (n_lu_other >= LU_MIN_COUNT) & (pval <= hot_p)

        lu_days = (lu_v * lu_valid).sum(axis=0)
        attach = (lu_v * hot).sum(axis=0)
        n_hot = hot.sum(axis=0)
        n_cold = (lu_valid & ~hot).sum(axis=0)

        with np.errstate(invalid="ignore", divide="ignore"):
            attach_rate = np.where(lu_days > 0, attach / np.maximum(lu_days, 1.0), np.nan)
            p_hot = (attach + 0.5) / (n_hot + 1.0)
            p_cold = (lu_days - attach + 0.5) / (n_cold + 1.0)
            lift = np.minimum(p_hot / p_cold, LIFT_CAP)

        # 涨停日概念支撑: 共振日直接记 1; 孤板日按概念(剔除自己)当日涨幅给分
        # 这样孤板领涨不会被当成 0, 也不会被当成满格共振
        support_raw = np.clip((loo - SUPPORT_LOW) / (SUPPORT_HIGH - SUPPORT_LOW), 0.0, 1.0)
        sup = np.where(hot, 1.0, np.where(np.isfinite(loo), support_raw, np.nan))
        sup = np.where(lu_v > 0, sup, np.nan)
        support_sum = np.nansum(sup, axis=0)
        support_n = np.isfinite(sup).sum(axis=0)

        solo = (lu_v > 0) & ~hot & np.isfinite(loo)
        solo_sum = np.where(solo, loo, 0.0).sum(axis=0)
        solo_n = solo.sum(axis=0)

        hot_ret = np.where(hot, loo, 0.0)
        cold_ret = np.where(lu_valid & ~hot, loo, 0.0)
        hot_ok = hot & np.isfinite(loo)
        cold_ok = lu_valid & ~hot & np.isfinite(loo)

        out.append(pd.DataFrame({
            "concept_code": concept_code,
            "stock_code": codes,
            "first_seen": sub["first_seen"].to_numpy(),
            "comovement": corr_w,
            "comovement_raw": corr,
            "winsor_hit_days": hit_days,
            "valid_days": valid_days,
            "span_days": span_days,
            "data_days": data_days,
            "lu_days": lu_days,
            "attach_days": attach,
            "attach_rate": attach_rate,
            "support_sum": support_sum,
            "support_n": support_n,
            "solo_days": solo_n,
            "solo_ret_sum": solo_sum,
            "hot_days": n_hot,
            "cold_days": n_cold,
            "lift": lift,
            "members_at_end": np.array(
                [int(active[-1, j]) for j in range(len(codes))], dtype=int),
            "hot_ret_sum": np.where(hot_ok, hot_ret, 0.0).sum(axis=0),
            "hot_ret_n": hot_ok.sum(axis=0),
            "cold_ret_sum": np.where(cold_ok, cold_ret, 0.0).sum(axis=0),
            "cold_ret_n": cold_ok.sum(axis=0),
        }))

        # 概念层面的热度诊断: 不做留一, 用于检查规模偏置是否被消除
        concept_ok = n >= MIN_MEMBERS
        hot_agg = concept_ok & (n_lu >= LU_MIN_COUNT) \
            & (binom.sf(n_lu - 1.0, n, base_rate) <= hot_p)
        diag.append({
            "concept_code": concept_code,
            "members": int(n[-1]) if d else 0,
            "valid_days": int(concept_ok.sum()),
            "hot_days": int(hot_agg.sum()),
            "hot_share": _r(hot_agg.sum() / max(concept_ok.sum(), 1), 3),
            "base_rate": _r(base_rate, 5),
            "max_lu": int(n_lu.max()) if d else 0,
        })

    if not out:
        return pd.DataFrame(), pd.DataFrame()
    return pd.concat(out, ignore_index=True), pd.DataFrame(diag)


def _score(df: pd.DataFrame, latest_date: str) -> pd.DataFrame:
    """把原始证据合成为 membership / reliability / weight."""
    if df.empty:
        return df
    comove_norm = _norm_anchor(df["comovement"].to_numpy(dtype=float),
                               COMOVE_ANCHORS[0], COMOVE_ANCHORS[1])

    lift_norm = _norm_anchor(df["lift"].to_numpy(dtype=float),
                             LIFT_ANCHORS[0], LIFT_ANCHORS[1])
    lu_days = df["lu_days"].to_numpy(dtype=float)
    support_n = df["support_n"].to_numpy(dtype=float)
    support_raw = np.where(support_n > 0,
                           df["support_sum"].to_numpy(dtype=float) / np.maximum(support_n, 1.0),
                           np.nan)
    # 小样本收缩: 3 次涨停全部落在共振日, 不能直接等于 1
    support = (np.where(np.isfinite(support_raw), support_raw, 0.0) * support_n
               + LU_SHRINK_K * LU_SHRINK_PRIOR) / (support_n + LU_SHRINK_K)
    part = ATTACH_WEIGHT * support \
        + (1.0 - ATTACH_WEIGHT) * np.where(np.isfinite(lift_norm), lift_norm, 0.0)

    has_lu = (lu_days >= LU_MIN_SAMPLES) \
        & (df["hot_days"].to_numpy(dtype=float) >= HOT_MIN_DAYS) \
        & (df["cold_days"].to_numpy(dtype=float) >= HOT_MIN_DAYS)
    df["lu_evidence"] = has_lu
    df["support_rate"] = support_raw
    df["participation"] = np.where(has_lu, part, LU_NEUTRAL)
    df["solo_support"] = np.where(
        df["solo_days"].to_numpy(dtype=float) > 0,
        df["solo_ret_sum"].to_numpy(dtype=float) / np.maximum(df["solo_days"].to_numpy(dtype=float), 1.0),
        np.nan)

    df["comovement_norm"] = comove_norm
    # 连续证据强度: 只有该股自己有足够涨停样本且概念冷热两侧天数足够时才放大参与权重
    strength = np.where(
        has_lu,
        np.minimum(1.0, lu_days / EVIDENCE_FULL_LU)
        * np.minimum(1.0, (df["hot_days"].to_numpy(dtype=float)
                           + df["cold_days"].to_numpy(dtype=float)) / EVIDENCE_FULL_DAYS),
        0.0,
    )
    w_part = PART_WEIGHT_BASE + PART_WEIGHT_BONUS * strength
    df["part_weight"] = w_part
    df["membership"] = (
        (1.0 - w_part) * comove_norm
        + w_part * df["participation"].to_numpy()
    )
    df.loc[~np.isfinite(df["comovement"].to_numpy(dtype=float)), "membership"] = np.nan

    # 诊断用: 旧口径(不缩尾, 固定 0.7/0.3)的分数, 只用于前后对比
    cn_raw = _norm_anchor(df["comovement_raw"].to_numpy(dtype=float),
                          COMOVE_ANCHORS[0], COMOVE_ANCHORS[1])
    df["membership_base"] = (
        0.70 * cn_raw + 0.30 * df["participation"].to_numpy()
    )
    df.loc[~np.isfinite(df["comovement_raw"].to_numpy(dtype=float)), "membership_base"] = np.nan

    # reliability 衡量数据质量: 存续期内有行情的天数占比, 与窗口长短无关;
    # 这样滚动节点不会因为回看天数少而系统性低权重
    span = df["span_days"].to_numpy(dtype=float)
    data = df["data_days"].to_numpy(dtype=float)
    df["reliability"] = np.where(
        span > 0, np.minimum(1.0, data / np.maximum(span, 1.0)), 0.0)
    df["weight"] = df["membership"] * df["reliability"]

    # 新标签标记: 快照首日即存在的老标签不标记; 窗口内新加入且不足 10 天的标记
    age_days = (pd.Timestamp(latest_date) - pd.to_datetime(df["first_seen"])).dt.days
    df["tag_age_days"] = age_days
    df["new_tag"] = (age_days <= 10).to_numpy()
    # 数据缺失、样本不足、窗口内新标签都计入不确定
    df["uncertain"] = (
        df["new_tag"]
        | (df["reliability"] < FILTER_RELIABILITY)
        | (df["span_days"] < MIN_VALID_DAYS)
    )
    return df


def _bucket(members: pd.Series) -> pd.Series:
    bins = [0, 10, 30, 100, 300, 10 ** 9]
    labels = ["1-10", "11-30", "31-100", "101-300", ">300"]
    return pd.cut(members, bins=bins, labels=labels, right=True)


def _delta_stats(delta: np.ndarray, mask: np.ndarray) -> Dict[str, Any]:
    """受影响样本的前后差值统计."""
    arr = np.asarray(delta, dtype=float)[np.asarray(mask, dtype=bool)]
    arr = arr[np.isfinite(arr)]
    if len(arr) == 0:
        return {}
    return {
        "pairs": int(len(arr)),
        "mean": _r(arr.mean()),
        "median": _r(np.median(arr)),
        "p10": _pct(arr.tolist(), 0.10),
        "p90": _pct(arr.tolist(), 0.90),
        "share_up": _r((arr > 0).mean(), 3),
        "share_down": _r((arr < 0).mean(), 3),
        "share_gt_0_05": _r((np.abs(arr) > 0.05).mean(), 3),
    }


def _summary(df: pd.DataFrame, concept_names: Dict[str, str],
             diag: Optional[pd.DataFrame] = None) -> Dict[str, Any]:
    if df.empty:
        return {}
    m = df["membership"].dropna()
    w = df["weight"].dropna()
    rel = df["reliability"].dropna()
    com = df["comovement"].dropna()

    df = df.copy()
    df["size_bucket"] = _bucket(df["members_at_end"])
    by_size = []
    for name, g in df.groupby("size_bucket", observed=True):
        by_size.append({
            "bucket": str(name),
            "concepts": int(g["concept_code"].nunique()),
            "pairs": int(len(g)),
            "membership_mean": _r(g["membership"].mean()),
            "weight_mean": _r(g["weight"].mean()),
            "comovement_mean": _r(g["comovement"].mean()),
            "participation_mean": _r(g["participation"].mean()),
            "lu_pairs_share": _r((g["lu_days"] > 0).mean(), 3),
        })

    hot_by_size = []
    if diag is not None and not diag.empty:
        dd = diag.copy()
        dd["size_bucket"] = _bucket(dd["members"])
        for name, g in dd.groupby("size_bucket", observed=True):
            hot_by_size.append({
                "bucket": str(name),
                "concepts": int(len(g)),
                "hot_share_mean": _r(g["hot_share"].mean(), 3),
                "hot_share_median": _r(g["hot_share"].median(), 3),
                "base_rate_mean": _r(g["base_rate"].mean(), 5),
                "max_lu_mean": _r(g["max_lu"].mean(), 1),
            })

    hist_edges = [i / 10 for i in range(11)]
    counts = pd.cut(m, bins=[-0.001] + hist_edges[1:], labels=[f"{i/10:.1f}" for i in range(1, 11)])
    hist = [{"bin": str(k), "pairs": int(v)} for k, v in counts.value_counts().sort_index().items()]

    # 受影响样本的前后对比: 缩尾只影响有极端日的关系, 连续加权只影响有涨停证据的关系
    cn_w = _norm_anchor(df["comovement"].to_numpy(dtype=float), COMOVE_ANCHORS[0], COMOVE_ANCHORS[1])
    cn_r = _norm_anchor(df["comovement_raw"].to_numpy(dtype=float), COMOVE_ANCHORS[0], COMOVE_ANCHORS[1])
    part = df["participation"].to_numpy(dtype=float)
    pw = df["part_weight"].to_numpy(dtype=float)
    base = 0.70 * cn_r + 0.30 * part
    win_only = 0.70 * cn_w + 0.30 * part
    part_only = (1.0 - pw) * cn_r + pw * part
    winsor_impact = _delta_stats(
        win_only - base, df["winsor_hit_days"].to_numpy(dtype=float) > 0)
    participation_impact = _delta_stats(
        part_only - base, df["lu_evidence"].to_numpy(dtype=bool))
    combined_impact = _delta_stats(
        df["membership"].to_numpy(dtype=float) - base,
        (df["winsor_hit_days"].to_numpy(dtype=float) > 0) | df["lu_evidence"].to_numpy(dtype=bool))

    def _rows(sub: pd.DataFrame, n: int = 15) -> List[Dict[str, Any]]:
        out = []
        for _, r in sub.head(n).iterrows():
            out.append({
                "concept_code": r["concept_code"],
                "concept_name": concept_names.get(r["concept_code"], r["concept_code"]),
                "stock_code": r["stock_code"],
                "members_at_end": int(r["members_at_end"]),
                "comovement": _r(r["comovement"]),
                "comovement_raw": _r(r.get("comovement_raw")),
                "winsor_hit_days": int(r.get("winsor_hit_days", 0)),
                "attach_rate": _r(r["attach_rate"], 3),
                "support_rate": _r(r.get("support_rate"), 3),
                "solo_days": int(r.get("solo_days", 0)),
                "solo_support": _r(r.get("solo_support")),
                "lift": _r(r["lift"], 2),
                "lu_days": int(r["lu_days"]),
                "participation": _r(r["participation"], 3),
                "part_weight": _r(r.get("part_weight"), 3),
                "membership": _r(r["membership"]),
                "membership_base": _r(r.get("membership_base")),
                "reliability": _r(r["reliability"], 3),
                "weight": _r(r["weight"]),
            })
        return out

    valid = df[df["membership"].notna()]
    top = _rows(valid.sort_values("weight", ascending=False))
    bottom = _rows(valid.sort_values("weight", ascending=True))
    leaders = _rows(valid[valid["lu_days"] >= LU_MIN_SAMPLES].sort_values(
        ["participation", "lu_days"], ascending=False))

    return {
        "membership": {
            "mean": _r(m.mean()), "median": _r(m.median()),
            "p10": _pct(m.tolist(), 0.10), "p25": _pct(m.tolist(), 0.25),
            "p75": _pct(m.tolist(), 0.75), "p90": _pct(m.tolist(), 0.90),
            "share_below_0_3": _r((m < 0.3).mean(), 3),
            "share_below_0_5": _r((m < 0.5).mean(), 3),
        },
        "weight": {
            "mean": _r(w.mean()), "median": _r(w.median()),
            "share_below_0_2": _r((w < 0.2).mean(), 3),
            "share_below_0_3": _r((w < 0.3).mean(), 3),
        },
        "reliability": {
            "mean": _r(rel.mean()), "median": _r(rel.median()),
            "share_below_0_7": _r((rel < FILTER_RELIABILITY).mean(), 3),
        },
        "comovement": {
            "mean": _r(com.mean()), "median": _r(com.median()),
            "p10": _pct(com.tolist(), 0.10), "p25": _pct(com.tolist(), 0.25),
            "p75": _pct(com.tolist(), 0.75), "p90": _pct(com.tolist(), 0.90),
            "share_above_anchor": _r((com >= COMOVE_ANCHORS[1]).mean(), 3),
            "affected_by_winsor": int((df["winsor_hit_days"] > 0).sum()),
            "affected_share": _r((df["winsor_hit_days"] > 0).mean(), 3),
        },
        "winsor_impact": winsor_impact,
        "participation_impact": participation_impact,
        "combined_impact": combined_impact,
        "patience": {
            "pairs_with_limit_up": int((df["lu_days"] > 0).sum()),
            "pairs_with_limit_up_share": _r((df["lu_days"] > 0).mean(), 3),
            "pairs_lu_evidence": int(df["lu_evidence"].sum()),
            "pairs_with_solo": int((df["solo_days"] > 0).sum()),
            "median_solo_support": _r(df["solo_support"].median()),
            "part_weight_mean": _r(df["part_weight"].mean(), 3),
            "part_weight_max": _r(df["part_weight"].max(), 3),
            "pairs_new_tag": int(df["new_tag"].sum()),
            "pairs_uncertain": int(df["uncertain"].sum()),
        },
        "by_size": by_size,
        "hot_by_size": hot_by_size,
        "histogram": hist,
        "top_pairs": top,
        "bottom_pairs": bottom,
        "limitup_leaders": leaders,
    }


def _validation(df: pd.DataFrame, dates: List[str], pairs: pd.DataFrame, excess: np.ndarray,
                lu: np.ndarray, stock_pos: Dict[str, int], hot_p: float,
                stock_eligible: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """样本内/外检验: 前半段算质量, 后半段看共动与涨停归属是否延续."""
    if len(dates) < 30:
        return {"ok": False, "message": "样本天数不足, 不做分段检验"}
    cut = int(len(dates) * 0.55)
    train_dates, test_dates = dates[:cut], dates[cut:]
    pos = {d: i for i, d in enumerate(dates)}
    train_excess = excess[[pos[d] for d in train_dates]]
    test_excess = excess[[pos[d] for d in test_dates]]
    train_lu = lu[[pos[d] for d in train_dates]]
    test_lu = lu[[pos[d] for d in test_dates]]

    train, _ = _compute_pairs(train_dates, pairs, train_excess, train_lu, stock_pos, hot_p, stock_eligible)
    train = _score(train, train_dates[-1])
    test, _ = _compute_pairs(test_dates, pairs, test_excess, test_lu, stock_pos, hot_p, stock_eligible)
    test = _score(test, test_dates[-1])
    if train.empty or test.empty:
        return {"ok": False, "message": "分段计算为空"}

    a = train[["concept_code", "stock_code", "comovement", "attach_rate",
               "support_rate", "lu_days", "membership"]]
    b = test[["concept_code", "stock_code", "comovement", "attach_rate",
              "support_rate", "lu_days"]]
    m = a.merge(b, on=["concept_code", "stock_code"], suffixes=("_train", "_test"))

    com = m[["comovement_train", "comovement_test"]].dropna()
    com_rho = _r(com.corr(method="spearman").iloc[0, 1]) if len(com) >= 30 else None

    part = m[(m["lu_days_train"] >= LU_MIN_SAMPLES) & (m["lu_days_test"] >= 1)][
        ["attach_rate_train", "attach_rate_test"]].dropna()
    part_rho = _r(part.corr(method="spearman").iloc[0, 1]) if len(part) >= 20 else None

    supp = m[(m["lu_days_train"] >= LU_MIN_SAMPLES) & (m["lu_days_test"] >= 1)][
        ["support_rate_train", "support_rate_test"]].dropna()
    supp_rho = _r(supp.corr(method="spearman").iloc[0, 1]) if len(supp) >= 20 else None

    mem = m[["membership", "comovement_test"]].dropna()
    mem_rho = _r(mem.corr(method="spearman").iloc[0, 1]) if len(mem) >= 30 else None

    # 归属检验: 被判为概念热的日子里, 概念(剔除本股)收益是否更高
    hot_n = float(df["hot_ret_n"].sum())
    cold_n = float(df["cold_ret_n"].sum())
    hot_mean = _r(df["hot_ret_sum"].sum() / hot_n * 100) if hot_n > 0 else None
    cold_mean = _r(df["cold_ret_sum"].sum() / cold_n * 100) if cold_n > 0 else None
    gap = _r((hot_mean - cold_mean), 4) if hot_mean is not None and cold_mean is not None else None

    return {
        "ok": True,
        "split": {"train_days": len(train_dates), "test_days": len(test_dates)},
        "comovement_oos_spearman": com_rho,
        "comovement_pairs": int(len(com)),
        "participation_oos_spearman": part_rho,
        "participation_pairs": int(len(part)),
        "support_oos_spearman": supp_rho,
        "support_pairs": int(len(supp)),
        "membership_vs_future_comovement": mem_rho,
        "membership_pairs": int(len(mem)),
        "attribution": {
            "hot_days_total": int(hot_n),
            "cold_days_total": int(cold_n),
            "hot_concept_mean_return_pct": hot_mean,
            "cold_concept_mean_return_pct": cold_mean,
            "gap_pct": gap,
        },
    }


def _shadow_filter(df: pd.DataFrame) -> Dict[str, Any]:
    """硬过滤影子: 只对 reliability 足够的低 membership 对生效, 不实际删除."""
    if df.empty:
        return {}
    mask = (df["reliability"] >= FILTER_RELIABILITY) & (df["membership"] < FILTER_MEMBERSHIP)
    removed = df[mask]
    keep = df[~mask]
    before = df.groupby("concept_code").size()
    after = keep.groupby("concept_code").size().reindex(before.index, fill_value=0)
    return {
        "threshold_membership": FILTER_MEMBERSHIP,
        "threshold_reliability": FILTER_RELIABILITY,
        "removed_pairs": int(mask.sum()),
        "removed_share": _r(mask.mean(), 4),
        "affected_concepts": int((before - after > 0).sum()),
        "member_count_before_median": _r(before.median(), 1),
        "member_count_after_median": _r(after.median(), 1),
        "concepts_below_min_after": int((after < MIN_MEMBERS).sum()),
    }


def _build(start: str, end: str, hot_p: float) -> Dict[str, Any]:
    dates_rows = execute_query(
        """
        SELECT DISTINCT trade_date FROM concept_stock_tag
        WHERE trade_date >= %s AND trade_date <= %s ORDER BY trade_date
        """,
        (start, end),
    )
    dates = [str(r["trade_date"])[:10] for r in dates_rows]
    if len(dates) < MIN_VALID_DAYS:
        return {"ok": False, "message": f"成员快照天数不足: {len(dates)}"}

    pairs = _load_pairs(start, end)
    concepts = _load_concepts()
    if pairs.empty:
        return {"ok": False, "message": "concept_stock_tag 无数据"}

    curated = concepts[concepts["is_curated"] & concepts["is_active"]]
    curated_codes = set(curated["concept_code"])
    pairs = pairs[pairs["concept_code"].isin(curated_codes)].reset_index(drop=True)
    names = dict(zip(curated["concept_code"], curated["concept_name"]))

    # 多取 45 个自然日: 保证首个交易日有前收盘, 同时覆盖新股上市后的无涨跌幅限制窗口
    ret = _load_returns(str(pd.Timestamp(start) - pd.Timedelta(days=45))[:10], end)
    if ret.empty:
        return {"ok": False, "message": "trade_stock_daily 无数据"}
    ret = ret.reindex([d for d in ret.index if d <= end])
    market = ret.mean(axis=1, skipna=True)
    excess_df = ret.sub(market, axis=0)

    # 新股上市后的前 5 个交易日不参与共动与涨停统计
    first_dates = _load_stock_first_dates()
    calendar = list(excess_df.index)
    cal_pos = {d: i for i, d in enumerate(calendar)}
    stock_eligible: Dict[str, str] = {}
    for code, fd in first_dates.items():
        p = cal_pos.get(fd)
        if p is None:
            continue
        k = p + IPO_SKIP_DAYS
        stock_eligible[code] = calendar[k] if k < len(calendar) else "9999-12-31"

    lu_df = _load_limit_up(start, end)
    stock_pos = {c: i for i, c in enumerate(excess_df.columns)}
    excess = excess_df.to_numpy(dtype=float)

    lu = np.zeros((len(excess_df.index), len(stock_pos)), dtype=float)
    day_pos = {d: i for i, d in enumerate(excess_df.index)}

    if not lu_df.empty:
        for d, g in lu_df.groupby("trade_date", sort=False):
            i = day_pos.get(d)
            if i is None:
                continue
            cols = [stock_pos[c] for c in g["stock_code"] if c in stock_pos]
            lu[i, cols] = 1.0

    # 日期序列必须与收益矩阵对齐
    dates = [d for d in dates if d in day_pos]
    excess = excess_df.loc[dates].to_numpy(dtype=float)
    lu = lu[[day_pos[d] for d in dates]]

    df, diag = _compute_pairs(dates, pairs, excess, lu, stock_pos, hot_p, stock_eligible)
    if df.empty:
        return {"ok": False, "message": "成员质量计算为空"}
    df = _score(df, dates[-1])

    latest = dates[-1]
    end_members = pairs[pairs["last_seen"] == latest].groupby("concept_code").size()
    df["members_at_end"] = df["concept_code"].map(end_members).fillna(df["members_at_end"])
    if not diag.empty:
        diag["members"] = diag["concept_code"].map(end_members).fillna(diag["members"])

    summary = _summary(df, names, diag)
    validation = _validation(df, dates, pairs, excess, lu, stock_pos, hot_p, stock_eligible)

    return {
        "ok": True,
        "meta": {
            "start": dates[0],
            "end": dates[-1],
            "snapshot_days": len(dates),
            "pairs": int(len(df)),
            "concepts": int(df["concept_code"].nunique()),
            "stocks": int(df["stock_code"].nunique()),
            "weights": {
                "comovement": round(1.0 - PART_WEIGHT_BASE, 2),
                "limitup_participation": PART_WEIGHT_BASE,
                "participation_max": round(PART_WEIGHT_BASE + PART_WEIGHT_BONUS, 2),
            },
            "thresholds": {
                "min_members": MIN_MEMBERS,
                "min_loo_members": MIN_LOO_MEMBERS,
                "min_valid_days": MIN_VALID_DAYS,
                "hot_p": hot_p,
                "lu_min_count": LU_MIN_COUNT,
                "lu_min_samples": LU_MIN_SAMPLES,
                "comove_anchors": COMOVE_ANCHORS,
                "comove_winsor": COMOVE_WINSOR,
                "lift_anchors": LIFT_ANCHORS,
                "attach_weight": ATTACH_WEIGHT,
                "support_anchors": (SUPPORT_LOW, SUPPORT_HIGH),
                "ipo_skip_days": IPO_SKIP_DAYS,
                "part_weight_base": PART_WEIGHT_BASE,
                "part_weight_bonus": PART_WEIGHT_BONUS,
                "part_weight_max": PART_WEIGHT_BASE + PART_WEIGHT_BONUS,
            },
        },
        "summary": summary,
        "validation": validation,
        "shadow_filter": _shadow_filter(df),
        "notes": [
            "membership 是概念-股票对级别; reliability 是存续期内有行情的天数占比, 衡量数据质量而非样本长度。",
            "概念热度用二项尾概率判定, 大概念不会因为成员多而天然算热。",
            "涨停参与 = 概念支撑度 + lift: 共振日记满, 孤板日按概念(剔除自己)当日涨幅给分, 不再一律记 0。",
            "涨停参与只在个股有足够涨停样本且概念冷热两侧天数足够时启用, 否则取中性 0.5。",
            "参与权重随证据强度连续变化: 无证据 0.30, 证据充分最高 0.50, 不做硬门槛跳变。",
            "新股上市前 5 个交易日无涨跌幅限制, 不参与共动与涨停统计。",
            "共动计算前把超额收益截断在 ±15%, 只削 20cm 板与极端日, 涨停参与仍使用原始收益。",
            "标签持续性不进权重: 快照几乎静态, 无区分度; 仅标记新标签。",
            "M3 只输出证据与影子对比, 不改线上统一分、阶段阈值和成员表。",
        ],
    }


def _weekly_nodes(dates: List[str]) -> List[str]:
    """取每个自然周最后一个快照日, 作为 point-in-time 滚动节点.

    当前周未走完时不生成本周节点, 沿用上周节点, 保持周内静态的既有口径;
    只有运行日是该周最后一个交易日(周五)才落本周节点。遇到节假日缩短的
    交易周, 该周最后一个交易日会在下一次运行时补齐。
    """
    if not dates:
        return []
    s = pd.Series(pd.to_datetime(dates))
    iso = s.dt.isocalendar()
    key = iso["year"].astype(str) + "-" + iso["week"].astype(str).str.zfill(2)
    nodes = [dates[int(g.index.max())] for _, g in s.groupby(key)]
    nodes = sorted(nodes)
    # dates[-1] 是当前可用快照的最后一天; 非周五说明本周还没走完
    if nodes and nodes[-1] == dates[-1] \
            and pd.Timestamp(dates[-1]).weekday() != 4:
        nodes = nodes[:-1]
    return nodes


def _expected_latest_node(dates: List[str]) -> Optional[str]:
    """最近一个已完成周的最后一个快照日, 用于判断节点是否真的推进.

    周五运行要求本周节点已生成; 周一到周四运行要求上周节点已生成。
    节假日缩短的交易周会在下一次运行时按上周最后快照日补齐。
    """
    if not dates:
        return None
    s = pd.Series(pd.to_datetime(dates))
    iso = s.dt.isocalendar()
    key = (iso["year"].astype(str) + "-"
           + iso["week"].astype(str).str.zfill(2)).tolist()
    weeks = list(dict.fromkeys(key))
    if len(weeks) < 2 and pd.Timestamp(dates[-1]).weekday() != 4:
        return None
    target = weeks[-1] if pd.Timestamp(dates[-1]).weekday() == 4 else weeks[-2]
    idx = [i for i, k in enumerate(key) if k == target]
    return dates[max(idx)] if idx else None


def _prepare_inputs(start: str, end: str) -> Dict[str, Any]:
    """加载滚动快照所需的成员对、收益、涨停与新股首日."""
    dates_rows = execute_query(
        """
        SELECT DISTINCT trade_date FROM concept_stock_tag
        WHERE trade_date >= %s AND trade_date <= %s ORDER BY trade_date
        """,
        (start, end),
    )
    dates = [str(r["trade_date"])[:10] for r in dates_rows]
    pairs = _load_pairs(start, end)
    concepts = _load_concepts()
    curated = concepts[concepts["is_curated"] & concepts["is_active"]]
    pairs = pairs[pairs["concept_code"].isin(set(curated["concept_code"]))].reset_index(drop=True)

    ret = _load_returns(str(pd.Timestamp(start) - pd.Timedelta(days=45))[:10], end)
    ret = ret.reindex([d for d in ret.index if d <= end])
    market = ret.mean(axis=1, skipna=True)
    excess_df = ret.sub(market, axis=0)

    first_dates = _load_stock_first_dates()
    calendar = list(excess_df.index)
    cal_pos = {d: i for i, d in enumerate(calendar)}
    eligible: Dict[str, str] = {}
    for code, fd in first_dates.items():
        p = cal_pos.get(fd)
        if p is None:
            continue
        k = p + IPO_SKIP_DAYS
        eligible[code] = calendar[k] if k < len(calendar) else "9999-12-31"

    lu_df = _load_limit_up(start, end)
    stock_pos = {c: i for i, c in enumerate(excess_df.columns)}
    day_pos = {d: i for i, d in enumerate(excess_df.index)}
    lu = np.zeros((len(excess_df.index), len(stock_pos)), dtype=float)
    if not lu_df.empty:
        for d, g in lu_df.groupby("trade_date", sort=False):
            i = day_pos.get(d)
            if i is None:
                continue
            cols = [stock_pos[c] for c in g["stock_code"] if c in stock_pos]
            lu[i, cols] = 1.0

    dates = [d for d in dates if d in day_pos]
    return {
        "dates": dates,
        "pairs": pairs,
        "excess_df": excess_df,
        "lu": lu,
        "stock_pos": stock_pos,
        "day_pos": day_pos,
        "eligible": eligible,
    }


_INSERT_SQL = """
INSERT INTO concept_member_quality
    (trade_date, concept_code, stock_code, confidence, comovement, participation,
     reliability, weight, part_weight, lu_days, hot_days, cold_days, reasons, version)
VALUES %s
ON CONFLICT (trade_date, concept_code, stock_code, version) DO UPDATE SET
    confidence = EXCLUDED.confidence,
    comovement = EXCLUDED.comovement,
    participation = EXCLUDED.participation,
    reliability = EXCLUDED.reliability,
    weight = EXCLUDED.weight,
    part_weight = EXCLUDED.part_weight,
    lu_days = EXCLUDED.lu_days,
    hot_days = EXCLUDED.hot_days,
    cold_days = EXCLUDED.cold_days,
    reasons = EXCLUDED.reasons
"""


def _snapshot_rows(df: pd.DataFrame, trade_date: str, version: str) -> List[tuple]:
    """把当日快照转成插入行; reasons 保留主要证据便于追溯."""
    rows: List[tuple] = []
    for r in df.itertuples(index=False):
        reasons = {
            "comovement": _r(r.comovement),
            "comovement_raw": _r(r.comovement_raw),
            "participation": _r(r.participation, 3),
            "part_weight": _r(r.part_weight, 3),
            "attach_rate": _r(r.attach_rate, 3),
            "support_rate": _r(r.support_rate, 3),
            "solo_days": int(r.solo_days),
            "winsor_hit_days": int(r.winsor_hit_days),
        }
        rows.append((
            trade_date, r.concept_code, r.stock_code,
            _r(r.membership, 6), _r(r.comovement, 6), _r(r.participation, 6),
            _r(r.reliability, 6), _r(r.weight, 6), _r(r.part_weight, 6),
            int(r.lu_days), int(r.hot_days), int(r.cold_days),
            Json(reasons), version,
        ))
    return rows


def _save_snapshot_rows(rows: List[tuple]) -> None:
    """批量写入成员质量表, 同一主键覆盖更新."""
    if not rows:
        return
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            execute_values(cur, _INSERT_SQL, rows, page_size=2000)
        conn.commit()
    finally:
        conn.close()


def build_member_quality_snapshots(
    start: Optional[str] = None,
    end: Optional[str] = None,
    hot_p: float = HOT_P,
    version: str = M3_VERSION,
    dry_run: bool = False,
    only_missing: bool = False,
    refresh_last: bool = False,
) -> Dict[str, Any]:
    """按自然周滚动计算 point-in-time 置信度并落表.

    每个节点只用该日及之前可见的成员快照与行情, 避免前视:
    - 成员对只保留 first_seen <= 节点日 的关系;
    - 收益与涨停矩阵截断到节点日;
    - 只保存节点日仍存续(last_seen >= 节点日)的关系。
    """
    t0 = time.time()
    start = start or DEFAULT_START
    if end is None:
        rows = execute_query("SELECT MAX(trade_date) AS d FROM concept_stock_tag")
        end = str(rows[0]["d"])[:10] if rows and rows[0]["d"] else None
    if end is None:
        return {"ok": False, "message": "成员快照为空"}

    prep = _prepare_inputs(start, end)
    dates = prep["dates"]
    pairs = prep["pairs"]
    excess_df = prep["excess_df"]
    if len(dates) < MIN_VALID_DAYS or pairs.empty:
        return {"ok": False, "message": f"样本不足: 快照天数 {len(dates)}"}

    nodes = _weekly_nodes(dates)
    existing_nodes: set = set()
    if only_missing:
        rows = execute_query(
            "SELECT DISTINCT trade_date FROM concept_member_quality WHERE version = %s",
            (version,),
        )
        existing_nodes = {str(r["trade_date"])[:10] for r in rows}
    result: Dict[str, Any] = {
        "ok": True,
        "version": version,
        "start": dates[0],
        "end": dates[-1],
        "nodes": [],
        "skipped": [],
        "rows": 0,
        "dry_run": dry_run,
        "existing_skipped": 0,
    }

    for t in nodes:
        if only_missing and t in existing_nodes:
            # refresh_last: 仅当 end 就是该节点日时重算覆盖, 避免盘中节点不再更新
            if not (refresh_last and t == nodes[-1] and t == end):
                result["existing_skipped"] += 1
                continue
        sub_dates = [d for d in dates if d <= t]
        if len(sub_dates) < MIN_VALID_DAYS:
            result["skipped"].append({"date": t, "reason": "快照天数不足"})
            continue
        # 只保留节点日之前已出现的标签, 防止未来标签回填历史
        sub_pairs = pairs[pairs["first_seen"] <= t].reset_index(drop=True)
        if sub_pairs.empty:
            result["skipped"].append({"date": t, "reason": "无可见成员对"})
            continue
        excess_sub = excess_df.loc[sub_dates].to_numpy(dtype=float)
        lu_sub = prep["lu"][[prep["day_pos"][d] for d in sub_dates]]
        df, _ = _compute_pairs(sub_dates, sub_pairs, excess_sub, lu_sub,
                               prep["stock_pos"], float(hot_p), prep["eligible"])
        if df.empty:
            result["skipped"].append({"date": t, "reason": "计算为空"})
            continue
        df = _score(df, t)
        df = df.merge(
            sub_pairs[["concept_code", "stock_code", "last_seen"]],
            on=["concept_code", "stock_code"], how="left",
        )
        # 只保存节点日仍存续且有共动分数的关系
        df = df[df["membership"].notna() & (df["last_seen"] >= t)]
        rows_t = _snapshot_rows(df, t, version)
        if not dry_run:
            _save_snapshot_rows(rows_t)
        result["nodes"].append({
            "date": t,
            "days": len(sub_dates),
            "pairs": int(len(df)),
            "rows": len(rows_t),
        })
        result["rows"] += len(rows_t)

    # 节点新鲜度: 以"最近一个已完成周的最后一个快照日"为准, 不用日历天数,
    # 避免节假日或周末造成误判; 该节点缺失说明本周成员没有推进。
    expected = _expected_latest_node(dates)
    latest_rows = execute_query(
        "SELECT MAX(trade_date) AS d FROM concept_member_quality "
        "WHERE version = %s", (version,))
    latest = (str(latest_rows[0]["d"])[:10]
              if latest_rows and latest_rows[0]["d"] else "")
    result["expected_node"] = expected
    result["latest_node"] = latest
    result["stale"] = bool(not dry_run and expected
                           and (not latest or latest < expected))

    result["elapsed_sec"] = round(time.time() - t0, 1)
    return result


def build_member_quality_report(
    start: Optional[str] = None,
    end: Optional[str] = None,
    hot_p: float = HOT_P,
    force: bool = False,
) -> Dict[str, Any]:
    start = start or DEFAULT_START
    if end is None:
        rows = execute_query("SELECT MAX(trade_date) AS d FROM concept_stock_tag")
        end = str(rows[0]["d"])[:10] if rows and rows[0]["d"] else None
    if end is None:
        return {"ok": False, "message": "成员快照为空"}

    key = (start, end, round(float(hot_p), 4))
    now = time.time()
    if not force and key in _CACHE:
        ts, cached = _CACHE[key]
        if now - ts <= _CACHE_TTL:
            _CACHE.move_to_end(key)
            return cached
    result = _build(start, end, float(hot_p))
    _CACHE[key] = (now, result)
    while len(_CACHE) > _CACHE_MAX:
        _CACHE.popitem(last=False)
    return result


def clear_cache() -> None:
    _CACHE.clear()
