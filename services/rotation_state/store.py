# -*- coding: utf-8 -*-
"""轮动状态表读写 (trade_rotation_state_daily)."""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from psycopg2.extras import Json, execute_values

from services.rotation.rotation_core import execute_query, get_connection
from services.rotation.table_router import state_table, state_write_table


def _read_sql(text: str) -> str:
    """读路径：打到 11 档只读视图（stage 三列来自 stage_v2/hmm11）。"""
    return text.replace("trade_rotation_state_daily", state_table())


def _write_sql(text: str) -> str:
    """写路径：只能落到物理表，视图不可写。"""
    return text.replace("trade_rotation_state_daily", state_write_table())

_COLUMNS = [
    "trade_date", "entity_type", "entity_key", "calc_source", "entity_name",
    "member_count", "limit_up_count", "lianban_count", "new_first_board",
    "highest_board", "promotion_rate", "break_count", "touch_fail_count",
    "break_ratio", "amount_ratio",
    "leader_code", "leader_name", "leader_board", "sentiment_score",
    "stage", "stage_reason", "stage_days", "crowding_pct",
    "breadth_up_ratio", "breadth_ma20_ratio", "breadth_coverage",
    "turnover_pct", "leader_amount_ratio", "leader_changed",
    "state_score", "confidence", "inputs",
    "risk_flags", "data_quality",
]

_INSERT_SQL = """
INSERT INTO trade_rotation_state_daily
    (trade_date, entity_type, entity_key, calc_source, entity_name,
     member_count, limit_up_count, lianban_count, new_first_board,
     highest_board, promotion_rate, break_count, touch_fail_count,
     break_ratio, amount_ratio,
     leader_code, leader_name, leader_board, sentiment_score,
     stage, stage_reason, stage_days, crowding_pct,
     breadth_up_ratio, breadth_ma20_ratio, breadth_coverage,
     turnover_pct, leader_amount_ratio, leader_changed,
     state_score, confidence, inputs,
     risk_flags, data_quality)
VALUES %s
ON CONFLICT (trade_date, entity_type, entity_key, calc_source)
DO UPDATE SET
    entity_name      = EXCLUDED.entity_name,
    member_count     = EXCLUDED.member_count,
    limit_up_count   = EXCLUDED.limit_up_count,
    lianban_count    = EXCLUDED.lianban_count,
    new_first_board  = EXCLUDED.new_first_board,
    highest_board    = EXCLUDED.highest_board,
    promotion_rate   = EXCLUDED.promotion_rate,
    break_count      = EXCLUDED.break_count,
    touch_fail_count = EXCLUDED.touch_fail_count,
    break_ratio      = EXCLUDED.break_ratio,
    amount_ratio     = EXCLUDED.amount_ratio,
    leader_code      = EXCLUDED.leader_code,
    leader_name      = EXCLUDED.leader_name,
    leader_board     = EXCLUDED.leader_board,
    sentiment_score  = EXCLUDED.sentiment_score,
    stage            = EXCLUDED.stage,
    stage_reason     = EXCLUDED.stage_reason,
    stage_days       = EXCLUDED.stage_days,
    crowding_pct     = EXCLUDED.crowding_pct,
    breadth_up_ratio = EXCLUDED.breadth_up_ratio,
    breadth_ma20_ratio = EXCLUDED.breadth_ma20_ratio,
    breadth_coverage = EXCLUDED.breadth_coverage,
    turnover_pct     = EXCLUDED.turnover_pct,
    leader_amount_ratio = EXCLUDED.leader_amount_ratio,
    leader_changed   = EXCLUDED.leader_changed,
    state_score      = EXCLUDED.state_score,
    confidence       = EXCLUDED.confidence,
    inputs           = EXCLUDED.inputs,
    risk_flags       = EXCLUDED.risk_flags,
    data_quality     = EXCLUDED.data_quality,
    updated_at       = NOW()
"""


def _row_values(row: Dict[str, Any]) -> tuple:
    return (
        row.get("trade_date"),
        row.get("entity_type"),
        row.get("entity_key"),
        row.get("calc_source", "strict"),
        row.get("entity_name"),
        row.get("member_count"),
        row.get("limit_up_count", 0),
        row.get("lianban_count", 0),
        row.get("new_first_board", 0),
        row.get("highest_board", 0),
        row.get("promotion_rate"),
        row.get("break_count", 0),
        row.get("touch_fail_count", 0),
        row.get("break_ratio"),
        row.get("amount_ratio"),
        row.get("leader_code"),
        row.get("leader_name"),
        row.get("leader_board"),
        row.get("sentiment_score"),
        row.get("stage"),
        row.get("stage_reason"),
        row.get("stage_days", 0),
        row.get("crowding_pct"),
        row.get("breadth_up_ratio"),
        row.get("breadth_ma20_ratio"),
        row.get("breadth_coverage"),
        row.get("turnover_pct"),
        row.get("leader_amount_ratio"),
        row.get("leader_changed"),
        row.get("state_score"),
        row.get("confidence"),
        Json(row.get("inputs") or {}),
        Json(row.get("risk_flags") or []),
        Json(row.get("data_quality") or {}),
    )


def save_day(rows: List[Dict[str, Any]], trade_date: str,
             entity_type: str = "concept", calc_source: str = "strict") -> int:
    """先删当日旧状态, 再写入新状态 (与轮动结果表一致的幂等语义)."""
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute(
            _write_sql("""
            DELETE FROM trade_rotation_state_daily
            WHERE trade_date = %s AND entity_type = %s AND calc_source = %s
            """),
            (trade_date, entity_type, calc_source),
        )
        if rows:
            values = [_row_values(r) for r in rows]
            execute_values(cursor, _write_sql(_INSERT_SQL), values)
        conn.commit()
        return len(rows)
    finally:
        cursor.close()
        conn.close()


def load_snapshot(trade_date: str, entity_type: str = "concept",
                  calc_source: str = "strict") -> List[Dict[str, Any]]:
    return execute_query(
        _read_sql("""
        SELECT * FROM trade_rotation_state_daily
        WHERE trade_date = %s AND entity_type = %s AND calc_source = %s
        ORDER BY stage DESC, sentiment_score DESC NULLS LAST
        """),
        (trade_date, entity_type, calc_source),
    )


def load_timeline(dates: List[str], entity_type: str = "concept",
                  calc_source: str = "strict") -> List[Dict[str, Any]]:
    if not dates:
        return []
    return execute_query(
        _read_sql("""
        SELECT * FROM trade_rotation_state_daily
        WHERE trade_date IN %s AND entity_type = %s AND calc_source = %s
        ORDER BY trade_date ASC
        """),
        (tuple(dates), entity_type, calc_source),
    )


def load_entity_history(entity_key: str, days: int = 60,
                        entity_type: str = "concept",
                        calc_source: str = "strict") -> List[Dict[str, Any]]:
    rows = execute_query(
        _read_sql("""
        SELECT * FROM trade_rotation_state_daily
        WHERE entity_key = %s AND entity_type = %s AND calc_source = %s
        ORDER BY trade_date DESC
        LIMIT %s
        """),
        (entity_key, entity_type, calc_source, max(1, days)),
    )
    return list(reversed(rows))


def get_detail(entity_key: str, trade_date: str,
               entity_type: str = "concept",
               calc_source: str = "strict") -> Optional[Dict[str, Any]]:
    rows = execute_query(
        _read_sql("""
        SELECT * FROM trade_rotation_state_daily
        WHERE entity_key = %s AND trade_date = %s
          AND entity_type = %s AND calc_source = %s
        """),
        (entity_key, trade_date, entity_type, calc_source),
    )
    return rows[0] if rows else None


def get_available_dates(days: int = 90, end_date: Optional[str] = None,
                        entity_type: str = "concept",
                        calc_source: str = "strict") -> List[str]:
    conditions = ["entity_type = %s", "calc_source = %s"]
    params: List[Any] = [entity_type, calc_source]
    if end_date:
        conditions.append("trade_date <= %s")
        params.append(end_date)
    rows = execute_query(
        f"""
        SELECT DISTINCT trade_date FROM {state_table()}
        WHERE {' AND '.join(conditions)}
        ORDER BY trade_date DESC
        LIMIT %s
        """,
        tuple(params + [max(1, days)]),
    )
    return sorted(str(r["trade_date"]) for r in rows)


def get_latest_date(entity_type: str = "concept",
                    calc_source: str = "strict") -> Optional[str]:
    rows = execute_query(
        f"""
        SELECT MAX(trade_date) AS d FROM {state_table()}
        WHERE entity_type = %s AND calc_source = %s
        """,
        (entity_type, calc_source),
    )
    return str(rows[0]["d"]) if rows and rows[0]["d"] else None


def count_rows(trade_date: Optional[str] = None, entity_type: str = "concept",
               calc_source: str = "strict") -> int:
    conditions = ["entity_type = %s", "calc_source = %s"]
    params: List[Any] = [entity_type, calc_source]
    if trade_date:
        conditions.append("trade_date = %s")
        params.append(trade_date)
    rows = execute_query(
        f"SELECT COUNT(*) AS n FROM {state_table()} WHERE {' AND '.join(conditions)}",
        tuple(params),
    )
    return int(rows[0]["n"]) if rows else 0
