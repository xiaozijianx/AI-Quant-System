# -*- coding: utf-8 -*-
"""评估页口径适配层(2026-11-27, P6 切口径后的"再补")。

背景: `services/rotation_eval/*` 原本自成一套 —— 事件读 `evt_v5`(2026-11-13 之后的
数据根本不存在)、状态标签读 `trade_rotation_state_base.stage`(人工规则六档)、
行体检的靶子表按六档名写死。主口径切到 hmm11 之后, 这些地方不会报错, 只会
"算出一堆和主口径对不上的数字"。

本模块把口径收在一处:
- `event_version()`: 事件版本随主口径走(hmm11→evt_v7, 否则 evt_v6);
- `target_events()` / `confirm_target()` / `event_target()`: 靶子表;
  hmm 侧用 P2-0 样本外验证过的靶子(见 docs/概念轮动-HMM11档替换计划 的 P2-0);
- `state_version()`: 读 stage_v2 时用哪版 state_version;
- `start_stages()` / `early_stages()` / `started_stages()`: 语义集合;
- `is_rise()` / `is_fall()`: 走高/走低判据(直接转发 state_roles, 保证与主链路同源)。

原则: 六档口径的分支原样保留(回滚后行为不变), 新增的只有 hmm 分支。
"""
from __future__ import annotations

from typing import Dict, Tuple

from services.rotation_state.state_roles import (  # noqa: F401  (re-export)
    is_fall,
    is_rise,
    members as role_members,
)
from services.rotation_state.versions import MAIN as STATE_VERSION
from services.rotation_state.versions import is_hmm

# ---- 六档(既有口径, 回滚用) ----
TARGET_EVENTS_SIX: Dict[str, Tuple[str, ...]] = {
    "ferment": ("E1", "E4"),
    "advance": ("E2",),
    "climax": ("B0", "B1b"),
    "diverge": ("B1a", "B1b"),
    "ebb": ("B1a",),
}
CONFIRM_TARGET_SIX: Dict[str, Tuple[str, ...]] = {"B3": ("ebb",)}
EVENT_TARGET_SIX: Dict[str, Tuple[str, ...]] = {
    "E1": ("ferment",), "E4": ("ferment",),
    "E2": ("advance",), "B0": ("climax",),
    "B1a": ("diverge", "ebb"), "B1b": ("diverge", "climax"),
    "B3": ("ebb",), "B2": ("ebb",), "E3": ("diverge",),
}
OBSERVE_EVENTS_SIX: Tuple[str, ...] = ("E3", "B2")

# ---- 十一档(P2-0 样本外验证版) ----
# 只登记"两个切分同号、OOS 增量 ≥ +8pp"的靶子; E1/B0 不定靶, E3/B2 观察类。
TARGET_EVENTS_HMM: Dict[str, Tuple[str, ...]] = {
    "mid_diverge": ("E4", "B3"),
    "mid_limit": ("B1a", "B3"),
    "high_stall": ("E2",),
    "high_flat": ("E2", "B1b"),
    "high_spike": ("E2",),
    "advance": ("B1b",),
    "low_shift": ("E5",),
}
CONFIRM_TARGET_HMM: Dict[str, Tuple[str, ...]] = {
    "B3": ("mid_diverge", "mid_limit"),
}
EVENT_TARGET_HMM: Dict[str, Tuple[str, ...]] = {
    "E4": ("mid_diverge",),
    "B1a": ("mid_limit",),
    "B3": ("mid_diverge", "mid_limit"),
    "E2": ("high_stall", "high_flat", "high_spike"),
    "B1b": ("high_flat", "advance"),
    "E5": ("low_shift",),          # 破位反转(E5)唯一的靶子: 低位异动
    "E1": (),
    "B0": (),
    "E3": (),
    "B2": (),
}
OBSERVE_EVENTS_HMM: Tuple[str, ...] = ("E1", "E3", "B0", "B2")


def state_version() -> str:
    """读 stage_v2 时用的 state_version。"""
    return STATE_VERSION


def stage_source() -> Tuple[str, str]:
    """JOIN 状态表时用哪张表 + 哪个 state_version。

    11 档: `trade_rotation_state_stage_v2`(和主链路同源, 一直更新到最新交易日);
    六档: 沿用 R2 影子表 `trade_rotation_state_daily_v2`(止于 2026-10-30, 已冻结)。
    """
    if is_hmm():
        return "trade_rotation_state_stage_v2", STATE_VERSION
    return "trade_rotation_state_daily_v2", "state_v2"


def state_source(alias: str = "s") -> str:
    """可直接拼在 FROM 后面的状态源（带别名）。

    11 档: `trade_rotation_state_base` 提供广度/换手/拥挤等数值列, 再 JOIN
    stage_v2(该 state_version) 取 HMM 档位——研究链路要的是"11 档 stage + 六档同源数值";
    六档: 仍是人工规则 base 表。
    """
    table, ver = stage_source()
    if table == "trade_rotation_state_stage_v2":
        return (
            f"trade_rotation_state_base {alias} JOIN ("
            f"SELECT trade_date, entity_type, entity_key, stage, stage_days "
            f"FROM {table} WHERE state_version = '{ver}') sv "
            f"ON sv.trade_date = {alias}.trade_date "
            f"AND sv.entity_key = {alias}.entity_key "
            f"AND sv.entity_type = {alias}.entity_type"
        )
    return f"{table} {alias}"


def stage_expr(alias: str = "s") -> str:
    """状态列在 FROM 之后该写 s.stage 还是 sv.stage（配合 state_source）。"""
    table, _ = stage_source()
    return "sv.stage" if table == "trade_rotation_state_stage_v2" else f"{alias}.stage"


def event_version() -> str:
    """事件表的 event_version; 与生产 events 步骤写的版本一致。"""
    return "evt_v7" if is_hmm() else "evt_v6"


def target_events() -> Dict[str, Tuple[str, ...]]:
    return TARGET_EVENTS_HMM if is_hmm() else TARGET_EVENTS_SIX


def confirm_target() -> Dict[str, Tuple[str, ...]]:
    return CONFIRM_TARGET_HMM if is_hmm() else CONFIRM_TARGET_SIX


def event_target() -> Dict[str, Tuple[str, ...]]:
    return EVENT_TARGET_HMM if is_hmm() else EVENT_TARGET_SIX


def observe_events() -> Tuple[str, ...]:
    return OBSERVE_EVENTS_HMM if is_hmm() else OBSERVE_EVENTS_SIX


def start_stages() -> Tuple[str, ...]:
    """启动档(用于"进入启动"类标签)。"""
    return role_members("start")


def started_stages() -> Tuple[str, ...]:
    """已启动档(启动 + 高潮), 用于"是否已经在启动里"。"""
    return role_members("started")


def early_stages() -> Tuple[str, ...]:
    """早期/弱势档(启动前的观察窗口)。"""
    return role_members("weak")


def describe() -> Dict[str, object]:
    return {
        "is_hmm": is_hmm(),
        "state_version": state_version(),
        "event_version": event_version(),
        "targets": sorted(target_events()),
        "observe": list(observe_events()),
    }
