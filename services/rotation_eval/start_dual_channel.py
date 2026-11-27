# -*- coding: utf-8 -*-
"""R3.6 启动双通道: A 领先通道 / B 确认通道.

锚点(civ2 波段切点)只在评估中使用, 不写生产表、不写事件表。
A: 锚点前 1-3 日是否提前看见; B: 锚点后 0-2 日是否确认且仍有剩余空间。
"""
from __future__ import annotations

from datetime import date as _date
from datetime import timedelta
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from services.rotation.rotation_core import execute_query
from services.rotation.table_router import rotation_table, state_table
from .event_eval import _load_close

DIAG_WIN = ("2026-08-03", "2026-09-15")
VAL_WIN = ("2026-09-16", "2026-10-30")
FORMAL_WIN = ("2026-08-03", "2026-10-30")

MIN_MEMBERS = 10
L_TRIGGER = 0.80          # 领先分触发阈值(约当日截面前 20%)
COOLDOWN_DAYS = 5         # 同概念重复触发冷却
REVERSAL = 0.04           # 波段反转阈值
MIN_AMP = 0.06            # 最小波段幅度
MIN_LEG = 3               # 最短波段长度
MIN_SIZE_N = 5            # 规模桶最少样本
BUCKET_LABELS = ["10-19", "20-39", "40-79", "80+"]

LEAD_NAMES = ("L1", "L2", "L3")


def _rank(df: pd.DataFrame, col: str) -> pd.Series:
    """按日截面分位, 缺失按 0.5 中性."""
    return df.groupby("trade_date")[col].rank(pct=True).fillna(0.5)


def _load_panel(start: str, end: str) -> pd.DataFrame:
    """读取状态表与轮动表; 预留 20 日缓冲用于 3 日变化与新鲜度."""
    y, m, d = (int(x) for x in start.split("-"))
    buffer_start = (_date(y, m, d) - timedelta(days=30)).isoformat()
    rows = execute_query(
        f"""
        SELECT s.trade_date, s.entity_key AS concept_code, s.entity_name,
               s.member_count, s.limit_up_count, s.new_first_board,
               s.highest_board, s.promotion_rate, s.break_count,
               s.breadth_up_ratio, s.breadth_ma20_ratio, s.crowding_pct,
               s.state_score,
               r.unified_score
        FROM {state_table()} s
        JOIN {rotation_table()} r
          ON r.trade_date = s.trade_date AND r.concept_code = s.entity_key
        WHERE s.entity_type = 'concept'
          AND s.trade_date >= %s AND s.trade_date <= %s
        ORDER BY s.entity_key, s.trade_date
        """,
        (buffer_start, end),
    )
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    num = ["member_count", "limit_up_count", "new_first_board",
           "highest_board", "promotion_rate", "break_count",
           "breadth_up_ratio", "breadth_ma20_ratio", "crowding_pct",
           "state_score", "unified_score"]
    for c in num:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.sort_values(["concept_code", "trade_date"]).reset_index(drop=True)
    g = df.groupby("concept_code", sort=False)
    df["nf_chg3"] = df["new_first_board"] - g["new_first_board"].shift(3)
    df["breadth_chg3"] = df["breadth_up_ratio"] - g["breadth_up_ratio"].shift(3)
    df["days_since_ignite"] = _days_since_ignite(df)
    df = df[(df["trade_date"] >= start)
            & (df["member_count"] >= MIN_MEMBERS)].reset_index(drop=True)
    return df


def _days_since_ignite(df: pd.DataFrame) -> pd.Series:
    """最近一次有成分股首板的日期距今天数, 无首板记 99."""
    out = np.full(len(df), 99, dtype=float)
    codes = df["concept_code"].values
    flags = (df["new_first_board"].fillna(0).values > 0)
    start = 0
    for i in range(1, len(df) + 1):
        if i == len(df) or codes[i] != codes[start]:
            seg = flags[start:i]
            last = -1
            for j, f in enumerate(seg):
                if f:
                    last = j
                out[start + j] = (j - last) if last >= 0 else 99.0
            start = i
    return pd.Series(out, index=df.index)


def _zigzag_anchors(close: np.ndarray) -> List[Tuple[int, int, bool]]:
    """上行波段 (低点, 高点, 是否未封闭); 反转 4%, 幅度 >=6%, 长度 >=3."""
    n = len(close)
    if n <= MIN_LEG:
        return []
    direction = -1  # -1 下行, 1 上行
    ext = 0
    low = 0
    legs: List[Tuple[int, int, bool]] = []
    for i in range(1, n):
        p = close[i]
        if not np.isfinite(p) or not np.isfinite(close[ext]):
            continue
        if direction == -1:
            if p < close[ext]:
                ext = i
            elif p >= close[ext] * (1 + REVERSAL):
                low = ext
                direction = 1
                ext = i
        else:
            if p > close[ext]:
                ext = i
            elif p <= close[ext] * (1 - REVERSAL):
                legs.append((low, ext, False))
                direction = -1
                ext = i
    # 数据末日仍未反转的波段: 已达最小幅度则按未封闭纳入, 避免尾部右删失
    if direction == 1:
        legs.append((low, n - 1, True))
    out: List[Tuple[int, int, bool]] = []
    for low, high, provisional in legs:
        if high - low < MIN_LEG:
            continue
        if close[low] <= 0 or close[high] <= 0:
            continue
        if close[high] / close[low] - 1 < MIN_AMP:
            continue
        out.append((low, high, provisional))
    return out


def _anchor_table(close: pd.DataFrame) -> pd.DataFrame:
    """按概念生成锚点表; 未封闭波段同样纳入(标记 provisional)."""
    recs: List[Dict[str, Any]] = []
    for code in close.columns:
        series = close[code].dropna()
        if len(series) <= MIN_LEG:
            continue
        arr = series.values.astype(float)
        dates = list(series.index)
        for low, high, provisional in _zigzag_anchors(arr):
            recs.append({
                "concept_code": code,
                "anchor_date": dates[low],
                "peak_date": dates[high],
                "amp": round(float(arr[high] / arr[low] - 1), 4) if arr[low] > 0 else None,
                "leg_days": int(high - low),
                "provisional": bool(provisional),
            })
    return pd.DataFrame.from_records(recs)


def _attach_market(panel: pd.DataFrame, start: str, end: str) -> pd.DataFrame:
    """附加未来 5 日超额、近 1/3/5 日超额、距 20 日高点回撤."""
    buf = (pd.Timestamp(start) - pd.Timedelta(days=90)).strftime("%Y-%m-%d")
    close = _load_close(buf, end)
    if close.empty:
        return panel
    ret5f = close.shift(-5) / close - 1.0
    exf5 = ret5f.sub(ret5f.mean(axis=1), axis=0)
    ret1 = close / close.shift(1) - 1.0
    ex1 = ret1.sub(ret1.mean(axis=1), axis=0)
    ret3 = close / close.shift(3) - 1.0
    ex3 = ret3.sub(ret3.mean(axis=1), axis=0)
    ret5p = close / close.shift(5) - 1.0
    dd20 = close / close.rolling(20, min_periods=5).max() - 1.0

    def _flat(frame: pd.DataFrame, name: str) -> pd.DataFrame:
        s = frame.stack().rename(name).reset_index()
        s.columns = ["trade_date", "concept_code", name]
        return s

    out = panel.copy()
    for name, frame in (("fwd5", exf5), ("ex1", ex1), ("ex3", ex3),
                        ("ret5p", ret5p), ("dd20", dd20)):
        out = out.merge(_flat(frame, name), on=["trade_date", "concept_code"], how="left")
    return out


def _scores(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    share = out["new_first_board"] / out["limit_up_count"].clip(lower=1)
    out["first_board_share"] = share
    out["L1"] = (_rank(out, "new_first_board")
                 + _rank(out, "first_board_share")
                 + _rank(out, "highest_board")
                 + _rank(out.assign(_neg_break=-out["break_count"].fillna(0)), "_neg_break")) / 4
    out["L2"] = (_rank(out.assign(_neg_age=-out["days_since_ignite"]), "_neg_age")
                 + _rank(out, "nf_chg3")
                 + _rank(out, "promotion_rate")) / 3
    out["L3"] = (_rank(out, "breadth_chg3")
                 + _rank(out, "breadth_up_ratio")
                 + _rank(out.assign(_neg_ma20=-out["breadth_ma20_ratio"]), "_neg_ma20")) / 3

    k1 = (out["ex3"] >= 0.03) & (out["ex1"] > 0)
    k2 = ((out["breadth_up_ratio"] >= 0.55)
          & (out["breadth_chg3"] > 0)
          & (out["limit_up_count"] >= 2))
    k3 = ((out["ret5p"] < 0.15)
          & (out["crowding_pct"].fillna(0.5) < 0.85)
          & (out["dd20"] >= -0.03))
    out["K1"] = k1.fillna(False)
    out["K2"] = k2.fillna(False)
    out["K3"] = k3.fillna(False)
    out["K"] = (out["K1"] & out["K2"] & out["K3"])
    return out


def _cooldown(df: pd.DataFrame, col: str, thresh: Optional[float] = None,
              cooldown: int = COOLDOWN_DAYS) -> pd.DataFrame:
    """同概念触发冷却: 保留首次与冷却期后首次."""
    sub = df.sort_values(["concept_code", "trade_date"]).copy()
    flag = sub[col] >= thresh if thresh is not None else sub[col].astype(bool)
    keep = np.zeros(len(sub), dtype=bool)
    codes = sub["concept_code"].values
    last = -10 ** 9
    prev = None
    for i in range(len(sub)):
        c = codes[i]
        if c != prev:
            last = -10 ** 9
            prev = c
        if flag.iloc[i] and (i - last) >= cooldown:
            keep[i] = True
            last = i
    return sub[keep]


def _window(df: pd.DataFrame, win: Tuple[str, str]) -> pd.DataFrame:
    return df[(df["trade_date"] >= win[0]) & (df["trade_date"] <= win[1])]


def _with_pos(df: pd.DataFrame) -> pd.DataFrame:
    out = df.sort_values(["concept_code", "trade_date"]).copy()
    out["pos"] = out.groupby("concept_code").cumcount()
    return out


def _pos_map(df: pd.DataFrame) -> Dict[str, Dict[str, int]]:
    return {c: dict(zip(g["trade_date"], g["pos"]))
            for c, g in df.groupby("concept_code")}


def _lead_metrics(sub: pd.DataFrame, col: str, anchors: pd.DataFrame,
                  pos_by_code: Dict[str, Dict[str, int]]) -> Dict[str, Any]:
    """领先通道: 触发后 1-3 日出现锚点视为命中."""
    trig = _cooldown(sub, col, L_TRIGGER)
    anchor_pos = {}
    for r in anchors.itertuples():
        p = pos_by_code.get(r.concept_code, {}).get(r.anchor_date)
        if p is not None:
            anchor_pos.setdefault(r.concept_code, set()).add(p)
    trig_pos = {}
    for r in trig.itertuples():
        trig_pos.setdefault(r.concept_code, set()).add(r.pos)
    hits = 0
    leads: List[int] = []
    for r in trig.itertuples():
        aset = anchor_pos.get(r.concept_code, set())
        hit = [p - r.pos for p in (r.pos + 1, r.pos + 2, r.pos + 3) if p in aset]
        if hit:
            hits += 1
            leads.append(int(hit[0]))
    covered = 0
    for r in anchors.itertuples():
        p = pos_by_code.get(r.concept_code, {}).get(r.anchor_date)
        if p is None:
            continue
        tset = trig_pos.get(r.concept_code, set())
        if any((p - k) in tset for k in (1, 2, 3)):
            covered += 1
    n_trig, n_anchor = int(len(trig)), int(len(anchors))
    vals = trig["fwd5"].dropna()
    return {
        "triggers": n_trig,
        "lead_hits": hits,
        "lead_rate": round(hits / n_trig, 4) if n_trig else None,
        "false_rate": round(1 - hits / n_trig, 4) if n_trig else None,
        "anchors": n_anchor,
        "covered_anchors": covered,
        "coverage": round(covered / n_anchor, 4) if n_anchor else None,
        "lead_days_median": int(np.median(leads)) if leads else None,
        "fwd5_mean": round(float(vals.mean()) * 100, 2) if len(vals) else None,
        "fwd5_n": int(len(vals)),
        "random": _random_baseline(sub, anchors, pos_by_code, trig, 3),
    }


def _confirm_metrics(sub: pd.DataFrame, anchors: pd.DataFrame,
                     pos_by_code: Dict[str, Dict[str, int]]) -> Dict[str, Any]:
    """确认通道: 锚点后 0-2 日出现 K 触发视为确认."""
    trig = _cooldown(sub, "K")
    anchor_pos = {}
    for r in anchors.itertuples():
        p = pos_by_code.get(r.concept_code, {}).get(r.anchor_date)
        if p is not None:
            anchor_pos.setdefault(r.concept_code, set()).add(p)
    trig_pos = {}
    for r in trig.itertuples():
        trig_pos.setdefault(r.concept_code, set()).add(r.pos)
    confirmed = 0
    delays: List[int] = []
    for r in anchors.itertuples():
        p = pos_by_code.get(r.concept_code, {}).get(r.anchor_date)
        if p is None:
            continue
        tset = trig_pos.get(r.concept_code, set())
        for k in (0, 1, 2):
            if (p + k) in tset:
                confirmed += 1
                delays.append(k)
                break
    n_trig, n_anchor = int(len(trig)), int(len(anchors))
    vals = trig["fwd5"].dropna()
    neg = int((vals < 0).sum())
    buckets = []
    for label, lo, hi in [("10-19", 0, 20), ("20-39", 20, 40),
                          ("40-79", 40, 80), ("80+", 80, 9999)]:
        sel = trig[(trig["member_count"] >= lo) & (trig["member_count"] < hi)]
        v = sel["fwd5"].dropna()
        buckets.append({
            "bucket": label,
            "triggers": int(len(sel)),
            "fwd5_n": int(len(v)),
            "fwd5_mean": round(float(v.mean()) * 100, 2) if len(v) else None,
        })
    return {
        "triggers": n_trig,
        "anchors": n_anchor,
        "confirmed_anchors": confirmed,
        "confirm_rate": round(confirmed / n_anchor, 4) if n_anchor else None,
        "delay_median": int(np.median(delays)) if delays else None,
        "remaining_mean": round(float(vals.mean()) * 100, 2) if len(vals) else None,
        "remaining_n": int(len(vals)),
        "false_rate": round(neg / len(vals), 4) if len(vals) else None,
        "buckets": buckets,
        "random": _random_baseline(sub, anchors, pos_by_code, trig, 3),
    }


def _random_baseline(sub: pd.DataFrame, anchors: pd.DataFrame,
                     pos_by_code: Dict[str, Dict[str, int]],
                     trig: pd.DataFrame, days: int = 3) -> Dict[str, Any]:
    """同概念、同窗口内随机触发时的期望命中率, 用于判断信号是否只是巧合."""
    n_days = sub.groupby("concept_code").size().to_dict()
    n_trig = trig.groupby("concept_code").size().to_dict()
    valid = anchors[anchors.apply(
        lambda r: pos_by_code.get(r["concept_code"], {}).get(r["anchor_date"]) is not None,
        axis=1)]
    n_anc = valid.groupby("concept_code").size().to_dict()
    n_anchor = int(sum(n_anc.values()))
    if not n_anchor:
        return {"coverage": None, "rate": None}
    exp_cov = 0.0
    for c, k in n_anc.items():
        d = n_days.get(c, 0)
        t = n_trig.get(c, 0)
        if d <= 0:
            continue
        p = min(1.0, days / d)
        exp_cov += k * (1 - (1 - p) ** t) if t > 0 else 0.0
    den = int(sum(n_trig.values()))
    num = sum(t * min(1.0, days * n_anc.get(c, 0) / d)
              for c, t in n_trig.items() if (d := n_days.get(c, 0)) > 0)
    return {
        "coverage": round(exp_cov / n_anchor, 4),
        "rate": round(num / den, 4) if den else None,
    }


def _corr(sub: pd.DataFrame, col: str, other: str = "unified_score") -> Optional[float]:
    d = sub[[col, other]].dropna()
    if len(d) < 30:
        return None
    return round(float(d.corr(method="spearman").iloc[0, 1]), 4)


def _corr_flag(sub: pd.DataFrame, col: str, other: str = "unified_score") -> Optional[float]:
    d = sub[[col, other]].dropna()
    if len(d) < 30 or d[col].nunique() < 2:
        return None
    return round(float(d.corr(method="spearman").iloc[0, 1]), 4)


def evaluate_start_dual(start: str = FORMAL_WIN[0],
                        end: str = FORMAL_WIN[1]) -> Dict[str, Any]:
    panel = _load_panel(start, end)
    if panel.empty:
        return {"ok": False, "message": "窗口内无面板数据"}
    base = _with_pos(_attach_market(panel, start, end))
    scored = _scores(base)
    anchors_all = _anchor_table(_load_close(
        (pd.Timestamp(start) - pd.Timedelta(days=90)).strftime("%Y-%m-%d"), end))
    pos_by_code = _pos_map(base)

    anchors = []
    for win in (DIAG_WIN, VAL_WIN):
        a = anchors_all[(anchors_all["anchor_date"] >= win[0])
                        & (anchors_all["anchor_date"] <= win[1])]
        anchors.append(a)

    out: Dict[str, Any] = {
        "ok": True, "start": start, "end": end,
        "rows": int(len(scored)),
        "dates": int(scored["trade_date"].nunique()),
        "anchors_total": int(len(anchors_all)),
        "anchors_provisional": int(anchors_all["provisional"].sum()) if len(anchors_all) else 0,
        "diag_window": list(DIAG_WIN), "val_window": list(VAL_WIN),
        "lead": {}, "confirm": {},
        "note": "锚点仅评估用; 未来 5 日截面超额为主指标",
    }
    for name in LEAD_NAMES:
        diag = _lead_metrics(_window(scored, DIAG_WIN), name, anchors[0], pos_by_code)
        val = _lead_metrics(_window(scored, VAL_WIN), name, anchors[1], pos_by_code)
        corr_u = _corr(_window(scored, FORMAL_WIN), name)
        corr_s = _corr(_window(scored, FORMAL_WIN), name, "state_score")
        checks = {
            "diag_lead_rate": diag["lead_rate"] is not None and diag["lead_rate"] >= 0.30,
            "val_lead_rate": val["lead_rate"] is not None and val["lead_rate"] >= 0.30,
            "diag_false_rate": diag["false_rate"] is not None and diag["false_rate"] <= 0.40,
            "val_false_rate": val["false_rate"] is not None and val["false_rate"] <= 0.40,
            "diag_coverage": diag["coverage"] is not None and diag["coverage"] >= 0.25,
            "val_coverage": val["coverage"] is not None and val["coverage"] >= 0.25,
            "diag_fwd5_pos": diag["fwd5_mean"] is not None and diag["fwd5_mean"] > 0,
            "val_fwd5_pos": val["fwd5_mean"] is not None and val["fwd5_mean"] > 0,
            "corr_under_07": (corr_u is not None and abs(corr_u) < 0.70
                              and corr_s is not None and abs(corr_s) < 0.70),
        }
        out["lead"][name] = {
            "diag": diag, "val": val,
            "corr_unified": corr_u, "corr_state_score": corr_s,
            "checks": checks, "passed": all(checks.values()),
            "failed_checks": [k for k, v in checks.items() if not v],
        }

    kdiag = _confirm_metrics(_window(scored, DIAG_WIN), anchors[0], pos_by_code)
    kval = _confirm_metrics(_window(scored, VAL_WIN), anchors[1], pos_by_code)
    corr_k = _corr_flag(_window(scored, FORMAL_WIN), "K")
    corr_ks = _corr_flag(_window(scored, FORMAL_WIN), "K", "state_score")
    formal_anchors = pd.concat([anchors[0], anchors[1]], ignore_index=True)
    bucket_dir = all(b["fwd5_mean"] is not None and b["fwd5_mean"] > 0
                     for b in _confirm_metrics(_window(scored, FORMAL_WIN),
                                               formal_anchors, pos_by_code)["buckets"]
                     if b["fwd5_n"] >= MIN_SIZE_N)
    checks = {
        "diag_confirm_rate": kdiag["confirm_rate"] is not None and kdiag["confirm_rate"] >= 0.50,
        "val_confirm_rate": kval["confirm_rate"] is not None and kval["confirm_rate"] >= 0.50,
        "diag_delay": kdiag["delay_median"] is not None and kdiag["delay_median"] <= 1,
        "val_delay": kval["delay_median"] is not None and kval["delay_median"] <= 1,
        "diag_remaining": kdiag["remaining_mean"] is not None and kdiag["remaining_mean"] >= 2.0,
        "val_remaining": kval["remaining_mean"] is not None and kval["remaining_mean"] >= 2.0,
        "diag_false_rate": kdiag["false_rate"] is not None and kdiag["false_rate"] <= 0.30,
        "val_false_rate": kval["false_rate"] is not None and kval["false_rate"] <= 0.30,
        "bucket_direction": bucket_dir,
        "corr_under_07": (corr_k is not None and abs(corr_k) < 0.70
                          and corr_ks is not None and abs(corr_ks) < 0.70),
    }
    out["confirm"] = {
        "diag": kdiag, "val": kval,
        "corr_unified": corr_k, "corr_state_score": corr_ks,
        "checks": checks, "passed": all(checks.values()),
        "failed_checks": [k for k, v in checks.items() if not v],
    }

    passed_items = [f"lead:{k}" for k, v in out["lead"].items() if v["passed"]]
    if out["confirm"]["passed"]:
        passed_items.append("confirm:K")
    out["passed"] = bool(passed_items)
    out["passed_items"] = passed_items
    return out
