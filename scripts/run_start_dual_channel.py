# -*- coding: utf-8 -*-
"""R3.6 启动双通道检验; 只读."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation_eval.start_dual_channel import evaluate_start_dual  # noqa: E402


def _brief_lead(name: str, r: dict) -> dict:
    return {
        "name": name,
        "passed": r.get("passed"),
        "diag": r.get("diag"),
        "val": r.get("val"),
        "corr_unified": r.get("corr_unified"),
        "corr_state_score": r.get("corr_state_score"),
        "failed_checks": r.get("failed_checks"),
    }


def _brief_confirm(r: dict) -> dict:
    return {
        "passed": r.get("passed"),
        "diag": r.get("diag"),
        "val": r.get("val"),
        "corr_unified": r.get("corr_unified"),
        "corr_state_score": r.get("corr_state_score"),
        "failed_checks": r.get("failed_checks"),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="R3.6 启动双通道检验")
    parser.add_argument("--start", default="2026-08-03")
    parser.add_argument("--end", default="2026-10-30")
    parser.add_argument("--report", default="data/r3_6_start_dual.json")
    args = parser.parse_args()

    res = evaluate_start_dual(start=args.start, end=args.end)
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
        "dates": res["dates"],
        "anchors_total": res["anchors_total"],
        "passed": res["passed"],
        "passed_items": res["passed_items"],
        "lead": {k: _brief_lead(k, v) for k, v in res["lead"].items()},
        "confirm": _brief_confirm(res["confirm"]),
        "report": str(report_path),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
