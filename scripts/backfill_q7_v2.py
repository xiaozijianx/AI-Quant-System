# -*- coding: utf-8 -*-
"""P4-1 回填 Q7 机会窗口 v2 信号.

写入 rotation_signal_daily:
- q7_event_opportunity_v2: 3 日窗口 + 衰减 + 事件质量, 当日事件内分位;
- q7_confirmed_opportunity: 同上, 但仅 Q5b tier 为 burst/rising 时有值。
只回填 2026-01-26 ~ 2026-11-16, 不改变 Q7 主口径。
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List

from psycopg2.extras import Json, execute_values

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation.rotation_core import execute_query, get_connection  # noqa: E402
from services.rotation_hub.opportunity_v2 import load_day  # noqa: E402

START, END = "2026-01-26", "2026-11-16"
KEYS = ("q7_event_opportunity_v2", "q7_confirmed_opportunity")


def _rows_for(date: str, df) -> List[tuple]:
    values = []
    for r in df.itertuples():
        pct = round(float(r.pct), 4)
        values.append((
            date, "concept", str(r.concept_code), "q7_event_opportunity_v2",
            pct, f"{r.source}|d{int(r.window_day)}", "shadow", date,
            Json({"raw_score": round(float(r.raw_score), 4),
                  "quality": round(float(r.quality or 0.0), 4),
                  "weight": float(r.weight),
                  "window_day": int(r.window_day),
                  "source": str(r.source),
                  "q5b_tier": None if r.q5b_tier is None else str(r.q5b_tier),
                  "confirmed": bool(r.confirmed),
                  "formula": "max(weight*quality), 1.0/0.7/0.4"}),
        ))
        values.append((
            date, "concept", str(r.concept_code), "q7_confirmed_opportunity",
            pct if bool(r.confirmed) else None,
            "结构确认" if bool(r.confirmed) else None,
            "shadow" if bool(r.confirmed) else "unavailable", date,
            Json({"raw_score": round(float(r.raw_score), 4),
                  "window_day": int(r.window_day),
                  "source": str(r.source),
                  "q5b_tier": None if r.q5b_tier is None else str(r.q5b_tier),
                  "confirmed": bool(r.confirmed),
                  "rule": "Q5b tier in burst/rising"}),
        ))
    return values


def main() -> None:
    dates = [str(r["trade_date"])[:10] for r in execute_query(
        """
        SELECT DISTINCT trade_date FROM trade_rotation_state_stage_v2
        WHERE state_version = 'state_v2' AND entity_type = 'concept'
          AND trade_date BETWEEN %s AND %s ORDER BY trade_date
        """, (START, END))]
    total = 0
    days = 0
    for d in dates:
        df = load_day(d)
        if df.empty:
            continue
        values = _rows_for(d, df)
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM rotation_signal_daily WHERE trade_date = %s "
                    "AND signal_key = ANY(%s)", (d, list(KEYS)))
                execute_values(cur, """
                    INSERT INTO rotation_signal_daily
                    (trade_date, entity_type, entity_code, signal_key, value,
                     value_text, status, as_of, evidence)
                    VALUES %s
                """, values, page_size=1000)
            conn.commit()
        finally:
            conn.close()
        total += len(values)
        days += 1
    print({"ok": True, "days": days, "rows": total,
           "start": dates[0] if dates else None,
           "end": dates[-1] if dates else None})


if __name__ == "__main__":
    main()
