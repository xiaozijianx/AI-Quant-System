# -*- coding: utf-8 -*-
"""重算 Q5b 历史分数; 只更新 q5b_rule_day_strength 的 value, 档位不变.

结构口径取 rotation_structure_daily (按 E(t) 重建), 与生产 compute_panel 一致。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import List, Tuple

import numpy as np
import pandas as pd
from psycopg2.extras import execute_values

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation.rotation_core import execute_query, get_connection  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="重算 Q5b 历史分数")
    parser.add_argument("--start", default="2026-01-26")
    parser.add_argument("--end", default="2026-11-16")
    args = parser.parse_args()

    rows = execute_query(
        """
        SELECT trade_date::text AS d, concept_code AS c,
               limit_up_count, new_first_board, lianban_count, highest_board,
               prev_limit_up_count AS prev_lu
        FROM rotation_structure_daily
        WHERE trade_date BETWEEN %s AND %s
        """, (args.start, args.end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        print("无状态数据")
        return
    df["d"] = df["d"].astype(str).str[:10]
    for c in ("limit_up_count", "new_first_board", "lianban_count",
              "highest_board", "prev_lu"):
        df[c] = pd.to_numeric(df[c], errors="coerce").fillna(0)

    raw = (0.50 * np.minimum(df["limit_up_count"] / 8.0, 1.0)
           + 0.20 * np.minimum(df["new_first_board"] / 5.0, 1.0)
           + 0.10 * np.minimum(df["lianban_count"] / 4.0, 1.0)
           + 0.15 * np.minimum(df["highest_board"] / 6.0, 1.0)
           + 0.05 * np.minimum(df["prev_lu"] / 5.0, 1.0))
    df["score"] = (raw * 100).round(1)

    values: List[Tuple] = [
        (r.d, str(r.c), float(r.score)) for r in df.itertuples(index=False)
    ]
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TEMP TABLE tmp_q5b_score (
                    trade_date date, concept_code varchar(64), score numeric
                ) ON COMMIT DROP
                """)
            execute_values(
                cur,
                "INSERT INTO tmp_q5b_score (trade_date, concept_code, score) VALUES %s",
                values, page_size=5000)
            cur.execute(
                """
                UPDATE rotation_signal_daily s
                SET value = t.score, as_of = now()::date
                FROM tmp_q5b_score t
                WHERE s.trade_date = t.trade_date
                  AND s.entity_code = t.concept_code
                  AND s.entity_type = 'concept'
                  AND s.signal_key = 'q5b_rule_day_strength'
                """)
            updated = cur.rowcount
        conn.commit()
    finally:
        conn.close()
    print(f"Q5b 历史分数重算完成: 候选 {len(values)}, 更新 {updated}")


if __name__ == "__main__":
    main()
