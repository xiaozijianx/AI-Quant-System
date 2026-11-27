# -*- coding: utf-8 -*-
"""PA worker 子进程公共协议。

`profile_stream`、`scan` 以及后续批处理都通过这里拼命令、传请求、读事件，
避免每处各写一份 Popen/环境变量/编码逻辑。
"""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from . import profiles

PROJECT_ROOT = Path(__file__).resolve().parents[2]
WORKER = Path(__file__).resolve().parent / "profile_worker.py"


def worker_env(profile: str | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    if profile:
        spec = profiles.get_profile(profile)
        env["PA_PROFILE"] = spec.id
        env["PA_PROMPTS_DIR"] = str(spec.prompt_dir)
        env["PA_EXPERIENCE_DIR"] = str(spec.experience_dir)
        env["PA_RECORDS_DIR"] = str(spec.records_dir)
    return env


def worker_command(profile: str) -> tuple[list[str], dict[str, str]]:
    spec = profiles.get_profile(profile)
    cmd = [
        sys.executable,
        "-u",
        str(WORKER),
        "--vendor", str(spec.vendor_dir),
        "--prompts", str(spec.prompt_dir),
        "--experience", str(spec.experience_dir),
        "--profile", spec.id,
    ]
    return cmd, worker_env(spec.id)


def start_worker(
    profile: str,
    request: dict[str, Any],
    *,
    command: tuple[list[str], dict[str, str]] | None = None,
) -> tuple[subprocess.Popen[bytes], list[str]]:
    """启动 worker 并写入请求；返回进程与 stderr 尾部列表。"""
    cmd, env = command or worker_command(profile)
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(PROJECT_ROOT),
        env=env,
    )
    tail: list[str] = []

    def _drain() -> None:
        try:
            assert proc.stderr is not None
            for raw in iter(proc.stderr.readline, b""):
                text = raw.decode("utf-8", errors="replace").rstrip()
                if text:
                    tail.append(text)
                    del tail[:-80]
        except Exception:  # noqa: BLE001
            pass

    threading.Thread(target=_drain, name="pa-worker-stderr", daemon=True).start()
    try:
        assert proc.stdin is not None
        proc.stdin.write((json.dumps(request, ensure_ascii=False) + "\n").encode("utf-8"))
        proc.stdin.close()
    except OSError:
        pass
    return proc, tail


def run_worker_sync(
    profile: str,
    request: dict[str, Any],
    *,
    cancel_event: threading.Event | None = None,
    command: tuple[list[str], dict[str, str]] | None = None,
    timeout_s: float | None = None,
) -> dict[str, Any]:
    """同步跑一票，返回 result.view；失败/取消抛 RuntimeError。

    扫描线程池用这个函数；流式页面请用 `start_worker` + 自行读 stdout。
    """
    proc, tail = start_worker(profile, request, command=command)
    assert proc.stdout is not None
    lines: queue.Queue[Any] = queue.Queue()

    def _read() -> None:
        try:
            for raw in iter(proc.stdout.readline, b""):
                lines.put(raw)
        finally:
            lines.put(None)

    threading.Thread(target=_read, name="pa-worker-stdout", daemon=True).start()
    view: dict[str, Any] | None = None
    worker_error = ""
    cancelled = False
    timed_out = False
    deadline = time.monotonic() + timeout_s if timeout_s else None
    try:
        while True:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                proc.terminate()
                break
            if deadline is not None and time.monotonic() > deadline:
                timed_out = True
                proc.terminate()
                break
            try:
                raw = lines.get(timeout=0.2)
            except queue.Empty:
                if proc.poll() is not None and lines.empty():
                    break
                continue
            if raw is None:
                break
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if event.get("type") == "result":
                view = event.get("view") or {}
            elif event.get("type") == "error":
                worker_error = str(event.get("error") or event.get("message") or "worker error")
    finally:
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
    if cancelled:
        raise RuntimeError("已取消")
    if timed_out:
        raise RuntimeError(f"worker 超时（{timeout_s:.0f}s）")
    if view is None:
        detail = worker_error or (tail[-1] if tail else "")
        raise RuntimeError("worker 未返回结果" + (f"：{detail}" if detail else ""))
    return view
