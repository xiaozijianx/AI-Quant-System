# -*- coding: utf-8 -*-
"""M3 对 M2 状态描述的影响: 清洗前后概念成员纯度、涨停覆盖、广度与离散度.

只读评估, 不改标签表、不改评分/排名。比较三种口径:
- raw: 原始全部成员, 等权
- soft: 保留全部成员, 按置信度加权
- hard: 置信度低于阈值剔除, 但当日涨停与龙头豁免
"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from services.rotation.rotation_core import execute_query
from services.rotation.table_router import rotation_table, state_table
from .member_quality import M3_VERSION

DEFAULT_TOP_N = 20
TOPN_MIN_MEMBERS = 20
DEFAULT_THRESHOLD = 0.25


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


def _load_snapshot_dates(start: str, end: str, version: str) -> List[str]:
    rows = execute_query(
        """
        SELECT DISTINCT trade_date FROM concept_member_quality
        WHERE version = %s AND trade_date >= %s AND trade_date <= %s
        ORDER BY trade_date
        """,
        (version, start, end),
    )
    return [str(r["trade_date"])[:10] for r in rows]


def _load_tags(dates: List[str]) -> Dict[str, Dict[str, set]]:
    if not dates:
        return {}
    rows = execute_query(
        """
        SELECT trade_date, concept_code, stock_code FROM concept_stock_tag
        WHERE trade_date::text = ANY(%s)
        """,
        (dates,),
    )
    out: Dict[str, Dict[str, set]] = {}
    for r in rows:
        d = str(r["trade_date"])[:10]
        out.setdefault(d, {}).setdefault(str(r["concept_code"]), set()).add(
            str(r["stock_code"]))
    return out


def _load_confidence(dates: List[str], version: str) -> Dict[str, Dict[tuple, float]]:
    if not dates:
        return {}
    rows = execute_query(
        """
        SELECT trade_date, concept_code, stock_code, confidence
        FROM concept_member_quality
        WHERE version = %s AND trade_date::text = ANY(%s)
        """,
        (version, dates),
    )
    out: Dict[str, Dict[tuple, float]] = {}
    for r in rows:
        v = r["confidence"]
        if v is None:
            continue
        d = str(r["trade_date"])[:10]
        out.setdefault(d, {})[(str(r["concept_code"]), str(r["stock_code"]))] = float(v)
    return out


def _load_limit_up(dates: List[str]) -> Dict[str, set]:
    if not dates:
        return {}
    rows = execute_query(
        """
        SELECT trade_date, stock_code FROM dragon_limit_up_daily
        WHERE trade_date::text = ANY(%s) AND is_strict_limit_up = TRUE
        """,
        (dates,),
    )
    out: Dict[str, set] = {}
    for r in rows:
        out.setdefault(str(r["trade_date"])[:10], set()).add(str(r["stock_code"]))
    return out


def _load_leaders(dates: List[str]) -> Dict[str, Dict[str, str]]:
    if not dates:
        return {}
    rows = execute_query(
        f"""
        SELECT trade_date, entity_key, leader_code
        FROM {state_table()}
        WHERE entity_type = 'concept' AND calc_source = 'strict'
          AND trade_date::text = ANY(%s)
        """,
        (dates,),
    )
    out: Dict[str, Dict[str, str]] = {}
    for r in rows:
        if not r["leader_code"]:
            continue
        out.setdefault(str(r["trade_date"])[:10], {})[str(r["entity_key"])] = str(r["leader_code"])
    return out


def _load_pool(dates: List[str]) -> Dict[str, List[Dict[str, Any]]]:
    if not dates:
        return {}
    rows = execute_query(
        f"""
        SELECT trade_date, concept_code, member_count, unified_rank
        FROM {rotation_table()}
        WHERE trade_date::text = ANY(%s)
        """,
        (dates,),
    )
    out: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        out.setdefault(str(r["trade_date"])[:10], []).append({
            "concept_code": str(r["concept_code"]),
            "member_count": int(r["member_count"]) if r["member_count"] is not None else 0,
            "rank": float(r["unified_rank"]) if r["unified_rank"] is not None else 1e9,
        })
    return out


def _load_index_changes(dates: List[str]) -> Dict[tuple, float]:
    if not dates:
        return {}
    rows = execute_query(
        """
        SELECT trade_date, concept_code, change_pct FROM concept_daily_full
        WHERE trade_date::text = ANY(%s)
        """,
        (dates,),
    )
    out: Dict[tuple, float] = {}
    for r in rows:
        v = r["change_pct"]
        if v is None:
            continue
        out[(str(r["trade_date"])[:10], str(r["concept_code"]))] = float(v)
    return out


def _load_returns(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date, stock_code, close_price FROM trade_stock_daily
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
    return close.pct_change() * 100.0


def _size_bucket(n: int) -> str:
    if n <= 30:
        return "11-30"
    if n <= 100:
        return "31-100"
    if n <= 300:
        return "101-300"
    return ">300"


def _concept_metrics(members: set, weights: Dict[str, float],
                     keep_no: set, keep_ex: set,
                     lu: set, ret_row: pd.Series, idx_pct: Optional[float]) -> Dict[str, Any]:
    """单个概念一天的四口径指标: 原始/软权重/硬过滤/硬过滤+豁免."""
    valid = {s for s in members if s in ret_row.index and np.isfinite(ret_row.get(s, np.nan))}
    valid_no = valid & keep_no
    valid_ex = valid & keep_ex
    if not valid or not valid_no or not valid_ex:
        return {}

    def _agg(ss: set, ww: Dict[str, float] | None) -> Dict[str, Any]:
        codes = list(ss)
        rs = np.array([float(ret_row[s]) for s in codes], dtype=float)
        if ww is None:
            w = np.ones(len(codes), dtype=float)
        else:
            w = np.array([float(ww.get(s, 1.0)) for s in codes], dtype=float)
        if w.sum() <= 0:
            return {}
        mean = float((w * rs).sum() / w.sum())
        var = float((w * (rs - mean) ** 2).sum() / w.sum())
        up = float((w * (rs > 0)).sum() / w.sum())
        purity = float((w * np.array([1.0 if s in lu else 0.0 for s in codes])).sum() / w.sum())
        return {
            "purity": purity,
            "dispersion": float(np.sqrt(max(var, 0.0))),
            "breadth": up,
            "mean_ret": mean,
            "index_dev": (abs(mean - idx_pct) if idx_pct is not None else None),
        }

    raw = _agg(valid, None)
    soft = _agg(valid, weights)
    hard = _agg(valid_no, None)
    hard_ex = _agg(valid_ex, None)
    return {"raw": raw, "soft": soft, "hard": hard, "hard_exempt": hard_ex}


def build_member_state_impact(
    start: Optional[str] = None,
    end: Optional[str] = None,
    top_n: int = DEFAULT_TOP_N,
    threshold: float = DEFAULT_THRESHOLD,
    version: str = M3_VERSION,
) -> Dict[str, Any]:
    t0 = time.time()
    start = start or "2026-07-03"
    if end is None:
        rows = execute_query("SELECT MAX(trade_date) AS d FROM concept_stock_tag")
        end = str(rows[0]["d"])[:10] if rows and rows[0]["d"] else None
    if end is None:
        return {"ok": False, "message": "成员快照为空"}

    dates = _load_snapshot_dates(start, end, version)
    if not dates:
        return {"ok": False, "message": "成员质量快照为空"}

    tags = _load_tags(dates)
    conf = _load_confidence(dates, version)
    lu = _load_limit_up(dates)
    leaders = _load_leaders(dates)
    pool = _load_pool(dates)
    idx = _load_index_changes(dates)
    ret = _load_returns(start, end)

    modes = ("raw", "soft", "hard", "hard_exempt")
    agg: Dict[str, Dict[str, List[float]]] = {
        k: {"purity": [], "dispersion": [], "breadth": [], "index_dev": []}
        for k in modes
    }
    cov: Dict[str, List[float]] = {k: [] for k in modes}
    leader_hit: Dict[str, List[float]] = {k: [] for k in modes}
    tag_counts: Dict[str, List[float]] = {k: [] for k in modes}
    buckets = ("11-30", "31-100", "101-300", ">300")
    agg_size: Dict[str, Dict[str, Dict[str, List[float]]]] = {
        b: {k: {"purity": [], "dispersion": [], "breadth": []}
            for k in modes}
        for b in buckets
    }
    by_date: List[Dict[str, Any]] = []

    for d in dates:
        day_tags = tags.get(d, {})
        day_conf = conf.get(d, {})
        day_lu = lu.get(d, set())
        day_leaders = leaders.get(d, {})
        ret_row = ret.loc[d] if (not ret.empty and d in ret.index) else None
        if ret_row is None:
            continue
        top = sorted([x for x in pool.get(d, []) if x["member_count"] >= TOPN_MIN_MEMBERS],
                     key=lambda x: x["rank"])[:top_n]
        top_codes = [x["concept_code"] for x in top]
        if not top_codes:
            continue

        covered = {"raw": set(), "soft": {}, "hard": set(), "hard_exempt": set()}
        for c in top_codes:
            members = day_tags.get(c, set())
            if not members:
                continue
            weights = {s: day_conf.get((c, s), 1.0) for s in members}
            keep_no = {s for s in members
                       if day_conf.get((c, s)) is None
                       or day_conf[(c, s)] >= threshold}
            keep_ex = keep_no | {s for s in members
                                 if s in day_lu or day_leaders.get(c) == s}
            idx_pct = idx.get((d, c))
            m = _concept_metrics(set(weights), weights, keep_no, keep_ex,
                                 day_lu, ret_row, idx_pct)
            if not m:
                continue
            bucket = _size_bucket(len(members))
            for k in modes:
                for key in ("purity", "dispersion", "breadth", "index_dev"):
                    v = m[k].get(key)
                    if v is not None:
                        agg[k][key].append(float(v))
                        if key != "index_dev":
                            agg_size[bucket][k][key].append(float(v))
            for s in members & day_lu:
                covered["raw"].add(s)
                if s in keep_no:
                    covered["hard"].add(s)
                if s in keep_ex:
                    covered["hard_exempt"].add(s)
                covered["soft"][s] = max(covered["soft"].get(s, 0.0), weights.get(s, 1.0))
            lc = day_leaders.get(c)
            if lc:
                leader_hit["raw"].append(1.0 if lc in day_lu else 0.0)
                leader_hit["soft"].append(1.0 if lc in day_lu else 0.0)
                leader_hit["hard"].append(1.0 if (lc in keep_no and lc in day_lu) else 0.0)
                leader_hit["hard_exempt"].append(
                    1.0 if (lc in keep_ex and lc in day_lu) else 0.0)

        # 每只涨停股平均归属多少个概念, 以及按置信度折算后的有效归属数
        for s in day_lu:
            cs = [c for c in day_tags if s in day_tags[c]]
            if not cs:
                continue
            tag_counts["raw"].append(float(len(cs)))
            tag_counts["soft"].append(
                float(sum(day_conf.get((c, s), 0.0) for c in cs)))
            tag_counts["hard"].append(
                float(sum(1 for c in cs if day_conf.get((c, s), 0.0) >= threshold)))
            # 豁免后涨停股在所有相关概念里都保留, 归属数回到原始值
            tag_counts["hard_exempt"].append(float(len(cs)))

        n_lu = max(len(day_lu), 1)
        cov["raw"].append(len(covered["raw"]) / n_lu)
        cov["soft"].append(float(sum(covered["soft"].values())) / n_lu)
        cov["hard"].append(len(covered["hard"]) / n_lu)
        cov["hard_exempt"].append(len(covered["hard_exempt"]) / n_lu)
        by_date.append({
            "trade_date": d,
            "top_concepts": len(top_codes),
            "coverage_raw": _r(cov["raw"][-1], 3),
            "coverage_soft": _r(cov["soft"][-1], 3),
            "coverage_hard": _r(cov["hard"][-1], 3),
            "coverage_hard_exempt": _r(cov["hard_exempt"][-1], 3),
            "limit_up_total": len(day_lu),
        })

    metrics = {}
    for key in modes:
        metrics[key] = {
            "purity": _r(np.mean(agg[key]["purity"]) if agg[key]["purity"] else None, 3),
            "dispersion": _r(np.mean(agg[key]["dispersion"]) if agg[key]["dispersion"] else None, 3),
            "breadth": _r(np.mean(agg[key]["breadth"]) if agg[key]["breadth"] else None, 3),
            "index_dev": _r(np.mean(agg[key]["index_dev"]) if agg[key]["index_dev"] else None, 3),
            "coverage": _r(np.mean(cov[key]) if cov[key] else None, 3),
            "leader_hit": _r(np.mean(leader_hit[key]) if leader_hit[key] else None, 3),
            "limitup_avg_concepts": _r(
                np.mean(tag_counts[key]) if tag_counts[key] else None, 2),
            "observations": len(agg[key]["purity"]),
        }

    by_size = []
    for b in buckets:
        row: Dict[str, Any] = {
            "bucket": b,
            "observations": len(agg_size[b]["raw"]["purity"]),
        }
        for k in modes:
            row[k] = {
                "purity": _r(np.mean(agg_size[b][k]["purity"])
                             if agg_size[b][k]["purity"] else None, 3),
                "dispersion": _r(np.mean(agg_size[b][k]["dispersion"])
                                 if agg_size[b][k]["dispersion"] else None, 3),
                "breadth": _r(np.mean(agg_size[b][k]["breadth"])
                              if agg_size[b][k]["breadth"] else None, 3),
            }
        by_size.append(row)

    return {
        "ok": True,
        "version": version,
        "range": {"start": dates[0], "end": dates[-1], "days": len(dates)},
        "top_n": top_n,
        "hard_threshold": threshold,
        "metrics": metrics,
        "by_size": by_size,
        "by_date": by_date,
        "elapsed_sec": round(time.time() - t0, 1),
        "notes": [
            "raw 为原始全部成员等权; soft 为全部成员按置信度加权; hard 为低于阈值直接剔除; hard_exempt 为剔除但当日涨停与龙头豁免。",
            "purity 是概念成员中涨停股占比; coverage 是 TopN 概念覆盖全市场涨停股的比例。",
            "dispersion 是概念内成员当日收益标准差; index_dev 是成员加权收益与概念指数的绝对偏差(百分点)。",
            "只做同期状态描述对照, 不涉及未来收益。",
        ],
    }
