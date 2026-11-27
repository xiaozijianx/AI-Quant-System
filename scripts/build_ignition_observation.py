# -*- coding: utf-8 -*-
"""R4-C 启动确认观察名单: 计算并写入 rotation_ignition_observation."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation_hub.ignition import build_ignition_observation  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(description="R4-C 启动确认观察")
    parser.add_argument("--date", default=None, help="交易日 YYYY-MM-DD, 默认最新")
    parser.add_argument("--dry-run", action="store_true", help="只计算不写库")
    args = parser.parse_args()

    res = build_ignition_observation(date=args.date, write=not args.dry_run)
    print(json.dumps(res, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
