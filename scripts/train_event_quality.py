# -*- coding: utf-8 -*-
"""R4.7 P2 事件质量模型入口: 训练 E1/E4/B2 并落库.

事件来源 evt_v5, 标签为事件后 10 日超额 > 0, 特征 f4 (排除定义字段)。
输出写 rotation_ml_signal_daily (signal_type=event_{type}), 只读 shadow 展示。
"""
from __future__ import annotations

import json
import os
import sys
from datetime import date as _date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("CONCEPT_INDEX_MODE", "corrected_v3")
os.environ.setdefault("ROTATION_TABLE_MODE", "v3")

from services.rotation_ml.event_quality import (  # noqa: E402
    QUALITY_TYPES,
    build_dataset,
    save_artifact,
    score_dataset,
    train,
    write_signals,
)
from services.rotation_ml.features import load_features  # noqa: E402

START = "2026-01-26"
END = "2026-10-30"
VERSION = "v20261105"
OUT_PATH = ROOT / "data" / "r4_7_p2_event_quality.json"


def main() -> None:
    feats = load_features(START, END)
    if feats.empty:
        print(json.dumps({"ok": False, "message": "f4 特征为空"}, ensure_ascii=False))
        return

    results = []
    for etype in QUALITY_TYPES:
        # 全量事件用于打分展示, 其中只有已成熟标签的事件参与训练与 G2
        data = build_dataset(etype, START, END, feats_df=feats, require_label=False)
        res = train(etype, data, VERSION)
        if not res.get("ok"):
            results.append({k: res.get(k) for k in
                            ("ok", "event_type", "events", "positives", "message")})
            print(f"[skip] {etype} {res.get('message')} events={res.get('events')}",
                  flush=True)
            continue
        path = save_artifact(etype, VERSION, res)
        score = score_dataset(data, res)
        written = write_signals(etype, data, score, VERSION)
        summary = {k: v for k, v in res.items() if k != "bundle"}
        summary["artifact"] = path
        summary["signals_written"] = written
        results.append(summary)
        print(f"[done] {etype} model={res['model']} auc={res['holdout'].get('roc_auc')} "
              f"gate={res['gate']} top_excess={res['top_half_excess']} "
              f"overall={res['overall_excess']} signals={written}", flush=True)

    passed = [r["event_type"] for r in results if r.get("ok") and r.get("gate")]
    report = {
        "version": "r4_7_p2_event_quality",
        "date": _date.today().isoformat(),
        "event_version": "evt_v5",
        "feature_version": "f4",
        "data_mode": "v3",
        "horizon": 10,
        "design": {
            "sample": "事件 episode (概念 + 事件日)",
            "label": "事件后 10 日超额 > 0",
            "exclude": "事件定义字段",
            "model_selection": "训练窗内时间块 CV AUC 选择 logit/hgb, 留出只评一次",
            "gate": "留出 AUC >= 0.60 且质量 Top 半区间 10 日超额 > 全体均值",
        },
        "results": results,
        "gate_pass": passed,
        "conclusion": ("至少一个事件类型通过 G2, 可升为有条件展示"
                       if passed else "无事件类型通过 G2, 质量分维持 shadow 观察"),
    }
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"ok": True, "report": str(OUT_PATH),
                      "gate_pass": passed, "conclusion": report["conclusion"]},
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
