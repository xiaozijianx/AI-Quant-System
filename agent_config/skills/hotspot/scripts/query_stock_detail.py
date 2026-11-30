#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""查询单只涨停股的详情 (题材识别技能工具).

用于模型对某只股票的归属不确定时补查: 概念、板块、板数、成交额、近 10 日涨停,
以及该股所属概念/板块里今日还有哪些涨停股 (看是否成团)。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(PROJECT_ROOT))

from services.hotspot.data import load_day_stocks, load_recent_limit_up


# 随结果一起返回的字段解释: 不依赖外部文档, 模型拿到即可理解每个字段和单位
FIELD_NOTES = {
    "board": "严格口径连板数, 1=首板",
    "amount_yi": "成交额, 单位亿元",
    "turnover_rate": "换手率, 百分数",
    "volume_ratio": "量比, 当日成交量/近5个交易日平均成交量",
    "sector_1": "申万一级板块",
    "sector_2": "申万二级板块",
    "concepts": "该股概念标签列表",
    "recent_limit_up": "近10个交易日的严格涨停日期",
    "concept_context": "该股每个概念下: count=当天涨停股数, peers=前5只同伴(代码/名称/板数)",
    "sector_context": "同申万二级板块: count=当天涨停股数, peers=前5只同伴",
}


def main() -> None:
    parser = argparse.ArgumentParser(description="查询单只涨停股详情")
    parser.add_argument("--date", required=True, help="交易日 YYYY-MM-DD")
    parser.add_argument("--code", required=True, help="股票代码, 如 603278.SH")
    args = parser.parse_args()

    stocks = load_day_stocks(args.date)
    target = next((s for s in stocks if s["code"] == args.code), None)
    if not target:
        print(json.dumps({
            "ok": False,
            "error": f"{args.code} 不在 {args.date} 的严格涨停名单里",
        }, ensure_ascii=False, separators=(",", ":")))
        sys.exit(1)

    recent = load_recent_limit_up(args.date, lookback_days=10)
    amount = target.get("amount")

    # 同概念今日涨停股: 看该股所在的每个概念今天是否成团
    peers_by_concept: dict[str, list] = {}
    for s in stocks:
        for c in (s.get("concepts") or []):
            peers_by_concept.setdefault(c, []).append(s)
    concept_context = []
    for c in sorted(target.get("concepts") or [],
                    key=lambda c: (-len(peers_by_concept.get(c, [])), c))[:8]:
        group = peers_by_concept.get(c, [])
        others = sorted((x for x in group if x["code"] != target["code"]),
                        key=lambda x: (-x["board"], x["code"]))
        concept_context.append({
            "concept": c,
            "count": len(group),
            "peers": [
                {"code": x["code"], "name": x["name"], "board": x["board"]}
                for x in others[:5]
            ],
        })

    # 同申万二级板块今日涨停股
    sector = target.get("sector_2") or ""
    sector_peers = sorted(
        (x for x in stocks if x["code"] != target["code"]
         and (x.get("sector_2") or "") == sector),
        key=lambda x: (-x["board"], x["code"]),
    ) if sector else []
    sector_context = {
        "sector": sector,
        "count": len(sector_peers) + (1 if sector else 0),
        "peers": [
            {"code": x["code"], "name": x["name"], "board": x["board"]}
            for x in sector_peers[:5]
        ],
    } if sector else {}

    print(json.dumps({
        "ok": True,
        "date": args.date,
        "field_notes": FIELD_NOTES,
        "stock": {
            "code": target["code"],
            "name": target["name"],
            "board": target["board"],
            "amount_yi": round(amount / 1e8, 2) if isinstance(amount, (int, float)) else None,
            "turnover_rate": target.get("turnover_rate"),
            "volume_ratio": target.get("volume_ratio"),
            "sector_1": target.get("sector_1"),
            "sector_2": target.get("sector_2"),
            "concepts": target.get("concepts") or [],
            "recent_limit_up": recent.get(target["code"], []),
            "concept_context": concept_context,
            "sector_context": sector_context,
        },
    }, ensure_ascii=False, separators=(",", ":")))


if __name__ == "__main__":
    main()
