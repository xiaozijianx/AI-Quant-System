# -*- coding: utf-8 -*-
"""构建 M5 事件标签 (当前生产版本 evt_v5), 幂等重建.

用法:
  python scripts/build_rotation_event_labels.py
  python scripts/build_rotation_event_labels.py --start 2026-07-03 --end 2026-10-30
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation_eval.events import DEFAULT_START, build_event_labels


def main():
    parser = argparse.ArgumentParser(description="构建 M5 事件标签")
    parser.add_argument("--start", default=DEFAULT_START, help="起始日期 YYYY-MM-DD")
    parser.add_argument("--end", default=None, help="结束日期 YYYY-MM-DD")
    args = parser.parse_args()
    res = build_event_labels(start=args.start, end=args.end)
    print(json.dumps(res, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
