# -*- coding: utf-8 -*-
"""R4.5 每日启动信号预测入口."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation_ml.evaluate import evaluate  # noqa: E402
from services.rotation_ml.predict import predict  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="生成每日 ML 启动信号并评估")
    parser.add_argument("--date", default=None, help="预测日期, 默认最新")
    parser.add_argument("--model-version", default=None, help="指定模型版本")
    parser.add_argument("--no-eval", action="store_true", help="跳过到期评估")
    args = parser.parse_args()

    res = predict(args.date, args.model_version)
    if res.get("ok") and not args.no_eval:
        res["evaluation"] = evaluate(res["model_version"])
    summary = {k: v for k, v in res.items() if k != "signals"}
    summary["top"] = (res.get("signals") or [])[:5]
    print(json.dumps(summary, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
