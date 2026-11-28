# -*- coding: utf-8 -*-
"""三轴验收入口: 按 11 档口径实时复算, 输出到 data/r4_7_c5_axis_validation_hmm11.json.

六档时代的 services/rotation_eval/three_axis_validation.py 依赖已删除的
p_next1_*/p_next3_* 定宽列, 不再使用; 现在统一走 axis_validation.compute().
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation.rotation_core import execute_query  # noqa: E402
from services.rotation_eval.axis_validation import compute  # noqa: E402

OUT = ROOT / "data" / "r4_7_c5_axis_validation_hmm11.json"


def _latest_trade_date() -> str:
    """最新交易日; 不写死截止日, 避免报告过期."""
    rows = execute_query("SELECT MAX(trade_date) AS d FROM trade_stock_daily")
    return str(rows[0]["d"])[:10] if rows and rows[0]["d"] else ""


def main() -> None:
    parser = argparse.ArgumentParser(description="三轴验收")
    parser.add_argument("--days", type=int, default=120,
                        help="复算窗口(交易日), 默认 120")
    parser.add_argument("--end", default=None, help="截止日, 默认最新交易日")
    args = parser.parse_args()
    if not args.end:
        args.end = _latest_trade_date()
    res = compute(args.end, days=args.days)
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(res, ensure_ascii=False, indent=2, default=str),
                   encoding="utf-8")
    print(json.dumps(res, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
