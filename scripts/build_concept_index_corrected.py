# -*- coding: utf-8 -*-
"""构建 M3.5 修正概念指数 (L1 唯一生产口径).

默认全区间重建, 支持 --dry-run 只计算不写库, --compare 输出 raw 对照。
"""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation_eval.concept_index_corrected import (
    build_corrected_index,
    compare_with_raw,
)
from services.rotation.rotation_core import get_connection


def _create_table(sql_path: Path) -> None:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(sql_path.read_text(encoding="utf-8"))
        conn.commit()
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(description="构建修正概念指数")
    parser.add_argument("--start", default=None, help="起始日期 YYYY-MM-DD")
    parser.add_argument("--end", default=None, help="结束日期 YYYY-MM-DD")
    parser.add_argument("--dry-run", action="store_true", help="只计算不写库")
    parser.add_argument("--compare", action="store_true", help="输出 raw 对照")
    parser.add_argument("--version", default=None, help="指数版本, 默认 civ1")
    parser.add_argument("--min-weight", type=float, default=0.0,
                        help="有效成员权重阈值 tau, 默认 0 表示 weight>0")
    parser.add_argument("--table", default="concept_daily_corrected",
                        help="目标表, 默认 civ1 表")
    parser.add_argument("--strict-members", action="store_true",
                        help="R4.7 civ3 严格口径: 只用 weight>=0.25 且成员数>=10 的 E(t)")
    parser.add_argument("--min-members", type=int, default=None,
                        help="严格口径的成员数下限, 默认 10")
    parser.add_argument("--create-table", action="store_true",
                        help="写入前按 v2 schema 建表")
    args = parser.parse_args()

    if args.create_table:
        schema = ("concept_daily_corrected_v3_schema.sql"
                  if args.strict_members else "concept_daily_corrected_v2_schema.sql")
        _create_table(ROOT / "scripts" / "sql" / schema)

    kwargs = {}
    if args.version:
        kwargs["version"] = args.version
    res = build_corrected_index(start=args.start, end=args.end,
                                min_weight=args.min_weight,
                                table=args.table, dry_run=args.dry_run,
                                strict_members=args.strict_members,
                                min_members=args.min_members,
                                **kwargs)
    if args.compare:
        res["compare"] = compare_with_raw(start=args.start, end=args.end)
    print(json.dumps(res, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
