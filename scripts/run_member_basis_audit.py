# -*- coding: utf-8 -*-
"""P0 口径审计（只读）。

目的：在统一成员口径之前，量化不同 weight 阈值 tau 的代价：
- 成员对数过滤比例、概念池缩水（有效成员 <10）；
- 股票层重复暴露变化；
- 涨停/首板家数变化；
- 广度比例变化与阈值翻转比例。

只读，不写任何生产表。口径：
- 成员全集来自 concept_member_quality（固定版本 m3_v1）；
- 原始对照来自 concept_stock_tag 点位快照；
- 涨停来自 dragon_limit_up_daily 的严格涨停；
- 广度用 trade_stock_daily 收盘价，up = 当日收盘 > 前一日收盘。
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from datetime import date as _date
from datetime import timedelta
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation.rotation_core import concept_index_table, execute_query

START = "2026-07-31"
TAUS = (0.0, 0.15, 0.20, 0.25, 0.30, 0.40)
MIN_MEMBERS = 10
BREADTH_FLIP = 0.50
BUFFER_DAYS = 30


def _load_calendar(start: str, end: str) -> list:
    rows = execute_query(
        f"""
        SELECT DISTINCT trade_date FROM {concept_index_table()}
        WHERE trade_date BETWEEN %s AND %s AND close_idx > 0
        ORDER BY trade_date
        """,
        (start, end),
    )
    return [str(r["trade_date"])[:10] for r in rows]


def _load_m3(end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date, concept_code, stock_code, confidence, reliability, weight
        FROM concept_member_quality
        WHERE version = 'm3_v1' AND trade_date <= %s
        """,
        (end,),
    )
    df = pd.DataFrame.from_records(rows)
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["stock_code"] = df["stock_code"].astype(str)
    for c in ("confidence", "reliability", "weight"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df.dropna(subset=["weight"])


def _load_tags(end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date, concept_code, stock_code
        FROM concept_stock_tag
        WHERE trade_date <= %s
        """,
        (end,),
    )
    df = pd.DataFrame.from_records(rows)
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["stock_code"] = df["stock_code"].astype(str)
    return df.drop_duplicates(subset=["trade_date", "concept_code", "stock_code"])


def _load_close(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date, stock_code, close_price
        FROM trade_stock_daily
        WHERE trade_date >= %s AND trade_date <= %s AND close_price IS NOT NULL
        """,
        (start, end),
    )
    df = pd.DataFrame.from_records(rows)
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["stock_code"] = df["stock_code"].astype(str)
    df["close_price"] = pd.to_numeric(df["close_price"], errors="coerce")
    return df.pivot(index="trade_date", columns="stock_code",
                    values="close_price").sort_index()


def _load_limit_up(start: str, end: str) -> dict:
    rows = execute_query(
        """
        SELECT trade_date, stock_code, strict_consecutive_days
        FROM dragon_limit_up_daily
        WHERE is_strict_limit_up = TRUE AND trade_date BETWEEN %s AND %s
        """,
        (start, end),
    )
    out = defaultdict(lambda: {"all": set(), "first": set()})
    for r in rows:
        d = str(r["trade_date"])[:10]
        s = str(r["stock_code"])
        out[d]["all"].add(s)
        if int(r["strict_consecutive_days"] or 0) == 1:
            out[d]["first"].add(s)
    return out


def _node_map_rows(df: pd.DataFrame, dates: list) -> dict:
    nodes = sorted(df["trade_date"].unique())
    out = {}
    for d in dates:
        cand = [n for n in nodes if n <= d]
        if cand:
            out[d] = cand[-1]
    return out


def _summarize(pairs: pd.DataFrame, up: set, lu_all: set, lu_first: set,
               alpha: float, raw_breadth: dict) -> dict:
    """pairs 需含 concept_code, stock_code, weight."""
    concept_members = pairs.groupby("concept_code").size()
    concepts_ok = int((concept_members >= MIN_MEMBERS).sum())
    stock_concepts = pairs.groupby("stock_code")["concept_code"].nunique()
    total_w = pairs["weight"].sum()
    up_w = pairs.loc[pairs["stock_code"].isin(up), "weight"].sum()
    breadth_all = up_w / total_w if total_w > 0 else np.nan
    lu = pairs[pairs["stock_code"].isin(lu_all)]
    first = pairs[pairs["stock_code"].isin(lu_first)]
    per_concept = pairs.groupby("concept_code").agg(
        w=("weight", "sum"),
    )
    per_concept["up_w"] = pairs[pairs["stock_code"].isin(up)].groupby(
        "concept_code")["weight"].sum().reindex(per_concept.index, fill_value=0.0)
    per_concept["breadth"] = per_concept["up_w"] / per_concept["w"]
    diffs = (per_concept["breadth"] - pd.Series(raw_breadth)).abs()
    flips = [
        (raw_breadth.get(c, np.nan) >= BREADTH_FLIP) != (v >= BREADTH_FLIP)
        for c, v in per_concept["breadth"].items()
        if c in raw_breadth and np.isfinite(v)
    ]
    return {
        "tau": alpha,
        "pairs": int(len(pairs)),
        "concepts": int(pairs["concept_code"].nunique()),
        "concepts_ok": concepts_ok,
        "concepts_below_min": int(len(concept_members) - concepts_ok),
        "member_count_median": round(float(concept_members.median()), 1),
        "concepts_per_stock_mean": round(float(stock_concepts.mean()), 2),
        "concepts_per_stock_median": round(float(stock_concepts.median()), 1),
        "stock_share_ge2": round(float((stock_concepts >= 2).mean()), 4),
        "stock_share_ge3": round(float((stock_concepts >= 3).mean()), 4),
        "limitup_total": int(len(lu)),
        "first_board_total": int(len(first)),
        "breadth_mean": round(float(breadth_all), 4),
        "breadth_absdiff_mean": round(float(diffs.mean()), 4) if len(diffs) else None,
        "breadth_flip_share": round(float(np.mean(flips)), 4) if flips else None,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="P0 成员口径审计")
    parser.add_argument("--start", default=START)
    parser.add_argument("--end", default=None)
    parser.add_argument("--output", default="data/member_basis_audit.json")
    args = parser.parse_args()

    dates = _load_calendar(args.start, args.end or "2099-01-01")
    end = args.end or dates[-1]
    dates = [d for d in dates if d <= end]
    y, m, d0 = (int(x) for x in dates[0].split("-"))
    buf_start = (_date(y, m, d0) - timedelta(days=BUFFER_DAYS)).isoformat()

    m3 = _load_m3(end)
    tags = _load_tags(end)
    close = _load_close(buf_start, end)
    limit_up = _load_limit_up(dates[0], end)

    prev_close = close.shift(1)
    up_panel = (close > prev_close) & close.notna() & prev_close.notna()

    m3_nodes = _node_map_rows(m3, dates)
    tag_nodes = _node_map_rows(tags, dates)
    m3_by = {n: g for n, g in m3.groupby("trade_date")}
    tag_by = {n: g for n, g in tags.groupby("trade_date")}

    weight_samples = []
    agg = {t: defaultdict(list) for t in TAUS}
    raw_agg = defaultdict(list)

    for d in dates:
        mnode = m3_nodes.get(d)
        tnode = tag_nodes.get(d)
        if mnode is None or tnode is None:
            continue
        up = set(up_panel.loc[d][up_panel.loc[d]].index) if d in up_panel.index else set()
        lu_all = limit_up.get(d, {}).get("all", set())
        lu_first = limit_up.get(d, {}).get("first", set())

        raw_pairs = tag_by[tnode][["concept_code", "stock_code"]].copy()
        raw_pairs["weight"] = 1.0
        raw_by_concept = raw_pairs.groupby("concept_code").agg(
            w=("weight", "sum"))
        raw_breadth = (raw_pairs[raw_pairs["stock_code"].isin(up)]
                       .groupby("concept_code").size()
                       .reindex(raw_by_concept.index, fill_value=0)
                       / raw_by_concept["w"])
        raw_breadth = raw_breadth.to_dict()
        raw_rows = _summarize(raw_pairs, up, lu_all, lu_first, 1.0, raw_breadth)
        raw_agg["pairs"].append(raw_rows["pairs"])
        raw_agg["concepts"].append(raw_rows["concepts"])
        raw_agg["concepts_ok"].append(raw_rows["concepts_ok"])
        raw_agg["concepts_below_min"].append(raw_rows["concepts_below_min"])
        raw_agg["member_count_median"].append(raw_rows["member_count_median"])
        raw_agg["concepts_per_stock_mean"].append(raw_rows["concepts_per_stock_mean"])
        raw_agg["stock_share_ge2"].append(raw_rows["stock_share_ge2"])
        raw_agg["stock_share_ge3"].append(raw_rows["stock_share_ge3"])
        raw_agg["limitup_total"].append(raw_rows["limitup_total"])
        raw_agg["first_board_total"].append(raw_rows["first_board_total"])
        raw_agg["breadth_mean"].append(raw_rows["breadth_mean"])

        node_pairs = m3_by[mnode].copy()
        weight_samples.extend(node_pairs["weight"].tolist())
        for tau in TAUS:
            sel = node_pairs[node_pairs["weight"] >= tau] if tau > 0 else node_pairs[node_pairs["weight"] > 0]
            if sel.empty:
                continue
            row = _summarize(sel, up, lu_all, lu_first, tau, raw_breadth)
            for k, v in row.items():
                if k != "tau":
                    agg[tau][k].append(v)

    report = {
        "start": dates[0], "end": end, "taus": list(TAUS),
        "weight_distribution": _weight_dist(weight_samples),
        "raw_baseline": _mean_rows(raw_agg),
        "per_tau": {str(t): _mean_rows(agg[t]) for t in TAUS if agg[t]},
        "notes": [
            "有效成员下限沿用 M2 排名池 MIN_MEMBERS=10",
            "广度 up 定义为当日收盘高于前一日收盘，未做 MA20 口径",
            "涨停为 dragon_limit_up_daily 严格涨停，首板为连续板=1",
            "只读审计，不写任何生产表",
        ],
    }
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str),
                   encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    print(f"\n报告已写入 {out}")


def _weight_dist(values: list) -> dict:
    if not values:
        return {}
    s = pd.Series(values, dtype=float)
    return {
        "pairs": int(len(s)),
        "p05": round(float(s.quantile(0.05)), 4),
        "p10": round(float(s.quantile(0.10)), 4),
        "p25": round(float(s.quantile(0.25)), 4),
        "median": round(float(s.median()), 4),
        "p75": round(float(s.quantile(0.75)), 4),
        "p90": round(float(s.quantile(0.90)), 4),
        "share_lt_0_15": round(float((s < 0.15).mean()), 4),
        "share_lt_0_20": round(float((s < 0.20).mean()), 4),
        "share_lt_0_25": round(float((s < 0.25).mean()), 4),
        "share_lt_0_30": round(float((s < 0.30).mean()), 4),
        "share_lt_0_40": round(float((s < 0.40).mean()), 4),
    }


def _mean_rows(rows: dict) -> dict:
    out = {}
    for k, v in rows.items():
        vals = [x for x in v if x is not None]
        out[k] = round(float(np.mean(vals)), 4) if vals else None
    return out


if __name__ == "__main__":
    main()
