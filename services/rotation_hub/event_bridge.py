# -*- coding: utf-8 -*-
"""Q7/Q8 事件输入桥: 从 evt_v6 与点火直接写 ML 事件信号.

背景:
- 旧的 event_E1/E4/B2 由 event_quality 写入, 使用 evt_v5;
- 旧的 ignition 由 ignition_confirm 写入, 使用 m3_v1_backfill;
- 两者都不在日更链路, 最新日期停在 2026-10-30 之前, 导致三分表
  的 10 日携带耗尽后 Q7/Q8 归零。

本模块只做口径对齐, 不训练模型:
- 事件来源统一为 evt_v6 的 E1/E4/B2;
- 点火来源统一为 rotation_ignition_observation 的 T1/T2;
- score 统一记 1.0, rank_pct 表示事件质量分位, 供三分表沿用现有读取逻辑;
- 不改三分表与状态卡结构, 历史旧模型行按日期替换。

quality 口径:
- E1: 位置 ppos / 0.40 截断到 [0.05, 0.95]; 越接近 0.40 越强;
- T1/T2: 当日点火事件内按 core_ret5 降序的分位, 单事件记 1.0;
- E4/B2: 观察类事件, rank_pct 固定 0.30, 低于 E1/T1T2, 不会覆盖机会门控。
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from psycopg2.extras import Json, execute_values

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation.rotation_core import execute_query, get_connection  # noqa: E402
from services.rotation_state.versions import MAIN as STATE_VERSION  # noqa: E402
from services.rotation_state.versions import is_hmm  # noqa: E402

# 事件口径随状态口径走: hmm11 下读 evt_v7, 否则 evt_v6
EVENT_VERSION = "evt_v7" if is_hmm() else "evt_v6"
MODEL_VERSION = "evt_v7_bridge_v1" if is_hmm() else "evt_v6_bridge_v1"
SIGNAL_TYPES = ("event_E1", "event_E4", "event_B2", "ignition")
E1_RANGE = 0.40
WATCH_RANK = 0.30


def _trading_dates(start: str, end: str) -> List[str]:
    rows = execute_query(
        """
        SELECT DISTINCT trade_date::text AS d FROM trade_stock_daily
        WHERE trade_date BETWEEN %s AND %s ORDER BY d
        """, (start, end))
    return [str(r["d"])[:10] for r in rows]


def _load_ppos(date: str) -> Dict[str, Optional[float]]:
    rows = execute_query(
        f"""
        SELECT entity_key, evidence
        FROM trade_rotation_state_stage_v2
        WHERE trade_date = %s AND state_version = '{STATE_VERSION}'
          AND entity_type = 'concept'
        """, (date,))
    out: Dict[str, Optional[float]] = {}
    for r in rows:
        ev = r.get("evidence") or {}
        p = ev.get("ppos") if isinstance(ev, dict) else None
        out[str(r["entity_key"])] = None if p is None else float(p)
    return out


def _e1_grade(ppos: Optional[float]) -> str:
    if ppos is None:
        return "normal"
    if 0.30 <= ppos < E1_RANGE:
        return "strong"
    if ppos < 0.15:
        return "deep"
    return "normal"


def _e1_rank(ppos: Optional[float]) -> float:
    """位置越接近 E1 定义上沿越强; 缺失时给中性值, 不伪造强弱."""
    if ppos is None:
        return 0.5
    return round(min(0.95, max(0.05, ppos / E1_RANGE)), 4)


def _ignition_ranks(rows: List[Dict[str, Any]]) -> Dict[str, float]:
    """当日点火事件内按 core_ret5 降序分位; 单事件记 1.0."""
    valid = [r for r in rows if r.get("core_ret5") is not None]
    valid.sort(key=lambda r: float(r["core_ret5"]), reverse=True)
    n = len(valid)
    out: Dict[str, float] = {}
    for i, r in enumerate(valid):
        out[str(r["concept_code"])] = round((n - i) / n, 4) if n else 0.5
    for r in rows:
        out.setdefault(str(r["concept_code"]), 0.5)
    return out


def _build_rows(date: str) -> List[Tuple]:
    events = execute_query(
        """
        SELECT concept_code, event_type
        FROM rotation_event_label
        WHERE trade_date = %s AND event_version = %s
          AND event_type IN ('E1', 'E4', 'B2')
        """, (date, EVENT_VERSION))
    ppos_map = _load_ppos(date)
    ignition = execute_query(
        """
        SELECT concept_code, tier, core_ret5
        FROM rotation_ignition_observation
        WHERE trade_date = %s AND tier IN ('T1', 'T2')
        """, (date,))
    ig_rank = _ignition_ranks([dict(r) for r in ignition])

    rows: List[Tuple] = []
    for r in events:
        code = str(r["concept_code"])
        etype = str(r["event_type"])
        if etype == "E1":
            ppos = ppos_map.get(code)
            rows.append((
                date, code, "event_E1", MODEL_VERSION, 1.0, _e1_rank(ppos),
                _e1_grade(ppos), Json({"source": EVENT_VERSION, "ppos": ppos,
                                       "rule": "E1 rank = ppos / 0.40"})))
        else:
            rows.append((
                date, code, f"event_{etype}", MODEL_VERSION, 1.0, WATCH_RANK,
                etype, Json({"source": EVENT_VERSION, "rule": "watch event"})))
    for r in ignition:
        code = str(r["concept_code"])
        rows.append((
            date, code, "ignition", MODEL_VERSION, 1.0,
            ig_rank.get(code, 0.5), str(r["tier"]),
            Json({"source": "rotation_ignition_observation",
                  "tier": r["tier"],
                  "core_ret5": (None if r["core_ret5"] is None
                                else float(r["core_ret5"])),
                  "rule": "rank by core_ret5 desc"})))
    return rows


def build_day(date: str) -> Dict[str, Any]:
    """重建单个交易日的事件桥信号; 先删当日四类旧行, 再写新行."""
    rows = _build_rows(date)
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                DELETE FROM rotation_ml_signal_daily
                WHERE trade_date = %s AND signal_type = ANY(%s)
                """, (date, list(SIGNAL_TYPES)))
            if rows:
                execute_values(
                    cur,
                    """
                    INSERT INTO rotation_ml_signal_daily
                        (trade_date, entity_key, signal_type, model_version,
                         score, rank_pct, tier, features)
                    VALUES %s
                    """,
                    rows, page_size=1000)
        conn.commit()
    finally:
        conn.close()
    counts: Dict[str, int] = {}
    for r in rows:
        counts[str(r[2])] = counts.get(str(r[2]), 0) + 1
    return {"ok": True, "date": date, "rows": len(rows), "counts": counts}


def build_range(start: str, end: str) -> Dict[str, Any]:
    """按交易日重建区间; 用于停更后的回填."""
    dates = _trading_dates(start, end)
    total: Dict[str, int] = {}
    days = 0
    for d in dates:
        res = build_day(d)
        days += 1
        for k, v in (res.get("counts") or {}).items():
            total[k] = total.get(k, 0) + int(v)
    return {"ok": True, "start": start, "end": end, "days": days,
            "counts": total}


__all__ = ["MODEL_VERSION", "SIGNAL_TYPES", "build_day", "build_range"]
