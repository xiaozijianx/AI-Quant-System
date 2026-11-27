# -*- coding: utf-8 -*-
"""构建 M4 概念展示层归组映射表."""
import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation.rotation_core import get_connection
from services.rotation_eval.alias_audit import build_alias_audit
from services.rotation_eval.display_groups import M4_VERSION, save_display_groups


def apply_schema() -> None:
    sql_path = ROOT / "scripts" / "sql" / "concept_display_group_schema.sql"
    sql = sql_path.read_text(encoding="utf-8")
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(sql)
        conn.commit()
    finally:
        conn.close()


def main():
    parser = argparse.ArgumentParser(description="构建概念展示归组映射")
    parser.add_argument("--version", default=M4_VERSION)
    args = parser.parse_args()
    apply_schema()
    audit = build_alias_audit()
    saved = save_display_groups(audit, version=args.version)
    print(json.dumps({
        "ok": True,
        "version": args.version,
        "groups": audit.get("group_summary", {}),
        "candidates": audit.get("candidate_pairs", 0),
        "saved_rows": saved,
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
