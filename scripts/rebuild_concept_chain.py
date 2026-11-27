# -*- coding: utf-8 -*-
"""概念链路重算命令行入口 (实现已迁移至 services/rotation/chain_rebuild.py).

按生产口径重建 v3 轮动/状态表（默认, 可回滚 v2）,
不做任何原始指数混算。
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation.chain_rebuild import rebuild


def main():
    parser = argparse.ArgumentParser(description="重建概念全链路")
    parser.add_argument("--start", default="2026-04-14", help="起始日期")
    parser.add_argument("--end", default=None, help="结束日期")
    parser.add_argument("--skip-index", action="store_true", help="跳过修正指数构造")
    parser.add_argument("--warmup", type=int, default=60, help="状态重建预热交易日")
    args = parser.parse_args()
    result = rebuild(start=args.start, end=args.end,
                     warmup=args.warmup, skip_index=args.skip_index)
    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
