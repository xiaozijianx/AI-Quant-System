# -*- coding: utf-8 -*-
"""M7 退潮概率流水线: 标签 → 训练 → 推理 → 评估 (历史入口, 已被 P5 取代).

生产每日退潮概率由 services/rotation_eval/ebb_p5.py (e_v3_10 / e_v3_20) 负责,
本脚本只用于复现 M7 的 e_v1 / e_v2 旧口径, 不要接入每日采集。
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation_eval.ebb_pipeline import (
    build_labels, train_model, predict, evaluate, LABEL_VERSION,
)


def main():
    parser = argparse.ArgumentParser(description="E 退潮概率流水线")
    parser.add_argument("--start", default="2026-07-31")
    parser.add_argument("--end", default="2026-10-30")
    parser.add_argument("--version", default="e1")
    parser.add_argument("--steps", default="labels,train,predict,eval")
    parser.add_argument("--label-version", default=LABEL_VERSION)
    parser.add_argument("--predict-date", default=None, help="预测/评估日期 YYYY-MM-DD")
    args = parser.parse_args()
    steps = {s.strip() for s in args.steps.split(",") if s.strip()}

    out = {}
    if "labels" in steps:
        out["labels"] = build_labels(args.start, args.end, args.label_version)
    if "train" in steps:
        out["train"] = train_model(args.version, args.start, args.end, args.label_version)
    if "predict" in steps:
        out["predict"] = predict(args.version, trade_date=args.predict_date)
    if "eval" in steps:
        out["eval"] = evaluate(args.version)
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
