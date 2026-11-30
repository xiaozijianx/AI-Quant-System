#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""提交题材识别结果: 校验 + 写库 (题材识别技能工具).

输入 JSON 文件格式:
{
  "topics": [{"name","parent","narrative","sub_directions","stock_codes","confidence","evidence"}],
  "assignments": [{"stock_code","topic","sub_direction","reason","confidence"}]
}

校验不通过时只返回错误列表, 不写库; 模型可以根据错误修正后重新提交。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(PROJECT_ROOT))

from services.hotspot.config import MIN_COVERAGE, MIN_TOPIC_STOCKS, MIN_TOPICS, UNCLASSIFIED
from services.hotspot.data import load_day_stocks
from services.hotspot.store import ensure_schema, save_results
from services.hotspot.validate import assign_stocks, build_topic_rows, normalize_topics


def _validate(payload: dict, stocks: list, stock_codes: set) -> list[str]:
    errors: list[str] = []
    topics = payload.get("topics") or []
    assignments = payload.get("assignments") or []

    raw_topics = [t for t in topics if str(t.get("name") or "").strip() not in ("", UNCLASSIFIED)]
    if len(raw_topics) < MIN_TOPICS:
        errors.append(f"热点数量 {len(raw_topics)} 少于 {MIN_TOPICS} 个")

    present_names = {str(t.get("name") or "").strip() for t in raw_topics}
    for t in raw_topics:
        name = str(t.get("name") or "").strip()
        codes = [c for c in (t.get("stock_codes") or []) if c in stock_codes]
        if len(codes) < MIN_TOPIC_STOCKS:
            errors.append(f"热点「{name}」只有 {len(codes)} 只当日涨停股, 至少 {MIN_TOPIC_STOCKS} 只")
        bad = [c for c in (t.get("stock_codes") or []) if c not in stock_codes]
        if bad:
            errors.append(f"热点「{name}」包含非当日涨停股: {', '.join(bad[:5])}")

    seen_codes: set[str] = set()
    for a in assignments:
        code = str(a.get("stock_code") or "").strip()
        if code not in stock_codes:
            errors.append(f"归类包含非当日涨停股: {code}")
            continue
        if code in seen_codes:
            errors.append(f"股票 {code} 被重复归类")
        seen_codes.add(code)
        topic = str(a.get("topic") or "").strip()
        if topic not in present_names and topic != UNCLASSIFIED:
            errors.append(f"股票 {code} 归到了不存在的热点「{topic}」")

    missing = stock_codes - seen_codes
    if missing:
        errors.append(f"有 {len(missing)} 只涨停股未归类: {', '.join(sorted(missing)[:10])}")

    coverage = len(stock_codes & seen_codes) / len(stock_codes) if stock_codes else 0.0
    if coverage < MIN_COVERAGE:
        errors.append(f"覆盖率 {coverage:.1%} 低于门槛 {MIN_COVERAGE:.0%}")
    return errors


def main() -> None:
    parser = argparse.ArgumentParser(description="提交题材识别结果")
    parser.add_argument("--date", required=True, help="交易日 YYYY-MM-DD")
    parser.add_argument("--file", required=True, help="结果 JSON 文件路径")
    args = parser.parse_args()

    path = Path(args.file)
    if not path.exists():
        print(json.dumps({"ok": False, "errors": [f"文件不存在: {args.file}"]},
                         ensure_ascii=False, indent=2))
        sys.exit(1)

    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        print(json.dumps({"ok": False, "errors": [f"JSON 解析失败: {e}"]},
                         ensure_ascii=False, indent=2))
        sys.exit(1)

    stocks = load_day_stocks(args.date)
    if not stocks:
        print(json.dumps({"ok": False, "errors": [f"{args.date} 没有严格涨停股"]},
                         ensure_ascii=False, indent=2))
        sys.exit(1)

    stock_codes = {s["code"] for s in stocks}
    errors = _validate(payload, stocks, stock_codes)
    if errors:
        print(json.dumps({"ok": False, "errors": errors}, ensure_ascii=False, indent=2))
        sys.exit(1)

    topics = normalize_topics(payload.get("topics") or [], stocks)
    assignments, coverage = assign_stocks(payload.get("assignments") or [], stocks, topics)
    rows = build_topic_rows(topics, assignments, args.date)

    ensure_schema()
    saved = save_results(args.date, rows, assignments)
    print(json.dumps({
        "ok": True,
        "date": args.date,
        "coverage": round(coverage, 4),
        "topics": [
            {
                "rank": r["rank"],
                "topic_name": r["topic_name"],
                "stock_count": r["stock_count"],
                "max_board": r["max_board"],
                "weighted_score": r["weighted_score"],
            }
            for r in rows
        ],
        "stocks_saved": saved,
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
