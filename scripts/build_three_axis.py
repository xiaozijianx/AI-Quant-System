# -*- coding: utf-8 -*-
"""R4.7 C5.1 三分轴回填入口."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation_eval.three_axis import backfill  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="回填 Strength/Opportunity/Risk 三轴")
    parser.add_argument("--start", default="2026-01-26", help="起始日")
    parser.add_argument("--end", default="2026-10-30", help="截止日")
    args = parser.parse_args()
    res = backfill(args.start, args.end)
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
