#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""题材识别 CLI (本地调试用).

生产环境由数据采集完成后调用 /api/hotspot/run (主进程执行, 会话历史前端可见);
这里直接本地运行, 用于离线调试技能脚本和 Prompt。

用法:
    python services/hotspot/run_hotspot.py --date 2026-10-22
    python services/hotspot/run_hotspot.py --days 3
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

# services/hotspot/ -> services/ -> 项目根
PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import load_dotenv

from lib.paths import ENV_FILE
from services.hotspot.agent import run_hotspot
from services.hotspot.data import recent_trade_dates

load_dotenv(ENV_FILE)


def main() -> None:
    parser = argparse.ArgumentParser(description="题材识别 Agent (CLI 调试)")
    parser.add_argument("--date", help="指定交易日 YYYY-MM-DD; 不传则用 --days 取最近交易日")
    parser.add_argument("--days", type=int, default=1, help="跑最近 N 个交易日, 默认 1")
    args = parser.parse_args()

    dates = [args.date] if args.date else recent_trade_dates(args.days)
    if not dates:
        print("[hotspot] 没有可运行的交易日")
        sys.exit(1)

    summaries = [asyncio.run(run_hotspot(d)) for d in dates]
    print(json.dumps({"ok": True, "runs": summaries}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
