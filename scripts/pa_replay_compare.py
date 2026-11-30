# -*- coding: utf-8 -*-
"""PA 回放批次对照（0 token，纯离线读 outputs/pa_replay/*/cases/*.json）。

用法：
    python scripts/pa_replay_compare.py                 # 默认对照 default 与 oos1
    python scripts/pa_replay_compare.py --a default --b oos1

输出：两批的整体指标并排、按票/按周期位置的分组、以及闸门命中数。
"""
from __future__ import annotations

import argparse
import json
import math
from collections import defaultdict
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
REPLAY_DIR = ROOT / "outputs" / "pa_replay"


def load_batch(tag: str) -> list[dict[str, Any]]:
    d = REPLAY_DIR / (tag if tag != "default" else "") / "cases"
    if not d.exists():
        d = REPLAY_DIR / "cases"
    out: list[dict[str, Any]] = []
    for p in sorted(d.glob("*.json")):
        try:
            out.append(json.loads(p.read_text(encoding="utf-8")))
        except Exception:  # noqa: BLE001
            continue
    return out


def stats(cases: list[dict[str, Any]]) -> dict[str, Any]:
    ok = [c for c in cases if c.get("status") == "ok"]
    trades = [c for c in ok if (c.get("settlement") or {}).get("filled")]
    rs = [float((c["settlement"] or {}).get("r") or 0.0) for c in trades]
    wins = [r for r in rs if r > 0]
    n = len(rs)
    total = sum(rs)
    avg = total / n if n else 0.0
    sd = math.sqrt(sum((r - avg) ** 2 for r in rs) / (n - 1)) if n > 1 else 0.0
    se = sd / math.sqrt(n) if n else 0.0
    t = avg / se if se else 0.0
    ci = (avg - 1.96 * se, avg + 1.96 * se) if se else (0.0, 0.0)
    gated = [c for c in ok if (c.get("policy") or {}).get("gate")]
    signals = [c for c in ok if ((c.get("stage2") or {}).get("terminal_outcome") == "trade")]
    return {
        "cases": len(cases), "ok": len(ok), "signals": len(signals),
        "filled": n, "not_filled": len([c for c in ok
                                        if (c.get("settlement") or {}).get("status") == "not_filled"]),
        "target": len([r for r in rs if r > 0]), "stopped": len([r for r in rs if r <= 0]),
        "win_rate": round(100.0 * len(wins) / n, 1) if n else 0.0,
        "total_r": round(total, 2), "avg_r": round(avg, 2),
        "sd": round(sd, 3), "se": round(se, 3), "t": round(t, 2),
        "ci_low": round(ci[0], 2), "ci_high": round(ci[1], 2),
        "gated": len(gated), "waits": len([c for c in ok
                                           if (c.get("settlement") or {}).get("status") == "no_trade"]),
    }


def group(cases: list[dict[str, Any]], key: str) -> dict[str, dict[str, Any]]:
    buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for c in cases:
        if c.get("status") != "ok":
            continue
        if key == "symbol":
            k = c.get("symbol") or "?"
        elif key == "cycle":
            k = ((c.get("stage1") or {}).get("cycle_position") or "?")
        else:
            k = "?"
        buckets[k].append(c)
    return {k: stats(v) for k, v in sorted(buckets.items())}


def _row(label: str, a: dict[str, Any], b: dict[str, Any]) -> str:
    def f(d, k, fmt="{:.2f}"):
        v = d.get(k)
        if v is None:
            return "-"
        if isinstance(v, (int, float)):
            return fmt.format(v)
        return str(v)
    return (f"| {label} | {f(a,'cases','{:.0f}')} / {f(a,'filled','{:.0f}')} | "
            f"{f(a,'win_rate','{:.1f}')}% | {f(a,'total_r')} | {f(a,'avg_r')} | "
            f"{f(b,'cases','{:.0f}')} / {f(b,'filled','{:.0f}')} | {f(b,'win_rate','{:.1f}')}% | "
            f"{f(b,'total_r')} | {f(b,'avg_r')} |")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="PA 回放批次对照")
    ap.add_argument("--a", default="default", help="基准批次（默认 default = 首批 20 天）")
    ap.add_argument("--b", default="oos1", help="对照批次（默认 oos1 = 样本外 20 天）")
    args = ap.parse_args(argv)

    a_cases, b_cases = load_batch(args.a), load_batch(args.b)
    if not a_cases or not b_cases:
        print(f"批次缺失：{args.a}={len(a_cases)} 例，{args.b}={len(b_cases)} 例")
        return 1
    a, b = stats(a_cases), stats(b_cases)

    print(f"# 回放对照：`{args.a}` vs `{args.b}`\n")
    print("| 指标 | " + args.a + " | " + args.b + " |")
    print("|---|---|---|")
    for k, label in [
        ("cases", "案例数"), ("signals", "交易信号"), ("filled", "成交"),
        ("not_filled", "未触及入场"), ("target", "止盈"), ("stopped", "止损/到期亏损"),
        ("win_rate", "胜率 %"), ("total_r", "总 R"), ("avg_r", "每笔 R"),
        ("t", "t 值"), ("ci_low", "95% CI 下界"), ("ci_high", "95% CI 上界"),
        ("gated", "闸门拦截"), ("waits", "不下单"),
    ]:
        va, vb = a.get(k), b.get(k)
        fmt = "{:.2f}" if isinstance(va, float) or isinstance(vb, float) else "{}"
        print(f"| {label} | {fmt.format(va)} | {fmt.format(vb)} |")

    for key, title in (("symbol", "按票"), ("cycle", "按周期位置")):
        ga, gb = group(a_cases, key), group(b_cases, key)
        keys = sorted(set(ga) | set(gb))
        print(f"\n## {title}\n")
        print(f"| 分组 | {args.a} 例/成交 | 胜率 | 总R | 每笔R | {args.b} 例/成交 | 胜率 | 总R | 每笔R |")
        print("|---|---|---|---|---|---|---|---|---|")
        for k in keys:
            print(_row(k, ga.get(k, {}), gb.get(k, {})))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
