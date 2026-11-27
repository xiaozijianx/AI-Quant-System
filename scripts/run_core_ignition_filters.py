# -*- coding: utf-8 -*-
"""R3.8 首次点火与早期过滤验证; 只读."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation_eval.core_ignition_filters import evaluate_ignition_filters  # noqa: E402


def _brief(r: dict) -> dict:
    return {
        "passed": r.get("passed"),
        "formal": r.get("formal"),
        "diag_5d": (r.get("diag") or {}).get("fwd5_mean"),
        "val_5d": (r.get("val") or {}).get("fwd5_mean"),
        "buckets": r.get("buckets"),
        "corr_unified": r.get("corr_unified"),
        "corr_state_score": r.get("corr_state_score"),
        "failed_checks": r.get("failed_checks"),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="R3.8 首次点火与早期过滤验证")
    parser.add_argument("--start", default="2026-08-03")
    parser.add_argument("--end", default="2026-10-30")
    parser.add_argument("--report", default="data/r3_8_ignition_filters.json")
    args = parser.parse_args()

    res = evaluate_ignition_filters(start=args.start, end=args.end)
    if not res.get("ok"):
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    report_path = Path(args.report)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        json.dumps(res, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )

    out = {
        "ok": True,
        "rows": res["rows"],
        "days": res["days"],
        "anchor_source": res["anchor_source"],
        "core": res["core"],
        "baseline": res["baseline"],
        "filters": res["filters"],
        "passed": res["passed"],
        "passed_items": res["passed_items"],
        "near_pass_items": res["near_pass_items"],
        "candidates": {k: _brief(v) for k, v in res["candidates"].items()},
        "report": str(report_path),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
