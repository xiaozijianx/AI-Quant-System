#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""查询某交易日的严格涨停股 (题材识别技能工具).

输出字段已压缩到适合模型阅读的粒度: 成交额(亿)/换手/量比/概念/申万板块/近5日涨停日期。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(PROJECT_ROOT))

from services.hotspot.data import load_day_stocks, load_recent_limit_up


def _amount_yi(value) -> float | None:
    if not isinstance(value, (int, float)):
        return None
    return round(value / 1e8, 2)


# 随结果一起返回的字段解释: 不依赖外部文档, 模型拿到即可理解每个字段和单位
FIELD_NOTES = {
    "board": "严格口径连板数, 1=首板",
    "change_pct": "当日涨幅, 百分数",
    "amount_yi": "成交额, 单位亿元",
    "turnover_rate": "换手率, 百分数",
    "volume_ratio": "量比, 当日成交量/近5个交易日平均成交量",
    "sector_1": "申万一级板块",
    "sector_2": "申万二级板块",
    "concepts": "该股概念标签列表",
    "recent_limit_up": "近5个交易日的严格涨停日期",
}


def main() -> None:
    parser = argparse.ArgumentParser(description="查询当日严格涨停股")
    parser.add_argument("--date", required=True, help="交易日 YYYY-MM-DD")
    args = parser.parse_args()

    stocks = load_day_stocks(args.date)
    recent = load_recent_limit_up(args.date)
    items = []
    for s in stocks:
        items.append({
            "code": s["code"],
            "name": s["name"],
            "board": s["board"],
            "change_pct": s.get("change_pct"),
            "amount_yi": _amount_yi(s.get("amount")),
            "turnover_rate": s.get("turnover_rate"),
            "volume_ratio": s.get("volume_ratio"),
            "sector_1": s.get("sector_1"),
            "sector_2": s.get("sector_2"),
            "concepts": s.get("concepts") or [],
            "recent_limit_up": recent.get(s["code"], []),
        })
    print(json.dumps({
        "ok": True,
        "date": args.date,
        "count": len(items),
        "field_notes": FIELD_NOTES,
        "stocks": items,
    }, ensure_ascii=False, separators=(",", ":")))


if __name__ == "__main__":
    main()
