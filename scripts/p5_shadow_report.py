# -*- coding: utf-8 -*-
"""P5 影子验收日报 CLI (指标实现在 services/rotation_eval/p5_report.py).

用法::

    python scripts/p5_shadow_report.py --start 2026-10-27 --end 2026-11-26
    python scripts/p5_shadow_report.py --days 20 --save      # 顺手落一行验收快照

`--save` 会写 `rotation_acceptance_daily` 的当日行 (与每日一键采集同一条路径).
"""
from __future__ import annotations

import argparse
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from services.rotation_eval import p5_report  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default=None, help="窗口起点 (缺省按 --days 推)")
    ap.add_argument("--end", default=None, help="窗口终点 (缺省为最新状态日)")
    ap.add_argument("--days", type=int, default=20, help="未给 --start 时回看几个交易日")
    ap.add_argument("--save", action="store_true", help="同时写入验收快照表")
    args = ap.parse_args()

    if args.save:
        from services.rotation_eval import acceptance
        res = acceptance.build_and_save(end=args.end)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        if not res.get("ok"):
            return 1
        # 落库已经算过一遍, 直接打印库里这一行, 避免重复计算
        rows = acceptance.load(1)["rows"]
        if rows:
            print(json.dumps(rows[0]["metrics"], ensure_ascii=False, indent=2))
        return 0

    end = args.end
    start = args.start
    if not end or not start:
        from services.rotation_eval import acceptance as _acc
        days = _acc.trading_days(end, args.days)
        if not days:
            print("没有可用的交易日", file=sys.stderr)
            return 1
        start, end = days[0], days[-1]
    out = p5_report.build_report(start, end)
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
