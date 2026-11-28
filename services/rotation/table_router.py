# -*- coding: utf-8 -*-
"""轮动/状态表名路由（2026-11-28 起状态口径唯一化）.

状态口径：只有 HMM 11 档一套。
- ``state_table()``     返回**唯一读取入口** ``v_rotation_state_current``
  （base 事实特征 + stage_v2(hmm11) 的 stage/stage_reason/stage_days），
  全仓所有"读阶段"的 SQL 都走它，列名与历史 base 表完全一致。
- ``state_write_table()`` 返回物理写入表 ``trade_rotation_state_base``，
  只允许持久化层（store.py / compute.py）使用；该表不再写入 stage 三列。
"""
from __future__ import annotations

import os

STATE_VIEW = "v_rotation_state_current"
STATE_BASE = "trade_rotation_state_base"


def rotation_v3_mode() -> bool:
    raw = (os.environ.get("ROTATION_TABLE_MODE") or "v3").strip().lower()
    return raw != "v2"


def rotation_table() -> str:
    return "trade_concept_rotation_daily_v3" if rotation_v3_mode() \
        else "trade_concept_rotation_daily"


def state_table() -> str:
    """状态读取表：唯一 11 档口径视图。"""
    return STATE_VIEW


def state_write_table() -> str:
    """状态物理写入表（不含 stage 语义，仅事实特征）。"""
    return STATE_BASE


def stage_table() -> str:
    """state_v2 阶段标签层表名（hmm11 状态落在这里）."""
    return "trade_rotation_state_stage_v2"
