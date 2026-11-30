#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""DeepSeek 联网搜索 / 网页抓取技能脚本.

复用 lib/web_search.py 的封装, 供 AI 助手通过 run_commands 调用。
输出统一为 JSON (ok / 结果 / 错误), 便于 LLM 解析。

用法:
    python web_search.py --query "机器人 涨停 原因" --date-from 2026-10-22 --date-to 2026-10-22 --count 8
    python web_search.py --fetch "https://example.com/news/123"
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

# scripts/ -> web-search/ -> skills/ -> agent_config/ -> 项目根
PROJECT_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(PROJECT_ROOT))

from dotenv import load_dotenv

from lib.paths import ENV_FILE
from lib.web_search import WebSearchError, fetch, search

load_dotenv(ENV_FILE)


def main() -> None:
    parser = argparse.ArgumentParser(description="DeepSeek 联网搜索 / 网页抓取")
    parser.add_argument("--query", help="搜索词 (1~128 字符), 支持 site: / lang: 等语法")
    parser.add_argument("--date-from", help="起始发布日期 YYYY-MM-DD (含当天)")
    parser.add_argument("--date-to", help="截止发布日期 YYYY-MM-DD (含当天)")
    parser.add_argument("--count", type=int, default=8, help="返回条数 1~50, 默认 8")
    parser.add_argument("--need-content", action="store_true", help="同时返回网页正文")
    parser.add_argument("--require-date", action="store_true",
                        help="丢弃没有发布时间的条目 (做日期证据时必须开启)")
    parser.add_argument("--fetch", dest="fetch_url", help="抓取单个网页 URL (与 --query 二选一)")
    args = parser.parse_args()

    try:
        if args.fetch_url:
            # 注意: 抓取接口不返回官方发布时间, 无法判断页面属于哪一天,
            # 回填历史日期时不要用它取证据 (用搜索结果的 date_cn 判断)。
            result = fetch(args.fetch_url)
        else:
            if not args.query:
                raise WebSearchError("--query 必填 (或改用 --fetch 抓取网页)")
            result = search(
                query=args.query,
                date_from=args.date_from,
                date_to=args.date_to,
                count=args.count,
                need_content=args.need_content,
            )
            if args.require_date:
                # 严格模式: 只保留发布时间(北京时间)落在 [date_from, date_to] 内的条目。
                # 日期只认接口返回的官方时间戳(date_cn), 不扫描正文里的日期文本:
                # 正常文章里会出现预测、日程等多种日期写法, 按文本判断会大量误杀。
                lo, hi = args.date_from, args.date_to
                result["results"] = [
                    r for r in result["results"]
                    if r.get("date_cn")
                    and (not lo or r["date_cn"] >= lo)
                    and (not hi or r["date_cn"] <= hi)
                ]
        print(json.dumps({"ok": True, **result}, ensure_ascii=False, indent=2))
    except WebSearchError as e:
        print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False, indent=2))
        sys.exit(1)


if __name__ == "__main__":
    main()
