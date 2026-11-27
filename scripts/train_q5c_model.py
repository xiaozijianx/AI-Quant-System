# -*- coding: utf-8 -*-
"""P3 M3 入口: 训练 Q5c 影子模型并回填留出期预测.

用法:
    python scripts/train_q5c_model.py
"""
from __future__ import annotations

import json
import sys
from datetime import date as _date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation_ml.q5c_model import (  # noqa: E402
    END,
    MODEL_VERSION,
    predict_range,
    save_report,
    train,
)


def main() -> None:
    res = train()
    if not res.get("ok"):
        print(json.dumps(res, ensure_ascii=False))
        return
    # 留出期回填影子预测, 便于立即做影子对比; 不入主口径
    shadow = predict_range("2026-09-07", END, MODEL_VERSION)
    payload = {
        "ok": True,
        "date": _date.today().isoformat(),
        "model_version": MODEL_VERSION,
        "train": res,
        "shadow_backfill": shadow,
    }
    path = save_report(payload)
    print(json.dumps({
        "ok": True, "report": path,
        "model_version": MODEL_VERSION,
        "split": res["metrics"]["split"],
        "holdout": res["metrics"]["holdout"],
        "gate": res["metrics"]["gate"],
        "gate_checks": res["metrics"]["gate_checks"],
        "shadow_backfill": shadow,
    }, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
