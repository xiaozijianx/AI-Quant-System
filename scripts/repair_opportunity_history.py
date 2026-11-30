# -*- coding: utf-8 -*-
"""把历史「机会 O」统一回填成当前结构口径（2026-11-30 一次性修复，保留备查）.

背景
----
`rotation_score_daily.opportunity_pct` 在 2026-11-17 之前写的是旧事件口径
（事件命中才有值，多数行为 0），11-17 起才改成结构口径 `up10[档位]`；
`rotation_state_card_daily.p_opportunity_5d` 与 `rotation_signal_daily`
的 `q7_event_opportunity` 同源，于是同一列在前端出现「有时有、有时没有」
「同一信号两套覆盖」。用户要求：只保留 11 档实现后的那一套口径，历史必须修。

做法（三步，均可重复执行）
1. 逐日 `three_axis.backfill(d, d)` 重算 score（O/状态/标签都按当前代码）；
2. 用 score 覆盖卡片的 p_opportunity_5d / opportunity_status / source；
3. 重建 `q7_event_opportunity` 信号（删旧、按卡片全量插入）。

用法
----
    python scripts/repair_opportunity_history.py --start 2026-01-26 --end 2026-11-16
    python scripts/repair_opportunity_history.py --start 2026-01-26 --end 2026-11-16 --dry-run
"""
from __future__ import annotations

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.rotation.rotation_core import execute_query, get_connection  # noqa: E402


def repair_score(start: str, end: str) -> int:
    from services.rotation_eval import three_axis

    dates = [str(r["d"]) for r in execute_query(
        "SELECT DISTINCT trade_date AS d FROM rotation_score_daily "
        "WHERE trade_date BETWEEN %s AND %s ORDER BY 1", (start, end))]
    total = 0
    for i, d in enumerate(dates, 1):
        out = three_axis.backfill(d, d)
        total += int(out.get("rows") or 0)
        if i % 25 == 0 or i == len(dates):
            print(f"  score [{i}/{len(dates)}] {d} rows={out.get('rows')}", flush=True)
    return total


def sync_card() -> int:
    with get_connection() as conn, conn.cursor() as cur:
        cur.execute("""
            UPDATE rotation_state_card_daily c
            SET p_opportunity_5d = s.opportunity_pct,
                opportunity_status = s.opportunity_status,
                opportunity_source = s.opportunity_source
            FROM rotation_score_daily s
            WHERE c.trade_date = s.trade_date AND c.concept_code = s.concept_code
        """)
        n = cur.rowcount
        conn.commit()
    return n


def rebuild_signal() -> tuple[int, int]:
    ev = execute_query("""
        SELECT evidence FROM rotation_signal_daily
        WHERE signal_key = 'q7_event_opportunity'
        ORDER BY trade_date DESC LIMIT 1
    """)
    payload = json.dumps(ev[0]["evidence"] if ev else {}, ensure_ascii=False)
    with get_connection() as conn, conn.cursor() as cur:
        cur.execute("DELETE FROM rotation_signal_daily WHERE signal_key = 'q7_event_opportunity'")
        deleted = cur.rowcount
        cur.execute("""
            INSERT INTO rotation_signal_daily
                (trade_date, entity_type, entity_code, signal_key, value, value_text, status, as_of, evidence)
            SELECT c.trade_date, 'concept', c.concept_code, 'q7_event_opportunity',
                   c.p_opportunity_5d, NULL, 'validated', c.trade_date, %s::jsonb
            FROM rotation_state_card_daily c
            WHERE c.p_opportunity_5d IS NOT NULL
        """, (payload,))
        inserted = cur.rowcount
        conn.commit()
    return deleted, inserted


def main() -> int:
    ap = argparse.ArgumentParser(description="把历史机会 O 回填成当前结构口径")
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", required=True)
    ap.add_argument("--dry-run", action="store_true", help="只列日期, 不写库")
    args = ap.parse_args()

    if args.dry_run:
        rows = execute_query(
            "SELECT count(DISTINCT trade_date) n FROM rotation_score_daily "
            "WHERE trade_date BETWEEN %s AND %s", (args.start, args.end))
        print("dry-run dates:", rows[0]["n"])
        return 0

    n_score = repair_score(args.start, args.end)
    n_card = sync_card()
    deleted, inserted = rebuild_signal()
    print(json.dumps({"score_rows": n_score, "card_rows": n_card,
                      "signal_deleted": deleted, "signal_inserted": inserted},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
