# -*- coding: utf-8 -*-
"""M6 股票层投影评估（只读）。

目的：在建立任何投影模块之前，先量化多标签重复暴露，并比较 max / mean /
unique_weight / top_k 四种概念分到股票的聚合方式，输出 IC、TopN 超额、
换手、集中度与回撤。

口径：
- 信号：t 日收盘后落库的 trade_concept_rotation_daily.unified_score，取截面分位；
- 收益：t 收盘到 t+h 收盘（股票用 trade_stock_daily.close_price）；
- 成员：concept_stock_tag 点位快照，取不晚于 t 的最近一期；
- 概念层基线：concept_daily_corrected.close_idx，同样的收益与指标口径；
- 只读，不写任何表。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation.rotation_core import (
    concept_index_table,
    execute_query,
    member_set_eval_start,
)

SIGNAL_START = member_set_eval_start()
METHODS = ("max", "mean", "unique_weight", "top_k")


def _load_scores(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date, concept_code, unified_score, unified_rank, member_count
        FROM trade_concept_rotation_daily
        WHERE trade_date >= %s AND trade_date <= %s AND unified_score IS NOT NULL
        """,
        (start, end),
    )
    df = pd.DataFrame.from_records(rows)
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["unified_score"] = pd.to_numeric(df["unified_score"], errors="coerce")
    df["member_count"] = pd.to_numeric(df["member_count"], errors="coerce")
    df = df.dropna(subset=["unified_score"]).reset_index(drop=True)
    df["score_pct"] = df.groupby("trade_date")["unified_score"].rank(pct=True)
    return df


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


def _load_m3_nodes(start: str, end: str, version: str = "m3_v1") -> tuple:
    """加载 M3 成员质量节点, 返回 (节点日期列表, 节点权重表).

    节点为周频快照; 评估日取不晚于当日的最近节点, 与 corrected 指数口径一致。
    只取固定版本, 避免多版本行重复计入。
    """
    rows = execute_query(
        """
        SELECT DISTINCT trade_date
        FROM concept_member_quality
        WHERE trade_date <= %s AND version = %s
        ORDER BY trade_date
        """,
        (end, version),
    )
    nodes = [str(r["trade_date"])[:10] for r in rows]
    if not nodes:
        return [], pd.DataFrame()
    keep = [n for n in nodes if n >= start]
    if not keep:
        keep = [nodes[-1]]
    else:
        before = [n for n in nodes if n < start]
        if before:
            keep = [before[-1]] + keep
    rows = execute_query(
        """
        SELECT trade_date, concept_code, stock_code, confidence, reliability, weight
        FROM concept_member_quality
        WHERE trade_date IN %s AND version = %s
        """,
        (tuple(keep), version),
    )
    df = pd.DataFrame.from_records(rows)
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["stock_code"] = df["stock_code"].astype(str)
    for c in ("confidence", "reliability", "weight"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return keep, df


def _load_stock_close(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date, stock_code, close_price
        FROM trade_stock_daily
        WHERE trade_date >= %s AND trade_date <= %s
        """,
        (start, end),
    )
    df = pd.DataFrame.from_records(rows)
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["stock_code"] = df["stock_code"].astype(str)
    df["close_price"] = pd.to_numeric(df["close_price"], errors="coerce")
    return df.pivot(index="trade_date", columns="stock_code",
                    values="close_price").sort_index()


def _load_concept_close(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        f"""
        SELECT trade_date, concept_code, close_idx
        FROM {concept_index_table()}
        WHERE trade_date >= %s AND trade_date <= %s AND close_idx > 0
        """,
        (start, end),
    )
    df = pd.DataFrame.from_records(rows)
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["close_idx"] = pd.to_numeric(df["close_idx"], errors="coerce")
    return df.pivot(index="trade_date", columns="concept_code",
                    values="close_idx").sort_index()


def _snap_map(tags: pd.DataFrame, dates: list, backfill: bool = False) -> dict:
    """为每个交易日找到不晚于它的最近一期成员快照.

    backfill=True 时, 早于全部快照的日期用最早一期回溯(近似层, 有误差)。
    """
    snap_dates = sorted(tags["trade_date"].unique())
    out = {}
    for d in dates:
        cand = [s for s in snap_dates if s <= d]
        if not cand:
            if backfill and snap_dates:
                out[d] = snap_dates[0]
            continue
        out[d] = cand[-1]
    return out


def _exposure(scores_day: pd.DataFrame, members: pd.DataFrame,
              top_n: int = 20) -> dict:
    """单日重复暴露：每只股票覆盖概念数、TopN 概念的成分重叠。"""
    counted = members.groupby("stock_code")["concept_code"].nunique()
    top = scores_day.nsmallest(top_n, "unified_rank")
    top_members = members[members["concept_code"].isin(set(top["concept_code"]))]
    covered = top_members["stock_code"].nunique()
    gross = len(top_members)
    top_counts = top_members.groupby("stock_code")["concept_code"].nunique()
    return {
        "concepts_per_stock_mean": round(float(counted.mean()), 3),
        "concepts_per_stock_median": round(float(counted.median()), 3),
        "stock_share_ge2": round(float((counted >= 2).mean()), 4),
        "stock_share_ge3": round(float((counted >= 3).mean()), 4),
        "top_concepts": int(len(top)),
        "top_gross_members": int(gross),
        "top_unique_stocks": int(covered),
    }


def _project(score_pct: dict, member_counts: dict, members_day: pd.DataFrame,
             method: str) -> pd.Series:
    """把概念分投影到股票层。

    score_pct: concept_code -> 截面分位
    member_counts: concept_code -> 当日成员数（unique_weight 用）
    members_day: 当日成员关系 (concept_code, stock_code)
    """
    m = members_day.copy()
    m["score"] = m["concept_code"].map(score_pct)
    m = m.dropna(subset=["score"])
    if m.empty:
        return pd.Series(dtype=float)
    if method == "max":
        return m.groupby("stock_code")["score"].max()
    if method == "mean":
        return m.groupby("stock_code")["score"].mean()
    if method == "unique_weight":
        w = m["concept_code"].map(member_counts).astype(float)
        w = 1.0 / w.where(w > 0)
        m["wscore"] = m["score"] * w
        m["w"] = w
        g = m.groupby("stock_code").agg(wscore=("wscore", "sum"), w=("w", "sum"))
        return g["wscore"] / g["w"]
    if method == "top_k":
        ranked = m.sort_values("score", ascending=False)
        top = ranked.groupby("stock_code").head(2)
        return top.groupby("stock_code")["score"].mean()
    raise ValueError(f"unknown method: {method}")


def _project_m3(score_pct: dict, m3_day: pd.DataFrame, method: str) -> pd.Series:
    """M3 口径投影：成员已按 weight>0 过滤，按 M3 weight 加权。

    weighted: 加权均值（与 corrected 指数口径一致）
    max / top_k: 只放大不平均，用于对照
    """
    m = m3_day.copy()
    m["score"] = m["concept_code"].map(score_pct)
    m = m.dropna(subset=["score", "weight"])
    m = m[m["weight"] > 0]
    if m.empty:
        return pd.Series(dtype=float)
    if method == "weighted":
        m["ws"] = m["score"] * m["weight"]
        g = m.groupby("stock_code").agg(ws=("ws", "sum"), w=("weight", "sum"))
        return g["ws"] / g["w"]
    if method == "max":
        return m.groupby("stock_code")["score"].max()
    if method == "top_k":
        ranked = m.sort_values("score", ascending=False)
        top = ranked.groupby("stock_code").head(2)
        return top.groupby("stock_code")["score"].mean()
    raise ValueError(f"unknown m3 method: {method}")


def _spearman(a: pd.Series, b: pd.Series) -> float:
    df = pd.concat([a, b], axis=1, join="inner").dropna()
    if len(df) < 10:
        return np.nan
    return float(df.iloc[:, 0].corr(df.iloc[:, 1], method="spearman"))


def _max_drawdown(equity: pd.Series) -> float:
    if equity.empty:
        return np.nan
    peak = equity.cummax()
    return float((equity / peak - 1).min())


def _evaluate_panel(score_panel: dict, fwd: dict, daily_ret: dict,
                    top_n: int, label: str) -> dict:
    """对一组截面分数做 IC / TopN 超额 / 换手 / 回撤。"""
    ic = {h: [] for h in fwd}
    excess = {h: [] for h in fwd}
    prev_top = None
    turnovers = []
    top_rets = []
    for d in sorted(score_panel.keys()):
        s = score_panel[d]
        if s.empty:
            continue
        for h, panel in fwd.items():
            if d not in panel.index:
                continue
            r = panel.loc[d]
            ic[h].append(_spearman(s, r))
            top = s.nlargest(top_n).index
            base = r.dropna()
            if len(top) and len(base) > 0:
                excess[h].append(float(r.reindex(top).mean() - base.mean()))
        top = s.nlargest(top_n).index
        if prev_top is not None and len(top):
            turnovers.append(len(set(top) & set(prev_top)) / len(top))
        prev_top = top
        if d in daily_ret.index and len(top):
            top_rets.append(float(daily_ret.loc[d].reindex(top).mean()))
    equity = pd.Series(top_rets).fillna(0)
    equity = (1 + equity).cumprod()
    return {
        "label": label,
        "days": int(len([d for d in score_panel if not score_panel[d].empty])),
        "ic": {f"h{h}": round(float(np.nanmean(v)), 4) if v else None
               for h, v in ic.items()},
        "topn_excess": {f"h{h}": round(float(np.nanmean(v)) * 100, 3) if v else None
                        for h, v in excess.items()},
        "turnover": round(float(np.mean(turnovers)), 4) if turnovers else None,
        "max_drawdown": round(_max_drawdown(equity), 4),
    }


def _summarize_exposure(rows: list) -> dict:
    """把逐日暴露统计汇总成均值。"""
    if not rows:
        return {"days": 0}
    return {
        "days": len(rows),
        "concepts_per_stock_mean": round(float(np.mean([r["concepts_per_stock_mean"]
                                                        for r in rows])), 3),
        "concepts_per_stock_median": round(float(np.median([r["concepts_per_stock_median"]
                                                            for r in rows])), 3),
        "stock_share_ge2": round(float(np.mean([r["stock_share_ge2"] for r in rows])), 4),
        "stock_share_ge3": round(float(np.mean([r["stock_share_ge3"] for r in rows])), 4),
        "top_gross_members": int(np.mean([r["top_gross_members"] for r in rows])),
        "top_unique_stocks": int(np.mean([r["top_unique_stocks"] for r in rows])),
        "top_duplicate_ratio": round(float(np.mean([
            r["top_gross_members"] / max(r["top_unique_stocks"], 1)
            for r in rows])), 3),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="M6 股票层投影评估")
    parser.add_argument("--start", default=SIGNAL_START)
    parser.add_argument("--end", default=None)
    parser.add_argument("--topn", type=int, default=20)
    parser.add_argument("--split", default="2026-09-15")
    parser.add_argument("--backfill-tags", action="store_true",
                        help="早于成员快照起点的日期用最早一期回溯(近似层, 有误差)")
    parser.add_argument("--tau", type=float, default=0.25,
                        help="M3 有效成员权重阈值, 默认 0.25 与 member_set_v1 一致")
    parser.add_argument("--output", default="data/m6_projection_eval.json")
    args = parser.parse_args()

    scores = _load_scores(args.start, args.end or "2099-01-01")
    end = args.end or str(scores["trade_date"].max())
    scores = scores[scores["trade_date"] <= end]
    dates = sorted(scores["trade_date"].unique())
    tags = _load_tags(end)
    stock_close = _load_stock_close(args.start, end)
    concept_close = _load_concept_close(args.start, end)

    # 前视收益：t 收盘到 t+h 收盘；日收益用于组合回撤
    stock_fwd = {h: stock_close.shift(-h) / stock_close - 1 for h in (5, 10)}
    stock_daily = stock_close.shift(-1) / stock_close - 1
    concept_fwd = {h: concept_close.shift(-h) / concept_close - 1 for h in (5, 10)}
    concept_daily = concept_close.shift(-1) / concept_close - 1

    snaps = _snap_map(tags, dates, args.backfill_tags)
    by_snap = {s: g for s, g in tags.groupby("trade_date")}
    nodes, m3_weights = _load_m3_nodes(args.start, end)
    by_node = {n: g for n, g in m3_weights.groupby("trade_date")}

    def node_for(d: str):
        cand = [n for n in nodes if n <= d]
        if cand:
            return cand[-1]
        return nodes[0] if (args.backfill_tags and nodes) else None

    exposure_rows = []
    exposure_m3_rows = []
    exposure_m3f_rows = []
    exposure_raw_same_rows = []
    panels = {m: {} for m in METHODS}
    m3_panels = {m: {} for m in ("weighted", "max", "top_k")}
    m3f_panels = {m: {} for m in ("weighted", "top_k")}

    for d in dates:
        sday = scores[scores["trade_date"] == d]
        if sday.empty or d not in snaps:
            continue
        members = by_snap[snaps[d]]
        if members.empty:
            continue
        concepts = set(sday["concept_code"])
        members = members[members["concept_code"].isin(concepts)]
        if members.empty:
            continue
        score_pct = dict(zip(sday["concept_code"], sday["score_pct"]))
        member_counts = dict(zip(sday["concept_code"], sday["member_count"]))

        # 原始标签口径
        exposure_rows.append(_exposure(sday, members, top_n=args.topn))
        for method in METHODS:
            panels[method][d] = _project(score_pct, member_counts, members, method)

        # M3 口径：统一 member_set_v1, weight >= tau(默认 0.25), 按 weight 加权
        node = node_for(d)
        if node is None or by_node.get(node) is None:
            continue
        m3d = by_node[node][by_node[node]["concept_code"].isin(concepts)]
        # 与原始标签快照取交集：标签全集来自 concept_stock_tag，M3 只提供权重
        keys = set(zip(members["concept_code"], members["stock_code"]))
        m3d = m3d[[(c, s) in keys
                   for c, s in zip(m3d["concept_code"], m3d["stock_code"])]]
        allpos = m3d[m3d["weight"] > 0]
        valid = m3d[m3d["weight"] >= args.tau]
        if valid.empty:
            continue
        exposure_m3_rows.append(_exposure(sday, valid, top_n=args.topn))
        # 同一股票池的原始标签对照，避免股票数不同导致均值不可比
        same_universe = members[members["stock_code"].isin(set(valid["stock_code"]))]
        exposure_raw_same_rows.append(_exposure(sday, same_universe, top_n=args.topn))
        shadow = allpos[(allpos["reliability"] >= 0.70) & (allpos["confidence"] < 0.25)]
        filt = allpos.drop(shadow.index)
        exposure_m3f_rows.append(_exposure(sday, filt, top_n=args.topn))
        for method in m3_panels:
            m3_panels[method][d] = _project_m3(score_pct, valid, method)
        for method in m3f_panels:
            m3f_panels[method][d] = _project_m3(score_pct, filt, method)

    exposure = {
        "raw_tags": _summarize_exposure(exposure_rows),
        "raw_tags_same_universe": _summarize_exposure(exposure_raw_same_rows),
        "m3_valid": _summarize_exposure(exposure_m3_rows),
        "m3_shadow_filter": _summarize_exposure(exposure_m3f_rows),
    }

    # 概念层基线：同口径（截面分位 + 概念指数收益）
    concept_panels = {}
    for d in dates:
        sday = scores[scores["trade_date"] == d]
        concept_panels[d] = pd.Series(dict(zip(sday["concept_code"],
                                               sday["score_pct"])))

    panel_map = {f"stock:raw:{m}": (panels[m], stock_fwd, stock_daily)
                 for m in METHODS}
    panel_map.update({f"stock:m3:{m}": (m3_panels[m], stock_fwd, stock_daily)
                      for m in m3_panels})
    panel_map.update({f"stock:m3filter:{m}": (m3f_panels[m], stock_fwd, stock_daily)
                      for m in m3f_panels})
    panel_map["concept:unified_score"] = (concept_panels, concept_fwd, concept_daily)

    results = {}
    for key, (src, fwd_src, ret_src) in panel_map.items():
        results[key] = _evaluate_panel(src, fwd_src, ret_src, args.topn, key)

    # 双窗：诊断窗 / 验证窗，检查方向是否一致
    diag_dates = [d for d in dates if d <= args.split]
    valid_dates = [d for d in dates if d > args.split]
    diag = {}
    valid = {}
    for key, (src, fwd_src, ret_src) in panel_map.items():
        diag[key] = _evaluate_panel(
            {d: src[d] for d in diag_dates if d in src}, fwd_src, ret_src,
            args.topn, key)
        valid[key] = _evaluate_panel(
            {d: src[d] for d in valid_dates if d in src}, fwd_src, ret_src,
            args.topn, key)

    report = {
        "start": args.start, "end": end, "topn": args.topn, "split": args.split,
        "diag_start": args.start, "diag_end": args.split,
        "valid_start": args.split, "valid_end": end,
        "exposure": exposure, "results": results,
        "split_results": {"diag": diag, "valid": valid},
        "notes": [
            "收益口径为 t 收盘到 t+h 收盘，概念层与股票层一致",
            "raw_tags 为 concept_stock_tag 原始标签；m3_valid 为 member_set_v1 口径 weight>=tau（默认 0.25）；m3_shadow_filter 为 weight>0 再剔除 confidence<0.25 且 reliability>=0.70 的对照",
            "M3 投影按 weight=membership*reliability 加权，与 corrected 指数口径一致",
            "max_drawdown 由每日 TopN 等权、次日收益复利计算",
            "双窗仅比较方向与量级，样本短，不据此选参数",
        ],
    }
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str),
                   encoding="utf-8")

    print(json.dumps(report, ensure_ascii=False, indent=2, default=str))
    print(f"\n报告已写入 {out}")


if __name__ == "__main__":
    main()
