# -*- coding: utf-8 -*-
"""构建 M5 事件标签并输出事件基线报告.

用法:
  python scripts/run_rotation_events.py
  python scripts/run_rotation_events.py --skip-build --output data/rotation_event_baseline.json
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation_eval.events import (
    DEFAULT_START,
    EVENT_VERSION,
    PARAM_SET,
    SIGNAL_START,
    build_event_labels,
)
from services.rotation_eval.event_eval import evaluate_baseline


def _print_summary(report):
    counts = {r["event_type"]: r for r in report["event_counts"]}
    print("事件数（episode）:")
    for k in ("E1", "E2", "E3", "E4", "B1", "B2", "B3"):
        c = counts.get(k)
        if c:
            print(f"  {k}: {c['episodes']} 次 / {c['concepts']} 概念")

    print("\n基线（horizon=10，按 AUC 排序，已剔除同源信号）:")
    rows = [r for r in report["results"] if r["horizon"] == 10]
    for etype in ("E1", "E2", "E3", "E4", "B1", "B2", "B3"):
        sub = [r for r in rows if r["event_type"] == etype and r["auc"] is not None]
        sub.sort(key=lambda r: r["auc"], reverse=True)
        if not sub:
            print(f"  {etype}: 暂无可评估信号")
            continue
        best = sub[0]
        print(f"  {etype}: 最佳 {best['signal']} AUC={best['auc']} "
              f"CI={best['auc_ci']} lift={best['lift']} "
              f"recall={best['recall20']} 提前={best['lead_median']}日")

    print("\n放行门槛候选（启动 AUC≥0.60 且 CI 下限>0.50）:")
    hits = []
    for r in report["results"]:
        if r["event_family"] != "start" or r["auc"] is None:
            continue
        ci = r["auc_ci"] or [None, None]
        if r["auc"] >= 0.60 and ci[0] is not None and ci[0] > 0.50:
            hits.append(r)
    if not hits:
        print("  无")
    for r in sorted(hits, key=lambda x: x["auc"], reverse=True)[:10]:
        print(f"  {r['event_type']} h={r['horizon']} {r['signal']} "
              f"AUC={r['auc']} CI={r['auc_ci']} 提前={r['lead_median']}日")


def main():
    parser = argparse.ArgumentParser(description="M5 事件标签与基线")
    parser.add_argument("--start", default=DEFAULT_START, help="标签起始日期")
    parser.add_argument("--end", default=None, help="标签结束日期")
    parser.add_argument("--signal-start", default=SIGNAL_START, help="评估信号起点")
    parser.add_argument("--version", default=EVENT_VERSION)
    parser.add_argument("--param-set", default=PARAM_SET)
    parser.add_argument("--skip-build", action="store_true", help="跳过标签重建")
    parser.add_argument("--output", default="data/rotation_event_baseline.json")
    args = parser.parse_args()

    if not args.skip_build:
        built = build_event_labels(start=args.start, end=args.end)
        print(json.dumps(built, ensure_ascii=False, indent=2))

    report = evaluate_baseline(signal_start=args.signal_start, end=args.end,
                               version=args.version, param_set=args.param_set)
    if not report.get("ok"):
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str),
                   encoding="utf-8")
    print(f"\n报告已写入 {out}")
    _print_summary(report)


if __name__ == "__main__":
    main()
