# -*- coding: utf-8 -*-
"""并发闸与取消传播（P3-2）的测试。

全部离线：不连数据库、不调模型。
"""
from __future__ import annotations

import threading
import time

from services.pa_analysis import concurrency, scan


class _Prefs:
    """临时改写 prefs.get，测完还原。"""

    def __init__(self, values: dict):
        self.values = values
        self._orig = None

    def __enter__(self):
        from services.pa_analysis import prefs

        self._orig = prefs.get
        prefs.get = lambda key, default=None: self.values.get(key, default if self._orig is None else self._orig(key, default))
        concurrency.reset()
        return self

    def __exit__(self, *exc):
        from services.pa_analysis import prefs

        prefs.get = self._orig
        concurrency.reset()
        return False


def test_slot_serialises_when_limit_is_one():
    with _Prefs({"max_concurrent": 1, "queue_timeout_sec": 10}):
        order: list[str] = []

        def worker(name: str, hold: float) -> None:
            with concurrency.slot(name):
                order.append(f"{name}-enter")
                time.sleep(hold)
                order.append(f"{name}-exit")

        t1 = threading.Thread(target=worker, args=("a", 0.30))
        t1.start()
        time.sleep(0.05)
        t2 = threading.Thread(target=worker, args=("b", 0.01))
        t2.start()
        t1.join(3)
        t2.join(3)

        assert order == ["a-enter", "a-exit", "b-enter", "b-exit"]
        assert concurrency.snapshot()["in_use"] == 0


def test_slot_times_out_with_actionable_error():
    with _Prefs({"max_concurrent": 1, "queue_timeout_sec": 0.2}):
        release = threading.Event()

        def holder() -> None:
            with concurrency.slot("holder"):
                release.wait(2)

        t = threading.Thread(target=holder)
        t.start()
        time.sleep(0.05)
        try:
            with concurrency.slot("late", timeout=0.2):
                raise AssertionError("不应该抢到槽位")
        except concurrency.AnalysisBusy as exc:
            assert "排队" in str(exc)
            assert exc.snapshot.get("limit") == 1
            assert exc.snapshot.get("in_use") == 1
        finally:
            release.set()
            t.join(3)


def test_on_wait_fires_only_when_queued():
    with _Prefs({"max_concurrent": 1, "queue_timeout_sec": 5}):
        seen: list[dict] = []
        release = threading.Event()

        def holder() -> None:
            with concurrency.slot("holder"):
                release.wait(2)

        t = threading.Thread(target=holder)
        t.start()
        time.sleep(0.05)
        with concurrency.slot("second", timeout=5, on_wait=seen.append):
            pass
        release.set()
        t.join(3)

        assert len(seen) == 1
        assert seen[0]["in_use"] == 1
        assert seen[0]["label"] == "second"


def test_run_codes_stops_submitting_after_cancel():
    ran: list[str] = []

    def fake_scan_one(index, symbol, *, timeframe, bars, stance, alias, cancel_token=None,
                      cancel_event=None, profile="624", alignment="system"):
        ran.append(symbol)
        time.sleep(0.05)
        return scan._row(index, symbol, status="ok", terminal="wait")

    original = scan._scan_one
    scan._scan_one = fake_scan_one
    try:
        codes = [f"60000{i}.SH" for i in range(10)]
        cancel = threading.Event()
        threading.Timer(0.08, cancel.set).start()

        started = time.time()
        rows = scan._run_codes(
            codes, timeframe="1d", bars=60, stance="balanced", alias=None,
            workers=1, cancel_event=cancel,
        )
        elapsed = time.time() - started
    finally:
        scan._scan_one = original

    assert 1 <= len(ran) < 10            # 没有全部跑完
    assert elapsed < 1.5                 # 也没有傻等满 10 个 × 0.05s 的批次
    assert len(rows) == len(ran)


def test_is_cancelled_recognises_upstream_error():
    from pa_agent.ai.deepseek_client import CancelledError

    assert scan._is_cancelled(CancelledError("Request cancelled during streaming")) is True
    assert scan._is_cancelled(RuntimeError("用户已取消")) is True
    assert scan._is_cancelled(RuntimeError("connection reset")) is False
