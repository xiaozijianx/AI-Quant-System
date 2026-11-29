#!/usr/bin/env python
"""概念轮动子系统建库脚本（幂等）。

为什么需要它：单一口径改造后，状态读取依赖一个只读视图
``v_rotation_state_current``（base + stage_v2 的 hmm11 状态），而它原来只存在于
``scripts/sql/rotation_state_view.sql``，没有任何脚本负责执行；另外两张验收表
（``rotation_acceptance_daily`` / ``rotation_axis_validation_daily``）只在代码里懒建。
换一台机器/重建库时，必须按下面的顺序手工执行，否则链路会报"表不存在"。

用法::

    python scripts/init_rotation_schema.py            # 建表（幂等，可重复跑）
    python scripts/init_rotation_schema.py --check    # 只检查现状，不改库
    python scripts/init_rotation_schema.py --quiet    # 少打印

顺序很重要：

1. ``trade_rotation_state_base``        事实特征表（不存 stage）
2. ``trade_rotation_state_stage_v2``    11 档状态（state_version='hmm11'）
3. ``v_rotation_state_current``         视图，依赖 1+2（INNER JOIN）
4. 其余派生表（卡片/事件/分数/模型/验收…）
5. 只在代码里懒建的表（hmm 拟合结果、转移统计）通过各模块 ``ensure_table()`` 兜底
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

SQL_DIR = ROOT / "scripts" / "sql"

# (说明, SQL 文件)；顺序即执行顺序，视图必须排在 base + stage_v2 之后。
SQL_FILES = [
    ("事实特征表", "rotation_state_schema.sql"),
    ("11 档状态表", "rotation_state_stage_v2_schema.sql"),
    ("状态读取视图", "rotation_state_view.sql"),
    ("状态卡", "rotation_state_card_schema.sql"),
    ("信号长表", "rotation_signal_schema.sql"),
    ("ML 信号表", "rotation_ml_signal_schema.sql"),
    ("信号注册表", "rotation_signal_registry.sql"),
    ("事件标签", "rotation_event_label_schema.sql"),
    ("四问分数", "rotation_score_daily_schema.sql"),
    ("微特征", "rotation_feature_micro_schema.sql"),
    ("点火观察", "rotation_ignition_observation_schema.sql"),
    ("观察期", "rotation_observation_schema.sql"),
    ("P5 验收日报", "rotation_acceptance_schema.sql"),
    ("三分验收轨迹", "rotation_axis_validation_schema.sql"),
    ("覆盖区间缓存", "rotation_coverage_cache_schema.sql"),
    ("模型注册/预测/评估", "rotation_model_schema.sql"),
    ("M2 研究表", "rotation_state_m2_schema.sql"),
]

# 只在代码里懒建的表：(模块, 函数, 说明)
PY_ENSURE = [
    ("services.rotation_state.hmm_state", "ensure_table", "HMM 拟合结果"),
    ("services.rotation_state.stage_stats", "ensure_tables", "状态转移/阶段统计"),
]

# --check 检查项：表/视图名 -> 中文说明
EXPECTED = [
    ("trade_rotation_state_base", "事实特征表"),
    ("trade_rotation_state_stage_v2", "11 档状态表"),
    ("v_rotation_state_current", "状态读取视图"),
    ("rotation_state_card_daily", "状态卡"),
    ("rotation_signal_daily", "信号长表"),
    ("rotation_signal_registry", "信号注册表"),
    ("rotation_event_label", "事件标签"),
    ("rotation_score_daily", "四问分数"),
    ("rotation_feature_micro_daily", "微特征"),
    ("rotation_ignition_observation", "点火观察"),
    ("rotation_observation_daily", "观察期"),
    ("rotation_acceptance_daily", "P5 验收日报"),
    ("rotation_axis_validation_daily", "三分验收轨迹"),
    ("rotation_coverage_cache", "覆盖区间缓存"),
    ("rotation_model_registry", "模型注册表"),
    ("trade_rotation_state_hmm", "HMM 拟合结果"),
    ("trade_rotation_state_transition", "状态转移矩阵"),
]


def _conn():
    from services.rotation.rotation_core import get_connection
    return get_connection()


def run_sql(quiet: bool = False) -> list:
    """按顺序执行 SQL 文件，返回失败列表。"""
    failures = []
    with _conn() as conn:
        for label, name in SQL_FILES:
            path = SQL_DIR / name
            if not path.exists():
                failures.append(f"{label}: 缺文件 scripts/sql/{name}")
                continue
            text = path.read_text(encoding="utf-8")
            try:
                with conn.cursor() as cur:
                    cur.execute(text)
                conn.commit()
                if not quiet:
                    print(f"  [OK]   {label:<18} {name}")
            except Exception as exc:  # noqa: BLE001
                conn.rollback()
                failures.append(f"{label}: {type(exc).__name__}: {exc}")
                if not quiet:
                    print(f"  [FAIL] {label:<18} {name} -> {exc}")
    return failures


def run_py_ensure(quiet: bool = False) -> list:
    """调用代码里的 ensure_table()（懒建表兜底），返回失败列表。"""
    import importlib

    failures = []
    for mod_name, fn_name, label in PY_ENSURE:
        try:
            mod = importlib.import_module(mod_name)
            getattr(mod, fn_name)()
            if not quiet:
                print(f"  [OK]   {label:<18} {mod_name}.{fn_name}()")
        except Exception as exc:  # noqa: BLE001
            failures.append(f"{label}: {type(exc).__name__}: {exc}")
            if not quiet:
                print(f"  [FAIL] {label:<18} {mod_name}.{fn_name}() -> {exc}")
    return failures


def _one(cur, sql, params=()):
    cur.execute(sql, params)
    row = cur.fetchone()
    return row[0] if row else None


def check(quiet: bool = False) -> list:
    """只读检查：表/视图存在性 + 关键数据面。返回问题列表。"""
    problems = []
    with _conn() as conn:
        with conn.cursor() as cur:
            for name, label in EXPECTED:
                try:
                    found = _one(cur, "SELECT to_regclass(%s)::text", (name,))
                except Exception as exc:  # noqa: BLE001
                    problems.append(f"{label} ({name}): 查询失败 {exc}")
                    continue
                if not found and not quiet:
                    print(f"  [MISS] {label:<18} {name}")
                elif not found:
                    problems.append(f"{label} ({name}) 不存在")
                elif not quiet:
                    print(f"  [OK]   {label:<18} {found}")

            # 视图：行数 / 日期范围 / 是否含 11 档
            try:
                rows = _one(cur, "SELECT count(*) FROM v_rotation_state_current")
                d0 = _one(cur, "SELECT min(trade_date)::text FROM v_rotation_state_current")
                d1 = _one(cur, "SELECT max(trade_date)::text FROM v_rotation_state_current")
                n_stage = _one(
                    cur,
                    "SELECT count(DISTINCT stage) FROM v_rotation_state_current")
                if not quiet:
                    print(f"  [INFO] 视图 {rows:,} 行 / {d0} ~ {d1} / {n_stage} 个档位")
                if rows == 0:
                    problems.append("视图 v_rotation_state_current 为空（stage_v2 里没有 hmm11 行？）")
            except Exception as exc:  # noqa: BLE001
                problems.append(f"视图查询失败: {exc}")

            # base 不应再有 stage 列（单一口径）
            try:
                has_stage = _one(
                    cur,
                    "SELECT count(*) FROM information_schema.columns "
                    "WHERE table_name='trade_rotation_state_base' AND column_name='stage'")
                if has_stage:
                    problems.append("trade_rotation_state_base 仍有 stage 列（P3 未清理干净）")
            except Exception as exc:  # noqa: BLE001
                problems.append(f"检查 base.stage 失败: {exc}")

            # stage_v2 是否只有 hmm11
            try:
                vers = _one(
                    cur,
                    "SELECT string_agg(DISTINCT state_version, ',' ORDER BY state_version) "
                    "FROM trade_rotation_state_stage_v2")
                if not quiet:
                    print(f"  [INFO] stage_v2 版本: {vers}")
                if vers and vers != "hmm11":
                    problems.append(f"stage_v2 混有其他口径: {vers}")
            except Exception as exc:  # noqa: BLE001
                problems.append(f"检查 stage_v2 版本失败: {exc}")

            # 信号注册表
            try:
                n_reg = _one(cur, "SELECT count(*) FROM rotation_signal_registry")
                n_stale = _one(
                    cur, "SELECT count(*) FROM rotation_signal_registry WHERE status='stale'")
                if not quiet:
                    print(f"  [INFO] 注册表 {n_reg} 行 / stale {n_stale}")
                if n_stale:
                    problems.append(f"注册表仍有 {n_stale} 条 stale")
            except Exception as exc:  # noqa: BLE001
                problems.append(f"检查注册表失败: {exc}")
    return problems


def main() -> int:
    quiet = "--quiet" in sys.argv
    only_check = "--check" in sys.argv

    if only_check:
        print("== 检查轮动建库现状 ==")
        problems = check(quiet)
    else:
        print("== 1/3 执行 SQL 文件 ==")
        problems = run_sql(quiet)
        print("== 2/3 调用代码 ensure_table（懒建表兜底）==")
        problems += run_py_ensure(quiet)
        print("== 3/3 验收检查 ==")
        problems += check(quiet)

    if problems:
        print("\n发现问题:")
        for p in problems:
            print(f"  - {p}")
        return 1
    print("\n全部通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
