# -*- coding: utf-8 -*-
"""M5 P4: E1 受约束模型基线.

用法:
  python scripts/run_event_model.py
  python scripts/run_event_model.py --end 2026-11-05 --output data/rotation_event_model.json
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation.rotation_core import execute_query
from services.rotation_eval.event_model import HORIZONS, evaluate_model


def _latest_trade_date() -> str:
    """最新交易日; 不写死截止日, 避免报告过期."""
    rows = execute_query("SELECT MAX(trade_date) AS d FROM trade_stock_daily")
    return str(rows[0]["d"])[:10] if rows and rows[0]["d"] else ""


def main():
    parser = argparse.ArgumentParser(description="M5 P4 模型基线")
    parser.add_argument("--split-end", default="2026-09-15")
    parser.add_argument("--validation-start", default="2026-09-16")
    parser.add_argument("--end", default=None, help="截止日, 默认最新交易日")
    parser.add_argument("--output", default="data/rotation_event_model.json")
    args = parser.parse_args()
    if not args.end:
        args.end = _latest_trade_date()

    results = []
    for h in HORIZONS:
        r = evaluate_model(horizon=h, split_end=args.split_end,
                           validation_start=args.validation_start, end=args.end)
        results.append(r)
        if not r.get("ok"):
            print(f"h={h}: {r.get('message')}")
            continue
        print(f"h={h} 训练 {r['train_days']} 日 / 验证 {r['test_days']} 日, "
              f"事件基准率 {r['prevalence_train']:.2%}")
        for name in ("const", "crowding", "full"):
            m = r["models"][name]
            print(f"  {name:8s} PR-AUC {m.get('pr_auc')} Brier {m.get('brier')} "
                  f"precision@20 {m.get('precision20')} lift {m.get('lift20')}")
        print(f"  时间块 CV：crowding PR-AUC {r['cv']['crowding'].get('pr_auc')} / "
              f"full PR-AUC {r['cv']['full'].get('pr_auc')}；"
              f"门槛通过={r['gate_pass']}")

    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"results": results}, ensure_ascii=False,
                              indent=2, default=str), encoding="utf-8")
    print(f"\n报告已写入 {out}")


if __name__ == "__main__":
    main()
