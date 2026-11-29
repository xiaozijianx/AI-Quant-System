#!/usr/bin/env python
"""在独立 schema 里从零跑一遍建库 SQL，验证"新库能建起来"。

为什么需要它：``scripts/init_rotation_schema.py`` 是在现有库上跑（幂等），
它证明不了"空库能不能建"。本脚本新建一个临时 schema（默认 ``rot_init_test``），
把 ``search_path`` 只指向它（不回落 public），依次执行全部建库 SQL，
检查视图能编译、关键表列数正确，最后 DROP SCHEMA 清理。

用法::

    python scripts/check_rotation_schema_fresh.py
    python scripts/check_rotation_schema_fresh.py --schema rot_init_test2 --keep
"""

from __future__ import annotations

import argparse
import io
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SQL_DIR = ROOT / "scripts" / "sql"

FILES = [
    "rotation_state_schema.sql",
    "rotation_state_stage_v2_schema.sql",
    "rotation_state_view.sql",
    "rotation_state_card_schema.sql",
    "rotation_signal_schema.sql",
    "rotation_ml_signal_schema.sql",
    "rotation_signal_registry.sql",
    "rotation_event_label_schema.sql",
    "rotation_score_daily_schema.sql",
    "rotation_feature_micro_schema.sql",
    "rotation_ignition_observation_schema.sql",
    "rotation_observation_schema.sql",
    "rotation_acceptance_schema.sql",
    "rotation_axis_validation_schema.sql",
    "rotation_coverage_cache_schema.sql",
    "rotation_model_schema.sql",
    "rotation_state_m2_schema.sql",
]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--schema", default="rot_init_test")
    ap.add_argument("--keep", action="store_true", help="跑完保留 schema 便于排查")
    args = ap.parse_args()
    schema = args.schema

    from services.rotation.rotation_core import get_connection

    conn = get_connection()
    fail = 0
    try:
        with conn.cursor() as cur:
            cur.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            cur.execute(f'CREATE SCHEMA "{schema}"')
            # 只留空 schema：任何漏建/引用旧表都会立刻报错，不会回落到 public
            cur.execute(f'SET search_path TO "{schema}"')
        conn.commit()

        for name in FILES:
            text = io.open(SQL_DIR / name, encoding="utf-8").read()
            try:
                with conn.cursor() as cur:
                    cur.execute(text)
                conn.commit()
                print(f"  [OK]   {name}")
            except Exception as exc:  # noqa: BLE001
                conn.rollback()
                fail += 1
                print(f"  [FAIL] {name} -> {type(exc).__name__}: {exc}")

        with conn.cursor() as cur:
            cur.execute(
                "SELECT to_regclass(%s)", (f"{schema}.v_rotation_state_current",))
            print("  view:", cur.fetchone()[0])
            cur.execute("SELECT count(*) FROM v_rotation_state_current")
            print("  view rows (新库应为 0):", cur.fetchone()[0])
            cur.execute(
                "SELECT count(*) FROM information_schema.columns "
                "WHERE table_schema=%s AND table_name='trade_rotation_state_base'",
                (schema,))
            cols = cur.fetchone()[0]
            print("  trade_rotation_state_base 列数 (应为 32):", cols)
            if cols and cols != 32:
                fail += 1
            cur.execute(
                "SELECT count(*) FROM information_schema.tables "
                "WHERE table_schema=%s", (schema,))
            print("  schema 内表/视图数:", cur.fetchone()[0])
            cur.execute(
                "SELECT to_regclass(%s)",
                (f"{schema}.rotation_coverage_cache",))
            cov = cur.fetchone()[0]
            print("  rotation_coverage_cache:", cov)
            if cov is None:
                fail += 1
    finally:
        try:
            with conn.cursor() as cur:
                cur.execute("RESET search_path")
                if not args.keep:
                    cur.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            conn.commit()
        finally:
            conn.close()

    if fail:
        print(f"\n失败 {fail} 项。")
        return 1
    print("\n新库建表全部通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
