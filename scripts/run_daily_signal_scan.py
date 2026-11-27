# -*- coding: utf-8 -*-
"""R3.11 日线单变量潜力盘点; 只读."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation_eval.daily_signal_scan import scan_daily_signals  # noqa: E402


def _brief(r: dict) -> dict:
    return {
        "passed": r.get("passed"),
        "expect_sign": r.get("expect_sign"),
        "diag_tb": (r.get("diag") or {}).get("top_bottom"),
        "val_tb": (r.get("val") or {}).get("top_bottom"),
        "formal_tb": (r.get("formal") or {}).get("top_bottom"),
        "spearman": (r.get("formal") or {}).get("spearman"),
        "pre_mean_pct": (r.get("pre_event") or {}).get("pre_mean_pct"),
        "corr_unified": r.get("corr_unified"),
        "corr_state": r.get("corr_state"),
        "corr_member_count": r.get("corr_member_count"),
        "failed_checks": r.get("failed_checks"),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="R3.11 日线单变量潜力盘点")
    parser.add_argument("--start", default="2026-08-03")
    parser.add_argument("--end", default="2026-10-30")
    parser.add_argument("--report", default="data/r3_11_daily_signal_scan.json")
    args = parser.parse_args()

    res = scan_daily_signals(start=args.start, end=args.end)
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
        "concepts": res["concepts"],
        "passed": res["passed"],
        "indicators": {k: _brief(v) for k, v in res["indicators"].items()},
        "report": str(report_path),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
