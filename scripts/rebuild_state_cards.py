# -*- coding: utf-8 -*-
"""按现行口径全量重算状态卡.

口径升级后, 表内历史行会与新代码产生版本差异;
本脚本逐日重算并覆盖写入, 用于统一整段状态卡。
只覆盖 rotation_state_card_daily, 不改状态表与其他派生表。
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

# 脚本在 scripts/ 下执行, 需要把项目根加入模块搜索路径
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from services.rotation.rotation_core import execute_query
from services.rotation.table_router import state_table
from services.rotation_eval import drawdown_prior
from services.rotation_hub.state_card import (
    build_prior_series,
    compute_day,
    save_day,
)
from services.rotation_hub.structure import build as build_structure
from services.rotation_ml.state_model import predict_range

PRIOR_START = "2026-01-26"


def _dates(start: str | None, end: str | None, days: int | None) -> list:
    rows = execute_query(
        f"""
        SELECT DISTINCT trade_date FROM {state_table()}
        WHERE entity_type = 'concept'
        ORDER BY trade_date
        """)
    out = [str(r["trade_date"])[:10] for r in rows]
    if start:
        out = [d for d in out if d >= start]
    if end:
        out = [d for d in out if d <= end]
    if days:
        out = out[-days:]
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description="全量重算概念状态卡")
    parser.add_argument("--start", default=None, help="起始日期 YYYY-MM-DD")
    parser.add_argument("--end", default=None, help="截止日期 YYYY-MM-DD")
    parser.add_argument("--days", type=int, default=None, help="只重算最近 N 个交易日")
    args = parser.parse_args()

    dates = _dates(args.start, args.end, args.days)
    if not dates:
        print("无日期可算", flush=True)
        return 1

    t0 = time.time()
    print(f"重算 {len(dates)} 个交易日: {dates[0]} ~ {dates[-1]}", flush=True)
    # Q5b/Q5c 结构先重建: 有结构的日期不再依赖状态表旧成员基
    struct = build_structure(dates[0], dates[-1])
    print(f"涨停结构: {struct}", flush=True)
    prior = build_prior_series(PRIOR_START, dates[-1])
    m1 = predict_range(dates[0], dates[-1], 1)
    m3 = predict_range(dates[0], dates[-1], 3)
    print(f"先验与模型准备完成, 耗时 {time.time() - t0:.1f}s, "
          f"n1 gate={m1.get('gate')}, n3 gate={m3.get('gate')}", flush=True)

    total = 0
    for i, d in enumerate(dates, 1):
        rows = compute_day(d, prior.get(d) or {}, m1, m3)
        n = save_day(rows, d) if rows else 0
        total += n
        # 回撤先验按日期缓存面板, 逐日重算时清空, 避免内存累积
        drawdown_prior._CACHE.clear()
        print(f"[{i}/{len(dates)}] {d} 写入 {n} 行, 累计 {total}", flush=True)

    print(f"完成: {len(dates)} 天, {total} 行, 耗时 {time.time() - t0:.1f}s", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
