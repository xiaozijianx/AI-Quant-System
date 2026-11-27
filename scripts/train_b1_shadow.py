# -*- coding: utf-8 -*-
"""训练 B1 shadow 模型并回填留出期影子预测.

用法:
    python scripts/train_b1_shadow.py
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation_ml.b1_shadow import (  # noqa: E402
    END,
    OOS_START,
    predict_q2,
    predict_q5c,
    train_q2,
    train_q5c,
)


def main() -> None:
    out = {
        "q2_train": train_q2(),
        "q5c_train": train_q5c(),
    }
    out["q2_shadow"] = predict_q2(OOS_START, END)
    out["q5c_shadow"] = predict_q5c(OOS_START, END)
    path = ROOT / "data" / "experiments" / "b1_shadow" / "summary.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(out, ensure_ascii=False, indent=1,
                               default=str), encoding="utf-8")
    print(json.dumps(out, ensure_ascii=False, indent=1, default=str))


if __name__ == "__main__":
    main()
