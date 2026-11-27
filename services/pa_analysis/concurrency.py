# -*- coding: utf-8 -*-
"""分析并发闸（P3-2）。

## 为什么需要

页面有三条入口都能同时触发大模型调用：

1. 单票分析（``/stream``，用户点「提交分析」）；
2. 批量扫描（``/scan/stream``，一池 20 只票，内部还有 1–2 个 worker）；
3. 分析后追问（``/chat/send``）。

它们各自看起来都「限量」了（扫描 1–2 个 worker），但**彼此之间没有任何约束**：
开两个浏览器标签各点一次扫描，实际就是 4 路并发；再叠一个单票分析就是 5 路。
网关是按 token 流量限流的，多路并发只会更快撞上 429，而且撞上之后
所有在跑的请求一起失败。

## 做法

一个进程级的计数闸（不是信号量，因为上限要能随配置改）：

* ``limit`` 默认 2，可在 ``agent_config/pa_analysis.json`` 改 ``max_concurrent``；
* 拿不到槽位就**排队**（默认最多等 300 秒），排队时通过 ``on_wait`` 回调
  给页面推一条「前面还有 N 个」的提示，而不是静默卡住；
* 等超时就抛 :class:`AnalysisBusy`，由调用方转成用户可读的错误，
  **不静默降级、不丢请求**；
* 释放时 ``notify`` 一个等待者（FIFO 不保证，但不会被饿死）。

线程模型：FastAPI 的 SSE 处理在线程里跑 orchestration，队列也放在它们各自的
线程里，所以用 :class:`threading.Condition` 而不是 asyncio 原语。
"""
from __future__ import annotations

import logging
import threading
import time
from contextlib import contextmanager
from typing import Any, Callable, Iterator

logger = logging.getLogger(__name__)

LIMIT_DEFAULT = 2
MAX_LIMIT = 4
WAIT_DEFAULT = 300.0

_cond = threading.Condition()
_in_use = 0
_waiting = 0
_active: dict[int, dict[str, Any]] = {}


class AnalysisBusy(RuntimeError):
    """排队超时：前一个分析还没跑完，且已经等够了。"""

    def __init__(self, message: str, *, snapshot: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.snapshot = snapshot or {}


def _settings() -> tuple[int, float]:
    try:
        from . import prefs

        limit = int(prefs.get("max_concurrent", LIMIT_DEFAULT) or LIMIT_DEFAULT)
    except Exception:  # noqa: BLE001 —— 配置坏了也不能把页面卡死
        limit = LIMIT_DEFAULT
    limit = max(1, min(MAX_LIMIT, limit))
    try:
        from . import prefs

        wait = float(prefs.get("queue_timeout_sec", WAIT_DEFAULT) or WAIT_DEFAULT)
    except Exception:  # noqa: BLE001
        wait = WAIT_DEFAULT
    return limit, max(5.0, wait)


def snapshot() -> dict[str, Any]:
    """当前占用情况（给 /config 与错误信息用）。"""
    limit, wait = _settings()
    with _cond:
        active = [
            {"thread": tid, "label": info.get("label", ""), "elapsed": round(time.time() - info.get("started", time.time()), 1)}
            for tid, info in _active.items()
        ]
        return {
            "limit": limit,
            "in_use": _in_use,
            "waiting": _waiting,
            "queue_timeout_sec": wait,
            "active": active,
        }


@contextmanager
def slot(
    label: str = "analysis",
    *,
    timeout: float | None = None,
    on_wait: Callable[[dict[str, Any]], None] | None = None,
) -> Iterator[dict[str, Any]]:
    """占一个分析槽位；拿不到就排队，等超时抛 :class:`AnalysisBusy`。

    ``on_wait(snapshot)`` 在真正需要排队时被调用一次，用于给页面推提示。
    """
    global _in_use, _waiting

    limit, default_wait = _settings()
    wait_for = default_wait if timeout is None else max(0.0, float(timeout))
    deadline = time.time() + wait_for
    waited = False

    with _cond:
        if _in_use >= limit:
            waited = True
            _waiting += 1
            if on_wait is not None:
                snap = {
                    "limit": limit,
                    "in_use": _in_use,
                    "waiting": _waiting,
                    "queue_timeout_sec": wait_for,
                    "label": label,
                }
                try:
                    on_wait(snap)
                except Exception:  # noqa: BLE001 —— 回调失败不影响排队
                    logger.debug("on_wait 回调异常", exc_info=True)
            while _in_use >= _settings()[0]:
                remaining = deadline - time.time()
                if remaining <= 0:
                    _waiting -= 1
                    snap = snapshot()
                    raise AnalysisBusy(
                        f"已排队 {wait_for:.0f} 秒仍未轮到（当前上限 {snap['limit']} 路并发，"
                        f"正在跑 {snap['in_use']} 路）。请等前一个分析结束再试，"
                        f"或在设置里调高 max_concurrent。",
                        snapshot=snap,
                    )
                _cond.wait(timeout=min(remaining, 5.0))
            _waiting -= 1
        _in_use += 1
        tid = threading.get_ident()
        _active[tid] = {"label": label, "started": time.time()}

    info = {"label": label, "waited": waited, "limit": limit, "elapsed": 0.0}
    started = time.time()
    try:
        yield info
    finally:
        info["elapsed"] = round(time.time() - started, 1)
        with _cond:
            _active.pop(threading.get_ident(), None)
            _in_use = max(0, _in_use - 1)
            _cond.notify()


def reset() -> None:
    """仅测试用：把计数清回零。"""
    global _in_use, _waiting
    with _cond:
        _in_use = 0
        _waiting = 0
        _active.clear()
        _cond.notify_all()
