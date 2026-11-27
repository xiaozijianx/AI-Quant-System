# -*- coding: utf-8 -*-
"""PA 分析页的测试运行器（零依赖、零 token）。

用法::

    python scripts/pa_run_tests.py                # 跑 tests/pa_analysis 下全部
    python scripts/pa_run_tests.py -k experience  # 只跑名字含 experience 的
    python scripts/pa_run_tests.py -v             # 打印每条用例

为什么不用 pytest：本项目运行环境（conda Agu-2）没有装 pytest，而测试必须能
在任何时候直接跑起来。本文件只做三件事——收集 ``test_*.py`` 里的 ``test_*``
函数、逐条执行、汇总失败。用例本身写成标准的 pytest 风格（纯 assert、无 fixture），
将来装了 pytest 也能 ``pytest tests/pa_analysis`` 直接跑。
"""
from __future__ import annotations

import argparse
import importlib.util
import inspect
import sys
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TESTS_DIR = ROOT / "tests" / "pa_analysis"


def _load_module(path: Path):
    name = f"pa_tests_{path.stem}"
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载 {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def collect(pattern: str = ""):
    terms = [t.strip().lower() for t in pattern.replace(" or ", " ").split()] if pattern else []
    cases = []
    for path in sorted(TESTS_DIR.glob("test_*.py")):
        module = _load_module(path)
        for name, func in inspect.getmembers(module, inspect.isfunction):
            if not name.startswith("test_"):
                continue
            label = f"{path.stem}.{name}"
            if terms and not any(t in label.lower() for t in terms):
                continue
            cases.append((label, func))
    return cases


def main() -> int:
    parser = argparse.ArgumentParser(description="运行 PA 分析页离线测试")
    parser.add_argument("-k", "--keyword", default="", help="只跑名字包含该关键字的用例")
    parser.add_argument("-v", "--verbose", action="store_true", help="打印每条用例")
    args = parser.parse_args()

    if not TESTS_DIR.exists():
        print(f"测试目录不存在：{TESTS_DIR}")
        return 2

    started = time.time()
    cases = collect(args.keyword)
    if not cases:
        print("没有收集到任何用例")
        return 2

    failures = []
    for name, func in cases:
        try:
            func()
        except Exception:  # noqa: BLE001  —— 测试要吃掉任何断言/异常并继续
            failures.append((name, traceback.format_exc()))
            print(f"FAIL  {name}")
            if args.verbose:
                print(traceback.format_exc())
        else:
            if args.verbose:
                print(f"PASS  {name}")

    elapsed = time.time() - started
    total = len(cases)
    print()
    print(f"合计 {total}：通过 {total - len(failures)}，失败 {len(failures)}，耗时 {elapsed:.2f}s")
    if failures:
        print()
        for name, tb in failures:
            print(f"--- {name} ---")
            print(tb.rstrip())
            print()
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
