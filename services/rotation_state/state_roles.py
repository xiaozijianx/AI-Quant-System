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


# --- 11 档的方向语义(2026-11-26 定稿) -------------------------------------
# 口径: 启动 = 走高, 退潮 = 走低。强弱序由特征画像排出, 位置为主, 同段内
# 有涨停梯队的更强; 高位三档按趋势排 high_stall < high_flat < advance(主升)
# < high_spike(冲高) < climax(高潮) —— 冲高在位置与广度上都高于主升。
HMM_LADDER: Tuple[str, ...] = (
    "ice", "low_shift", "low_start",          # 低位
    "mid_shrink", "mid_diverge", "mid_limit",  # 中位
    "high_stall", "high_flat", "advance", "high_spike", "climax",  # 高位
)
HMM_RANK: Dict[str, int] = {k: i for i, k in enumerate(HMM_LADDER)}
# 向上动: 当日有涨停梯队(lu_log 1.09~1.37); 静档只有 noise 级涨停(0.04~0.09)
HMM_UP: Tuple[str, ...] = (
    "low_shift", "low_start", "mid_limit", "high_stall", "high_spike",
    "advance", "climax",
)
# 弱势档: 无涨停梯队且位置不高, 是走低时"变弱"的落点
HMM_WEAK: Tuple[str, ...] = ("ice", "mid_shrink", "mid_diverge")
# 启动起点(静档)。中位缩量/分歧本身已在退潮途中, 但仍算启动的起点(用户 11-26 定)。
HMM_START_SRC: Tuple[str, ...] = ("ice", "mid_shrink", "mid_diverge", "high_flat")
# 退潮起点: 语义向上、相对高位的档。中位缩量/分歧已在退潮过程中, 不作起点(用户 11-26 定)。
HMM_EBB_SRC: Tuple[str, ...] = (
    "mid_limit", "advance", "climax", "high_stall", "high_flat", "high_spike",
)
# Q7/Q8 的"机会"门控源: 哪些事件算"接下来会更强"的证据。
# 六档沿用 2026-11-15 定下的 E1 + 点火; 11 档下 E1 对未来 3 日 burst 的增量
# 两切分不同号(IS -4.9pp / OOS +3.7pp), 状态迁移 AUC 只有 0.495, 已退出门控。
OPP_GATE_SIX: Tuple[str, ...] = ("E1", "T1T2")
# 11 档: B0/T1T2 是"强势机会"(burst 0.43~0.45), E5 是"机会观察"(0.224)。
# E2 虽然两切分同号(+7.2/+1.3)但弱且在 2026-10~11 窗口内为负(-2.5pp),
# 只保留在 Q7 机会权重里给分, 不进 Q8 的门控, 免得把"机会观察"稀释成基线。
OPP_GATE_HMM: Tuple[str, ...] = ("B0", "E5", "T1T2")
# 非门控但仍有增量的事件(实测 burst: B3 +12.4pp / B1b +4.1pp / E2 -2.5pp)。
# 它们不给"机会"主口径, 但要能在页面上看见, 不能被抹成"无事件机会"。
OPP_WATCH_HMM: Tuple[str, ...] = ("B3", "B1b", "E2")


def opp_watch_sources(version: str = None) -> Tuple[str, ...]:
    """Q7 观察类事件源(不进机会主口径, 只做可见的佐证)。"""
    v = version or ("hmm11" if _is_hmm_role() else SIX)
    return OPP_WATCH_HMM if v == "hmm11" else ("E4", "B2")


def opp_gate_sources(version: str = None) -> Tuple[str, ...]:
    """Q7/Q8 机会门控源; version 缺省时按当前口径。"""
    v = version or ("hmm11" if _is_hmm_role() else SIX)
    return OPP_GATE_HMM if v == "hmm11" else OPP_GATE_SIX


def _is_hmm_role() -> bool:
    from .versions import is_hmm  # 延迟导入, 避免模块级循环
    return bool(is_hmm())


def rank_of(stage: str):
    """档位的强弱序位次; 未知档返回 None(不猜)。"""
    return HMM_RANK.get(str(stage))


def start_targets(stage: str) -> Tuple[str, ...]:
    """从该档"走高"能到达的向上动档; 起点不是静档则返回空(不算新启动)。"""
    if str(stage) not in HMM_START_SRC:
        return ()
    r = HMM_RANK[str(stage)]
    return tuple(k for k in HMM_UP if HMM_RANK[k] > r)


def ebb_targets(stage: str) -> Tuple[str, ...]:
    """从该档"走低"能到达的弱势档; 起点不在退潮起点集合则返回空。"""
    if str(stage) not in HMM_EBB_SRC:
        return ()
    r = HMM_RANK[str(stage)]
    return tuple(k for k in HMM_WEAK if HMM_RANK[k] < r)


def is_rise(prev, cur) -> bool:
    """一次迁移是否"走高": 落点是向上动档, 且强弱序严格高于起点。

    评估/标签层用这个, 不要自己写 `cur in (...) and rank(...)`, 否则口径会漂。
    """
    if not prev or not cur:
        return False
    rp, rc = HMM_RANK.get(str(prev)), HMM_RANK.get(str(cur))
    if rp is None or rc is None or rc <= rp:
        return False
    return str(cur) in HMM_UP


def is_fall(prev, cur) -> bool:
    """一次迁移是否"走低": 落点是弱势档, 且强弱序严格低于起点。"""
    if not prev or not cur:
        return False
    rp, rc = HMM_RANK.get(str(prev)), HMM_RANK.get(str(cur))
    if rp is None or rc is None or rc >= rp:
        return False
    return str(cur) in HMM_WEAK


def _sum_keys(dist: Mapping[str, float], keys: Iterable[str]) -> float:
    total = 0.0
    for k in keys:
        v = (dist or {}).get(k)
        if v is None:
            continue
        try:
            total += float(v)
        except (TypeError, ValueError):
            continue
    return total


def start_prob(dist: Mapping[str, float], stage: str):
    """Q3b: 走高概率。返回 (概率, 目标档); 起点不是静档时返回 (None, ())."""
    targets = start_targets(stage)
    if not targets:
        return None, ()
    return _sum_keys(dist, targets), targets


def ebb_prob(dist: Mapping[str, float], stage: str):
    """Q4b: 走低概率。返回 (概率, 目标档); 起点不在退潮起点时返回 (None, ())."""
    targets = ebb_targets(stage)
    if not targets:
        return None, ()
    return _sum_keys(dist, targets), targets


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
