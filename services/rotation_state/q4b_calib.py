# -*- coding: utf-8 -*-
"""Q4b 水平校准（11 档）——``level_calib`` 的 Q4b 薄封装。

历史实现（本模块原身）只服务 Q4b；2026-11-27 因 Q3b 出现同性质偏差
（窗口内预测 0.2716 / 实际 0.2128），把共用逻辑抽到 ``level_calib``，
这里保留同名函数，调用方零改动。
"""

from __future__ import annotations

from typing import Any, Dict, Optional

from services.rotation_state import level_calib as _lc

#: 校准用的最近交易日数
WINDOW_DAYS = _lc.WINDOW_DAYS
MULT_MIN, MULT_MAX = _lc.MULT_MIN, _lc.MULT_MAX
MIN_SAMPLES = _lc.MIN_SAMPLES
LABEL_LAG = _lc.LABEL_LAG


def prime_predictions(probs: Dict[str, Dict[str, Dict[str, float]]],
                      start: str, end: str) -> int:
    """预置整窗原始概率（Q4b 部分），返回行数。"""
    return int(_lc.prime_predictions(probs, start, end).get("q4b") or 0)


def compute_mult(date: str, window: int = WINDOW_DAYS) -> Dict[str, Any]:
    return _lc.compute_mult(date, "q4b", window)


def latest_mult(date: str) -> float:
    return _lc.latest_mult(date, "q4b")


def calibrate(p: Optional[float], mult: float) -> Optional[float]:
    return _lc.calibrate(p, mult)


def clear_cache() -> None:
    _lc.clear_cache()
