# -*- coding: utf-8 -*-
"""R3.9 启动确认信号验证; 只读."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation_eval.ignition_tiers import evaluate_ignition_tiers  # noqa: E402


def _brief(r: dict) -> dict:
    return {
        "passed": r.get("passed"),
        "formal": r.get("formal"),
        "diag_5d": (r.get("diag") or {}).get("fwd5_mean"),
        "diag_10d": (r.get("diag") or {}).get("fwd10_mean"),
        "val_5d": (r.get("val") or {}).get("fwd5_mean"),
        "val_10d": (r.get("val") or {}).get("fwd10_mean"),
        "buckets": r.get("buckets"),
        "corr_unified": r.get("corr_unified"),
        "corr_state_score": r.get("corr_state_score"),
        "failed_checks": r.get("failed_checks"),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="R3.9 启动确认信号验证")
    parser.add_argument("--start", default="2026-08-03")
    parser.add_argument("--end", default="2026-10-30")
    parser.add_argument("--report", default="data/r3_9_ignition_tiers.json")
    args = parser.parse_args()

    res = evaluate_ignition_tiers(start=args.start, end=args.end)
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
        "core": res["core"],
        "in_sample": res["in_sample"],
        "sample_out_validated": res["sample_out_validated"],
        "passed": res["passed"],
        "passed_items": res["passed_items"],
        "tiers": {k: _brief(v) for k, v in res["tiers"].items()},
        "report": str(report_path),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
