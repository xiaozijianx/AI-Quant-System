# -*- coding: utf-8 -*-
"""M2 状态一致性: 评估当前统一分对市场状态的同期描述.

只读: 不改评分、权重、阈值、生产表。
阶段转移不假定单向; 只做阶段区分度与实证转移矩阵展示。
"""
from __future__ import annotations

import bisect
import json
import time
from collections import OrderedDict
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from services.rotation.rotation_core import concept_index_table, execute_query
from services.rotation.table_router import rotation_table

from . import dataset as ds
from .member_quality import M3_VERSION
from .eval_scope import is_hmm
from .member_state_impact import build_member_state_impact

DEFAULT_START = "2026-01-26"  # 回溯后概念轮动可用起点
DEFAULT_DAYS = 60
WEIGHTS = {
    "limitup_leader": 0.30,
    "breadth_return": 0.25,
    "stage_separation": 0.20,
    "rank_stability": 0.15,
    "coverage": 0.10,
}
LABELS = {
    "limitup_leader": "涨停/龙头一致性",
    "breadth_return": "整体涨跌/广度一致性",
    "stage_separation": "阶段区分度",
    "rank_stability": "排名稳定性",
    "coverage": "覆盖率/可解释性",
}
ANCHORS = {
    "top20_limit_up_share": (0.60, 0.95),
    "top20_unique_limitup_capture": (0.15, 0.45),
    "top20_leader_limitup_share": (0.40, 0.85),
    "top20_return_excess": (-0.5, 1.5),
    "top20_up_spread": (-0.2, 0.4),
    "score_breadth_corr": (0.30, 0.80),
    "stage_separation": (0.02, 0.15),
    "rank_autocorr": (0.50, 0.90),
    "confidence_mean": (0.40, 0.90),
    "data_gap_rate": (0.60, 0.10),  # 反向: 0.60 对应 0 分, 0.10 对应 1 分
    "breadth_coverage_mean": (0.60, 0.98),
}

_CACHE: "OrderedDict[tuple, tuple]" = OrderedDict()
_CACHE_MAX = 8
_CACHE_TTL = 300.0


def _diverge_stages() -> Tuple[str, ...]:
    """「分歧」在 6 档是 diverge, 11 档是 mid_diverge(中位分歧)。"""
    return ("mid_diverge",) if is_hmm() else ("diverge",)


def _r(v: Any, digits: int = 4) -> Optional[float]:
    if v is None:
        return None
    try:
        x = float(v)
    except Exception:
        return None
    if pd.isna(x) or x in (float("inf"), float("-inf")):
        return None
    return round(x, digits)


def _mean(values: List[Optional[float]], min_count: int = 1) -> Optional[float]:
    vals = [float(x) for x in values if x is not None and not pd.isna(x)]
    if len(vals) < min_count:
        return None
    return float(np.mean(vals))


def _norm(v: Optional[float], key: str) -> Optional[float]:
    if v is None or pd.isna(v):
        return None
    low, high = ANCHORS[key]
    if high == low:
        return None
    x = (float(v) - float(low)) / (float(high) - float(low))
    return float(min(1.0, max(0.0, x)))


def _pct(v: Optional[float], digits: int = 1) -> str:
    return "-" if v is None else f"{float(v) * 100:.{digits}f}%"


def _pct_points(v: Optional[float], digits: int = 2) -> str:
    """已经是百分数单位的字段, 不再乘 100."""
    return "-" if v is None else f"{float(v):.{digits}f}%"


def _num(v: Optional[float], digits: int = 2) -> str:
    return "-" if v is None else f"{float(v):.{digits}f}"


def _parse_quality(v: Any) -> bool:
    """data_quality 是否表示真实数据缺口.

    data_quality 不是“有没有内容”, 而是看 trend_missing / breadth_missing /
    breadth_snapshot_lag_days 这些实际缺口标记。
    """
    if v is None:
        return False
    if isinstance(v, str):
        s = v.strip()
        if s in ("", "{}", "[]", "null", "None"):
            return False
        try:
            v = json.loads(s)
        except Exception:
            return False
    if isinstance(v, dict):
        if bool(v.get("trend_missing")) or bool(v.get("breadth_missing")):
            return True
        try:
            return float(v.get("breadth_snapshot_lag_days") or 0) > 0
        except Exception:
            return False
    return False


def _load_index(end: str) -> pd.DataFrame:
    # 状态一致性评估跟随生产口径, 不再固定读原始指数
    rows = execute_query(
        f"""
        SELECT trade_date, concept_code, change_pct, close_idx
        FROM {concept_index_table()}
        WHERE trade_date <= %s
        """,
        (end,),
    )
    df = pd.DataFrame([dict(r) for r in rows])
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str)
    df["concept_code"] = df["concept_code"].astype(str)
    df["change_pct"] = pd.to_numeric(df["change_pct"], errors="coerce")
    df["close_idx"] = pd.to_numeric(df["close_idx"], errors="coerce")
    close = df.pivot(index="trade_date", columns="concept_code", values="close_idx").sort_index()
    ma20 = close.rolling(20, min_periods=20).mean()
    above = (close > ma20).stack().reset_index()
    above.columns = ["trade_date", "concept_code", "above_ma20"]
    out = df[["trade_date", "concept_code", "change_pct"]].merge(
        above, on=["trade_date", "concept_code"], how="left")
    return out


def _load_limit_up(start: str, end: str) -> Dict[str, set]:
    rows = execute_query(
        """
        SELECT trade_date, stock_code
        FROM dragon_limit_up_daily
        WHERE trade_date >= %s AND trade_date <= %s
          AND is_strict_limit_up = TRUE
        """,
        (start, end),
    )
    out: Dict[str, set] = {}
    for r in rows:
        d = str(r["trade_date"])
        out.setdefault(d, set()).add(str(r["stock_code"]))
    return out


def _load_member_confidence(start: str, end: str, version: str) -> pd.DataFrame:
    """读取成员质量快照; 按日分组后取不晚于当日的最近一期, 保证 point-in-time."""
    rows = execute_query(
        """
        SELECT trade_date, concept_code, stock_code, confidence
        FROM concept_member_quality
        WHERE version = %s AND trade_date >= %s AND trade_date <= %s
        """,
        (version, start, end),
    )
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["stock_code"] = df["stock_code"].astype(str)
    df["confidence"] = pd.to_numeric(df["confidence"], errors="coerce")
    return df


def _load_stock_returns(start: str, end: str) -> pd.DataFrame:
    """个股日收益, 多取 7 个自然日保证首个交易日有前收盘."""
    rows = execute_query(
        """
        SELECT trade_date, stock_code, close_price
        FROM trade_stock_daily
        WHERE trade_date >= %s AND trade_date <= %s
        """,
        (str(pd.Timestamp(start) - pd.Timedelta(days=7))[:10], end),
    )
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["stock_code"] = df["stock_code"].astype(str)
    df["close_price"] = pd.to_numeric(df["close_price"], errors="coerce")
    close = df.pivot(index="trade_date", columns="stock_code", values="close_price").sort_index()
    return close.pct_change()


def _load_stock_panel(start: str, end: str) -> pd.DataFrame:
    """个股收盘面板, 前推 45 自然日保证 MA20 可用; 用于市场层唯一股票口径."""
    rows = execute_query(
        """
        SELECT trade_date, stock_code, close_price
        FROM trade_stock_daily
        WHERE trade_date >= %s AND trade_date <= %s AND close_price > 0
        """,
        (str(pd.Timestamp(start) - pd.Timedelta(days=45))[:10], end),
    )
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return pd.DataFrame()
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["stock_code"] = df["stock_code"].astype(str)
    df["close_price"] = pd.to_numeric(df["close_price"], errors="coerce")
    return df.pivot(index="trade_date", columns="stock_code",
                    values="close_price").sort_index()


def _member_weight_day(top_codes: List[str], tags: Dict[str, set],
                       limit_stocks: set, cmap: Dict[tuple, float],
                       ret_row: Optional[pd.Series]) -> Optional[Dict[str, Any]]:
    """单日对照: 等权 vs 按成员置信度加权的涨停覆盖与成员广度."""
    if ret_row is None or not top_codes:
        return None

    # 涨停覆盖: 每只涨停股取它在 TopN 概念中的最高置信度
    conf_by_stock: Dict[str, float] = {}
    for c in top_codes:
        for s in tags.get(c, set()):
            v = cmap.get((c, s))
            if v is not None and np.isfinite(v):
                conf_by_stock[s] = max(conf_by_stock.get(s, 0.0), float(v))
    eq_capture = None
    soft_capture = None
    if limit_stocks:
        covered = limit_stocks & set(conf_by_stock)
        eq_capture = len(covered) / len(limit_stocks)
        soft_capture = sum(conf_by_stock[s] for s in covered) / len(limit_stocks)

    # 成员广度: 同一批有效成员上比较等权与置信度加权
    eq_list: List[float] = []
    soft_list: List[float] = []
    pairs = 0
    for c in top_codes:
        valid = []
        for s in tags.get(c, set()):
            v = cmap.get((c, s))
            r = ret_row.get(s)
            if v is None or r is None or not np.isfinite(v) or not np.isfinite(r):
                continue
            valid.append((float(v), float(r)))
        if not valid:
            continue
        up = np.array([1.0 if r > 0 else 0.0 for _, r in valid])
        w = np.array([v for v, _ in valid])
        eq_list.append(float(up.mean()))
        soft_list.append(float((w * up).sum() / w.sum()) if w.sum() > 0 else None)
        pairs += len(valid)

    return {
        "eq_limitup_capture": _r(eq_capture, 4),
        "soft_limitup_capture": _r(soft_capture, 4),
        "eq_member_breadth": _r(float(np.mean(eq_list)) if eq_list else None, 4),
        "soft_member_breadth": _r(float(np.mean(soft_list)) if soft_list else None, 4),
        "member_pairs": int(pairs),
    }


def _load_top_tags(trade_date: str, concept_codes: List[str]) -> Dict[str, set]:
    if not concept_codes:
        return {}
    rows = execute_query(
        """
        SELECT concept_code, stock_code
        FROM concept_stock_tag
        WHERE trade_date = %s AND concept_code = ANY(%s)
        """,
        (trade_date, concept_codes),
    )
    out: Dict[str, set] = {}
    for r in rows:
        out.setdefault(str(r["concept_code"]), set()).add(str(r["stock_code"]))
    return out


def _eta_squared(g: pd.DataFrame, value_col: str, group_col: str = "stage") -> Optional[float]:
    sub = g.dropna(subset=[value_col, group_col])
    if sub.empty:
        return None
    valid = [name for name, x in sub.groupby(group_col) if len(x) >= 5]
    if len(valid) < 2:
        return None
    sub = sub[sub[group_col].isin(valid)]
    total = pd.to_numeric(sub[value_col], errors="coerce")
    ss_total = float(((total - total.mean()) ** 2).sum())
    if ss_total <= 0:
        return None
    ss_between = 0.0
    for _, x in sub.groupby(group_col):
        v = pd.to_numeric(x[value_col], errors="coerce")
        ss_between += len(v) * float((v.mean() - total.mean()) ** 2)
    return float(ss_between / ss_total)


def _daily(
    start: str, end: str, min_members: int, top_n: int,
    topn_min_members: int, member_weight: bool = False,
    conf_df: Optional[pd.DataFrame] = None,
    ret_df: Optional[pd.DataFrame] = None,
    stock_close: Optional[pd.DataFrame] = None,
    stage_df: Optional[pd.DataFrame] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    data = ds.load_dataset(start=start, end=end)
    df = data.get("df")
    if df is None or df.empty:
        return [], {}
    df = df.copy()
    df["trade_date"] = df["trade_date"].astype(str)
    df["concept_code"] = df["concept_code"].astype(str)
    stock_ret = (stock_close.pct_change()
                 if stock_close is not None and not stock_close.empty else None)
    stock_ma20 = (stock_close.rolling(20).mean()
                  if stock_close is not None and not stock_close.empty else None)
    idx = _load_index(end)
    if not idx.empty:
        df = df.merge(idx, on=["trade_date", "concept_code"], how="left")
    for c in ("member_count", "unified_rank", "limit_up_count", "highest_board",
              "stage_days", "confidence", "breadth_coverage", "c_breadth_pct"):
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")
    if stage_df is not None and not stage_df.empty:
        sm = stage_df[["trade_date", "concept_code", "stage"]].rename(
            columns={"stage": "stage_v2"})
        df = df.drop(columns=["stage"], errors="ignore").merge(
            sm, on=["trade_date", "concept_code"], how="left")
        df["stage"] = df["stage_v2"].fillna("diverge")
        df = df.drop(columns=["stage_v2"])
    limit_by_date = _load_limit_up(start, end)

    dates = sorted(df["trade_date"].unique())
    score_pivot = df.pivot(index="trade_date", columns="concept_code",
                           values="unified_score").sort_index()
    conf_dates: List[str] = []
    conf_groups: Dict[str, pd.DataFrame] = {}
    if member_weight and conf_df is not None and not conf_df.empty:
        conf_dates = sorted(conf_df["trade_date"].unique().tolist())
        conf_groups = {k: g for k, g in conf_df.groupby("trade_date")}
    prev_top: Optional[set] = None
    prev_date: Optional[str] = None
    daily: List[Dict[str, Any]] = []

    for d in dates:
        g = df[df["trade_date"] == d].copy()
        pool = g[g["member_count"] >= min_members].copy()
        if pool.empty:
            continue
        top = pool[pool["member_count"] >= topn_min_members].sort_values(
            "unified_rank", ascending=True).head(top_n)
        top_codes = list(top["concept_code"])
        tags = _load_top_tags(d, top_codes)
        top_members = set().union(*tags.values()) if tags else set()
        limit_stocks = limit_by_date.get(d, set())

        # 软权重对照: 用不晚于当日的最近一期成员置信度, 不改主口径
        mw = None
        if member_weight and conf_dates:
            k = bisect.bisect_right(conf_dates, d) - 1
            if k >= 0:
                snap = conf_dates[k]
                g = conf_groups[snap]
                cmap = {(r.concept_code, r.stock_code): r.confidence
                        for r in g.itertuples(index=False)}
                ret_row = (ret_df.loc[d]
                           if ret_df is not None and d in ret_df.index else None)
                mw = _member_weight_day(top_codes, tags, limit_stocks, cmap, ret_row)
                if mw:
                    mw["snapshot_date"] = snap

        # A. 涨停/龙头
        a1 = float((top["limit_up_count"] > 0).mean()) if len(top) else None
        a2 = None
        if limit_stocks:
            covered = len(limit_stocks & top_members)
            a2 = covered / len(limit_stocks)
        leaders = top["leader_code"].dropna().astype(str)
        leaders = leaders[leaders.str.strip() != ""]
        a3 = None
        if len(leaders):
            a3 = float(leaders.isin(limit_stocks).mean())
        top_max_board = float(top["highest_board"].max()) if len(top) else None
        market_max_board = float(pool["highest_board"].max()) if len(pool) else None
        a4 = (top_max_board - market_max_board
              if top_max_board is not None and market_max_board is not None else None)

        # B. 整体涨跌/广度
        b1 = None
        b2 = None
        if len(top) and top["change_pct"].notna().any():
            b1 = float(top["change_pct"].mean() - pool["change_pct"].mean())
            b2 = float((top["change_pct"] > 0).mean() - (pool["change_pct"] > 0).mean())
        b3 = None
        bc = pool.dropna(subset=["unified_score", "c_breadth_pct"])
        if len(bc) >= 30 and bc["unified_score"].nunique() > 1 and bc["c_breadth_pct"].nunique() > 1:
            b3 = float(bc["unified_score"].rank().corr(bc["c_breadth_pct"].rank()))

        # C. 阶段区分度 (只在已触发的状态之间计算; diverge 视为中性未触发)
        non_neutral = pool[pool["stage"] != "diverge"]
        eta_vals = [_eta_squared(non_neutral, c) for c in
                    ("change_pct", "limit_up_count", "c_breadth_pct")]
        eta_vals = [x for x in eta_vals if x is not None]
        c_raw = float(np.mean(eta_vals)) if eta_vals else None

        # D. 排名稳定性
        d_raw = None
        if prev_date is not None:
            s0 = score_pivot.loc[prev_date]
            s1 = score_pivot.loc[d]
            pair = pd.concat([s0, s1], axis=1).dropna()
            if len(pair) >= 30 and pair.iloc[:, 0].nunique() > 1 and pair.iloc[:, 1].nunique() > 1:
                d_raw = float(pair.iloc[:, 0].rank().corr(pair.iloc[:, 1].rank()))
        jaccard = None
        cur_top = set(top_codes)
        if prev_top is not None and (prev_top | cur_top):
            jaccard = len(prev_top & cur_top) / len(prev_top | cur_top)

        # E. 覆盖率/可解释性
        e1 = float(pool["confidence"].mean()) if pool["confidence"].notna().any() else None
        e2 = float(pool["data_quality"].map(_parse_quality).mean()) if "data_quality" in pool.columns else None
        e3 = float(pool["breadth_coverage"].mean()) if pool["breadth_coverage"].notna().any() else None

        # 上下文
        ctx = {
            "pool_size": int(len(pool)),
            "top_size": int(len(top)),
            "up_share": _r((pool["change_pct"] > 0).mean(), 4),
            "median_return": _r(pool["change_pct"].median(), 4),
            "above_ma20_share": _r(pool["above_ma20"].mean(), 4),
            "limit_up_breadth": _r((pool["limit_up_count"] > 0).mean(), 4),
            "dispersion": _r(pool["change_pct"].std(), 4),
            "market_max_board": _r(market_max_board, 2),
            "diverge_share": _r(pool["stage"].isin(_diverge_stages()).mean(), 4),
            "neutral_share": _r(pool["stage"].isin(_diverge_stages()).mean(), 4),
            "non_neutral_rows": int(len(non_neutral)),
            "confidence_mean": _r(e1, 4),
        }

        # 市场层唯一股票口径: 与概念等权并列, 不进入五维主分
        if stock_ret is not None and d in stock_ret.index:
            r_row = stock_ret.loc[d].dropna()
            ctx["stock_pool_size"] = int(len(r_row))
            if len(r_row):
                ctx["up_share_unique"] = _r(float((r_row > 0).mean()), 4)
                # 与概念层 change_pct 对齐为百分数
                ctx["median_return_unique"] = _r(float(r_row.median()) * 100, 4)
        if stock_ma20 is not None and d in stock_ma20.index:
            close_row = stock_close.loc[d].dropna()
            ma_row = stock_ma20.loc[d].dropna()
            common = close_row.index.intersection(ma_row.index)
            if len(common):
                above = close_row.reindex(common) > ma_row.reindex(common)
                ctx["above_ma20_share_unique"] = _r(float(above.mean()), 4)

        # TopN 重复暴露: 毛成员与唯一股票
        if tags:
            gross = sum(len(tags.get(c, set())) for c in top_codes)
            uniq = len(top_members)
            ctx["top20_gross_members"] = int(gross)
            ctx["top20_unique_stocks"] = int(uniq)
            ctx["top20_duplicate_ratio"] = _r(gross / uniq, 3) if uniq else None

        comp_a = _mean([_norm(a1, "top20_limit_up_share"),
                        _norm(a2, "top20_unique_limitup_capture"),
                        _norm(a3, "top20_leader_limitup_share")], min_count=2)
        comp_b = _mean([_norm(b1, "top20_return_excess"),
                        _norm(b2, "top20_up_spread"),
                        _norm(b3, "score_breadth_corr")], min_count=2)
        comp_c = _norm(c_raw, "stage_separation")
        comp_d = _norm(d_raw, "rank_autocorr")
        comp_e = _mean([_norm(e1, "confidence_mean"),
                        _norm(e2, "data_gap_rate"),
                        _norm(e3, "breadth_coverage_mean")], min_count=2)
        comps = {
            "limitup_leader": comp_a,
            "breadth_return": comp_b,
            "stage_separation": comp_c,
            "rank_stability": comp_d,
            "coverage": comp_e,
        }
        if all(v is not None for v in comps.values()):
            composite = sum(WEIGHTS[k] * comps[k] for k in WEIGHTS) * 100.0
            composite_equal = float(np.mean(list(comps.values())) * 100.0)
        else:
            composite = None
            composite_equal = None

        daily.append({
            "trade_date": d,
            "composite": _r(composite, 2),
            "composite_equal_weight": _r(composite_equal, 2),
            "components": {k: _r(v, 4) for k, v in comps.items()},
            "raw": {
                "top20_limit_up_share": _r(a1, 4),
                "top20_unique_limitup_capture": _r(a2, 4),
                "top20_leader_limitup_share": _r(a3, 4),
                "top20_max_board_gap": _r(a4, 2),
                "top20_return_excess": _r(b1, 4),
                "top20_up_spread": _r(b2, 4),
                "score_breadth_corr": _r(b3, 4),
                "stage_separation": _r(c_raw, 4),
                "rank_autocorr": _r(d_raw, 4),
                "top20_jaccard": _r(jaccard, 4),
                "confidence_mean": _r(e1, 4),
                "data_gap_rate": _r(e2, 4),
                "breadth_coverage_mean": _r(e3, 4),
            },
            "context": ctx,
            "member_weight": mw,
        })
        prev_top = cur_top
        prev_date = d

    # 转移矩阵: 只展示, 不假定单向
    seq = df.sort_values(["concept_code", "trade_date"]).copy()
    seq["prev_stage"] = seq.groupby("concept_code")["stage"].shift(1)
    trans = (seq.dropna(subset=["prev_stage"]).groupby(["prev_stage", "stage"])
             .size().reset_index(name="count"))
    transition = {}
    if not trans.empty:
        trans["prob"] = trans["count"] / trans.groupby("prev_stage")["count"].transform("sum")
        typicality = float((trans["prob"] * trans["count"]).sum() / trans["count"].sum())
        top_trans = trans.sort_values("count", ascending=False).head(12)
        transition = {
            "typicality": _r(typicality, 4),
            "top": [{"from": r["prev_stage"], "to": r["stage"],
                     "count": int(r["count"]), "prob": _r(r["prob"], 4)}
                    for _, r in top_trans.iterrows()],
            "diverge_share": _r(df["stage"].isin(_diverge_stages()).mean(), 4),
            "stage_persistence_median": _r(pd.to_numeric(df["stage_days"], errors="coerce").median(), 1),
            "distribution": {str(k): int(v) for k, v in df["stage"].value_counts().items()},
        }
    return daily, transition


def _component_summary(daily: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    raw_keys = {
        "limitup_leader": ["top20_limit_up_share", "top20_unique_limitup_capture",
                           "top20_leader_limitup_share", "top20_max_board_gap"],
        "breadth_return": ["top20_return_excess", "top20_up_spread", "score_breadth_corr"],
        "stage_separation": ["stage_separation", "top20_jaccard"],
        "rank_stability": ["rank_autocorr", "top20_jaccard"],
        "coverage": ["confidence_mean", "data_gap_rate", "breadth_coverage_mean"],
    }
    for key, label in LABELS.items():
        scores = [d["components"].get(key) for d in daily]
        score = _mean(scores, min_count=1)
        raw = {}
        for rk in raw_keys[key]:
            raw[rk] = _mean([d["raw"].get(rk) for d in daily], min_count=1)
        out.append({
            "key": key,
            "label": label,
            "weight": WEIGHTS[key],
            "score": _r(score, 4),
            "raw": raw,
            "raw_text": _raw_text(key, raw),
        })
    return out


def _raw_text(key: str, raw: Dict[str, Any]) -> str:
    if key == "limitup_leader":
        return (f"Top20涨停 {_pct(raw.get('top20_limit_up_share'))} / "
                f"唯一捕获 {_pct(raw.get('top20_unique_limitup_capture'))} / "
                f"龙头涨停 {_pct(raw.get('top20_leader_limitup_share'))} / "
                f"最高板差 {_num(raw.get('top20_max_board_gap'), 2)}")
    if key == "breadth_return":
        return (f"Top20超额 {_pct_points(raw.get('top20_return_excess'), 2)} / "
                f"上涨差 {_pct(raw.get('top20_up_spread'), 1)} / "
                f"广度相关 {_num(raw.get('score_breadth_corr'), 2)}")
    if key == "stage_separation":
        return (f"阶段区分度 {_num(raw.get('stage_separation'), 3)} / "
                f"Top20 Jaccard {_num(raw.get('top20_jaccard'), 2)}")
    if key == "rank_stability":
        return (f"排名自相关 {_num(raw.get('rank_autocorr'), 2)} / "
                f"Top20 Jaccard {_num(raw.get('top20_jaccard'), 2)}")
    return (f"置信 {_pct(raw.get('confidence_mean'))} / "
            f"缺口率 {_pct(raw.get('data_gap_rate'))} / "
            f"广度覆盖 {_pct(raw.get('breadth_coverage_mean'))}")


def _grade(score: Optional[float]) -> str:
    if score is None:
        return "-"
    if score >= 75:
        return "高"
    if score >= 50:
        return "中"
    return "低"


def _load_stage_v2(start: str, end: str) -> Optional[pd.DataFrame]:
    """读取 R2 影子状态(state_v2 六档), 供评估做"按 v2 阶段重算"的对照.

    注意: 这张表故意**不**跟随主口径 —— 它存在的意义就是把当前 hmm11 口径
    和历史 state_v2 口径放在一起比。表已冻结在 2026-10-30, 因此对照窗口
    也止于那天; 影子表不存在时返回 None。
    """
    rows = execute_query(
        """
        SELECT trade_date, entity_key AS concept_code, stage
        FROM trade_rotation_state_daily_v2
        WHERE state_version = 'state_v2'
          AND trade_date >= %s AND trade_date <= %s
        """, (start, end))
    if not rows:
        return None
    df = pd.DataFrame.from_records(rows)
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    return df


def _build(start: str, end: str, min_members: int, top_n: int,
           topn_min_members: int, days: int, member_weight: bool = False,
           version: str = M3_VERSION,
           stage_source: Optional[str] = None) -> Dict[str, Any]:
    conf_df = None
    ret_df = None
    stage_df = _load_stage_v2(start, end) if stage_source == "v2" else None
    stock_close = _load_stock_panel(start, end)
    if not stock_close.empty:
        ret_df = stock_close.pct_change()
    if member_weight:
        conf_df = _load_member_confidence(start, end, version)
    daily, transition = _daily(start, end, min_members, top_n, topn_min_members,
                               member_weight=member_weight, conf_df=conf_df,
                               ret_df=ret_df, stock_close=stock_close,
                               stage_df=stage_df)
    if not daily:
        return {"ok": False, "message": "状态一致性数据为空, 请检查概念轮动与成员快照"}
    comps = _component_summary(daily)
    composite = _mean([d["composite"] for d in daily], min_count=1)
    composite_equal = _mean([d["composite_equal_weight"] for d in daily], min_count=1)
    summary = {
        "composite": _r(composite, 2),
        "composite_equal_weight": _r(composite_equal, 2),
        "grade": _grade(composite),
        "days": len(daily),
        "days_composite": sum(1 for d in daily if d["composite"] is not None),
        "latest": daily[-1],
    }
    # 软权重对照: 只统计, 不替换 M2 主口径
    compare = None
    if member_weight:
        mws = [d["member_weight"] for d in daily if d.get("member_weight")]
        if mws:
            def _avg(key: str) -> Optional[float]:
                return _r(_mean([x.get(key) for x in mws], min_count=1), 4)

            def _delta(soft: str, eq: str) -> Optional[float]:
                vals = [x[soft] - x[eq] for x in mws
                        if x.get(soft) is not None and x.get(eq) is not None]
                return _r(_mean(vals, min_count=1), 4)

            compare = {
                "version": version,
                "days": len(mws),
                "eq_limitup_capture_mean": _avg("eq_limitup_capture"),
                "soft_limitup_capture_mean": _avg("soft_limitup_capture"),
                "limitup_capture_delta_mean": _delta(
                    "soft_limitup_capture", "eq_limitup_capture"),
                "eq_member_breadth_mean": _avg("eq_member_breadth"),
                "soft_member_breadth_mean": _avg("soft_member_breadth"),
                "member_breadth_delta_mean": _delta(
                    "soft_member_breadth", "eq_member_breadth"),
                "member_pairs_mean": _avg("member_pairs"),
            }

    # 成员质量观察块: 软权重为准, 硬过滤只对照, 不进入主分
    member_quality = None
    if member_weight:
        member_quality = build_member_state_impact(
            start=start, end=end, top_n=top_n, version=version)
        member_quality.pop("by_date", None)

    latest_ctx = daily[-1].get("context") or {}
    avg_ctx = {}
    for k in latest_ctx:
        avg_ctx[k] = _r(_mean([d["context"].get(k) for d in daily], min_count=1), 4)
    return {
        "ok": True,
        "entity_type": "concept",
        "range": {"start": start, "end": end},
        "params": {"min_members": min_members, "top_n": top_n,
                   "topn_min_members": topn_min_members, "days": days},
        "summary": summary,
        "components": comps,
        "context": {"latest": latest_ctx, "average": avg_ctx},
        "transition": transition,
        "daily": daily[-days:],
        "member_weight_compare": compare,
        "member_quality": member_quality,
        "anchors": {k: list(v) for k, v in ANCHORS.items()},
        "notes": [
            "状态一致性只评估同期描述, 不预测未来, 不用于排序或仓位。",
            "阶段转移不假定单向; 转移矩阵只展示, 不用固定循环打分。",
            "M2 主分仍为概念等权; 成员质量块单独观察, 不进入五维权重。",
            "软权重为准: 保留全部成员, 按置信度加权; 硬过滤仅作对照, 不启用。",
            "成员质量块含纯度、覆盖、离散度、广度与涨停股归属概念数。",
            "TopN 最小成员 20, 排名池最小成员 10; 归一化锚点为起始值。",
        ],
    }


def clear_cache() -> None:
    _CACHE.clear()


def build_state_report(
    start: Optional[str] = None,
    end: Optional[str] = None,
    min_members: int = 10,
    top_n: int = 20,
    topn_min_members: int = 20,
    days: int = DEFAULT_DAYS,
    member_weight: bool = False,
    force: bool = False,
    stage_source: Optional[str] = None,
) -> Dict[str, Any]:
    start = start or DEFAULT_START
    if end is None:
        rows = execute_query(
            f"SELECT MAX(trade_date) AS d FROM {rotation_table()}")
        end = str(rows[0]["d"]) if rows and rows[0]["d"] else None
    if end is None:
        return {"ok": False, "message": "轮动数据为空"}
    key = (start, end, int(min_members), int(top_n), int(topn_min_members),
           int(days), bool(member_weight), stage_source)
    now = time.time()
    if not force and key in _CACHE:
        ts, cached = _CACHE[key]
        if now - ts <= _CACHE_TTL:
            _CACHE.move_to_end(key)
            return cached
    result = _build(start, end, int(min_members), int(top_n),
                    int(topn_min_members), int(days), member_weight=bool(member_weight),
                    stage_source=stage_source)
    _CACHE[key] = (now, result)
    while len(_CACHE) > _CACHE_MAX:
        _CACHE.popitem(last=False)
    return result
