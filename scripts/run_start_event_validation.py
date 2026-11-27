# -*- coding: utf-8 -*-
"""R3 启动事件候选双窗校验; 默认 dry-run, 不写事件表."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation_eval.start_events import (  # noqa: E402
    _merge_candidates,
    build_start_events,
    save_start_events,
    validate_start_events,
)


def _brief(name: str, r: dict) -> dict:
    diag = r.get("diag", {})
    val = r.get("val", {})
    size = r.get("size", {})
    return {
        "name": name,
        "passed": r.get("passed"),
        "events": r.get("events"),
        "diag": {k: diag.get(k) for k in ("events", "with_outcome", "mean", "positive_share")},
        "val": {k: val.get(k) for k in ("events", "with_outcome", "mean", "positive_share")},
        "size_corr": size.get("size_corr"),
        "buckets": size.get("buckets"),
        "failed_checks": [k for k, v in (r.get("checks") or {}).items() if not v],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="R3 启动事件候选校验")
    parser.add_argument("--start", default="2026-08-03")
    parser.add_argument("--end", default="2026-10-30")
    parser.add_argument("--write", action="store_true", help="写入 evt_v5_start 候选事件")
    parser.add_argument("--report", default="data/r3_start_events.json")
    args = parser.parse_args()

    res = validate_start_events(start=args.start, end=args.end)
    if not res.get("ok"):
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    if args.write:
        built = build_start_events(args.start, args.end)
        events = _merge_candidates(built)
        res["written"] = save_start_events(events)

    report_path = Path(args.report)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        json.dumps(res, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )

    out = {
        "ok": True,
        "version": res["version"],
        "written": res.get("written", 0),
        "candidates": {k: _brief(k, v) for k, v in res["candidates"].items()},
        "controls": {k: _brief(k, v) for k, v in res["controls"].items()},
        "report": str(report_path),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
