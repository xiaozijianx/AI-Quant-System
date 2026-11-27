# -*- coding: utf-8 -*-
"""龙虎数据采集入口: 存量重建 / 每日增量.

用法:
    python scripts/collect_dragon_micro.py --rebuild --start 2025-01-01
    python scripts/collect_dragon_micro.py --daily
    python scripts/collect_dragon_micro.py --rebuild --families margin

families:
    attempt      触板/封板/炸板 (QMT 日线, 2025-01 起)
    intraday     首封/开板次数/板上成交额 (QMT 1 分钟, 2025-11-14 起)
    seal         封单额 (QMT tick, 2026-10-16 起)
    pool         涨停/炸板/跌停/强势池 (akshare, 仅最近 30 个交易日)
    lhb          龙虎榜明细 (akshare, 可回补 2025-01 起)
    margin       沪深两融明细 (akshare, 可回补 2025-01 起)
    northbound   北向资金 (akshare, 2014 起)
    sentiment    千股千评/人气榜/赚钱效应 (仅当日, 逐日留存)
    concept_flow 概念资金流即时 (仅当日, 逐日留存)
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.collection import dragon_micro, dragon_snapshot  # noqa: E402

SUPPORTED = {"attempt", "intraday", "seal", "pool", "lhb", "margin",
             "northbound", "block", "sentiment", "concept_flow"}
DEFAULT_REBUILD = ("attempt,intraday,seal,pool,lhb,margin,northbound,"
                   "block,sentiment,concept_flow")
# 每日路线只保留高价值且已稳定验证的数据:
# QMT 派生 (D1/D4) + 龙虎榜/两融/北向/大宗交易 (资金面)
DEFAULT_DAILY = "attempt,intraday,seal,lhb,margin,block,northbound"
# 增强数据: 接口不稳定或概念口径待映射, 只做手动/按需采集, 不进每日路线
DEFAULT_ENRICH = "pool,sentiment,concept_flow"


def _rebuild(name: str, args) -> object:
    if name == "attempt":
        return dragon_micro.rebuild(args.start, args.end)
    if name == "intraday":
        start = max(args.start, "2025-11-14")
        return dragon_micro.rebuild_intraday(start, args.end)
    if name == "seal":
        start = max(args.start, "2026-10-16")
        return dragon_micro.rebuild_seal_amount(start, args.end)
    if name == "pool":
        return dragon_snapshot.rebuild_pools()
    if name == "lhb":
        return dragon_snapshot.rebuild_lhb(args.start, args.end)
    if name == "margin":
        return dragon_snapshot.rebuild_margin(args.start, args.end)
    if name == "northbound":
        return dragon_snapshot.rebuild_northbound()
    if name == "block":
        return dragon_snapshot.rebuild_block_trade(args.start, args.end)
    if name == "sentiment":
        return dragon_snapshot.daily_sentiment()
    return dragon_snapshot.daily_concept_flow()


def _daily(name: str) -> object:
    if name == "attempt":
        return dragon_micro.daily()
    if name == "intraday":
        return dragon_micro.daily_intraday()
    if name == "seal":
        return dragon_micro.daily_seal_amount()
    if name == "pool":
        return dragon_snapshot.daily_pools()
    if name == "lhb":
        return dragon_snapshot.daily_lhb()
    if name == "margin":
        return dragon_snapshot.daily_margin()
    if name == "northbound":
        return dragon_snapshot.daily_northbound()
    if name == "block":
        return dragon_snapshot.daily_block_trade()
    if name == "sentiment":
        return dragon_snapshot.daily_sentiment()
    return dragon_snapshot.daily_concept_flow()


def main() -> int:
    parser = argparse.ArgumentParser(description="龙虎数据采集")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--rebuild", action="store_true", help="存量重建")
    mode.add_argument("--daily", action="store_true", help="每日增量")
    mode.add_argument("--retry-gaps", action="store_true",
                      help="按缺口回补最近 N 个交易日")
    mode.add_argument("--enrich", action="store_true",
                      help="增强数据（手动, 不进每日路线）")
    parser.add_argument("--start", default="2025-01-01",
                        help="重建起点, 默认 2025-01-01")
    parser.add_argument("--end", default=None, help="重建终点, 默认最新交易日")
    parser.add_argument("--families", default=None,
                        help="逗号分隔, 默认全部")
    parser.add_argument("--days", type=int, default=20,
                        help="缺口回补回看交易日数, 默认 20")
    args = parser.parse_args()

    if args.retry_gaps:
        res = dragon_snapshot.retry_gaps(args.days)
        print(f"[GAP] {json.dumps(res, ensure_ascii=False)}", flush=True)
        return 0

    if args.enrich:
        raw = args.families or DEFAULT_ENRICH
        mode_name = "enrich"
    else:
        raw = args.families or (DEFAULT_REBUILD if args.rebuild else DEFAULT_DAILY)
        mode_name = "rebuild" if args.rebuild else "daily"
    families = [x.strip() for x in raw.split(",") if x.strip()]
    out = {"ok": True, "mode": mode_name, "families": {}}
    for name in families:
        if name not in SUPPORTED:
            print(f"[SKIP] 未知 family: {name}", flush=True)
            out["ok"] = False
            continue
        try:
            res = _rebuild(name, args) if args.rebuild else _daily(name)
            out["families"][name] = res
            if isinstance(res, dict) and res.get("ok") is False:
                out["ok"] = False
            print(f"[{name.upper()}] {json.dumps(res, ensure_ascii=False)}",
                  flush=True)
        except Exception as e:
            out["families"][name] = {"ok": False, "error": str(e)[:200]}
            out["ok"] = False
            print(f"[{name.upper()}] ERR {str(e)[:200]}", flush=True)
    print(f"[DONE] {json.dumps(out, ensure_ascii=False)}", flush=True)
    return 0 if out["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
