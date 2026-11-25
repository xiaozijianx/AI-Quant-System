# -*- coding: utf-8 -*-
"""R4-C: 启动确认观察名单 (T1/T2/T3).

复用 R3.9 口径: E_core 事件 + 核心票组合 5 日收益分层。
只写 rotation_ignition_observation, 不改状态/统一分/事件表。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
from psycopg2.extras import execute_values

from services.rotation.rotation_core import execute_query, get_connection
from services.rotation.table_router import rotation_table
from services.rotation_ml.ignition_confirm import load_ignition_signals

from services.rotation_eval.core_ignition import (
    _build_events,
    _core_index,
    _flag,
    _load_core,
    _load_limits,
    _load_panel,
)
from services.rotation_eval.event_eval import _load_close
from services.rotation_eval.ignition_tiers import T1_MIN_RET5, T2_MAX_RET5

TABLE = "rotation_ignition_observation"
LOOKBACK_DAYS = 45
NOTE = "R3.9 in-sample 口径冻结, 仅观察不生成交易指令"
_ON_VALUES = ("on", "1", "true", "yes")

_INSERT_SQL = f"""
INSERT INTO {TABLE}
    (trade_date, concept_code, concept_name, tier, core_ret5,
     first_n, board_n, in_sample_note)
VALUES %s
ON CONFLICT (trade_date, concept_code) DO UPDATE SET
    concept_name    = EXCLUDED.concept_name,
    tier            = EXCLUDED.tier,
    core_ret5       = EXCLUDED.core_ret5,
    first_n         = EXCLUDED.first_n,
    board_n         = EXCLUDED.board_n,
    in_sample_note  = EXCLUDED.in_sample_note
"""


def ignition_enabled() -> bool:
    raw = (os.environ.get("ROTATION_IGNITION") or "on").strip().lower()
    return raw in _ON_VALUES


def ensure_table() -> None:
    sql_path = (Path(__file__).resolve().parent.parent.parent
                / "scripts" / "sql" / "rotation_ignition_observation_schema.sql")
    sql = sql_path.read_text(encoding="utf-8")
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(sql)
        conn.commit()
    finally:
        conn.close()


def _latest_date() -> Optional[str]:
    rows = execute_query("SELECT MAX(trade_date) AS d FROM trade_stock_daily")
    return str(rows[0]["d"])[:10] if rows and rows[0]["d"] else None


def _start_date(end: str, days: int = LOOKBACK_DAYS) -> str:
    rows = execute_query(
        """
        SELECT DISTINCT trade_date FROM trade_stock_daily
        WHERE trade_date <= %s ORDER BY trade_date DESC LIMIT %s
        """,
        (end, days),
    )
    dates = sorted(str(r["trade_date"])[:10] for r in rows)
    return dates[0] if dates else end


def compute_observations(date: Optional[str] = None) -> Dict[str, Any]:
    """计算指定日期的 E_core 事件与档位, 不落库."""
    end = date or _latest_date()
    if not end:
        return {"ok": False, "message": "无行情数据"}
    start = _start_date(end)

    panel = _load_panel(start, end)
    nodes, by_stock, _, by_concept = _load_core()
    lu = _load_limits(start, end)
    close = _load_close("2026-05-01", end)
    if close.empty:
        return {"ok": False, "message": "无概念指数数据"}
    core_idx = _core_index(nodes, by_concept, list(close.index))
    pos = {d: i for i, d in enumerate(close.index)}

    raw = _build_events(nodes, by_stock, lu)
    ev = _flag(raw, "E_core", pos)
    if ev.empty:
        return {"ok": True, "date": end, "rows": 0, "items": []}

    ret5 = core_idx / core_idx.shift(5) - 1.0
    r = ret5.stack().rename("core_ret5").reset_index()
    r.columns = ["trade_date", "concept_code", "core_ret5"]
    ev = ev.merge(r, on=["trade_date", "concept_code"], how="left")
    ev["tier"] = np.where(ev["core_ret5"] >= T1_MIN_RET5, "T1",
                          np.where(ev["core_ret5"] < T2_MAX_RET5, "T2", "T3"))
    ev = ev[ev["trade_date"] == end]
    if ev.empty:
        return {"ok": True, "date": end, "rows": 0, "items": []}

    names = {str(r["concept_code"]): r["concept_name"] for r in execute_query(
        f"""
        SELECT concept_code, concept_name FROM {rotation_table()}
        WHERE trade_date = %s
        """,
        (end,),
    )}

    items: List[Dict[str, Any]] = []
    for r in ev.itertuples():
        items.append({
            "trade_date": r.trade_date,
            "concept_code": r.concept_code,
            "concept_name": names.get(r.concept_code, r.concept_code),
            "tier": r.tier,
            "core_ret5": None if np.isnan(r.core_ret5) else round(float(r.core_ret5), 4),
            "first_n": int(r.first_n),
            "board_n": int(r.board_n),
            "in_sample_note": NOTE,
        })
    items.sort(key=lambda x: (x["tier"], -(x["core_ret5"] or 0)))
    return {"ok": True, "date": end, "rows": len(items), "items": items}


def save_observations(items: List[Dict[str, Any]]) -> int:
    if not items:
        return 0
    ensure_table()
    values = [(
        r["trade_date"], r["concept_code"], r["concept_name"], r["tier"],
        r["core_ret5"], r["first_n"], r["board_n"], r["in_sample_note"],
    ) for r in items]
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            execute_values(cursor, _INSERT_SQL, values, page_size=200)
        conn.commit()
    finally:
        conn.close()
    return len(values)


def build_ignition_observation(date: Optional[str] = None,
                               write: bool = True) -> Dict[str, Any]:
    res = compute_observations(date)
    if not res.get("ok"):
        return res
    if write:
        ensure_table()
    written = save_observations(res["items"]) if write else 0
    tiers = {"T1": 0, "T2": 0, "T3": 0}
    for r in res["items"]:
        tiers[r["tier"]] += 1
    return {
        "ok": True, "date": res["date"], "rows": res["rows"],
        "written": written, "tiers": tiers,
        "items": res["items"],
        "note": NOTE,
    }


def load_observations(date: Optional[str] = None) -> Dict[str, Any]:
    """读取当日观察名单; 开关关闭时返回空."""
    if not ignition_enabled():
        return {"enabled": False, "date": date, "items": [], "t3_count": 0}
    if not date:
        rows = execute_query(f"SELECT MAX(trade_date) AS d FROM {TABLE}")
        date = str(rows[0]["d"])[:10] if rows and rows[0]["d"] else None
    if not date:
        return {"enabled": True, "date": None, "items": [], "t3_count": 0}
    try:
        rows = execute_query(
            f"""
            SELECT trade_date, concept_code, concept_name, tier, core_ret5,
                   first_n, board_n, in_sample_note
            FROM {TABLE}
            WHERE trade_date = %s
            ORDER BY tier, core_ret5 DESC NULLS LAST
            """,
            (date,),
        )
    except Exception:
        return {"enabled": True, "date": date, "items": [], "t3_count": 0,
                "missing_table": True}

    items: List[Dict[str, Any]] = []
    t3_count = 0
    signals = load_ignition_signals(str(date)[:10], str(date)[:10])
    for r in rows:
        tier = r.get("tier")
        if tier == "T3":
            t3_count += 1
            continue
        key = (str(r["trade_date"])[:10], str(r["concept_code"]))
        sig = signals.get(key) or {}
        items.append({
            "trade_date": str(r["trade_date"])[:10],
            "concept_code": str(r["concept_code"]),
            "concept_name": r.get("concept_name"),
            "tier": tier,
            "core_ret5": None if r.get("core_ret5") is None else float(r["core_ret5"]),
            "first_n": r.get("first_n"),
            "board_n": r.get("board_n"),
            "continuation": sig.get("score"),
            "continuation_pct": sig.get("rank_pct"),
            "label": ("核心票集体首板（强延续）" if tier == "T1"
                      else "核心票集体首板（早期确认，低样本仅提示）"),
        })
    return {"enabled": True, "date": date, "items": items,
            "t1_count": sum(1 for x in items if x["tier"] == "T1"),
            "t2_count": sum(1 for x in items if x["tier"] == "T2"),
            "t3_count": t3_count, "note": NOTE}
