# -*- coding: utf-8 -*-
"""R4.5 启动模型训练入口."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation_ml.labeling import build_labels  # noqa: E402
from services.rotation_ml.train import train_model  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="训练启动(start) ML 模型")
    parser.add_argument("--version", required=True, help="模型版本号, 如 start_v20261104")
    parser.add_argument("--start", default="2026-01-26", help="标签起始日")
    parser.add_argument("--end", default="2026-10-30", help="标签截止日")
    parser.add_argument("--label-version", default="s_v2",
                        help="默认 v3 口径 s_v2; 复现旧 start_v20261104 时显式传 s_v1")
    parser.add_argument("--no-label", action="store_true", help="跳过标签重建")
    parser.add_argument("--kinds", default="logit,hgb", help="逗号分隔候选模型")
    args = parser.parse_args()

    out = {"label": None, "train": None}
    if not args.no_label:
        out["label"] = build_labels(args.start, args.end, args.label_version)
    kinds = tuple(x.strip() for x in args.kinds.split(",") if x.strip())
    out["train"] = train_model(args.version, args.start, args.end,
                               label_version=args.label_version, kinds=kinds)
    print(json.dumps(out, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
