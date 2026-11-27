# -*- coding: utf-8 -*-
"""验证: 用 dragon_limit_attempt_daily 重建的涨停结构, 与状态表口径是否一致 (只读).

重建字段: limit_up_count / new_first_board / lianban_count / highest_board
成员口径: E(t), weight >= 0.25, 成员数 >= 10
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation.rotation_core import execute_query  # noqa: E402
from services.rotation.member_canon import load_member_sets  # noqa: E402


def _load_dates(start: str, end: str):
    rows = execute_query(
        """
        SELECT DISTINCT trade_date::text AS d FROM trade_rotation_state_stage_v2
        WHERE state_version = 'state_v2' AND trade_date BETWEEN %s AND %s
        ORDER BY d
        """, (start, end))
    return [str(r["d"])[:10] for r in rows]


def _load_attempt(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date::text AS d, stock_code, touched, sealed
        FROM dragon_limit_attempt_daily
        WHERE trade_date BETWEEN %s AND %s
        """, ("2025-01-02", end))
    df = pd.DataFrame.from_records(rows)
    df["d"] = df["d"].astype(str).str[:10]
    df["sealed"] = df["sealed"].fillna(False).astype(bool)
    return df


def main() -> None:
    parser = argparse.ArgumentParser(description="结构口径一致性验证")
    parser.add_argument("--start", default="2026-01-26")
    parser.add_argument("--end", default="2026-11-16")
    parser.add_argument("--report", default="data/q5b_structure_attempt_v3.json")
    args = parser.parse_args()

    dates = _load_dates(args.start, args.end)
    members = load_member_sets(dates)
    att = _load_attempt(args.start, args.end)
    piv = att.pivot_table(index="stock_code", columns="d", values="sealed",
                          aggfunc="max").fillna(False).astype(bool)
    all_dates = sorted(piv.columns)

    # 连续封板天数与昨日封板
    consec: Dict[str, pd.Series] = {}
    prev: Dict[str, pd.Series] = {}
    run = pd.Series(0, index=piv.index, dtype="int64")
    last = pd.Series(False, index=piv.index)
    for d in all_dates:
        run = (run + 1).where(piv[d], 0)
        consec[d] = run.copy()
        prev[d] = last
        last = piv[d]

    recs = []
    for d in dates:
        mem = members.get(d)
        if mem is None or mem.empty:
            continue
        s = piv[d]
        p = prev[d]
        c = consec[d]
        m = mem[["concept_code", "stock_code"]].copy()
        m["sealed"] = m["stock_code"].map(s).fillna(False).astype(bool)
        m["prev"] = m["stock_code"].map(p).fillna(False).astype(bool)
        m["consec"] = m["stock_code"].map(c).fillna(0).astype(int)
        g = m.groupby("concept_code", sort=False)
        lu = g["sealed"].sum()
        nf = m[m["sealed"] & ~m["prev"]].groupby("concept_code").size()
        lb = m[m["sealed"] & (m["consec"] >= 2)].groupby("concept_code").size()
        hb = m[m["sealed"]].groupby("concept_code")["consec"].max()
        for code in lu.index:
            recs.append({
                "trade_date": d, "concept_code": str(code),
                "lu": int(lu.get(code, 0)),
                "nf": int(nf.get(code, 0)),
                "lb": int(lb.get(code, 0)),
                "hb": int(hb.get(code, 0)) if code in hb.index else 0,
            })
    mine = pd.DataFrame(recs)

    v3 = pd.DataFrame.from_records(execute_query(
        """
        SELECT trade_date::text AS trade_date, entity_key AS concept_code,
               limit_up_count, new_first_board, lianban_count, highest_board
        FROM trade_rotation_state_base
        WHERE entity_type = 'concept' AND trade_date BETWEEN %s AND %s
        """, (args.start, args.end)))
    v3["trade_date"] = v3["trade_date"].astype(str).str[:10]
    v3["concept_code"] = v3["concept_code"].astype(str)
    for c in ("limit_up_count", "new_first_board", "lianban_count", "highest_board"):
        v3[c] = pd.to_numeric(v3[c], errors="coerce").fillna(0).astype(int)

    m = mine.merge(v3, on=["trade_date", "concept_code"], how="inner")
    pairs = [("lu", "limit_up_count"), ("nf", "new_first_board"),
             ("lb", "lianban_count"), ("hb", "highest_board")]
    report: Dict[str, Any] = {
        "ok": True, "rows": int(len(m)), "days": int(m["trade_date"].nunique()),
        "concepts": int(m["concept_code"].nunique()),
        "match": {},
    }
    for a, b in pairs:
        diff = (m[a] - m[b]).abs()
        report["match"][b] = {
            "exact": round(float((diff == 0).mean()), 4),
            "within1": round(float((diff <= 1).mean()), 4),
            "mean_abs": round(float(diff.mean()), 3),
        }
    path = ROOT / args.report
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                    encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
