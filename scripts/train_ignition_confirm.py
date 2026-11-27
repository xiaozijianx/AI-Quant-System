# -*- coding: utf-8 -*-
"""R4.7 P3 启动确认模型入口: T1/T2 延续概率训练与落库."""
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

from services.rotation_ml.features import load_features  # noqa: E402
from services.rotation_ml.ignition_confirm import (  # noqa: E402
    build_dataset,
    save_artifact,
    score_dataset,
    train,
    write_observations,
    write_signals,
)

START = "2026-01-26"
END = "2026-10-30"
VERSION = "v20261105"
OUT_PATH = ROOT / "data" / "r4_7_p3_ignition_confirm.json"


def main() -> None:
    feats = load_features(START, END)
    if feats.empty:
        print(json.dumps({"ok": False, "message": "f4 特征为空"}, ensure_ascii=False))
        return
    data = build_dataset(START, END, feats_df=feats, require_label=False)
    res = train(data, VERSION)
    if not res.get("ok"):
        report = {"version": "r4_7_p3_ignition_confirm",
                  "date": _date.today().isoformat(), "result": res}
        OUT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2),
                            encoding="utf-8")
        print(json.dumps({"ok": False, **res}, ensure_ascii=False, indent=2))
        return

    path = save_artifact(VERSION, res)
    score = score_dataset(data, res)
    written = write_signals(data, score, VERSION)
    written_obs = write_observations(data)
    summary = {k: v for k, v in res.items() if k != "bundle"}
    summary["artifact"] = path
    summary["signals_written"] = written
    summary["observations_written"] = written_obs
    summary["events_all"] = int(len(data))
    summary["event_version"] = "m3_v1_backfill"

    report = {
        "version": "r4_7_p3_ignition_confirm",
        "date": _date.today().isoformat(),
        "feature_version": "f4",
        "data_mode": "v3",
        "design": {
            "sample": "E_core 事件, 核心票成分按最老快照前推",
            "tier": "R3.9: 事件日核心票过去 5 日收益 >=8% 为 T1, <0 为 T2",
            "label": "事件后 10 日超额 > 0; 5 日 >=8% 作为强延续描述",
            "validation": "时间块 OOF (4 块, 留 10 日隔离带), 模型按 OOF AUC 选择",
            "gate": "T2 样本 >= 30 且 Top 半区 10 日超额较全组提升 >= +1%",
        },
        "result": summary,
        "gate_pass": bool(res["gate"]),
        "conclusion": ("T2 组通过 G3, 延续概率可用于 T1/T2 观察项展示"
                       if res["gate"] else "T2 组未通过 G3, 延续概率维持 shadow 观察"),
    }
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"ok": True, "report": str(OUT_PATH), "gate": res["gate"],
                      "model": res["model"], "oof_auc": res["oof_auc"],
                      "T1": res["tiers"]["T1"], "T2": res["tiers"]["T2"],
                      "signals": written}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
