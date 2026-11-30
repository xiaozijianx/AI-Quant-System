#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""查询最近几个交易日的涨停结构、概念和题材主线 (题材识别技能工具).

用途: 识别当日题材前先看过去至少 3 个交易日的情况, 判断主线是延续、
扩散还是切换, 避免同一批股票每天换名字或主/子题材来回变。
容缺: 某天没有题材识别结果时, 该天的涨停股和概念照常返回。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(PROJECT_ROOT))

from services.hotspot.data import load_history_context


# 随结果一起返回的字段解释: 不依赖外部文档, 模型拿到即可理解每个字段含义
FIELD_NOTES = {
    "has_topic": "该交易日是否有题材识别结果, false 表示该日只有涨停股和概念",
    "topics": "当日题材主线: name=题材名, stock_count=涨停家数, max_board=最高板",
    "concepts": "概念 -> 当天带该概念的涨停股数量, 只列至少 2 只涨停股共有的概念",
    "stocks[].board": "严格口径连板数, 1=首板",
    "stocks[].sector_2": "申万二级板块",
    "stocks[].topics": "该股当日所属的题材名",
    "stocks[].sub_direction": "主归属题材对应的子题材",
    "concept_members": "指定 --concept 时返回: 该概念当天的涨停股代码",
}


def main() -> None:
    parser = argparse.ArgumentParser(description="查询最近几个交易日的涨停结构/概念/题材")
    parser.add_argument("--date", required=True, help="当日交易日 YYYY-MM-DD")
    parser.add_argument("--days", type=int, default=3, help="回看的交易日数, 默认 3")
    parser.add_argument("--concept", help="可选: 概念名, 额外返回该概念每天对应的涨停股代码")
    args = parser.parse_args()

    history = load_history_context(args.date, days=args.days, concept=args.concept)
    print(json.dumps({
        "ok": True,
        "date": args.date,
        "days": args.days,
        "field_notes": FIELD_NOTES,
        "history": history,
    }, ensure_ascii=False, separators=(",", ":")))


if __name__ == "__main__":
    main()
