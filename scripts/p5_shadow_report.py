# -*- coding: utf-8 -*-
"""P5 影子验收日报: 三套口径在同一窗口上的可比指标.

输出四段, 全部只读:
A 状态层   覆盖度 / 切换率 / 平均停留 (hmm11 vs state_v2)
B Q2 次日   top1 命中率 / 命中概率均值 / log-loss (hmm11 vs B1 结构头)
C Q3b/Q4b   预测均值 vs 实际第 3 日走高·走低频率 (校准)
D Q5c       预测均值 vs 实际 3 日内 burst 频率 + top10% 命中

用法::

    python scripts/p5_shadow_report.py --start 2026-10-27 --end 2026-11-26
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from typing import Any, Dict, List

import numpy as np
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from services.rotation.rotation_core import execute_query  # noqa: E402
from services.rotation_state.state_roles import (  # noqa: E402
    HMM_LADDER, HMM_RANK, HMM_UP, HMM_WEAK)
from services.rotation_state.stage_hmm import (  # noqa: E402
    STAGE_KEYS as _K, STAGE_LABELS as _L)

HMM_KEYS = sorted(HMM_LADDER, key=lambda s: HMM_RANK[s])
# state_name_stable 存中文名, 计算强弱序前要先折回英文键
CN2KEY = {_L[k]: _K[k] for k in _K}


def _df(sql: str, params: tuple) -> pd.DataFrame:
    return pd.DataFrame(execute_query(sql, params))


def _norm(df: pd.DataFrame) -> pd.DataFrame:
    """统一 trade_date 为字符串、档位为英文键."""
    d = df.copy()
    d["trade_date"] = d["trade_date"].astype(str).str.slice(0, 10)
    d["s"] = d["s"].map(lambda x: CN2KEY.get(x, x))
    return d


def _rank(s: Any) -> float:
    return float(HMM_RANK.get(s, np.nan))


def _load_hmm(start: str, end: str) -> pd.DataFrame:
    return _df(
        "SELECT trade_date, entity_key, state_name_stable AS s, state_days "
        "FROM trade_rotation_state_hmm WHERE entity_type='concept' "
        "AND trade_date BETWEEN %s AND %s", (start, end))


def _load_v2(start: str, end: str) -> pd.DataFrame:
    return _df(
        "SELECT trade_date, entity_key, stage AS s, stage_days AS state_days "
        "FROM trade_rotation_state_stage_v2 "
        "WHERE state_version='state_v2' AND entity_type='concept' "
        "AND trade_date BETWEEN %s AND %s", (start, end))


def _shift(df: pd.DataFrame, col: str, k: int) -> pd.Series:
    df = df.sort_values(["entity_key", "trade_date"]).copy()
    df[col] = df.groupby("entity_key")[col].shift(-k)
    return df.set_index(["trade_date", "entity_key"])[col]


def section_a(hmm: pd.DataFrame, v2: pd.DataFrame) -> Dict[str, Any]:
    def stats(df: pd.DataFrame, name: str) -> Dict[str, Any]:
        d = df.copy()
        d["trade_date"] = d["trade_date"].astype(str)
        per_day = d.groupby("trade_date")["s"].nunique()
        share = d.groupby("s").size() / len(d)
        unknown = float(share.get("unknown", 0.0))
        prev = d.sort_values(["entity_key", "trade_date"]).copy()
        prev["ps"] = prev.groupby("entity_key")["s"].shift(1)
        flip = float((prev["ps"].notna() & (prev["ps"] != prev["s"])).mean())
        days = (pd.to_numeric(d["state_days"], errors="coerce")
                if "state_days" in d.columns else None)
        dwell = (float(days.median())
                 if days is not None and bool(days.notna().any()) else None)
        return {"口径": name, "行数": len(d), "日数": int(d["trade_date"].nunique()),
                "覆盖概念": int(d["entity_key"].nunique()),
                "unknown占比": round(unknown, 4),
                "换档率": round(flip, 4),
                "停留中位": None if dwell is None else round(dwell, 2),
                "最大单档占比": round(float(share.max()), 4),
                "头三档": " / ".join("%s %.1f%%" % (k, v * 100)
                                     for k, v in share.sort_values(ascending=False).head(3).items())}
    return {"hmm11": stats(hmm, "hmm11"), "state_v2": stats(v2, "state_v2")}


def section_b(start: str, end: str, hmm: pd.DataFrame,
              v2: pd.DataFrame) -> Dict[str, Any]:
    """Q2 次日: 卡片 p_next1_hmm(top1) vs 实际次日档位; b1 用 6 档定宽列对齐次日六档."""
    rows = _df(
        "SELECT c.trade_date, c.concept_code, c.p_next1_hmm, c.p_next1_advance, "
        "c.p_next1_ferment, c.p_next1_climax, c.p_next1_ebb, c.p_next1_diverge, "
        "c.p_next1_ice "
        "FROM rotation_state_card_daily c WHERE c.trade_date BETWEEN %s AND %s",
        (start, end))
    rows["trade_date"] = rows["trade_date"].astype(str).str.slice(0, 10)
    nxt = hmm.sort_values(["entity_key", "trade_date"]).copy()
    nxt["next_s"] = nxt.groupby("entity_key")["s"].shift(-1)
    nxt = nxt.set_index(["trade_date", "entity_key"])["next_s"]
    n6 = v2.sort_values(["entity_key", "trade_date"]).copy()
    n6["next_s"] = n6.groupby("entity_key")["s"].shift(-1)
    n6 = n6.set_index(["trade_date", "entity_key"])["next_s"]
    rows["next_s"] = [nxt.get((d, c)) for d, c in
                      zip(rows["trade_date"], rows["concept_code"])]
    rows["next_six"] = [n6.get((d, c)) for d, c in
                        zip(rows["trade_date"], rows["concept_code"])]

    hit = tot = 0
    p_act: List[float] = []
    ll: List[float] = []
    b1_hit = b1_tot = 0
    for r in rows.itertuples():
        ns = r.next_s
        if not isinstance(ns, str) or not ns:
            continue
        dist = r.p_next1_hmm
        if isinstance(dist, str):
            dist = json.loads(dist)
        if not isinstance(dist, dict) or not dist:
            continue
        tot += 1
        top = max(dist, key=lambda k: dist[k])
        hit += int(top == ns)
        pa = float(dist.get(ns, 0.0))
        p_act.append(pa)
        ll.append(-math.log(max(pa, 1e-6)))
        six = {"advance": r.p_next1_advance, "ferment": r.p_next1_ferment,
               "climax": r.p_next1_climax, "ebb": r.p_next1_ebb,
               "diverge": r.p_next1_diverge, "ice": r.p_next1_ice}
        ns6 = r.next_six
        if isinstance(ns6, str) and all(v is not None for v in six.values()):
            b1_tot += 1
            b1_hit += int(max(six, key=lambda k: six[k]) == ns6)
    return {"口径": "Q2 次日分布", "样本": tot,
            "hmm_top1命中": round(hit / tot, 4) if tot else None,
            "hmm命中概率均值": round(float(np.mean(p_act)), 4) if p_act else None,
            "hmm_logloss": round(float(np.mean(ll)), 4) if ll else None,
            "b1样本": b1_tot,
            "b1_top1命中": round(b1_hit / b1_tot, 4) if b1_tot else None,
            "说明": ("hmm 用次日 state_name_stable, b1 用次日 state_v2 stage; "
                     "两者目标集不同, 命中率不可直接比较")}


def section_c(start: str, end: str, hmm: pd.DataFrame) -> Dict[str, Any]:
    """Q3b/Q4b 校准: 影子信号(第 3 日语义) vs 实际第 3 日严格走高·走低."""
    h = hmm.copy()
    h["r"] = h["s"].map(_rank)
    h = h.sort_values(["entity_key", "trade_date"]).copy()
    h["r3"] = h.groupby("entity_key")["r"].shift(-3)
    h["s3"] = h.groupby("entity_key")["s"].shift(-3)
    # 与 state_roles 完全一致的定义
    h["up3"] = [(1.0 if (isinstance(s3, str) and s3 in HMM_UP and r3 > r0)
                 else 0.0) for s3, r3, r0 in zip(h["s3"], h["r3"], h["r"])]
    h["dn3"] = [(1.0 if (isinstance(s3, str) and s3 in HMM_WEAK and r3 < r0)
                 else 0.0) for s3, r3, r0 in zip(h["s3"], h["r3"], h["r"])]
    h["ok3"] = h["s3"].notna()
    truth = h.set_index(["trade_date", "entity_key"])[["up3", "dn3", "ok3"]]

    sig = _df(
        "SELECT trade_date, entity_code, signal_key, value FROM "
        "rotation_signal_daily_hmm11 WHERE trade_date BETWEEN %s AND %s "
        "AND signal_key IN ('q3b_n3_start','q4b_n3_ebb')", (start, end))
    sig["trade_date"] = sig["trade_date"].astype(str).str.slice(0, 10)
    out: Dict[str, Any] = {}
    for key, col in (("q3b_n3_start", "up3"), ("q4b_n3_ebb", "dn3")):
        s = sig[sig["signal_key"] == key].copy()
        if s.empty:
            out[key] = {"样本": 0}
            continue
        s["actual"] = [truth[col].get((d, c), np.nan) for d, c in
                       zip(s["trade_date"], s["entity_code"])]
        s["ok3"] = [truth["ok3"].get((d, c), np.nan) for d, c in
                    zip(s["trade_date"], s["entity_code"])]
        s = s[s["actual"].notna() & (s["ok3"] == 1.0)]
        s["value"] = pd.to_numeric(s["value"], errors="coerce")
        s = s[s["value"].notna()]
        hi = s[s["value"] >= s["value"].quantile(0.8)]
        lo = s[s["value"] <= s["value"].quantile(0.2)]
        out[key] = {"样本": len(s),
                    "覆盖(概念·日)": int(s.groupby("trade_date").size().shape[0]),
                    "预测均值": round(float(s["value"].mean()), 4),
                    "实际频率": round(float(s["actual"].mean()), 4),
                    "前20%预测的实际频率": round(float(hi["actual"].mean()), 4) if len(hi) else None,
                    "后20%预测的实际频率": round(float(lo["actual"].mean()), 4) if len(lo) else None}
    return out


def section_d(start: str, end: str) -> Dict[str, Any]:
    try:
        df = _df(
            "SELECT s.trade_date::text AS d, s.entity_code, s.value, "
            "  (SELECT 1 FROM rotation_signal_daily b "
            "     WHERE b.signal_key = 'q5b_rule_day_strength' "
            "       AND b.entity_code = s.entity_code AND b.value_text = 'burst' "
            "       AND b.trade_date > s.trade_date "
            "       AND b.trade_date <= s.trade_date + 3 LIMIT 1) AS burst3 "
            "FROM rotation_signal_daily s "
            "WHERE s.signal_key = 'q5c_hmm_ml_burst_3d' "
            "AND s.trade_date BETWEEN %s AND %s", (start, end))
    except Exception as exc:  # noqa: BLE001
        return {"skip": "q5c 影子信号不可用: %s" % exc}
    if df.empty:
        return {"样本": 0}
    df["burst3"] = pd.to_numeric(df["burst3"], errors="coerce").fillna(0.0)
    df["value"] = pd.to_numeric(df["value"], errors="coerce")
    df = df[df["value"].notna() & df["burst3"].notna()]
    if df.empty:
        return {"样本": 0}
    hi = df[df["value"] >= df["value"].quantile(0.9)]
    return {"样本": len(df), "预测均值": round(float(df["value"].mean()), 4),
            "实际爆发率": round(float(df["burst3"].mean()), 4),
            "top10%命中": round(float(hi["burst3"].mean()), 4) if len(hi) else None,
            "top10%lift": round(float(hi["burst3"].mean() / df["burst3"].mean()), 2)
            if len(hi) and df["burst3"].mean() else None}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2026-10-27")
    ap.add_argument("--end", default="2026-11-26")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    hmm = _load_hmm(args.start, args.end)
    v2 = _load_v2(args.start, args.end)
    hmm, v2 = _norm(hmm), _norm(v2)
    out = {"window": [args.start, args.end],
           "A_状态层": section_a(hmm, v2),
           "B_Q2次日": section_b(args.start, args.end, hmm, v2),
           "C_Q3b_Q4b": section_c(args.start, args.end, hmm),
           "D_Q5c": section_d(args.start, args.end)}
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
