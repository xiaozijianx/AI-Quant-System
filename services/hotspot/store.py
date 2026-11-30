# -*- coding: utf-8 -*-
"""题材识别结果表读写.

写入遵循"当日先删后插", 保证同一天可以反复重跑而不产生重复数据。
"""
from __future__ import annotations

import json
from datetime import date as _date
from typing import Any, Dict, List

from services.rotation.rotation_core import execute_query, get_connection

from services.hotspot.config import SCHEMA_FILE


def _as_date(value: str | _date) -> str:
    if isinstance(value, _date):
        return value.isoformat()
    return str(value)


def _migrate_stock_primary_key(cursor) -> None:
    """旧库升级: 成分股表主键 (trade_date, stock_code) -> (trade_date, stock_code, topic_id).

    多归属需要同一只股票在一日里对应多个题材, 旧主键会挡住第二行;
    旧数据本身按股票唯一, 所以新主键天然满足。
    """
    cursor.execute(
        "ALTER TABLE dragon_daily_hotspot_stock "
        "ADD COLUMN IF NOT EXISTS is_primary BOOLEAN NOT NULL DEFAULT TRUE"
    )
    cursor.execute(
        """
        SELECT array_agg(a.attname ORDER BY a.attname)
        FROM pg_constraint c
        JOIN pg_attribute a
          ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey)
        WHERE c.conrelid = 'dragon_daily_hotspot_stock'::regclass AND c.contype = 'p'
        """
    )
    row = cursor.fetchone()
    cols = set(row[0]) if row and row[0] else set()
    if cols != {"trade_date", "stock_code", "topic_id"}:
        cursor.execute(
            "ALTER TABLE dragon_daily_hotspot_stock "
            "DROP CONSTRAINT IF EXISTS dragon_daily_hotspot_stock_pkey"
        )
        cursor.execute(
            "ALTER TABLE dragon_daily_hotspot_stock "
            "ADD PRIMARY KEY (trade_date, stock_code, topic_id)"
        )


def ensure_schema() -> None:
    """执行建表 SQL (幂等), 并把旧库的成分股主键升级为多归属口径.

    旧库已存在时先补 is_primary 列并改主键, 再执行建表 SQL,
    否则 COMMENT ON COLUMN is_primary 会因列不存在而报错。
    """
    sql = SCHEMA_FILE.read_text(encoding="utf-8")
    statements = [seg.strip() for seg in sql.split(";") if seg.strip()]
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("SELECT to_regclass('dragon_daily_hotspot_stock')")
        if cursor.fetchone()[0] is not None:
            _migrate_stock_primary_key(cursor)
        for stmt in statements:
            cursor.execute(stmt)
        conn.commit()
    finally:
        conn.close()


def clear_date(trade_date: str | _date) -> None:
    """清空某日的旧结果 (两张表)."""
    d = _as_date(trade_date)
    conn = get_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM dragon_daily_hotspot_stock WHERE trade_date = %s", (d,))
        cursor.execute("DELETE FROM dragon_daily_hotspot WHERE trade_date = %s", (d,))
        conn.commit()
    finally:
        conn.close()


def save_results(trade_date: str | _date,
                 topics: List[Dict[str, Any]],
                 assignments: List[Dict[str, Any]]) -> int:
    """写入当日热点与成分股, 返回写入的股票行数.

    topics 需已带 topic_id / rank / stock_count / max_board / weighted_score /
    confidence / evidence; assignments 需带 stock_code / topic / sub_direction /
    reason / confidence / is_primary (同一只股可有多条, 主归属唯一)。
    """
    d = _as_date(trade_date)
    clear_date(d)

    topic_rows = []
    for t in topics:
        topic_rows.append((
            d,
            t["topic_id"],
            t["topic_name"],
            t.get("parent_theme") or "",
            t.get("narrative") or "",
            int(t.get("rank") or 0),
            int(t.get("stock_count") or 0),
            int(t.get("max_board") or 0),
            float(t.get("weighted_score") or 0),
            float(t.get("confidence") or 0),
            json.dumps(t.get("evidence") or [], ensure_ascii=False),
            t.get("status") or "draft",
        ))

    topic_by_name = {t["topic_name"]: t["topic_id"] for t in topics}
    stock_rows = []
    for a in assignments:
        topic_id = topic_by_name.get(a["topic"])
        if not topic_id:
            continue
        stock_rows.append((
            d,
            topic_id,
            a["stock_code"],
            a.get("stock_name") or "",
            a.get("sub_direction") or "",
            int(a.get("board") or 1),
            float(a.get("confidence") or 0),
            a.get("reason") or "",
            bool(a.get("is_primary")),
        ))

    conn = get_connection()
    try:
        cursor = conn.cursor()
        if topic_rows:
            cursor.executemany(
                """
                INSERT INTO dragon_daily_hotspot
                    (trade_date, topic_id, topic_name, parent_theme, narrative, rank,
                     stock_count, max_board, weighted_score, confidence, evidence, status)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                topic_rows,
            )
        if stock_rows:
            cursor.executemany(
                """
                INSERT INTO dragon_daily_hotspot_stock
                    (trade_date, topic_id, stock_code, stock_name, sub_direction,
                     board, confidence, reason, is_primary)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                stock_rows,
            )
        conn.commit()
    finally:
        conn.close()
    return len(stock_rows)


def load_results(trade_date: str | _date) -> Dict[str, Any]:
    """读取某日热点与成分股, 供页面/助手使用."""
    d = _as_date(trade_date)
    topics = execute_query(
        """
        SELECT trade_date, topic_id, topic_name, parent_theme, narrative, rank,
               stock_count, max_board, weighted_score, confidence, evidence, status
        FROM dragon_daily_hotspot
        WHERE trade_date = %s
        ORDER BY rank ASC
        """,
        (d,),
    )
    stocks = execute_query(
        """
        SELECT trade_date, topic_id, stock_code, stock_name, sub_direction,
               board, confidence, reason, is_primary
        FROM dragon_daily_hotspot_stock
        WHERE trade_date = %s
        ORDER BY topic_id ASC, is_primary DESC, board DESC, stock_code ASC
        """,
        (d,),
    )
    by_topic: Dict[str, List[Dict[str, Any]]] = {}
    for s in stocks:
        by_topic.setdefault(s["topic_id"], []).append({
            "stock_code": s["stock_code"],
            "stock_name": s["stock_name"],
            "sub_direction": s["sub_direction"],
            "board": int(s["board"] or 1),
            "confidence": float(s["confidence"] or 0),
            "reason": s["reason"],
            "is_primary": bool(s["is_primary"]),
        })

    out_topics = []
    for t in topics:
        try:
            evidence = json.loads(t["evidence"] or "[]")
        except json.JSONDecodeError:
            evidence = []
        out_topics.append({
            "topic_id": t["topic_id"],
            "topic_name": t["topic_name"],
            "parent_theme": t["parent_theme"],
            "narrative": t["narrative"],
            "rank": int(t["rank"] or 0),
            "stock_count": int(t["stock_count"] or 0),
            "max_board": int(t["max_board"] or 0),
            "weighted_score": float(t["weighted_score"] or 0),
            "confidence": float(t["confidence"] or 0),
            "evidence": evidence,
            "status": t["status"],
            "stocks": by_topic.get(t["topic_id"], []),
        })
    return {"trade_date": d, "topics": out_topics}
