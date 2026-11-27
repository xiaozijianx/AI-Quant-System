# -*- coding: utf-8 -*-
"""evt_v4 结果锚点: 构建 + 四类校验 + 基线/双窗评估."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation.rotation_core import member_set_eval_start
from services.rotation_eval.event_anchor import (ANCHOR_START, ANCHOR_VERSION,
                                                 PARAM_SET, build_anchor_labels)
from services.rotation_eval.event_anchor_validation import validate_anchors
from services.rotation_eval.event_eval import evaluate_baseline, evaluate_split

EVAL_START = member_set_eval_start()
FAMILY = {"S": "start", "E": "ebb"}
STARTS = {"S": EVAL_START, "E": EVAL_START}


def main():
    parser = argparse.ArgumentParser(description="evt_v4 结果锚点")
    parser.add_argument("--start", default=ANCHOR_START)
    parser.add_argument("--eval-start", default=EVAL_START,
                        help="评估窗口起点, 默认口径生效日后首个交易日")
    parser.add_argument("--end", default="2026-10-30")
    parser.add_argument("--output", default="data/rotation_event_anchors.json")
    args = parser.parse_args()

    built = build_anchor_labels(args.start, args.end)
    print(json.dumps(built, ensure_ascii=False, indent=2))
    val = validate_anchors(args.start, args.end, eval_start=args.eval_start)
    print("\n四类校验:")
    for r in val.get("types", []):
        print(f"{r['event_type']}[{r['family']}] ev={r['events']} "
              f"outcome={r['outcome_mean']}% size_corr={r['size_corr']} "
              f"rate_corr={r.get('rate_corr')} passed={r['passed']}")
        print("   buckets:", r["buckets"])
    print("锚点收口:", val.get("anchors_closed"), "可复现:", val.get("reproducible"))

    base = evaluate_baseline(signal_start=args.eval_start, end=args.end,
                             version=ANCHOR_VERSION, param_set=PARAM_SET,
                             event_family=FAMILY, eval_starts=STARTS)
    split = evaluate_split(args.eval_start, "2026-09-15", "2026-09-16", args.end,
                           version=ANCHOR_VERSION, param_set=PARAM_SET,
                           event_family=FAMILY, eval_starts=STARTS)
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"validation": val, "baseline": base, "split": split},
                              ensure_ascii=False, indent=2, default=str),
                   encoding="utf-8")
    print(f"\n报告已写入 {out}")

    if base.get("ok"):
        print("\n基线（h=10）:")
        rows = [r for r in base["results"] if r["horizon"] == 10 and r["auc"]]
        for et in ("S", "E"):
            sub = sorted([r for r in rows if r["event_type"] == et],
                         key=lambda x: x["auc"], reverse=True)
            if sub:
                b = sub[0]
                print(f"  {et}: {b['signal']} AUC={b['auc']} CI={b['auc_ci']} "
                      f"lift={b['lift']} 提前={b['lead_median']} 事件={b['n_events']}")
    if split.get("ok"):
        print("\n双窗均过门槛:")
        hits = [r for r in split["consistency"]
                if r["pass_diag"] and r["pass_val"]]
        if not hits:
            print("  无")
        for r in sorted(hits, key=lambda x: x["auc_val"], reverse=True)[:10]:
            print(f"  {r['event_type']} h={r['horizon']} {r['signal']} "
                  f"AUC {r['auc_diag']}->{r['auc_val']} 提前 {r['lead_diag']}/{r['lead_val']}")


if __name__ == "__main__":
    main()
