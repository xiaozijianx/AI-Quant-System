# -*- coding: utf-8 -*-
"""评估页「离线指标重算」的后台任务管理。

页面上的四块指标(事件指标三件套 + 行级体检)是统计结论, 不在日更链路里,
但需要能随时重算。这里提供一个单并发后台任务:

- `start(target)` 起线程跑 `scripts/refresh_rotation_reports.py --only <keys>`;
- `status()` 读状态文件, 给页面轮询用(进程重启后仍可看到上次结果);
- 状态与日志分别落 `data/rotation_maintenance.json` / `data/rotation_maintenance.log`。

只做"重算离线产物", 不写任何业务表, 因此失败也不会污染页面数据。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parents[2]
STATUS_PATH = ROOT / "data" / "rotation_maintenance.json"
LOG_PATH = ROOT / "data" / "rotation_maintenance.log"

# target -> (中文名, 传给 refresh_rotation_reports.py 的 --only, 预计耗时秒)
TARGETS: Dict[str, tuple] = {
    "reports_all": ("全部离线指标", "state_prior,model,diagnosis,baseline,row_health", 1250),
    "state_prior": ("转移先验", "state_prior", 15),
    "event_model": ("事件 P4 模型", "model", 20),
    "event_diagnosis": ("事件 H1/H2/背离/退潮", "diagnosis", 300),
    "event_baseline": ("事件指标表", "baseline", 560),
    "row_health": ("行级体检", "row_health", 380),
}

_LOCK = threading.Lock()
_RUNNING = threading.Event()
_THREAD: Optional[threading.Thread] = None


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _write_status(payload: Dict[str, Any]) -> None:
    STATUS_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATUS_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(STATUS_PATH)


def _read_status() -> Dict[str, Any]:
    if not STATUS_PATH.exists():
        return {}
    try:
        return json.loads(STATUS_PATH.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _tail_log(lines: int = 8) -> List[str]:
    if not LOG_PATH.exists():
        return []
    try:
        text = LOG_PATH.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:  # noqa: BLE001
        return []
    return [ln.strip() for ln in text[-lines:]]


def status() -> Dict[str, Any]:
    """当前/上次重算状态, 页面每 3 秒轮询一次。"""
    st = _read_status()
    running = bool(st.get("running")) or _RUNNING.is_set()
    if st.get("running") and not _RUNNING.is_set():
        # 进程被重启: 状态文件还停在 running, 这里不再冒充"正在跑"
        st["running"] = False
        st["stale"] = True
    out = {
        "ok": True,
        "running": running,
        "target": st.get("target"),
        "label": st.get("label"),
        "started_at": st.get("started_at"),
        "finished_at": st.get("finished_at"),
        "elapsed": st.get("elapsed"),
        "success": st.get("success"),
        "returncode": st.get("returncode"),
        "tail": _tail_log() if running else (st.get("tail") or _tail_log(12)),
        "artifacts": st.get("artifacts") or {},
        "targets": [
            {"key": k, "label": v[0], "eta": v[2]} for k, v in TARGETS.items()
        ],
    }
    return out


def _artifact_mtimes() -> Dict[str, str]:
    files = {
        "事件指标表": ROOT / "data" / "rotation_event_baseline_v7.json",
        "事件分窗": ROOT / "data" / "rotation_event_p3_v7.json",
        "事件模型": ROOT / "data" / "rotation_event_model_v7.json",
        "行级体检": ROOT / "data" / "p0_row_healthcheck.json",
        "转移先验": ROOT / "data" / "r5_2_state_prior_eval.json",
    }
    out = {}
    for name, path in files.items():
        if path.exists():
            out[name] = datetime.fromtimestamp(path.stat().st_mtime).strftime("%m-%d %H:%M")
    return out


def _run(target: str, label: str, only: str) -> None:
    started = time.time()
    payload = {
        "running": True,
        "target": target,
        "label": label,
        "started_at": _now(),
        "finished_at": None,
        "elapsed": None,
        "success": None,
        "returncode": None,
        "tail": [],
        "artifacts": _artifact_mtimes(),
    }
    _write_status(payload)
    cmd = [sys.executable, "-X", "utf8",
           str(ROOT / "scripts" / "refresh_rotation_reports.py"),
           "--only", only]
    rc = -1
    try:
        with LOG_PATH.open("w", encoding="utf-8") as log:
            log.write(f"[{_now()}] start {target} ({only})\n")
            log.flush()
            proc = subprocess.run(cmd, cwd=str(ROOT), stdout=log,
                                  stderr=subprocess.STDOUT, text=True)
            rc = proc.returncode
    except Exception as exc:  # noqa: BLE001
        with LOG_PATH.open("a", encoding="utf-8") as log:
            log.write(f"[{_now()}] EXCEPTION {type(exc).__name__}: {exc}\n")
    finally:
        elapsed = round(time.time() - started, 1)
        payload.update({
            "running": False,
            "finished_at": _now(),
            "elapsed": elapsed,
            # 退出码 1 可能是末尾打印编码问题, 产物是否更新由 refresh 脚本内判定;
            # 这里以"是否有新产物时间"为准, 只要脚本跑完就报告成功与否分开看
            "returncode": rc,
            "success": rc == 0,
            "tail": _tail_log(12),
            "artifacts": _artifact_mtimes(),
        })
        _write_status(payload)
        _RUNNING.clear()


def start(target: str = "reports_all") -> Dict[str, Any]:
    global _THREAD
    if target not in TARGETS:
        return {"ok": False, "message": f"未知目标: {target}",
                "targets": list(TARGETS)}
    with _LOCK:
        if _RUNNING.is_set():
            cur = _read_status()
            return {"ok": False, "running": True,
                    "message": f"已有任务在跑: {cur.get('label') or cur.get('target')}",
                    "started_at": cur.get("started_at")}
        label, only, _eta = TARGETS[target]
        _RUNNING.set()
        _THREAD = threading.Thread(target=_run, args=(target, label, only),
                                   daemon=True, name=f"rotation-maint-{target}")
        _THREAD.start()
    return {"ok": True, "running": True, "target": target, "label": label,
            "started_at": _now()}
