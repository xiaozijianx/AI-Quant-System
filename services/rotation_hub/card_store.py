# -*- coding: utf-8 -*-
"""状态卡表与信号的建表/写入(single caliber: 主表, 无影子后缀表)。

从 ``state_card`` 抽出(2026-11-30)。读取侧仍在 ``card_read``/``state_card``;
``backfill`` 之类编排留在 ``state_card``。
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, List, Optional

from psycopg2.extras import Json, execute_values

from services.rotation.rotation_core import get_connection

OUT_TABLE = "rotation_state_card_daily"
SIGNAL_TABLE = "rotation_signal_daily"
# 长表信号只写主表（单一口径，不再有影子后缀表）。
SIGNAL_WRITE_TABLE = SIGNAL_TABLE


def ensure_table() -> None:
    base = Path(__file__).resolve().parent.parent.parent / "scripts" / "sql"
    sql = (base / "rotation_state_card_schema.sql").read_text(encoding="utf-8")
    sig_sql = (base / "rotation_signal_schema.sql").read_text(encoding="utf-8")
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(sql)
            cur.execute(sig_sql)
            # 建表语句是 CREATE TABLE IF NOT EXISTS, 存量库要靠显式补列。
            # 全部用 IF NOT EXISTS, 重复执行无副作用。
            for ddl in CARD_ADD_COLUMNS:
                cur.execute(ddl)
        conn.commit()
    finally:
        conn.close()


#: 状态卡增量列（11 档 / 主口径切换用）。ADD COLUMN IF NOT EXISTS 是幂等的。
CARD_ADD_COLUMNS = (
    "ALTER TABLE rotation_state_card_daily "
    "ADD COLUMN IF NOT EXISTS current_state_hmm varchar(16)",
    "ALTER TABLE rotation_state_card_daily "
    "ADD COLUMN IF NOT EXISTS state_prob_hmm numeric(6,4)",
    "ALTER TABLE rotation_state_card_daily "
    "ADD COLUMN IF NOT EXISTS state_days_hmm integer",
    "ALTER TABLE rotation_state_card_daily "
    "ADD COLUMN IF NOT EXISTS p_next1_hmm jsonb",
    "ALTER TABLE rotation_state_card_daily "
    "ADD COLUMN IF NOT EXISTS p_next3_hmm jsonb",
    "ALTER TABLE rotation_state_card_daily "
    "ADD COLUMN IF NOT EXISTS p_next1_hmm_prior jsonb",
    "ALTER TABLE rotation_state_card_daily "
    "ADD COLUMN IF NOT EXISTS p_next3_hmm_prior jsonb",
    "ALTER TABLE rotation_state_card_daily "
    "ADD COLUMN IF NOT EXISTS hmm_status varchar(16)",
    # Q7 截面增量的影子分: 同档位内"谁更可能在未来 10 日上行迁移"
    # (描述层, 不预测涨跌; 与档位基线并列展示)
    "ALTER TABLE rotation_state_card_daily "
    "ADD COLUMN IF NOT EXISTS p_up10_xsec numeric(6,4)",
)


def save_day(rows: List[Dict[str, Any]], date: str) -> int:
    if not rows:
        return 0
    ensure_table()
    # 单一口径: 只写 11 档主列, 六档定宽列与 B1 列已随旧口径删除(P3 同步 DROP).
    fields = ["trade_date", "concept_code", "concept_name", "current_stage",
              "stage_days", "stage_confidence", "data_quality"]
    fields += ["state_status", "next1_status", "next3_status",
               "p_start_now", "p_start_next3",
               "p_start_now_primary", "p_start_next3_primary",
               "start_next3_status", "start_state",
               "start_evidence", "start_status", "p_climax_next3",
               "climax_level", "p_ebb_10d", "p_ebb_20d",
               "p_ebb_10d_primary", "ebb10_status",
               "p_drawdown_5d", "drawdown_5d_status",
               "p_burst_3d", "burst_3d_status",
               "p_ignite_3d", "ignite_3d_status",
               "break_risk",
               "risk_status", "p_opportunity_5d", "opportunity_status",
               "opportunity_source", "strength_pct", "strength_status",
               "summary_text", "detail"]
    values = []
    for r in rows:
        vals = []
        for f in fields:
            v = r.get(f)
            if f in ("data_quality", "start_evidence", "detail"):
                vals.append(Json(v) if not isinstance(v, Json) else v)
            else:
                vals.append(v)
        values.append(tuple(vals))
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            # 不再整日 DELETE+INSERT: 那样会把同表里 *_hmm 影子列一起抹掉,
            # 而影子列由 sync_hmm_card/sync_q2_hmm 在另一个步骤写入。
            # 改为按主键 upsert + 清掉当日已不在批内的旧代码。
            codes = [r["concept_code"] for r in rows]
            cur.execute(
                f"DELETE FROM {OUT_TABLE} WHERE trade_date = %s "
                "AND NOT (concept_code = ANY(%s))", (date, codes))
            updatable = [f for f in fields
                         if f not in ("trade_date", "concept_code")]
            set_clause = ", ".join(f"{f} = EXCLUDED.{f}" for f in updatable)
            execute_values(cur, f"""
                INSERT INTO {OUT_TABLE} ({', '.join(fields)}) VALUES %s
                ON CONFLICT (trade_date, concept_code) DO UPDATE SET {set_clause}
            """, values, page_size=500,
                template="(" + ", ".join(["%s"] * len(fields)) + ")")
        conn.commit()
    finally:
        conn.close()
    _save_signals(rows, date)
    return len(rows)


from .card_hmm import (  # noqa: F401  (旧接口 re-export: HMM 影子通道)
    HMM_TABLE, HMM_PRIOR_START, HMM_PRIOR_MIN_N, _hmm_cum, _hmm_row_vec, _hmm_probs, sync_hmm_card, sync_q2_hmm, backfill_hmm_card,
)


def _save_signals(rows: List[Dict[str, Any]], date: str) -> int:
    """把长表信号写入 SIGNAL_WRITE_TABLE, 按日覆盖."""
    items = []
    for r in rows:
        for s in (r.get("_signals") or []):
            items.append((
                date, "concept", r["concept_code"], s["signal_key"],
                s.get("value"), s.get("value_text"),
                s.get("status") or "unavailable", date,
                Json(s.get("evidence") or {}),
            ))
    if not items:
        return 0
    # 只清理本模块写入的信号键, 不清空当日其他生产者的信号
    # (例如 q5b_burst_quality 由 burst_quality 独立写入, 不能被状态卡重算抹掉)
    keys = sorted({str(s.get("signal_key")) for r in rows
                   for s in (r.get("_signals") or []) if s.get("signal_key")})
    if not keys:
        return 0
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"DELETE FROM {SIGNAL_WRITE_TABLE} WHERE trade_date = %s "
                "AND signal_key = ANY(%s)", (date, keys))
            execute_values(cur, f"""
                INSERT INTO {SIGNAL_WRITE_TABLE}
                (trade_date, entity_type, entity_code, signal_key, value,
                 value_text, status, as_of, evidence) VALUES %s
            """, items, page_size=1000)
        conn.commit()
    finally:
        conn.close()
    return len(items)
