# -*- coding: utf-8 -*-
"""板块成员快照 (共享基础设施).

当前 trade_stock_status 只有最新板块归属, 因此只允许快照最新交易日;
从 M2 开始每日落库, P3 板块广度才有历史成员可用。
"""
from __future__ import annotations

from typing import Any, Dict

from psycopg2.extras import execute_values

from services.rotation.rotation_core import execute_query, get_connection


def snapshot_sector_members(trade_date: str = "") -> Dict[str, Any]:
    latest_rows = execute_query("SELECT MAX(trade_date) AS d FROM trade_stock_daily")
    latest = str(latest_rows[0]["d"]) if latest_rows and latest_rows[0]["d"] else None
    if not latest:
        return {"ok": False, "error": "没有个股日线数据"}
    target = trade_date or latest
    if target != latest:
        return {"ok": False, "error": "只能快照最新交易日的板块成员, 历史日期不做当前成员回填"}

    rows = execute_query(
        """
        SELECT stock_code, stock_name, sector_2
        FROM trade_stock_status
        WHERE sector_2 IS NOT NULL AND sector_2 <> ''
        """
    )
    if not rows:
        return {"ok": False, "error": "trade_stock_status 没有板块归属"}

    values = [(target, 2, str(r["sector_2"]), str(r["stock_code"]),
               r.get("stock_name"), "trade_stock_status") for r in rows]
    conn = get_connection()
    cur = conn.cursor()
    try:
        cur.execute(
            "DELETE FROM trade_sector_member_snapshot "
            "WHERE trade_date = %s AND sector_level = 2 AND source = 'trade_stock_status'",
            (target,),
        )
        execute_values(
            cur,
            """
            INSERT INTO trade_sector_member_snapshot
                (trade_date, sector_level, sector_name, stock_code, stock_name, source)
            VALUES %s
            ON CONFLICT (trade_date, sector_level, sector_name, stock_code)
            DO UPDATE SET stock_name = EXCLUDED.stock_name, source = EXCLUDED.source
            """,
            values,
        )
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "date": target, "count": len(values)}
