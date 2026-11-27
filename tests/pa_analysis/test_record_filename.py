# -*- coding: utf-8 -*-
"""记录文件名（`_build_basename`）的时间格式回归。

上游把 ``%M``（分钟）写成了 ``%m``（月份），结果是 11:26:33 被存成
``..._11-11-33_...``——**分钟位永远等于月份**。同小时同秒的两条记录会撞名，
页面里的 record_id 与文件 stem 也对不上，增量基线还会认错记录。
这个格式字符串看不出问题，只能靠一条回归用例钉住。
"""
from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

from pa_agent.records.pending_writer import _build_basename


def _record(ts_local: datetime):
    meta = SimpleNamespace(
        timestamp_local_ms=int(ts_local.timestamp() * 1000),
        symbol="600519.SH",
        timeframe="1d",
    )
    return SimpleNamespace(meta=meta)


def test_basename_minute_is_not_month():
    # 挑一个「分钟 ≠ 月份」且「秒 ≠ 分」的时刻，最容易暴露占位符错用
    ts = datetime(2026, 3, 9, 14, 37, 52)
    stem = _build_basename(_record(ts))
    assert stem == "2026-03-09_14-37-52_600519.SH_1d", stem
    assert stem.split("_")[1] == "14-37-52"


def test_basename_two_records_same_hour_do_not_collide():
    a = _build_basename(_record(datetime(2026, 11, 5, 10, 26, 33)))
    b = _build_basename(_record(datetime(2026, 11, 5, 10, 41, 33)))
    assert a != b, (a, b)


def test_basename_sorts_lexicographically_by_time():
    """文件名要能直接按字符串排序当时间排序用（上游按文件名取最新案例）。"""
    early = _build_basename(_record(datetime(2026, 11, 5, 9, 5, 0)))
    late = _build_basename(_record(datetime(2026, 11, 5, 14, 5, 0)))
    assert early < late
