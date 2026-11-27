# -*- coding: utf-8 -*-
"""M5b: 构建 evt_v3 并执行四类校验."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation.rotation_core import execute_query, member_set_eval_start
from services.rotation_eval.events import DEFAULT_START, EVENT_VERSION, build_event_labels
from services.rotation_eval.event_validation import validate


def _latest_trade_date() -> str:
    """最新交易日; 不写死截止日, 避免报告过期."""
    rows = execute_query("SELECT MAX(trade_date) AS d FROM trade_stock_daily")
    return str(rows[0]["d"])[:10] if rows and rows[0]["d"] else ""


def main():
    parser = argparse.ArgumentParser(description="M5b 事件定义四类校验")
    parser.add_argument("--start", default=DEFAULT_START)
    parser.add_argument("--version", default=EVENT_VERSION,
                        help="事件版本; 近似层用 evt_v3_approx 与正式层隔离")
    parser.add_argument("--eval-start", default=member_set_eval_start(),
                        help="评估窗口起点, 默认口径生效日后首个交易日")
    parser.add_argument("--end", default=None, help="截止日, 默认最新交易日")
    parser.add_argument("--output", default="data/rotation_event_validation.json")
    args = parser.parse_args()
    if not args.end:
        args.end = _latest_trade_date()

    built = build_event_labels(start=args.start, end=args.end, version=args.version)
    print(json.dumps(built, ensure_ascii=False, indent=2))
    report = validate(start=args.start, end=args.end, eval_start=args.eval_start,
                      version=args.version)
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str),
                   encoding="utf-8")
    print(f"\n校验报告: {out}\n")
    print(f"可复现: {report.get('reproducible')}  M5 收口: {report.get('m5_closed')}")
    for r in report.get("types", []):
        print(f"{r['event_type']}[{r['family']}] ev={r['events']} concepts={r['concepts']} "
              f"outcome={r['outcome_mean']}% size_corr={r['size_corr']} "
              f"pass(outcome/size/indep)=({r['pass_outcome']},{r['pass_size']},"
              f"{r['pass_independence']}) passed={r['passed']}")
        print("   buckets:", r["buckets"])


if __name__ == "__main__":
    main()
