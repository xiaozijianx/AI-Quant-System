# -*- coding: utf-8 -*-
"""R4.5 Phase 0: 事件参数敏感性扫描入口."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation_eval.event_param_scan import scan, summary  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="事件参数敏感性扫描")
    parser.add_argument("--start", default="2026-07-03", help="构建起点")
    parser.add_argument("--end", default="2026-10-30", help="评估终点")
    parser.add_argument("--events", default=None, help="逗号分隔, 如 E4,B2")
    parser.add_argument("--version", default="evt_v5", help="事件版本")
    parser.add_argument("--report", default="data/r4_5_event_param_scan.json")
    args = parser.parse_args()

    events = [x.strip() for x in args.events.split(",")] if args.events else None
    payload = scan(start=args.start, end=args.end, events=events,
                   version=args.version)
    report_path = Path(args.report)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8")
    print(json.dumps(summary(payload), ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
