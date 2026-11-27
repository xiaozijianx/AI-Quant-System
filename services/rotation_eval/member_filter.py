# -*- coding: utf-8 -*-
"""M3 硬过滤对照: 按成员置信度阈值剔除低可信成员, 检查副作用.

只读评估, 不写标签表、不改评分/排名。重点回答两个问题:
1. 剔除后有多少概念跌破最小成员数;
2. 被剔除的成员里有多少是当日涨停、龙头或强势股, 用于判断误删风险。
"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from services.rotation.rotation_core import execute_query
from services.rotation.table_router import state_table
from .member_quality import M3_VERSION, MIN_MEMBERS

DEFAULT_THRESHOLDS = (0.25, 0.35, 0.50)
STRONG_RET = 0.05          # 当日涨幅超过该值视为强势股, 用于误删检查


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


def _median(values: List[float]) -> Optional[float]:
    if not values:
        return None
    return _r(float(np.median(values)), 1)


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
        SELECT trade_date, concept_code, stock_code
        FROM concept_stock_tag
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
        d = str(r["trade_date"])[:10]
        v = r["confidence"]
        if v is None:
            continue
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


def _load_returns(start: str, end: str) -> pd.DataFrame:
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


def _load_names() -> Dict[str, str]:
    rows = execute_query("SELECT concept_code, concept_name FROM concept_meta")
    return {str(r["concept_code"]): r["concept_name"] for r in rows}


def _size_bucket(n: int) -> str:
    if n <= 30:
        return "11-30"
    if n <= 100:
        return "31-100"
    if n <= 300:
        return "101-300"
    return ">300"


def build_member_filter_compare(
    start: Optional[str] = None,
    end: Optional[str] = None,
    thresholds: tuple = DEFAULT_THRESHOLDS,
    version: str = M3_VERSION,
) -> Dict[str, Any]:
    """按阈值扫描硬过滤的成员变化与误删情况."""
    t0 = time.time()
    start = start or "2026-07-03"
    if end is None:
        rows = execute_query("SELECT MAX(trade_date) AS d FROM concept_stock_tag")
        end = str(rows[0]["d"])[:10] if rows and rows[0]["d"] else None
    if end is None:
        return {"ok": False, "message": "成员快照为空"}

    dates = _load_snapshot_dates(start, end, version)
    if not dates:
        return {"ok": False, "message": "成员质量快照为空, 先运行 build_member_quality"}

    tags = _load_tags(dates)
    conf = _load_confidence(dates, version)
    lu = _load_limit_up(dates)
    leaders = _load_leaders(dates)
    ret = _load_returns(start, end)
    names = _load_names()

    # 每个概念的成员数分布(过滤前), 用于规模分层
    sizes: List[int] = []
    for d in dates:
        for c, members in tags.get(d, {}).items():
            if len(members) >= MIN_MEMBERS:
                sizes.append(len(members))

    compare: List[Dict[str, Any]] = []
    examples: List[Dict[str, Any]] = []

    for th in thresholds:
        removed = 0
        member_total = 0
        member_lu = 0
        removed_lu = 0
        removed_leaders = 0
        removed_strong = 0
        affected = 0
        below_min = 0
        before_list: List[int] = []
        after_list: List[int] = []
        size_drop: Dict[str, int] = {}
        size_keep: Dict[str, float] = {}
        size_count: Dict[str, int] = {}

        for d in dates:
            day_tags = tags.get(d, {})
            day_conf = conf.get(d, {})
            day_lu = lu.get(d, set())
            day_leaders = leaders.get(d, {})
            ret_row = ret.loc[d] if (not ret.empty and d in ret.index) else None

            for c, members in day_tags.items():
                if len(members) < MIN_MEMBERS:
                    continue
                member_total += len(members)
                member_lu += len(members & day_lu)
                drop = {s for s in members
                        if (day_conf.get((c, s)) is not None
                            and day_conf[(c, s)] < th)}
                keep = members - drop
                before_list.append(len(members))
                after_list.append(len(keep))
                bucket = _size_bucket(len(members))
                size_count[bucket] = size_count.get(bucket, 0) + 1
                size_keep[bucket] = size_keep.get(bucket, 0.0) + len(keep) / len(members)
                if drop:
                    affected += 1
                    removed += len(drop)
                    size_drop[bucket] = size_drop.get(bucket, 0) + len(drop)
                if len(keep) < MIN_MEMBERS:
                    below_min += 1

                drop_lu = drop & day_lu
                removed_lu += len(drop_lu)
                leader = day_leaders.get(c)
                if leader and leader in drop:
                    removed_leaders += 1
                if ret_row is not None:
                    for s in drop:
                        r = ret_row.get(s)
                        if r is not None and np.isfinite(r) and r > STRONG_RET:
                            removed_strong += 1
                    for s in drop_lu:
                        if len(examples) < 40:
                            r = ret_row.get(s)
                            examples.append({
                                "threshold": th,
                                "trade_date": d,
                                "concept_code": c,
                                "concept_name": names.get(c, c),
                                "stock_code": s,
                                "confidence": _r(day_conf.get((c, s), 0.0), 3),
                                "return_pct": _r(float(r) * 100 if r is not None else None, 2),
                            })

        compare.append({
            "threshold": th,
            "days": len(dates),
            "member_pairs": member_total,
            "removed_pairs": removed,
            "removed_share": _r(removed / max(member_total, 1), 4),
            "affected_concept_days": affected,
            "concepts_below_min": below_min,
            "member_before_median": _median([float(x) for x in before_list]),
            "member_after_median": _median([float(x) for x in after_list]),
            "removed_limitup": removed_lu,
            "removed_limitup_share": _r(removed_lu / max(removed, 1), 4),
            "member_limitup_share": _r(member_lu / max(member_total, 1), 4),
            "removed_leaders": removed_leaders,
            "removed_strong": removed_strong,
            "strict_worse_than_member": bool(
                removed_lu / max(removed, 1) > member_lu / max(member_total, 1) * 1.5),
            "by_size": [
                {"bucket": b, "concept_days": size_count.get(b, 0),
                 "removed_pairs": size_drop.get(b, 0),
                 "keep_ratio_mean": _r(size_keep.get(b, 0.0) / max(size_count.get(b, 0), 1), 3)}
                for b in ("11-30", "31-100", "101-300", ">300")
            ],
        })

    return {
        "ok": True,
        "version": version,
        "range": {"start": dates[0], "end": dates[-1], "snapshot_days": len(dates)},
        "thresholds": list(thresholds),
        "compare": compare,
        "examples_limitup_removed": examples[:20],
        "elapsed_sec": round(time.time() - t0, 1),
        "notes": [
            "硬过滤只做对照, 不写标签表、不改排名池和评分。",
            "只对已有置信度且低于阈值的成员生效; 无置信度的成员保留。",
            "误删检查看被删成员中当日涨停、龙头、涨幅超过 5% 的比例。",
        ],
    }
