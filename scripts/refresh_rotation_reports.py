# -*- coding: utf-8 -*-
"""重算轮动页面的离线指标产物（研究档案快照）。

日常一键采集只保证"表"是当日的；下面这些页面区块读的是离线 json 快照，
生成代价大（合计约 15 分钟），所以不放进 17:10 的日更链路，按周或按需跑本脚本：

| 页面区块 | 产物 | 生成器 | 典型耗时 |
| --- | --- | --- | --- |
| 事件评估（指标表） | data/rotation_event_baseline_v7.json | build_event_baseline_v7 | ~540s |
| 事件评估（H1/H2/背离/退潮回撤） | data/rotation_event_p3_v7.json | run_event_diagnosis | ~285s |
| 事件评估（P4 模型） | data/rotation_event_model_v7.json | run_event_model | ~12s |
| 行级体检 | data/p0_row_healthcheck.json | run_row_healthcheck | 见 --only row_health |
| 转移先验 | data/r5_2_state_prior_eval.json | state_prior_eval.save_report | ~11s |

用法：
    python scripts/refresh_rotation_reports.py                 # 全部
    python scripts/refresh_rotation_reports.py --only state_prior,model
    python scripts/refresh_rotation_reports.py --end 2026-11-27
"""
from __future__ import annotations

import argparse
import io
import os
import subprocess
import sys
import time
from typing import Dict, List, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
os.environ.setdefault("PYTHONUTF8", "1")
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

ORDER: List[str] = ["state_prior", "model", "diagnosis", "baseline", "row_health"]

SCRIPTS: Dict[str, Tuple[str, List[str]]] = {
    "baseline": ("build_event_baseline_v7.py", ["--end", "{end}"]),
    "diagnosis": ("run_event_diagnosis.py",
                  ["--start", "2026-07-31", "--end", "{end}",
                   "--output", "data/rotation_event_p3_v7.json"]),
    "model": ("run_event_model.py",
              ["--end", "{end}", "--output", "data/rotation_event_model_v7.json"]),
    "row_health": ("run_row_healthcheck.py", ["--end", "{end}"]),
}

# 判定成功的依据是"产物真的被更新"，而不是退出码：
# 这些脚本末尾会把结论表打印到 GBK 控制台，个别字符可能让 Python 以 1 退出，
# 但产物此时已经落盘；反过来退出码 0 也不代表产物更新了。
ARTIFACTS: Dict[str, str] = {
    "baseline": "data/rotation_event_baseline_v7.json",
    "diagnosis": "data/rotation_event_p3_v7.json",
    "model": "data/rotation_event_model_v7.json",
    "row_health": "data/p0_row_healthcheck.json",
}


def _run_script(name: str, end: str) -> bool:
    script, args = SCRIPTS[name]
    artifact = os.path.join(ROOT, ARTIFACTS[name])
    before = os.path.getmtime(artifact) if os.path.exists(artifact) else 0.0
    cmd = [sys.executable, "-X", "utf8", os.path.join(ROOT, "scripts", script)]
    cmd += [a.format(end=end) for a in args]
    t0 = time.time()
    proc = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")
    cost = time.time() - t0
    fresh = os.path.exists(artifact) and os.path.getmtime(artifact) > before
    ok = proc.returncode == 0 or fresh
    tail = (proc.stdout or "").strip().splitlines()[-1:] or [""]
    mark = "OK" if ok else "FAIL"
    note = "" if proc.returncode == 0 else f"(rc={proc.returncode}, artifact_fresh={fresh})"
    print(f"[{mark}] {name:11s} {cost:7.1f}s {tail[0][:80]} {note}")
    if not ok:
        err = (proc.stderr or "").strip().splitlines()[-3:]
        for line in err:
            print("      ", line[:160])
    return ok


def _run_state_prior(end: str) -> bool:
    from services.rotation_eval import state_prior_eval

    t0 = time.time()
    try:
        payload = state_prior_eval.evaluate(end=end)
        path = state_prior_eval.save_report(payload)
    except Exception as exc:  # noqa: BLE001
        print(f"[FAIL] state_prior {time.time() - t0:7.1f}s {type(exc).__name__}: {exc}")
        return False
    print(f"[OK]   state_prior {time.time() - t0:7.1f}s rows={payload.get('rows')} -> {path}")
    return True


def main() -> int:
    ap = argparse.ArgumentParser(description="重算轮动页面离线指标产物")
    ap.add_argument("--end", default="", help="截止交易日, 默认最新交易日")
    ap.add_argument("--only", default="", help=f"逗号分隔, 可选: {','.join(ORDER)}")
    args = ap.parse_args()

    end = args.end
    if not end:
        from services.rotation.rotation_core import execute_query
        end = execute_query("SELECT MAX(trade_date)::text AS d FROM trade_stock_daily")[0]["d"]

    todo = [x.strip() for x in args.only.split(",") if x.strip()] or list(ORDER)
    unknown = [x for x in todo if x not in ORDER]
    if unknown:
        print("未知项:", ", ".join(unknown))
        return 2

    print(f"end={end} steps={','.join(todo)}")
    t0 = time.time()
    results = {}
    for name in ORDER:
        if name not in todo:
            continue
        results[name] = _run_state_prior(end) if name == "state_prior" else _run_script(name, end)

    cost = time.time() - t0
    failed = [k for k, v in results.items() if not v]
    print(f"done in {cost:.1f}s, ok={len(results) - len(failed)}/{len(results)}"
          + (f", failed={failed}" if failed else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
