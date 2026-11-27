# -*- coding: utf-8 -*-
"""D1 微观结构特征构建入口; 只读派生, 不改生产口径."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation_eval.micro_features import build  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="D1 微观结构特征构建")
    parser.add_argument("--start", default="2025-01-02")
    parser.add_argument("--end", default="2026-11-16")
    parser.add_argument("--report", default="data/d1_micro_features_report.json")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    res = build(args.start, args.end, write=not args.dry_run)
    path = ROOT / args.report
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(res, ensure_ascii=False, indent=2, default=str),
                    encoding="utf-8")

    print(f"D1 完成: {args.start} ~ {args.end}, 记录 {res.get('records')}")
    print(f"报告: {path}")
    for key, item in (res.get("coverage") or {}).items():
        print(f"{key:<20} rows={item['rows']:<8} days={item['days']:<4} "
              f"coverage={item['coverage']}")
    uni = (res.get("univariate") or {}).get("strict") or {}
    for key, item in (uni.get("features") or {}).items():
        f3 = item.get("fwd3") or {}
        s3 = item.get("seal3") or {}
        d5 = item.get("dd5") or {}
        print(f"[strict] {key:<20} fwd3={f3.get('top_bottom_pp')}pp "
              f"ic={f3.get('ic_mean')} | seal3 lift={s3.get('top_lift')} | "
              f"dd5 auc={d5.get('auc')} top={d5.get('top_precision')} "
              f"lift={d5.get('top_lift')} base={d5.get('base_rate')}")


if __name__ == "__main__":
    main()
