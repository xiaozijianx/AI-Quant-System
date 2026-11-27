# -*- coding: utf-8 -*-
"""R3.7 核心票首板点火: 先构建启动标签, 再验证标签是否成立.

只读评估; 不写生产表、不写事件表。
"""
from __future__ import annotations

import bisect
import hashlib
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from services.rotation.member_canon import load_member_sets, snapshot_dates
from services.rotation.rotation_core import execute_query
from services.rotation.table_router import rotation_table, state_table
from .event_eval import _load_close
from .start_dual_channel import _anchor_table

DIAG_WIN = ("2026-08-03", "2026-09-15")
VAL_WIN = ("2026-09-16", "2026-10-30")
FORMAL_WIN = ("2026-08-03", "2026-10-30")

NODE_VERSION = "m3_v1"
TOP_K = 5
MIN_WEIGHT = 0.25
MIN_MEMBERS = 10
COOLDOWN = 10
MIN_SIZE_N = 5
BUCKET_LABELS = ["10-19", "20-39", "40-79", "80+"]

EVENT_KINDS = ("E_core", "E_core_3", "E_any", "E_core_board")


def _load_panel(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        f"""
        SELECT s.trade_date, s.entity_key AS concept_code, s.member_count,
               s.state_score, r.unified_score
        FROM {state_table()} s
        JOIN {rotation_table()} r
          ON r.trade_date = s.trade_date AND r.concept_code = s.entity_key
        WHERE s.entity_type = 'concept'
          AND s.trade_date BETWEEN %s AND %s
        """,
        (start, end),
    )
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    for c in ("member_count", "state_score", "unified_score"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    return df[df["member_count"] >= MIN_MEMBERS].reset_index(drop=True)


def _load_core() -> Tuple[List[str], Dict[str, Dict[str, List[str]]], Dict[str, List[str]]]:
    """核心票: 统一 E(t) 成员 (m3_v1, weight>=0.25, 成员数>=10), 每概念 Top 5."""
    nodes = snapshot_dates()
    if not nodes:
        return [], {}, {}, {}
    sets = load_member_sets(nodes)
    by_stock: Dict[str, Dict[str, List[str]]] = {}
    core_sets: Dict[str, List[str]] = {}
    by_concept: Dict[str, Dict[str, List[str]]] = {}
    for node in nodes:
        g = sets.get(node)
        if g is None or g.empty:
            by_stock[node] = {}
            by_concept[node] = {}
            continue
        per_stock: Dict[str, List[str]] = {}
        per_concept: Dict[str, List[str]] = {}
        for c, gg in g.groupby("concept_code"):
            top = gg.nlargest(TOP_K, "weight")["stock_code"].tolist()
            core_sets[f"{node}|{c}"] = top
            per_concept[str(c)] = top
            for s in top:
                per_stock.setdefault(s, []).append(str(c))
        by_stock[node] = per_stock
        by_concept[node] = per_concept
    return nodes, by_stock, core_sets, by_concept


def _core_index(nodes: List[str], by_concept: Dict[str, Dict[str, List[str]]],
                dates: List[str], backfill_first_node: bool = False) -> pd.DataFrame:
    """核心票等权组合指数: 周度换成分, 按日收益连乘, 不改价格水平.

    backfill_first_node=True 时, 早于首个周节点的日期使用首个节点的成分
    (前推口径, 仅用于扩展层训练/回测, 默认关闭)。
    """
    stocks = sorted({s for node in by_concept.values()
                     for lst in node.values() for s in lst})
    if not stocks:
        return pd.DataFrame(index=dates)
    rows = execute_query(
        """
        SELECT trade_date, stock_code, close_price
        FROM trade_stock_daily
        WHERE trade_date BETWEEN %s AND %s AND stock_code IN %s
        """,
        (dates[0], dates[-1], tuple(stocks)),
    )
    px = pd.DataFrame.from_records(rows)
    px["trade_date"] = px["trade_date"].astype(str).str[:10]
    px["stock_code"] = px["stock_code"].astype(str)
    px["close_price"] = pd.to_numeric(px["close_price"], errors="coerce")
    ret = px.pivot(index="trade_date", columns="stock_code", values="close_price") \
             .reindex(dates).pct_change()

    node_of = {}
    for d in dates:
        i = bisect.bisect_right(nodes, d)
        if i:
            node_of[d] = nodes[i - 1]
        else:
            node_of[d] = nodes[0] if (backfill_first_node and nodes) else None

    concepts = sorted({c for node in by_concept.values() for c in node})
    out = pd.DataFrame(index=dates, columns=concepts, dtype=float)
    for c in concepts:
        vals = []
        last = None
        cur: List[str] = []
        for d in dates:
            node = node_of[d]
            if node != last:
                cur = by_concept.get(node, {}).get(c, [])
                last = node
            if not cur:
                vals.append(0.0)
                continue
            rs = ret.loc[d, [s for s in cur if s in ret.columns]].dropna()
            vals.append(float(rs.mean()) if len(rs) else 0.0)
        out[c] = 1000.0 * np.cumprod(1.0 + np.asarray(vals))
    return out


def _load_limits(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date, stock_code, strict_consecutive_days
        FROM dragon_limit_up_daily
        WHERE trade_date BETWEEN %s AND %s AND strict_consecutive_days >= 1
        """,
        (start, end),
    )
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["stock_code"] = df["stock_code"].astype(str)
    df["board"] = pd.to_numeric(df["strict_consecutive_days"], errors="coerce").fillna(1)
    return df


def _build_events(nodes: List[str], by_stock: Dict[str, Dict[str, List[str]]],
                  lu: pd.DataFrame) -> pd.DataFrame:
    """按概念日累计核心票首板/连板家数."""
    recs: Dict[Tuple[str, str], Dict[str, int]] = {}
    for r in lu.itertuples():
        i = bisect.bisect_right(nodes, r.trade_date)
        if i == 0:
            continue
        node = nodes[i - 1]
        for c in by_stock.get(node, {}).get(r.stock_code, []):
            cur = recs.setdefault((r.trade_date, c), {"first_n": 0, "board_n": 0})
            if int(r.board) == 1:
                cur["first_n"] += 1
            else:
                cur["board_n"] += 1
    if not recs:
        return pd.DataFrame(columns=["trade_date", "concept_code", "first_n", "board_n"])
    df = pd.DataFrame([{"trade_date": k[0], "concept_code": k[1], **v}
                       for k, v in recs.items()])
    return df


def _flag(events: pd.DataFrame, kind: str, close_idx: Dict[str, int]) -> pd.DataFrame:
    """按事件定义打标, 并施加同概念 10 日冷却."""
    if kind == "E_core":
        m = (events["first_n"] >= 2) & (events["board_n"] == 0)
    elif kind == "E_core_3":
        m = (events["first_n"] >= 3) & (events["board_n"] == 0)
    elif kind == "E_any":
        m = events["first_n"] >= 1
    elif kind == "E_core_board":
        # 对照: 核心票 >=2 只涨停, 且其中至少一只连板
        m = (events["first_n"] + events["board_n"] >= 2) & (events["board_n"] >= 1)
    else:
        raise ValueError(kind)
    sub = events[m].sort_values(["concept_code", "trade_date"]).copy()
    keep = []
    last_code, last_pos = None, -10 ** 9
    for r in sub.itertuples():
        pos = close_idx.get(r.trade_date, -10 ** 9)
        if r.concept_code != last_code:
            last_code, last_pos = r.concept_code, -10 ** 9
        if pos - last_pos >= COOLDOWN:
            keep.append(True)
            last_pos = pos
        else:
            keep.append(False)
    sub = sub[pd.Series(keep, index=sub.index)]
    return sub[["trade_date", "concept_code", "first_n", "board_n"]]


def _attach(panel: pd.DataFrame, events: pd.DataFrame,
            close: pd.DataFrame) -> pd.DataFrame:
    """合并事件标记并附加结果指标."""
    out = panel.merge(events.assign(is_event=1),
                      on=["trade_date", "concept_code"], how="left")
    out["is_event"] = out["is_event"].fillna(0).astype(int)

    ret5 = close.shift(-5) / close - 1.0
    ret10 = close.shift(-10) / close - 1.0
    ex5 = ret5.sub(ret5.mean(axis=1), axis=0)
    ex10 = ret10.sub(ret10.mean(axis=1), axis=0)

    def _flat(frame, name):
        s = frame.stack().rename(name).reset_index()
        s.columns = ["trade_date", "concept_code", name]
        return s

    for name, frame in (("fwd5", ex5), ("fwd10", ex10)):
        out = out.merge(_flat(frame, name), on=["trade_date", "concept_code"], how="left")

    # 事件后 10 日最大回撤
    dd = []
    for r in out.itertuples():
        if r.is_event != 1 or r.concept_code not in close.columns or r.trade_date not in close.index:
            dd.append(np.nan)
            continue
        i = close.index.get_loc(r.trade_date)
        base = close.at[r.trade_date, r.concept_code]
        seg = close.iloc[i + 1:i + 11][r.concept_code].dropna()
        dd.append(float(seg.min() / base - 1) if len(seg) and base > 0 else np.nan)
    out["dd10"] = dd
    return out


def _anchor_info(close: pd.DataFrame) -> Tuple[pd.DataFrame, Dict[str, int]]:
    anchors = _anchor_table(close)
    pos = {d: i for i, d in enumerate(close.index)}
    return anchors, pos


def _attach_anchor(out: pd.DataFrame, anchors: pd.DataFrame,
                   pos: Dict[str, int]) -> pd.DataFrame:
    """事件距最近波段起点的交易日差(负值=事件早于起点)."""
    apos: Dict[str, Dict[str, int]] = {}
    peaks: Dict[str, Dict[str, int]] = {}
    for r in anchors.itertuples():
        if r.anchor_date in pos:
            apos.setdefault(r.concept_code, {})[r.anchor_date] = pos[r.anchor_date]
        if r.peak_date in pos:
            peaks.setdefault(r.concept_code, {})[r.peak_date] = pos[r.peak_date]
    dist, dur = [], []
    for r in out.itertuples():
        if r.is_event != 1 or r.trade_date not in pos or not apos.get(r.concept_code):
            dist.append(np.nan)
            dur.append(np.nan)
            continue
        p = pos[r.trade_date]
        near = min((p - a for a in apos[r.concept_code].values()), key=abs)
        dist.append(near)
        peak = min(peaks.get(r.concept_code, {}).values(),
                   key=lambda x: abs(x - p), default=None)
        dur.append(peak - p if peak is not None and peak > p else np.nan)
    out["dist_start"] = dist
    out["duration"] = dur
    return out


def _window(df: pd.DataFrame, win: Tuple[str, str]) -> pd.DataFrame:
    return df[(df["trade_date"] >= win[0]) & (df["trade_date"] <= win[1])
              & (df["is_event"] == 1)]


def _stats(sub: pd.DataFrame) -> Dict[str, Any]:
    v5 = sub["fwd5"].dropna()
    v10 = sub["fwd10"].dropna()
    dd = sub["dd10"].dropna()
    dv = sub["dist_start"].dropna()
    hist = {}
    for v in dv.astype(int):
        key = str(v) if -5 <= v <= 5 else "outside"
        hist[key] = hist.get(key, 0) + 1
    return {
        "events": int(len(sub)),
        "concepts": int(sub["concept_code"].nunique()) if len(sub) else 0,
        "fwd5_mean": round(float(v5.mean()) * 100, 2) if len(v5) else None,
        "fwd5_pos_share": round(float((v5 > 0).mean()), 4) if len(v5) else None,
        "fwd5_n": int(len(v5)),
        "fwd10_mean": round(float(v10.mean()) * 100, 2) if len(v10) else None,
        "fwd10_pos_share": round(float((v10 > 0).mean()), 4) if len(v10) else None,
        "dd10_mean": round(float(dd.mean()) * 100, 2) if len(dd) else None,
        "failure_share": round(float((v5 < -0.03).mean()), 4) if len(v5) else None,
        "duration_median": float(sub["duration"].median()) if sub["duration"].notna().any() else None,
        "dist_median": float(dv.median()) if len(dv) else None,
        "dist_abs_median": float(dv.abs().median()) if len(dv) else None,
        "dist_share_2": round(float((dv.abs() <= 2).mean()), 4) if len(dv) else None,
        "dist_hist": hist,
    }


def _buckets(sub: pd.DataFrame) -> List[Dict[str, Any]]:
    out = []
    for label, lo, hi in [("10-19", 0, 20), ("20-39", 20, 40),
                          ("40-79", 40, 80), ("80+", 80, 9999)]:
        sel = sub[(sub["member_count"] >= lo) & (sub["member_count"] < hi)]
        v = sel["fwd5"].dropna()
        out.append({
            "bucket": label, "events": int(len(sel)), "fwd5_n": int(len(v)),
            "fwd5_mean": round(float(v.mean()) * 100, 2) if len(v) else None,
        })
    return out


def _corr(panel: pd.DataFrame, other: str) -> Optional[float]:
    d = panel[["is_event", other]].dropna()
    if len(d) < 30 or d["is_event"].nunique() < 2:
        return None
    return round(float(d.corr(method="spearman").iloc[0, 1]), 4)


def _hash(df: pd.DataFrame) -> str:
    h = hashlib.md5()
    for r in df.sort_values(["trade_date", "concept_code"]).itertuples():
        h.update(f"{r.trade_date}|{r.concept_code}|{r.first_n}|{r.board_n}".encode("utf-8"))
    return h.hexdigest()


def _evaluate(out: pd.DataFrame, kind: str) -> Dict[str, Any]:
    diag = _stats(_window(out, DIAG_WIN))
    val = _stats(_window(out, VAL_WIN))
    formal = _stats(_window(out, FORMAL_WIN))
    checks = {
        "fwd5_mean": formal["fwd5_mean"] is not None and formal["fwd5_mean"] >= 0.50,
        "fwd5_pos": formal["fwd5_pos_share"] is not None and formal["fwd5_pos_share"] >= 0.55,
        "both_windows_positive": (diag["fwd5_mean"] or 0) > 0 and (val["fwd5_mean"] or 0) > 0,
        "dist_median": formal["dist_median"] is not None and formal["dist_median"] <= 3,
        "dist_share": formal["dist_share_2"] is not None and formal["dist_share_2"] >= 0.30,
        "sample": formal["events"] >= 60 and formal["concepts"] >= 25,
    }
    return {
        "diag": diag, "val": val, "formal": formal,
        "buckets": _buckets(_window(out, FORMAL_WIN)),
        "corr_unified": _corr(out[(out["trade_date"] >= FORMAL_WIN[0])
                                  & (out["trade_date"] <= FORMAL_WIN[1])], "unified_score"),
        "corr_state_score": _corr(out[(out["trade_date"] >= FORMAL_WIN[0])
                                      & (out["trade_date"] <= FORMAL_WIN[1])], "state_score"),
        "checks": checks,
    }


def evaluate_core_ignition(start: str = FORMAL_WIN[0],
                           end: str = FORMAL_WIN[1],
                           anchor_source: str = "index") -> Dict[str, Any]:
    panel = _load_panel(start, end)
    if panel.empty:
        return {"ok": False, "message": "窗口内无面板数据"}
    nodes, by_stock, core_sets, by_concept = _load_core()
    lu = _load_limits(start, end)
    close = _load_close("2026-05-01", end)

    if anchor_source == "core":
        anchor_close = _core_index(nodes, by_concept, list(close.index))
    elif anchor_source == "index":
        anchor_close = close
    else:
        return {"ok": False, "message": f"未知 anchor_source: {anchor_source}"}
    if anchor_close.empty:
        return {"ok": False, "message": "锚点价格序列为空"}
    pos = {d: i for i, d in enumerate(anchor_close.index)}

    # 可复现: 同参数构建两次
    raw1 = _build_events(nodes, by_stock, lu)
    raw2 = _build_events(nodes, by_stock, lu)
    reproducible = _hash(raw1) == _hash(raw2)

    anchors, _ = _anchor_info(anchor_close)
    out: Dict[str, Any] = {
        "ok": True, "start": start, "end": end,
        "rows": int(len(panel)), "days": int(panel["trade_date"].nunique()),
        "anchor_source": anchor_source,
        "core": {
            "version": NODE_VERSION, "top_k": TOP_K, "min_weight": MIN_WEIGHT,
            "nodes": len(nodes), "concepts_with_core": len({k.split("|")[1] for k in core_sets}),
            "reproducible": reproducible,
        },
        "events": {}, "passed": False, "passed_items": [],
        "note": "标签验证; 5 日超额为主, 10 日与回撤仅报告",
    }
    for kind in EVENT_KINDS:
        ev = _flag(raw1, kind, pos)
        merged = _attach(panel, ev, close)
        merged = _attach_anchor(merged, anchors, pos)
        res = _evaluate(merged, kind)
        res["checks"]["reproducible"] = reproducible
        res["passed"] = all(res["checks"].values())
        res["failed_checks"] = [k for k, v in res["checks"].items() if not v]
        out["events"][kind] = res

    passed = [k for k in EVENT_KINDS if out["events"][k]["passed"]]
    out["passed"] = bool(passed)
    out["passed_items"] = passed
    return out
