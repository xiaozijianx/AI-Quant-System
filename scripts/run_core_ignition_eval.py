# -*- coding: utf-8 -*-
"""R3.7 核心票首板点火标签验证; 只读."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation_eval.core_ignition import evaluate_core_ignition  # noqa: E402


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
    parser = argparse.ArgumentParser(description="R3.7 核心票首板点火标签验证")
    parser.add_argument("--start", default="2026-08-03")
    parser.add_argument("--end", default="2026-10-30")
    parser.add_argument("--anchor", choices=("index", "core"), default="index",
                        help="锚点来源: index=概念指数, core=核心票等权组合")
    parser.add_argument("--report", default=None)
    args = parser.parse_args()

    report = args.report or (
        "data/r3_7b_core_anchor.json" if args.anchor == "core"
        else "data/r3_7_core_ignition.json")
    res = evaluate_core_ignition(start=args.start, end=args.end,
                                 anchor_source=args.anchor)
    if not res.get("ok"):
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    report_path = Path(report)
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
        "passed": res["passed"],
        "passed_items": res["passed_items"],
        "events": {k: _brief(v) for k, v in res["events"].items()},
        "report": str(report_path),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
