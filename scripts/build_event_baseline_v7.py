# -*- coding: utf-8 -*-
"""按当前口径重算事件基线指标表(取代 evt_v5 时代离线产物).

背景: 页面的"事件评估(M5)"表读的是 `data/rotation_event_baseline.json`,
那是 2026-11-06 用 evt_v5 + 六档语义跑出来的快照。状态口径切到 hmm11 后,
继续读它等于拿旧世界的结论指导新世界。

做法: 不重写事件 mask(那是另一条研究链路), 而是直接用**生产事件表**
`rotation_event_label` 里当前口径(evt_v7)的事件, 复用 `event_eval.evaluate_baseline`
的同一套指标(事件窗口 AUC / lift / recall / 提前天数 / 事件后超额),
只把事件来源换成 E1~E5、B0~B3。

用法:
  python scripts/build_event_baseline_v7.py            # 默认写到 data/rotation_event_baseline_v7.json
  python scripts/build_event_baseline_v7.py --out xxx.json
"""
import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation.rotation_core import execute_query  # noqa: E402
from services.rotation_eval import eval_scope  # noqa: E402
from services.rotation_eval.event_eval import evaluate_baseline, evaluate_split  # noqa: E402
from services.rotation_eval.events import SIGNAL_START  # noqa: E402

# 事件族: 与 events_v2.EVENT_ROLE 的含义对齐(start=启动/预警, ebb=退潮/确认, observe=观察)
EVENT_FAMILY_V7: Dict[str, str] = {
    "E1": "start", "E2": "start", "E3": "observe", "E4": "start",
    "E5": "start", "B0": "start",
    "B1a": "ebb", "B1b": "ebb", "B2": "ebb", "B3": "ebb",
}
EVENT_NAMES_V7: Dict[str, str] = {
    "E1": "阶段启动", "E2": "高位启动", "E3": "放量突破", "E4": "冷门反转",
    "E5": "破位反转", "B0": "高潮加速",
    "B1a": "阶段退潮", "B1b": "退潮延续", "B2": "拥挤退潮", "B3": "涨停退潮",
}


def load_production_events(start: str, end: str, version: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, concept_code, event_type
        FROM rotation_event_label
        WHERE event_version = %s AND trade_date BETWEEN %s AND %s
        """, (version, start, end))
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame.from_records(rows)
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["event_family"] = df["event_type"].map(EVENT_FAMILY_V7).fillna("observe")
    df["trigger_value"] = None
    df["stage"] = ""
    df["stage_days"] = None
    df["is_backfilled"] = False
    return df.sort_values(["trade_date", "event_type", "concept_code"]).reset_index(drop=True)


def main() -> int:
    ap = argparse.ArgumentParser(description="按当前口径重算事件基线")
    ap.add_argument("--start", default=SIGNAL_START)
    ap.add_argument("--end", default="")
    ap.add_argument("--version", default="")
    ap.add_argument("--out", default="data/rotation_event_baseline_v7.json")
    ap.add_argument("--diag-start", default="", help="诊断窗起点, 默认同 --start")
    ap.add_argument("--split", default="2026-10-01", help="诊断窗终点/验证窗起点")
    ap.add_argument("--no-split", action="store_true", help="跳过双窗, 只算全窗")
    args = ap.parse_args()

    version = args.version or eval_scope.event_version()
    end = args.end
    if not end:
        row = execute_query(
            "SELECT MAX(trade_date)::text AS d FROM rotation_event_label "
            "WHERE event_version = %s", (version,))
        end = row[0]["d"] if row else ""
    if not end:
        print(json.dumps({"ok": False, "message": "无事件数据"}, ensure_ascii=False))
        return 1

    events = load_production_events(args.start, end, version)
    if events.empty:
        print(json.dumps({"ok": False, "message": f"{version} 在窗口内无事件"},
                         ensure_ascii=False))
        return 1

    starts: Dict[str, str] = {t: args.start for t in EVENT_FAMILY_V7}
    report = evaluate_baseline(
        signal_start=args.start, end=end,
        events=events, event_family=EVENT_FAMILY_V7, eval_starts=starts,
        version=version,
    )
    if not report.get("ok"):
        print(json.dumps(report, ensure_ascii=False))
        return 1

    # 补齐页面需要的字段(类型中文名/族), 并按族分组
    by_type = events.groupby("event_type").agg(
        episodes=("concept_code", "size"),
        concepts=("concept_code", "nunique"),
    ).reset_index()
    report["event_counts"] = [
        {"event_type": r.event_type, "episodes": int(r.episodes),
         "concepts": int(r.concepts)} for r in by_type.itertuples()
    ]
    for row in report.get("results", []):
        row["name"] = EVENT_NAMES_V7.get(row.get("event_type"), row.get("event_type"))
        row["event_family"] = EVENT_FAMILY_V7.get(row.get("event_type"), "observe")

    report["state_version"] = eval_scope.state_version()
    report["generated_by"] = "scripts/build_event_baseline_v7.py"

    # 双窗: 诊断窗[--diag-start, split) / 验证窗[split, end)
    # 页面的 "诊断 AUC / 验证 AUC / 判定" 三列就是从这里来的。
    if not args.no_split:
        diag_start = args.diag_start or args.start
        split = args.split
        if split <= diag_start or split > end:
            report["split"] = {"ok": False, "message": f"切分点 {split} 不在窗口内"}
        else:
            split_rep = evaluate_split(
                diag_start, split, split, end,
                version=version, event_family=EVENT_FAMILY_V7,
                eval_starts={t: diag_start for t in EVENT_FAMILY_V7},
            )
            report["split"] = split_rep if split_rep.get("ok") else {
                "ok": False, "message": split_rep.get("message")}
    out = ROOT / args.out
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str),
                   encoding="utf-8")

    print(json.dumps({
        "ok": True,
        "out": str(out),
        "version": version,
        "state_version": eval_scope.state_version(),
        "window": [args.start, end],
        "events": {c["event_type"]: c["episodes"] for c in report["event_counts"]},
        "rows": len(report.get("results", [])),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
