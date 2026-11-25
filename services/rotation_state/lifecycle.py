# -*- coding: utf-8 -*-
"""M2 概念生命周期: 趋势 + 热度 + 广度 + 拥挤 + 龙头.

输入是 compute.py 已经算好的热度指标行; 本模块补广度/拥挤/龙头、
按可用维度重新归一状态分, 并用相对分位 + 3 日平滑 + 2 日确认判定阶段。
"""
from __future__ import annotations

from collections import defaultdict
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from .breadth import compute_concept_breadth
from .model import STAGE_LABELS


def _pct_rank(values: List[Optional[float]]) -> List[Optional[float]]:
    valid = [v for v in values if v is not None]
    n = len(valid)
    out: List[Optional[float]] = []
    for v in values:
        if v is None:
            out.append(None)
        elif n <= 1:
            out.append(0.5)
        else:
            below = sum(1 for x in valid if x < v)
            equal = sum(1 for x in valid if x == v)
            out.append((below + (equal - 1) / 2) / (n - 1))
    return out


def _f(v: Any) -> Optional[float]:
    if v is None:
        return None
    try:
        x = float(v)
    except Exception:
        return None
    return None if pd.isna(x) else x


def _avg3(seq: List[Dict[str, Any]], i: int, key: str) -> Optional[float]:
    vals = [_f(seq[j].get(key)) for j in range(max(0, i - 2), i + 1)]
    vals = [v for v in vals if v is not None]
    return sum(vals) / len(vals) if vals else None


def _trend_up(x: Dict[str, Any]) -> Optional[bool]:
    ts = x.get("trend_state")
    if ts is None:
        return None
    return ts in ("leading", "improving")


def _trend_down(x: Dict[str, Any]) -> Optional[bool]:
    ts = x.get("trend_state")
    if ts is None:
        return None
    return ts in ("lagging", "weakening")


def _classify(x: Dict[str, Any], prev: Optional[Dict[str, Any]],
              lu_avg5: float, heat: Optional[float], breadth: Optional[float],
              crowd: Optional[float], break_pct: Optional[float]) -> str:
    lu = x["limit_up_count"]
    nf = x["new_first_board"]
    pr = x["promotion_rate"]
    prev_lu = prev["limit_up_count"] if prev else None

    heat = heat if heat is not None else 0.5
    heat_high = heat >= 0.55
    heat_extreme = heat >= 0.75
    heat_low = heat <= 0.30
    breadth_high = breadth is not None and breadth >= 0.50
    breadth_low = breadth is not None and breadth <= 0.30
    crowding_high = crowd is not None and crowd >= 0.70
    break_high = break_pct is not None and break_pct >= 0.70
    up = _trend_up(x)
    down = _trend_down(x)

    # 冰点
    if lu == 0 and heat_low and (breadth is None or breadth_low):
        return "ice"

    # 退潮
    if prev_lu and prev_lu > 0 and lu < 0.6 * lu_avg5:
        if (down is True or (breadth is not None and breadth_low)) and (
                break_high or (pr is not None and pr < 0.3)):
            return "ebb"

    # 高潮
    if heat_extreme and crowding_high:
        breadth_divergence = breadth is not None and breadth < 0.50 and up is True
        if breadth_divergence or break_high or (pr is not None and pr < 0.50):
            return "climax"

    # 主升
    if up is True and heat_high and (breadth is None or breadth_high) and not break_high:
        return "advance"

    # 发酵: 温和走强 / 热度或广度环比改善
    heat_rising = prev is not None and heat > (_f(prev.get("heat_pct")) or 0.5)
    breadth_rising = (prev is not None and breadth is not None
                      and _f(prev.get("breadth_pct")) is not None
                      and breadth > _f(prev.get("breadth_pct")))
    if (down is not True and heat >= 0.40
            and (breadth is None or breadth >= 0.40)
            and (heat_rising or breadth_rising or heat_high)):
        return "ferment"

    # start 已移除: "热度低 + 有涨停" 条件互斥, 183 日 0 次;
    # "启动"交给事件 (E1/E2/E4) 与连续分, 不再占用状态槽。
    return "diverge"


def _stage_reason(stage: str, x: Dict[str, Any], prev: Optional[Dict[str, Any]],
                  lu_avg5: float) -> str:
    lu = x["limit_up_count"]
    hb = x["highest_board"]
    pr = x["promotion_rate"]
    br = x["break_count"]
    prev_lu = prev["limit_up_count"] if prev else None
    prev_hb = prev["highest_board"] if prev else None
    pr_text = "-" if pr is None else f"{pr * 100:.1f}%"
    parts = [
        f"涨停 {prev_lu if prev_lu is not None else '-'}->{lu}",
        f"最高板 {prev_hb if prev_hb is not None else '-'}->{hb}",
        f"晋级率 {pr_text}",
        f"断板 {br}",
    ]
    if x.get("breadth_pct") is None:
        parts.append("广度数据不足")
    else:
        up = x.get("breadth_up_ratio")
        ma = x.get("breadth_ma20_ratio")
        cov = x.get("breadth_coverage")
        parts.append(f"广度上涨 {up * 100:.1f}% / MA20 {ma * 100:.1f}% (覆盖 {cov * 100:.1f}%)"
                     if up is not None and ma is not None and cov is not None else "广度数据不足")
    if x.get("trend_state"):
        parts.append(f"趋势 {x['trend_state']}")
    return "；".join(parts)


def _support(stage: str, x: Dict[str, Any]) -> Tuple[int, int]:
    """返回 (命中条件数, 参与条件数); 用于置信度 agreement."""
    checks = []
    heat = _f(x.get("heat_pct")) if x.get("heat_pct") is not None else 0.5
    breadth = _f(x.get("breadth_pct"))
    crowd = _f(x.get("crowding_pct"))
    break_pct = _f(x.get("break_pct"))
    up = _trend_up(x)
    down = _trend_down(x)
    heat_high = heat >= 0.55
    heat_low = heat <= 0.30

    if stage == "advance":
        checks = [up is True, heat_high]
        if breadth is not None:
            checks.append(breadth >= 0.50)
        checks.append(not (break_pct is not None and break_pct >= 0.70))
    elif stage == "ebb":
        checks = [heat_low]
        if down is not None:
            checks.append(down is True)
        if breadth is not None:
            checks.append(breadth <= 0.30)
        checks.append(break_pct is not None and break_pct >= 0.70)
    elif stage == "climax":
        checks = [heat >= 0.75, crowd is not None and crowd >= 0.70]
        if breadth is not None:
            checks.append(breadth < 0.50)
        checks.append(break_pct is not None and break_pct >= 0.70)
    elif stage in ("ferment", "start"):
        checks = [heat_low if stage == "start" else heat >= 0.40]
        if breadth is not None:
            checks.append(breadth <= 0.30 if stage == "start" else breadth >= 0.40)
        if down is not None:
            checks.append(down is not True)
    elif stage == "ice":
        checks = [heat_low]
        if breadth is not None:
            checks.append(breadth <= 0.30)
    return sum(1 for c in checks if c), len(checks)


def apply_lifecycle(rows: List[Dict[str, Any]], seed: Dict[str, Dict[str, Any]],
                    entity_type: str, calc_source: str,
                    breadth_dates: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    if not rows:
        return rows
    dates = sorted({x["trade_date"] for x in rows})
    breadth_map = compute_concept_breadth(breadth_dates or dates)

    # 1) 广度 + 龙头成交占比
    for x in rows:
        b = breadth_map.get((x["trade_date"], x["entity_key"])) or {}
        x["breadth_up_ratio"] = b.get("breadth_up_ratio")
        x["breadth_ma20_ratio"] = b.get("breadth_ma20_ratio")
        x["breadth_coverage"] = b.get("breadth_coverage")
        x["breadth_missing"] = not b
        x["breadth_low_coverage"] = (x["breadth_coverage"] is not None
                                     and x["breadth_coverage"] < 0.6)
        dq = x.get("data_quality") or {}
        dq.update({
            "breadth_missing": x["breadth_missing"],
            "breadth_coverage": x["breadth_coverage"],
            "breadth_snapshot_date": b.get("breadth_snapshot_date"),
            "breadth_snapshot_lag_days": b.get("breadth_snapshot_lag_days"),
            "trend_missing": x.get("trend_state") is None,
        })
        x["data_quality"] = dq

    # 2) 当日截面百分位
    by_date: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for x in rows:
        by_date[x["trade_date"]].append(x)
    for dkey, items in by_date.items():
        breadth_vals = []
        for x in items:
            up = _f(x.get("breadth_up_ratio"))
            ma = _f(x.get("breadth_ma20_ratio"))
            cov = _f(x.get("breadth_coverage"))
            breadth_vals.append(0.5 * up + 0.5 * ma
                                if up is not None and ma is not None and cov is not None and cov >= 0.6
                                else None)
        bp = _pct_rank(breadth_vals)
        brp = _pct_rank([float(x["break_count"]) for x in items])
        lbp = _pct_rank([_f(x.get("leader_board")) if x.get("leader_board") is not None else 0.0
                         for x in items])
        lap = _pct_rank([_f(x.get("leader_amount_ratio")) for x in items])
        for i, x in enumerate(items):
            x["heat_pct"] = _f(x.get("sentiment_score"))
            x["breadth_pct"] = bp[i]
            x["break_pct"] = brp[i]
            leader_parts = [v for v in (lbp[i], lap[i]) if v is not None]
            x["leader_pct"] = sum(leader_parts) / len(leader_parts) if leader_parts else None
            x["breadth_raw"] = breadth_vals[i]

    # 3) 按概念滚动 3 日平滑 + 2 日确认阶段
    by_concept: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for x in rows:
        by_concept[x["entity_key"]].append(x)
    for code, seq in by_concept.items():
        seq.sort(key=lambda x: x["trade_date"])
        seed_row = seed.get(code)
        current_stage = seed_row.get("stage") if seed_row else None
        stage_days = int(seed_row.get("stage_days") or 0) if seed_row else 0
        pending_stage = None
        pending_count = 0
        prev: Optional[Dict[str, Any]] = seed_row
        for i, x in enumerate(seq):
            if prev is not None and x.get("leader_code") and prev.get("leader_code"):
                x["leader_changed"] = x["leader_code"] != prev["leader_code"]
            # 平滑值仅用于判定
            heat_s = _avg3(seq, i, "heat_pct")
            breadth_s = _avg3(seq, i, "breadth_pct")
            crowd_s = _avg3(seq, i, "crowding_pct")
            break_s = _avg3(seq, i, "break_pct")
            window = seq[max(0, i - 4):i + 1]
            lu_avg5 = sum(w["limit_up_count"] for w in window) / len(window)
            raw = _classify(x, prev, lu_avg5, heat_s, breadth_s, crowd_s, break_s)

            if current_stage is None:
                current_stage = raw
                stage_days = 1
                pending_stage, pending_count = None, 0
            elif raw == current_stage:
                pending_stage, pending_count = None, 0
                stage_days += 1
            else:
                if pending_stage == raw:
                    pending_count += 1
                else:
                    pending_stage, pending_count = raw, 1
                # 退潮是单日现象, ebb 免确认; 其余阶段仍需 2 日确认
                need = 1 if raw == "ebb" else 2
                if pending_count >= need:
                    current_stage = raw
                    stage_days = 1
                    pending_stage, pending_count = None, 0
                else:
                    stage_days += 1

            x["stage"] = current_stage
            x["stage_days"] = stage_days
            reason = _stage_reason(current_stage, x, prev, lu_avg5)
            if pending_stage and pending_stage != current_stage:
                reason = f"原始信号 {STAGE_LABELS.get(pending_stage, pending_stage)} 未确认；" + reason
            x["stage_reason"] = reason

            # 置信度
            dims = [
                x.get("trend_state") is not None,
                x.get("heat_pct") is not None,
                x.get("breadth_pct") is not None,
                x.get("crowding_pct") is not None,
            ]
            coverage = sum(1 for d in dims if d) / 4
            matched, participating = _support(current_stage, x)
            agreement = matched / participating if participating else 0.5
            confidence = 0.5 * coverage + 0.5 * agreement
            if x.get("breadth_pct") is None:
                confidence = min(confidence, 0.7)
            if x.get("trend_state") is None and x.get("breadth_pct") is None:
                confidence = min(confidence, 0.45)
            if x.get("breadth_low_coverage"):
                confidence = min(confidence, 0.6)
            x["confidence"] = round(max(0.0, min(1.0, confidence)), 4)

            # 状态分: 可用维度重新归一
            comps = [
                ("heat", _f(x.get("heat_pct")), 0.40),
                ("breadth", _f(x.get("breadth_pct")), 0.25),
                ("trend", (_f(x.get("trend_score")) / 100 if x.get("trend_score") is not None else None), 0.20),
                ("leader", _f(x.get("leader_pct")), 0.15),
            ]
            avail = [(v, w) for _, v, w in comps if v is not None]
            if avail:
                total_w = sum(w for _, w in avail)
                x["state_score"] = round(100 * sum(v * w for v, w in avail) / total_w, 4)
            else:
                x["state_score"] = None

            flags = []
            if x["highest_board"] >= 5:
                flags.append("high_board")
            if x.get("crowding_pct") is not None and x["crowding_pct"] >= 0.9:
                flags.append("crowded")
            if current_stage == "climax":
                flags.append("divergence")
            if x["break_count"] >= 2 or current_stage == "ebb":
                flags.append("break_risk")
            if x.get("breadth_pct") is not None and x["breadth_pct"] < 0.3:
                flags.append("breadth_weak")
            x["risk_flags"] = flags

            x["inputs"] = {
                "heat_pct": x.get("heat_pct"),
                "breadth_pct": x.get("breadth_pct"),
                "break_pct": x.get("break_pct"),
                "leader_pct": x.get("leader_pct"),
                "crowding_pct": x.get("crowding_pct"),
                "trend_state": x.get("trend_state"),
                "trend_score": x.get("trend_score"),
                "breadth_up_ratio": x.get("breadth_up_ratio"),
                "breadth_ma20_ratio": x.get("breadth_ma20_ratio"),
                "breadth_coverage": x.get("breadth_coverage"),
                # B1.1 影子: 加权涨停结构, 由 compute 写入, 这里保留
                "weighted_limit_up": (x.get("inputs") or {}).get(
                    "weighted_limit_up"),
            }
            prev = x
    return rows
