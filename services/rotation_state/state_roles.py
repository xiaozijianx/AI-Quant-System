# -*- coding: utf-8 -*-
"""状态语义角色集合（6 档 / 11 档共用）。

下游（状态卡、Q3b/Q4b/Q5c、概览、时间线）不应按档名取值：
- 6 档口径下 ``P(发酵) + P(推进)`` 这种写法在 11 档里会静默取到 0；
- 11 档里"启动""退潮"本来就不是单一档，而是一组档。

所以统一收敛为"角色 → 档集合"，由本模块集中声明。11 档的集合是业务判断，
先给保守初值，再用数据（样本外两切分 + 增量）重标定，不要散落在各处。

另外 ``project_to_six`` 只服务于状态卡的 6 个定宽历史列（p_next1_*/p_next3_*），
是向后兼容用的**投影**，不是决策口径——决策一律读 p_next1_hmm/p_next3_hmm。
"""

from __future__ import annotations

from typing import Dict, Iterable, Mapping, Tuple

from services.rotation_state.versions import is_hmm

SIX = "state_v2"
HMM = "hmm11"

#: 角色 → 档集合。键必须与对应口径的实际档名一致。
ROLES: Dict[str, Dict[str, Tuple[str, ...]]] = {
    SIX: {
        # 启动段：发酵 + 主升（Q3b 的既有口径，逐字保留）
        "start": ("ferment", "advance"),
        # 已在启动段（不算新启动）：发酵 / 主升 / 高潮
        "started": ("ferment", "advance", "climax"),
        # 高潮（Q5c 与 _climax 用）
        "climax": ("climax",),
        # 退潮（Q4b 用）
        "ebb": ("ebb",),
        # 高位家族（_climax 的阶段加成）
        "hot": ("advance", "climax"),
        # 弱势家族
        "weak": ("ice", "ebb", "diverge"),
    },
    HMM: {
        # 启动段：低位启动 / 中位涨停 / 主升
        # （低位异动是"异动"不是"启动"，故不含；待 P4-2b 用数据复核）
        "start": ("low_start", "mid_limit", "advance"),
        "started": ("low_start", "mid_limit", "advance", "climax"),
        "climax": ("climax", "high_spike"),
        # 退潮：中位缩量 → 冰点的衰减链（高位滞涨属分歧，不计入）
        "ebb": ("mid_shrink", "ice"),
        "hot": ("advance", "climax", "high_stall", "high_flat", "high_spike"),
        "weak": ("ice", "mid_shrink", "mid_diverge"),
    },
}

#: 11 档 → 6 档的**定宽列投影**（纯划分，不重算概率）。
#: 仅用于 state_card 的 p_next1_*/p_next3_* 六个历史列，保证 v2/B1 老读数不崩。
PROJECTION_11_TO_6: Dict[str, str] = {
    "ice": "ice",
    "low_shift": "ferment",
    "low_start": "ferment",
    "mid_shrink": "ebb",
    "mid_diverge": "diverge",
    "mid_limit": "advance",
    "advance": "advance",
    "climax": "climax",
    "high_stall": "diverge",
    "high_flat": "climax",
    "high_spike": "climax",
}

SIX_KEYS: Tuple[str, ...] = ("advance", "climax", "diverge", "ebb", "ferment", "ice")


def _table(version: str = None) -> Dict[str, Tuple[str, ...]]:
    if version is None:
        version = HMM if is_hmm() else SIX
    table = ROLES.get(version)
    if table is None:
        raise KeyError(f"未登记的状态口径: {version}")
    return table


def members(role: str, version: str = None) -> Tuple[str, ...]:
    """角色对应的档集合；未登记的角色返回空元组（宁可空也不回退到别的口径）。"""
    return _table(version).get(role, ())


def in_role(stage: str, role: str, version: str = None) -> bool:
    return str(stage) in members(role, version)


def prob_sum(dist: Mapping[str, float], role: str,
             version: str = None) -> float:
    """集合内概率之和；dist 里没有的档按 0 计。"""
    if not dist:
        return 0.0
    total = 0.0
    for k in members(role, version):
        v = dist.get(k)
        if v is not None:
            try:
                total += float(v)
            except (TypeError, ValueError):
                continue
    return total


def project_to_six(dist: Mapping[str, float],
                   keys: Iterable[str] = SIX_KEYS) -> Dict[str, float]:
    """把 11 档分布投影到 6 档定宽列；已经吻合的键原样保留。"""
    out = {k: 0.0 for k in keys}
    if not dist:
        return out
    for k, v in dist.items():
        try:
            val = float(v)
        except (TypeError, ValueError):
            continue
        target = PROJECTION_11_TO_6.get(k, k)
        if target in out:
            out[target] += val
    return out
