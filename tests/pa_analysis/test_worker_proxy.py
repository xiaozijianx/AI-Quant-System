# -*- coding: utf-8 -*-
"""worker_proxy：命令构造与同步单票协议。"""
from __future__ import annotations

import os
import sys

from services.pa_analysis import worker_proxy


def test_run_worker_sync_times_out():
    code = "import time\ntime.sleep(5)\n"
    cmd = ([sys.executable, "-c", code], os.environ.copy())
    try:
        worker_proxy.run_worker_sync(
            "624", {"profile": "624"}, command=cmd, timeout_s=0.5
        )
    except RuntimeError as exc:
        assert "超时" in str(exc)
    else:
        raise AssertionError("expected worker timeout")


def test_worker_command_sets_profile_env():
    cmd, env = worker_proxy.worker_command("616")
    assert "--profile" in cmd and cmd[-1] == "616"
    assert env["PA_PROFILE"] == "616"
    assert env["PA_PROMPTS_DIR"].endswith("prompts_616")
    assert env["PYTHONUTF8"] == "1"


def test_run_worker_sync_reads_result():
    code = (
        "import json,sys\n"
        "req=json.loads(sys.stdin.readline())\n"
        "print(json.dumps({'type':'result','view':{'record_id':'r1','ok':True}}))\n"
    )
    cmd = ([sys.executable, "-c", code], os.environ.copy())
    view = worker_proxy.run_worker_sync("624", {"profile": "624"}, command=cmd)
    assert view["record_id"] == "r1"
    assert view["ok"] is True
