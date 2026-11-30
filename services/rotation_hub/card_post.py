# -*- coding: utf-8 -*-
"""状态卡后处理: 截面证据(Q3a XSEC) + 截面排名(Q3a/Q7) + Q7 规则复核。

从 ``state_card.compute_day`` 尾部抽出(2026-11-30)。
输入: 当日 rows(含 concept_code/_signals/strength_pct/p_burst_3d)、parts、score_map。
输出: 同一 rows, 每行追加若干 experimental 信号。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

import pandas as pd

Q7_WEIGHTS = {"strength_pct": 0.50, "burst_3d": 0.30, "risk_inv": 0.20}


def post_process(rows: List[Dict[str, Any]], parts: Dict[str, Any],
                 score_map: Dict[str, Dict[str, Any]]) -> List[Dict[str, Any]]:
    # Q3a × XSEC: 当日启动候选分的截面分位 (连续量, 非二值)
    # 11 档下主口径证据只有 HMM 字段, v5_s/accel_s 仍在 state_v2 证据里
    # (v2_evidence_aux), 用它补, 否则整列会变成 None(2026-11-27 修)。
    def _xsec_ev(r: Dict[str, Any]) -> Dict[str, Any]:
        ev = r.get("v2_evidence")
        if not isinstance(ev, dict) or ev.get("v5_s") is None:
            ev = r.get("v2_evidence_aux")
        return ev if isinstance(ev, dict) else {}

    xdf = pd.DataFrame.from_records([
        {"code": str(r["concept_code"]),
         "v5_s": _xsec_ev(r).get("v5_s"),
         "accel_s": _xsec_ev(r).get("accel_s"),
         "breadth": _xsec_ev(r).get("breadth_up_ratio"),
         "ppos": _xsec_ev(r).get("ppos")}
        for r in parts["state"]
        if _xsec_ev(r)
    ])
    xs_map: Dict[str, float] = {}
    if not xdf.empty:
        for c in ("v5_s", "accel_s", "breadth", "ppos"):
            xdf[c] = pd.to_numeric(xdf[c], errors="coerce")
        xdf = xdf.dropna(subset=["v5_s", "accel_s", "breadth", "ppos"])
        if not xdf.empty:
            for c in ("v5_s", "accel_s", "breadth", "ppos"):
                xdf[c + "_rk"] = xdf[c].rank(pct=True)
            xdf["raw"] = (0.30 * (1.0 - xdf["ppos_rk"]) + 0.25 * xdf["v5_s_rk"]
                          + 0.20 * xdf["accel_s_rk"] + 0.25 * xdf["breadth_rk"])
            xdf["score"] = xdf["raw"].rank(pct=True)
            xs_map = dict(zip(xdf["code"], xdf["score"]))
    for r in rows:
        v = xs_map.get(str(r["concept_code"]))
        r["_signals"].append({
            "signal_key": "q3a_xsec_start",
            "value": None if v is None else round(float(v), 4),
            "status": "experimental" if v is not None else "unavailable",
            "evidence": {"formula": "0.30*(1-位置)+0.25*平滑速度+0.20*加速度+0.25*广度"},
        })

    # Q3a × XSEC / Q7 × XSEC: 当日截面分位, 需全市场算完再统一排名
    for base, out_key in (("q3a_rule_now", "q3a_xsec_ignition"),
                          ("q7_rule_composite", "q7_xsec_composite")):
        # 只对当日有效信号排名: 无事件概念不参与, 避免 0 值把分位稀释到 0.5
        vals: Dict[str, float] = {}
        for r in rows:
            for s in r.get("_signals") or []:
                if s.get("signal_key") == base and s.get("status") != "unavailable":
                    vals[str(r["concept_code"])] = s.get("value")
        vals = {k: v for k, v in vals.items() if v is not None}
        if not vals:
            continue
        rank = pd.Series(vals).rank(pct=True).to_dict()
        for r in rows:
            v = rank.get(str(r["concept_code"]))
            r["_signals"].append({
                "signal_key": out_key,
                "value": None if v is None else round(float(v), 4),
                "status": "experimental" if v is not None else "unavailable",
                "evidence": {"of": base},
            })

    # Q7 佐证(2026-11-15): 全市场强度候选分, 不写 p_opportunity_5d。
    # 组合相对单用强度无实质增量(AUC 0.577 vs 0.5745), 只作为非事件日的候选参考。
    q7_raw: Dict[str, float] = {}
    q7_parts: Dict[str, Dict[str, Optional[float]]] = {}
    for r in rows:
        code_q = str(r["concept_code"])
        sc_q = score_map.get(code_q, {})
        s_q = r.get("strength_pct")
        b_q = r.get("p_burst_3d")
        r_q = sc_q.get("risk_pct")
        parts_q: Dict[str, Optional[float]] = {
            "strength_pct": None if s_q is None else float(s_q),
            "burst_3d": None if b_q is None else float(b_q),
            "risk_inv": None if r_q is None else 1.0 - float(r_q),
        }
        q7_parts[code_q] = parts_q
        if parts_q["strength_pct"] is None:
            continue
        w_sum = sum(Q7_WEIGHTS[k] for k, v in parts_q.items() if v is not None)
        raw = sum(Q7_WEIGHTS[k] * v for k, v in parts_q.items()
                  if v is not None) / w_sum
        q7_raw[code_q] = raw
    q7_rank = (pd.Series(q7_raw).rank(pct=True).to_dict() if q7_raw else {})
    for r in rows:
        code_q = str(r["concept_code"])
        v = q7_rank.get(code_q)
        p_q = q7_parts.get(code_q) or {}
        r["_signals"].append({
            "signal_key": "q7_rule_opportunity",
            "value": None if v is None else round(float(v), 4),
            "status": "experimental" if v is not None else "unavailable",
            "evidence": {
                "formula": "0.50*强度 + 0.30*未来3日爆发 + 0.20*(1-风险), 缺失项按剩余权重归一",
                "inputs": p_q,
                "rank": "当日截面分位",
                "role": "佐证: 全市场强度候选, 不计入机会主口径",
                "audit": "193 日覆盖 100%, 截面 AUC 0.574, 顶底20%日价差 +0.43pp; 增量不足, 只作参考",
            },
        })
    return rows
