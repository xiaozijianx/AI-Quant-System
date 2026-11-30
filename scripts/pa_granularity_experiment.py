# -*- coding: utf-8 -*-
"""粒度敏感性实验：同一标的、同一天，分别按日线与 60 分钟线各跑一次两阶段分析。

目的：判断这套 Brooks 知识库在本系统数据上更适合哪个周期——如果两个周期给出的
市场状态（cycle_position）与方向（direction）差异很大，说明"同一套逻辑跑所有周期"
在本系统中并不成立，后续必须按周期分流；如果一致，则说明知识库的"按根定义"
确实与周期无关，只需要换算绝对时间。

用法：python scripts/pa_granularity_experiment.py [代码] [日线根数] [小时线根数]
结果：outputs/pa_granularity.json + 控制台对比表
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from services.pa_analysis import datafeed  # noqa: E402
from services.pa_analysis.runner import PARunner  # noqa: E402


def run_one(symbol: str, timeframe: str, bars: int) -> dict:
    frame = datafeed.build_frame(symbol, timeframe, bars)
    runner = PARunner(bar_count=bars)
    t0 = time.time()
    result = runner.analyze(frame)
    view = result.view or {}
    s1 = view.get("stage1") or {}
    s2 = view.get("stage2") or {}
    return {
        "timeframe": timeframe,
        "bars": len(frame.bars),
        "elapsed_s": round(time.time() - t0, 1),
        "record_path": str(result.record_path or ""),
        "cycle_position": s1.get("cycle_position"),
        "alt_position": s1.get("alternative_cycle_position"),
        "direction": s1.get("direction"),
        "gate_result": s1.get("gate_result"),
        "diagnosis_confidence": s1.get("diagnosis_confidence"),
        "patterns": s1.get("detected_patterns") or [],
        "order_type": s2.get("order_type"),
        "order_direction": s2.get("order_direction"),
        "entry": s2.get("entry_price"),
        "stop": s2.get("stop_loss_price"),
        "tp1": s2.get("take_profit_price"),
        "trade_confidence": s2.get("trade_confidence"),
        "terminal": s2.get("terminal_outcome") or s2.get("terminal_label"),
        "usage": view.get("usage") or {},
        "strategy_files": len(view.get("strategy_files_used") or []),
    }


def main() -> int:
    symbol = sys.argv[1] if len(sys.argv) > 1 else "600519.SH"
    bars_d = int(sys.argv[2]) if len(sys.argv) > 2 else 150
    bars_h = int(sys.argv[3]) if len(sys.argv) > 3 else 150

    out: dict = {"symbol": symbol, "runs": []}
    for tf, n in (("1d", bars_d), ("1h", bars_h)):
        print(f"=== {symbol} {tf} {n} 根 ===", flush=True)
        try:
            out["runs"].append(run_one(symbol, tf, n))
        except Exception as exc:  # noqa: BLE001
            print("失败:", exc, flush=True)
            out["runs"].append({"timeframe": tf, "error": str(exc)})
        print(json.dumps(out["runs"][-1], ensure_ascii=False), flush=True)

    keys = ("cycle_position", "direction", "gate_result", "diagnosis_confidence",
            "order_type", "order_direction", "trade_confidence", "terminal")
    print("\n=== 对比 ===")
    for key in keys:
        values = [str(r.get(key)) for r in out["runs"]]
        same = "一致" if len(set(values)) == 1 else "不同"
        print(f"{key:22s} {values[0]:>12s} | {values[1]:>12s}   {same}")
    out["agreement"] = {
        key: len({str(r.get(key)) for r in out["runs"]}) == 1 for key in keys
    }

    target = ROOT / "outputs" / "pa_granularity.json"
    target.parent.mkdir(exist_ok=True)
    target.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n写入", target)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
