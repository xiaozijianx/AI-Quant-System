"""广度 / 状态分 / 数据置信度（非状态部分）。

背景：原 `lifecycle.apply_lifecycle()` 同时做四件事——(1) 合并成员广度、(2) 算当日截面分位、
(3) 判定六档阶段、(4) 算 confidence/state_score。单一口径改造删掉了 (3)，但 (1)(2)(4)
是"结构侧"的量，和状态口径无关；一并删掉会让详情抽屉的广度、状态分、置信度整列变空。

本模块只恢复 (1)(2)(4)：
- 广度：成员上涨占比 / 站上 20 日线占比 / 覆盖率，并写回 data_quality 供前端提示；
- 截面分位：breadth_pct / break_pct / leader_pct / breadth_raw（heat_pct = sentiment_score）；
- state_score：heat 0.40 + breadth 0.25 + trend 0.20 + leader 0.15，按可用维度重新归一；
- confidence：四个数据维度（趋势/热度/广度/拥挤度）的覆盖率，按广度缺失与低覆盖打折。
  注意：这里不再包含"六档阶段一致性"，所以它衡量的是数据完整度而不是阶段置信度，
  前端文案相应改为"数据完整度"。
"""
from __future__ import annotations

import logging
from collections import defaultdict
from typing import Any, Dict, List, Optional

from .breadth import compute_concept_breadth

logger = logging.getLogger(__name__)


def _f(v: Any) -> Optional[float]:
    if v is None:
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x


def _pct_rank(values: List[Optional[float]]) -> List[Optional[float]]:
    """当日截面百分位（0~1），None 保持 None；并列取平均名次。"""
    idx = [i for i, v in enumerate(values) if v is not None]
    out: List[Optional[float]] = [None] * len(values)
    if not idx:
        return out
    order = sorted(idx, key=lambda i: float(values[i]))
    n = len(order)
    rank = 0
    while rank < n:
        j = rank
        while j + 1 < n and float(values[order[j + 1]]) == float(values[order[rank]]):
            j += 1
        # 名次区间 [rank, j] 的平均值, 再归一到 (0,1)
        pct = ((rank + j) / 2.0 + 0.5) / n
        for k in range(rank, j + 1):
            out[order[k]] = round(pct, 6)
        rank = j + 1
    return out


def enrich(rows: List[Dict[str, Any]], dates: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """就地补充广度、截面分位、state_score、confidence；返回同一个列表。"""
    if not rows:
        return rows
    target_dates = sorted({str(x["trade_date"]) for x in rows if x.get("trade_date")})
    try:
        breadth_map = compute_concept_breadth(sorted({str(d) for d in (dates or target_dates)}))
    except Exception as exc:  # 广度失败不能拖垮整条链
        logger.warning("compute_concept_breadth failed: %s", exc)
        breadth_map = {}

    # 1) 广度 + data_quality
    for x in rows:
        b = breadth_map.get((str(x["trade_date"]), str(x["entity_key"]))) or {}
        cov = _f(b.get("breadth_coverage"))
        x["breadth_up_ratio"] = _f(b.get("breadth_up_ratio"))
        x["breadth_ma20_ratio"] = _f(b.get("breadth_ma20_ratio"))
        x["breadth_coverage"] = cov
        x["breadth_low_coverage"] = cov is not None and cov < 0.6
        dq = dict(x.get("data_quality") or {})
        dq.update({
            "breadth_missing": not b,
            "breadth_coverage": cov,
            "breadth_snapshot_date": b.get("breadth_snapshot_date"),
            "breadth_snapshot_lag_days": b.get("breadth_snapshot_lag_days"),
            "trend_missing": x.get("trend_state") is None,
        })
        x["data_quality"] = dq

    # 2) 当日截面分位
    by_date: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for x in rows:
        by_date[str(x["trade_date"])].append(x)
    for items in by_date.values():
        breadth_vals: List[Optional[float]] = []
        for x in items:
            up = _f(x.get("breadth_up_ratio"))
            ma = _f(x.get("breadth_ma20_ratio"))
            cov = _f(x.get("breadth_coverage"))
            breadth_vals.append(0.5 * up + 0.5 * ma
                                if up is not None and ma is not None and cov is not None and cov >= 0.6
                                else None)
        bp = _pct_rank(breadth_vals)
        brp = _pct_rank([_f(x.get("break_count")) for x in items])
        lbp = _pct_rank([_f(x.get("leader_board")) if x.get("leader_board") is not None else 0.0
                         for x in items])
        lap = _pct_rank([_f(x.get("leader_amount_ratio")) for x in items])
        for i, x in enumerate(items):
            x["heat_pct"] = _f(x.get("sentiment_score"))
            x["breadth_pct"] = bp[i]
            x["break_pct"] = brp[i]
            parts = [v for v in (lbp[i], lap[i]) if v is not None]
            x["leader_pct"] = round(sum(parts) / len(parts), 6) if parts else None
            x["breadth_raw"] = breadth_vals[i]

    # 3) 数据完整度（原 confidence，去掉阶段一致性项）与状态分
    for x in rows:
        dims = [
            x.get("trend_state") is not None,
            x.get("heat_pct") is not None,
            x.get("breadth_pct") is not None,
            x.get("crowding_pct") is not None,
        ]
        confidence = sum(1 for d in dims if d) / len(dims)
        if x.get("breadth_pct") is None:
            confidence = min(confidence, 0.7)
        if x.get("trend_state") is None and x.get("breadth_pct") is None:
            confidence = min(confidence, 0.45)
        if x.get("breadth_low_coverage"):
            confidence = min(confidence, 0.6)
        x["confidence"] = round(max(0.0, min(1.0, confidence)), 4)

        comps = [
            (_f(x.get("heat_pct")), 0.40),
            (_f(x.get("breadth_pct")), 0.25),
            ((_f(x.get("trend_score")) / 100.0
              if x.get("trend_score") is not None else None), 0.20),
            (_f(x.get("leader_pct")), 0.15),
        ]
        avail = [(v, w) for v, w in comps if v is not None]
        if avail:
            total_w = sum(w for _, w in avail)
            x["state_score"] = round(100 * sum(v * w for v, w in avail) / total_w, 4)
        else:
            x["state_score"] = None
    return rows
