# -*- coding: utf-8 -*-
"""构建 R2 状态影子表 (只写 trade_rotation_state_daily_v2) 并输出对比报告."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation_state.state_v2 import build_shadow  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="构建 R2 状态影子表")
    parser.add_argument("--start", default="2026-01-26", help="起始日期 YYYY-MM-DD")
    parser.add_argument("--end", default=None, help="结束日期 YYYY-MM-DD, 默认取最新")
    parser.add_argument("--dry-run", action="store_true", help="只计算不写影子表")
    parser.add_argument("--official", action="store_true",
                        help="额外用 M2 正式口径计算阶段区分度")
    parser.add_argument("--report", default="data/r2_state_v2.json", help="报告路径")
    args = parser.parse_args()

    res = build_shadow(start=args.start, end=args.end, dry_run=args.dry_run)
    if not res.get("ok"):
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    if args.official and not args.dry_run:
        from services.rotation_eval.state_consistency import build_state_report
        official = {}
        for src in (None, "v2"):
            r = build_state_report(
                start=res["compare"]["formal_start"], end=res["end"],
                member_weight=True, force=True, stage_source=src)
            comps = {c["key"]: c for c in (r.get("components") or [])}
            official[src or "v1"] = {
                "stage_separation": comps["stage_separation"]["score"],
                "composite": r.get("summary", {}).get("composite"),
            }
        res["official"] = official
        sep = official["v2"]["stage_separation"]
        res["compare"]["checks"]["G1.2_stage_sep_ge_060"] = bool(sep >= 0.60)
        res["compare"]["checks_row_weighted"]["G1.2_stage_sep_ge_060"] = bool(sep >= 0.60)
        res["compare"]["passed"] = all(res["compare"]["checks"].values())
        res["compare"]["passed_row_weighted"] = all(
            res["compare"]["checks_row_weighted"].values())

    report_path = Path(args.report)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        json.dumps(res, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )

    comp = res["compare"]
    keys = ("neutral_share", "forward", "backward", "forward_backward_ratio",
            "stage_separation", "avg_days", "ebb_episodes")
    summary = {
        "ok": True,
        "start": res["start"],
        "end": res["end"],
        "rows": res["rows"],
        "written": res["written"],
        "dry_run": res["dry_run"],
        "checks": comp["checks"],
        "checks_row_weighted": comp["checks_row_weighted"],
        "passed": comp["passed"],
        "passed_row_weighted": comp["passed_row_weighted"],
        "official": res.get("official"),
        "formal": {
            "v1": {k: comp["formal"]["v1"].get(k) for k in keys},
            "v2": {k: comp["formal"]["v2"].get(k) for k in keys},
        },
        "report": str(report_path),
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
