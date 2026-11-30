# -*- coding: utf-8 -*-
"""提示词成本审计（P1-8）：不调用模型，只读已有记录。

回答三个问题：

1. 450 KB 策略库到底灌进去多少？——按 ``strategy_files_used`` 实际加载量统计。
2. 命中文件数会不会失控？——看分布，而不是看单次。
3. 阶段二提示词的钱花在哪？——系统提示 / 策略文件 / K 线表分别占多少字符。

用法::

    python scripts/pa_prompt_audit.py            # 全量记录
    python scripts/pa_prompt_audit.py --timeframe 1d --limit 200
    python scripts/pa_prompt_audit.py --json     # 额外打印 JSON

输出 ``outputs/pa_prompt_audit.json``。
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from services.pa_analysis import RECORDS_DIR  # noqa: E402
from services.pa_analysis.runner import prompt_composition  # noqa: E402

OUT_DIR = ROOT / "outputs"


def _load_records(timeframe: str, limit: int) -> list[tuple[Path, dict]]:
    files = sorted(
        Path(RECORDS_DIR).glob("*.json"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    out: list[tuple[Path, dict]] = []
    for path in files:
        if len(out) >= limit:
            break
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        meta = raw.get("meta") or {}
        if timeframe and str(meta.get("timeframe") or "") != timeframe:
            continue
        out.append((path, raw))
    return out


def _bucket(count: int) -> str:
    if count <= 6:
        return "1-6"
    if count <= 10:
        return "7-10"
    if count <= 14:
        return "11-14"
    return "15+"


def audit(timeframe: str = "", limit: int = 400) -> dict:
    records = _load_records(timeframe, limit)
    file_counts: Counter[int] = Counter()
    bucket_tokens: dict[str, list[int]] = {}
    comps: list[dict] = []
    two_stage = 0

    for _path, raw in records:
        usage = (raw.get("stage2_response") or {}).get("usage") or {}
        if not usage:
            continue
        two_stage += 1
        files = list(raw.get("strategy_files_used") or [])
        file_counts[len(files)] += 1
        bucket_tokens.setdefault(_bucket(len(files)), []).append(
            int(usage.get("prompt_tokens") or 0)
        )
        comp = prompt_composition(raw)
        if comp:
            comps.append(comp)

    buckets = {
        name: {
            "n": len(vals),
            "median_input": int(statistics.median(vals)) if vals else 0,
            "max_input": max(vals) if vals else 0,
        }
        for name, vals in sorted(bucket_tokens.items())
    }

    def _median(key: str) -> float:
        vals = [float(c.get(key) or 0) for c in comps]
        return round(statistics.median(vals), 1) if vals else 0.0

    over_10 = sum(n for count, n in file_counts.items() if count > 10)
    return {
        "records_scanned": len(records),
        "two_stage_records": two_stage,
        "strategy_file_counts": dict(sorted(file_counts.items())),
        "max_files": max(file_counts) if file_counts else 0,
        "over_10": over_10,
        "over_10_pct": round(100.0 * over_10 / two_stage, 1) if two_stage else 0.0,
        "tokens_by_bucket": buckets,
        "composition_median": {
            "prompt_chars": _median("prompt_chars"),
            "system_chars": _median("system_chars"),
            "strategy_chars": _median("strategy_chars"),
            "strategy_pct": _median("strategy_pct"),
            "table_chars": _median("table_chars"),
            "table_pct": _median("table_pct"),
            "library_chars": _median("library_chars"),
        },
        "timeframe": timeframe or "全部",
    }


def _print(result: dict) -> None:
    print(f"扫描记录 {result['records_scanned']} 条，其中两阶段 {result['two_stage_records']} 条"
          f"（周期 {result['timeframe']}）")
    print("\n策略文件命中数分布：")
    for count, n in result["strategy_file_counts"].items():
        print(f"  {count:>2} 个文件：{n:>3} 次")
    print(f"最多 {result['max_files']} 个；>10 个的有 {result['over_10']} 次"
          f"（{result['over_10_pct']}%）")

    print("\n按文件数分桶看阶段二输入 token：")
    for name, info in result["tokens_by_bucket"].items():
        print(f"  {name:>5} 个：n={info['n']:>3} 中位 {info['median_input']:>7}"
              f" 最大 {info['max_input']:>7}")

    comp = result["composition_median"]
    if comp["prompt_chars"]:
        print("\n阶段二提示词构成（中位）：")
        print(f"  总字符 {comp['prompt_chars']:.0f}")
        print(f"  系统提示 {comp['system_chars']:.0f}")
        print(f"  策略文件 {comp['strategy_chars']:.0f}（{comp['strategy_pct']}%）")
        print(f"  K 线表   {comp['table_chars']:.0f}（{comp['table_pct']}%）")
        print(f"  策略库总量 {comp['library_chars']:.0f}（参照）")


def main() -> int:
    parser = argparse.ArgumentParser(description="提示词成本审计（0 token）")
    parser.add_argument("--timeframe", default="", help="只统计某周期，如 1d / 1h")
    parser.add_argument("--limit", type=int, default=400, help="最多扫描多少条记录")
    parser.add_argument("--json", action="store_true", help="额外打印 JSON")
    args = parser.parse_args()

    result = audit(args.timeframe, args.limit)
    _print(result)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    path = OUT_DIR / "pa_prompt_audit.json"
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n已写入 {path}")
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
