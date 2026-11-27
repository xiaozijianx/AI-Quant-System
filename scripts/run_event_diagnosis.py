# -*- coding: utf-8 -*-
"""M5 P3: 诊断窗/验证窗切分 + H1/H2 诊断 + 退潮回撤规避."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation.rotation_core import execute_query
from services.rotation_eval.events import SIGNAL_START
from services.rotation_eval.event_eval import evaluate_split, ebb_drawdown_avoidance
from services.rotation_eval.event_diagnosis import diagnose


def _latest_trade_date() -> str:
    """最新交易日; 不写死截止日, 避免报告过期."""
    rows = execute_query("SELECT MAX(trade_date) AS d FROM trade_stock_daily")
    return str(rows[0]["d"])[:10] if rows and rows[0]["d"] else ""


def main():
    parser = argparse.ArgumentParser(description="M5 P3 诊断")
    parser.add_argument("--start", default="2026-07-03")
    parser.add_argument("--split-end", default="2026-09-15")
    parser.add_argument("--validation-start", default="2026-09-16")
    parser.add_argument("--end", default=None, help="截止日, 默认最新交易日")
    parser.add_argument("--output", default="data/rotation_event_p3.json")
    args = parser.parse_args()
    if not args.end:
        args.end = _latest_trade_date()

    split = evaluate_split(args.start, args.split_end, args.validation_start, args.end)
    diag = diagnose(args.start, args.end)
    avoid = ebb_drawdown_avoidance("2026-07-31", args.end, args.end, horizon=10)
    report = {"split": split, "diagnosis": diag, "ebb_avoidance": avoid}
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str),
                   encoding="utf-8")
    print(f"报告已写入 {out}\n")

    if split.get("ok"):
        print("诊断窗/验证窗一致性（启动/退潮，双窗均过门槛；E3 观察不参与）:")
        rows = [r for r in split["consistency"]
                if r["pass_diag"] and r["pass_val"] and r["event_type"] != "E3"]
        if not rows:
            print("  无")
        for r in sorted(rows, key=lambda x: x["auc_val"], reverse=True)[:10]:
            print(f"  {r['event_type']} h={r['horizon']} {r['signal']} "
                  f"AUC {r['auc_diag']} -> {r['auc_val']} "
                  f"提前 {r['lead_diag']}/{r['lead_val']} 日")
        print("\n方向不一致的信号数:",
              sum(1 for r in split["consistency"] if r["direction_same"] is False),
              "/", len(split["consistency"]))

    if diag.get("ok"):
        print("\nH1 阶段滞后（锚点 E1/E4）:")
        for r in diag["stage_lag"]:
            print(f"  {r['event_type']}: 事件前阶段领先 {r['lead_n']}、滞后 {r['lag_n']}、"
                  f"无变化 {r['none_n']}；滞后中位 {r['lag_median']} 日；"
                  f"事件前 5 日仍为 diverge 占 {r['prior5_diverge_share']}；"
                  f"判定滞后={r['stage_lag_verdict']}")
        print("H2 广度滞后（锚点 E1/E4）:")
        for r in diag["breadth_lag"]:
            print(f"  {r['event_type']}: 广度领先 {r['lead_n']}、滞后 {r['lag_n']}、"
                  f"无变化 {r['none_n']}；滞后中位 {r['lag_median']} 日；"
                  f"判定滞后={r['breadth_lag_verdict']}")
        d = diag["divergence"]
        print(f"  背离日对退潮: 样本 {d['divergence_pairs']}，"
              f"precision {d['precision']}，基准 {d['base_rate']}，lift {d['lift']}")

    if avoid.get("ok"):
        print("\n退潮回撤规避（Top20 vs 全样本，h=10，正值=Top20 回撤更深）:")
        for r in avoid["results"][:6]:
            print(f"  {r['signal']}: Top20 {r['top_dd_mean']}% vs 全样本 "
                  f"{r['universe_dd_mean']}%，规避 {r['avoidance_pp']}pp "
                  f"CI={r['avoidance_ci']} 过门槛={r['pass']}")


if __name__ == "__main__":
    main()
