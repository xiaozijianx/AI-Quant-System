# -*- coding: utf-8 -*-
"""构建 M3 成员质量 point-in-time 快照表.

按自然周滚动, 每个节点只用该日及之前可见的成员快照与行情。
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation_eval.member_quality import build_member_quality_snapshots


def main():
    parser = argparse.ArgumentParser(description="构建概念成员质量快照")
    parser.add_argument("--start", default=None, help="起始日期 YYYY-MM-DD")
    parser.add_argument("--end", default=None, help="结束日期 YYYY-MM-DD")
    parser.add_argument("--dry-run", action="store_true", help="只计算不写库")
    parser.add_argument("--only-missing", action="store_true",
                        help="只补库里尚不存在的节点, 用于每日/每周增量")
    parser.add_argument("--refresh-last", action="store_true",
                        help="配合 --only-missing: 重算并覆盖最后一个节点")
    args = parser.parse_args()
    res = build_member_quality_snapshots(
        start=args.start, end=args.end, dry_run=args.dry_run,
        only_missing=args.only_missing, refresh_last=args.refresh_last)
    print(json.dumps(res, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
