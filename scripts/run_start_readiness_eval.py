# -*- coding: utf-8 -*-
"""R3.5 启动准备度分档检验; 只读."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation_eval.start_readiness import evaluate_start_readiness  # noqa: E402


def _brief(name: str, r: dict) -> dict:
    diag = r.get("diag", {})
    val = r.get("val", {})
    size = r.get("size", {})
    return {
        "name": name,
        "passed": r.get("passed"),
        "diag": {k: diag.get(k) for k in ("rows", "spearman", "top_mean", "bottom_mean", "spread")},
        "val": {k: val.get(k) for k in ("rows", "spearman", "top_mean", "bottom_mean", "spread")},
        "size_corr": size.get("size_corr"),
        "top_bucket_shares": size.get("top_bucket_shares"),
        "corr_state_score": r.get("corr_state_score"),
        "corr_unified": r.get("corr_unified"),
        "failed_checks": [k for k, v in (r.get("checks") or {}).items() if not v],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="R3.5 启动准备度检验")
    parser.add_argument("--start", default="2026-08-03")
    parser.add_argument("--end", default="2026-10-30")
    parser.add_argument("--report", default="data/r3_5_start_readiness.json")
    args = parser.parse_args()

    res = evaluate_start_readiness(start=args.start, end=args.end)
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
        "passed": res["passed"],
        "passed_scores": res["passed_scores"],
        "scores": {k: _brief(k, v) for k, v in res["scores"].items()},
        "report": str(report_path),
    }
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
