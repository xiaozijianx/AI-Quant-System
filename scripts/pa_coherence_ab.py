# -*- coding: utf-8 -*-
"""P1-4 对照实验：coherence 三项校验 开 / 关，同一帧各跑一次。

目的不是证明"开更好"，而是量出**代价**：多触发几次重试、多花多少 token、
结论会不会因此改变。数据出来后才知道默认该开还是关。

用法：
    python scripts/pa_coherence_ab.py            # 默认 3 个案例
    python scripts/pa_coherence_ab.py --cases 5
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

OUT_DIR = ROOT / "outputs" / "pa_coherence"

# (代码, 周期, 根数)
DEFAULT_CASES = [
    ("600519.SH", "1d", 100),
    ("000001.SZ", "1d", 100),
    ("300750.SZ", "1h", 100),
]


def _run(frame, *, coherence: bool, alias: str | None) -> dict:
    from services.pa_analysis.provider import build_settings
    from services.pa_analysis.runner import PARunner

    settings = build_settings(
        alias,
        bar_count=len(frame.bars),
        stance="balanced",
        coherence_checks=coherence,
    )
    runner = PARunner(settings=settings)
    t0 = time.time()
    events: list[str] = []

    try:
        result = runner.analyze(
            frame,
            mode="full",
            on_event=lambda name, label: events.append(name),
        )
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "elapsed": round(time.time() - t0, 1),
            "events": events,
        }

    view = result.view or {}
    s1 = view.get("stage1") or {}
    s2 = view.get("stage2") or {}
    usage = view.get("usage") or {}
    return {
        "ok": True,
        "elapsed": round(time.time() - t0, 1),
        "stage1_retries": events.count("Stage1Retry"),
        "stage2_retries": events.count("Stage2Retry"),
        "input": usage.get("input", 0),
        "cached": usage.get("cached", 0),
        "output": usage.get("output", 0),
        "cycle_position": s1.get("cycle_position", ""),
        "direction": s1.get("direction", ""),
        "gate_result": s1.get("gate_result", ""),
        "order_type": s2.get("order_type", ""),
        "terminal": s2.get("terminal_outcome", ""),
        "trade_confidence": s2.get("trade_confidence"),
        "record_id": view.get("record_id", ""),
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--cases", type=int, default=len(DEFAULT_CASES))
    ap.add_argument("--alias", default="")
    args = ap.parse_args()

    from services.pa_analysis.datafeed import build_frame

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    rows: list[dict] = []
    for symbol, timeframe, bars in DEFAULT_CASES[: args.cases]:
        print(f"\n=== {symbol} {timeframe} {bars} 根 ===", flush=True)
        frame = build_frame(symbol, timeframe, bars)
        for coherence in (False, True):
            tag = "开" if coherence else "关"
            print(f"  coherence={tag} 运行中…", flush=True)
            res = _run(frame, coherence=coherence, alias=args.alias or None)
            res.update({"symbol": symbol, "timeframe": timeframe, "coherence": coherence})
            rows.append(res)
            if res.get("ok"):
                print(
                    f"    {res['elapsed']}s 重试 s1={res['stage1_retries']} s2={res['stage2_retries']} "
                    f"in={res['input']} cached={res['cached']} out={res['output']} "
                    f"→ {res['cycle_position']}/{res['direction']}/{res['order_type']}",
                    flush=True,
                )
            else:
                print(f"    失败：{res.get('error')}", flush=True)
            (OUT_DIR / "ab.json").write_text(
                json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8"
            )

    # 汇总
    print("\n=== 汇总 ===")
    for symbol, timeframe, _ in DEFAULT_CASES[: args.cases]:
        pair = [r for r in rows if r["symbol"] == symbol and r["timeframe"] == timeframe]
        if len(pair) != 2:
            continue
        off, on = pair[0], pair[1]
        if not (off.get("ok") and on.get("ok")):
            print(f"{symbol} {timeframe}: 有失败，跳过")
            continue
        d_in = on["input"] - off["input"]
        d_out = on["output"] - off["output"]
        same = (
            off["cycle_position"] == on["cycle_position"]
            and off["order_type"] == on["order_type"]
        )
        print(
            f"{symbol} {timeframe}: 重试 {off['stage1_retries'] + off['stage2_retries']}"
            f"→{on['stage1_retries'] + on['stage2_retries']}，"
            f"输入 {d_in:+d}、输出 {d_out:+d}、耗时 {off['elapsed']}→{on['elapsed']}s，"
            f"结论{'一致' if same else '改变'}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
