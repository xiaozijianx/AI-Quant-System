# -*- coding: utf-8 -*-
"""稳定性审计：把已经跑过的记录按「同一份输入」分组，数结论重复率（0 token）。

为什么要这个脚本：模型端不做确定性约束（thinking 模式下上游客户端刻意不发
temperature），同一份 K 线两次调用可能给出不同判断。跑一遍新实验很贵且会触发
限流，所以先用**历史记录**回答「同样的输入，结论到底会不会变」。

分组依据（必须完全相同的输入指纹）：
    symbol + timeframe + bar_count + 最新一根的 (ts_open, close, volume)
——同一个交易时段里对同一只票重复提交，指纹才会相同。

输出：
    outputs/pa_stability.json  逐组明细
    标准输出                    分组数、组内一致率、字段级分歧分布
"""
from __future__ import annotations

import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RECORDS = ROOT / "services" / "pa_analysis" / "records"
OUT = ROOT / "outputs" / "pa_stability.json"

FIELDS = ("cycle_position", "direction", "gate_result", "order_type", "terminal")


def _stage1(raw: dict) -> dict:
    return raw.get("stage1_diagnosis") or {}


def _stage2(raw: dict) -> dict:
    d = raw.get("stage2_decision") or {}
    return d.get("decision") or d


def _terminal(raw: dict) -> str:
    return str(((raw.get("stage2_decision") or {}).get("terminal") or {}).get("outcome") or "")


def fingerprint(raw: dict) -> tuple | None:
    bars = raw.get("kline_data") or []
    if not bars:
        return None
    meta = raw.get("meta") or {}
    head = bars[0]
    return (
        str(meta.get("symbol") or ""),
        str(meta.get("timeframe") or ""),
        int(meta.get("bar_count") or len(bars)),
        head.get("ts_open"),
        round(float(head.get("close") or 0.0), 4),
        round(float(head.get("volume") or 0.0), 2),
    )


def collect() -> dict:
    groups: dict[tuple, list[dict]] = defaultdict(list)
    skipped = 0
    for path in sorted(RECORDS.glob("*.json")):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            skipped += 1
            continue
        if raw.get("exception"):
            skipped += 1
            continue
        fp = fingerprint(raw)
        if fp is None:
            skipped += 1
            continue
        s1, s2 = _stage1(raw), _stage2(raw)
        groups[fp].append(
            {
                "record_id": path.stem,
                "stage1": {
                    "cycle_position": s1.get("cycle_position"),
                    "alternative_cycle_position": s1.get("alternative_cycle_position"),
                    "direction": s1.get("direction"),
                    "gate_result": s1.get("gate_result"),
                    "diagnosis_confidence": s1.get("diagnosis_confidence"),
                    "detected_patterns": s1.get("detected_patterns") or [],
                },
                "stage2": {
                    "order_type": s2.get("order_type"),
                    "order_direction": s2.get("order_direction"),
                    "entry_price": s2.get("entry_price"),
                    "stop_loss_price": s2.get("stop_loss_price"),
                    "trade_confidence": s2.get("trade_confidence"),
                    "terminal": _terminal(raw),
                },
                "usage": (raw.get("usage_total") or {}).get("prompt_tokens"),
                "ts": (raw.get("meta") or {}).get("timestamp_local_iso"),
            }
        )
    return {"groups": groups, "skipped": skipped}


def summarize(groups: dict[tuple, list[dict]]) -> dict:
    rows = []
    for fp, items in groups.items():
        if len(items) < 2:
            continue
        diffs = {}
        for field in FIELDS:
            values = []
            for it in items:
                if field in ("cycle_position", "direction", "gate_result"):
                    values.append(it["stage1"][field])
                elif field == "terminal":
                    values.append(it["stage2"]["terminal"])
                else:
                    values.append(it["stage2"][field])
            uniq = {v for v in values if v not in (None, "")}
            diffs[field] = {"values": values, "distinct": sorted(map(str, uniq)), "agree": len(uniq) <= 1}
        agree_flags = [d["agree"] for d in diffs.values() if d["values"]]
        rows.append(
            {
                "fingerprint": list(fp),
                "runs": len(items),
                "fully_agree": all(agree_flags) if agree_flags else False,
                "fields": diffs,
                "records": [it["record_id"] for it in items],
                "confidences": [it["stage1"]["diagnosis_confidence"] for it in items],
            }
        )
    rows.sort(key=lambda r: (r["fingerprint"][0], r["fingerprint"][1], r["fingerprint"][3] or 0))
    return {"repeat_groups": rows}


def main() -> int:
    data = collect()
    groups = data["groups"]
    summary = summarize(groups)
    rows = summary["repeat_groups"]

    field_disagree = Counter()
    for row in rows:
        for field, info in row["fields"].items():
            if info["values"] and not info["agree"]:
                field_disagree[field] += 1

    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(
        json.dumps({"repeat_groups": rows}, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print(f"记录目录：{RECORDS}")
    print(f"可用记录：{sum(len(v) for v in groups.values())} 条，跳过：{data['skipped']} 条")
    print(f"重复组（同一输入跑过 ≥2 次）：{len(rows)} 组")
    if rows:
        full = sum(1 for r in rows if r["fully_agree"])
        print(f"五字段完全一致：{full}/{len(rows)}（{full / len(rows):.0%}）")
        print("字段级分歧组数：" + ("、".join(f"{k}={v}" for k, v in field_disagree.most_common()) or "无"))
        print()
        for row in rows[:20]:
            fp = row["fingerprint"]
            print(f"— {fp[0]} {fp[1]} {fp[2]} 根 @ts={fp[3]} close={fp[4]}  ×{row['runs']}")
            for field in FIELDS:
                info = row["fields"][field]
                mark = "same" if info["agree"] else "DIFF"
                print(f"   [{mark}] {field:16s} {info['values']}")
            print(f"     诊断信心度 {row['confidences']}")
    print(f"\n明细已写入 {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
