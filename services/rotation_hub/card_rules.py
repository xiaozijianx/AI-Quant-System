# -*- coding: utf-8 -*-
"""状态卡的规则常量与纯函数(自 state_card 拆出)。

内容:
  - 11 档实测基率表(`_STAGE_UP3_HMM` 等): 用于"规则型佐证", 与模型口径区分;
  - Q7 门控源/观察源/审计文案;
  - evt_v7 事件→目标档映射(懒加载 eval_scope, 避免包间循环);
  - `_climax`(3 日高潮概率)、`_json`(jsonb 安全转 dict)。

全部为纯常量/纯函数, 不依赖 pandas, 也不依赖 state_card, 因此可以被计算层与取数层共用。
"""
from __future__ import annotations

from typing import Any, Dict, Tuple

from services.rotation_state.state_roles import (
    in_role,
    opp_gate_sources as _opp_gate_sources,
    opp_watch_sources as _opp_watch_sources,
    prob_sum,
)
from services.rotation_state.versions import HMM_VERSION, MAIN as STATE_VERSION

_STAGE_UP3_HMM = {
    "ice": 0.400, "mid_shrink": 0.257, "mid_diverge": 0.477, "high_flat": 0.299,
}

_STAGE_DOWN3_HMM = {
    "mid_limit": 0.317, "high_flat": 0.266, "high_stall": 0.242,
    "advance": 0.158, "high_spike": 0.117, "climax": 0.069,
}

_EVENT_UP3_HMM = {
    "B0": 0.525, "E5": 0.482, "B1a": 0.411, "B3": 0.357, "B1b": 0.353,
    "B2": 0.331, "E2": 0.327, "E3": 0.324, "E1": 0.312, "E4": 0.311,
}

_EVENT_DOWN3_HMM = {
    "E1": 0.368, "E4": 0.305, "B3": 0.287, "B1a": 0.275, "B2": 0.254,
    "B1b": 0.224, "E3": 0.212, "E2": 0.179, "B0": 0.144,
}

_UP3_BASE_HMM = 0.342  # 静档(可算起点)整体的 3 日走高基率

Q3B_TARGET = "rise_rank"

Q4B_TARGET = "lower_weak"

Q7_GATE_SOURCES = _opp_gate_sources()

Q7_WATCH_SOURCES = _opp_watch_sources()

Q7_AUDIT_TEXT = (
    "结构机会: 该档位未来 10 日走高到更强档的转移概率(全历史估计); "
    "对上行迁移 AUC 0.698(2025 0.747 / 2026 0.715), 对 10 日超额无 edge, 非收益预测"
    if STATE_VERSION == HMM_VERSION
    else "事件内 AUC 0.670, 头部超额 +2.49pp, 胜率 71.9%, 覆盖 3.94%"
)

_EVENT_TARGET_CACHE: Dict[str, Tuple[str, ...]] = {}

def _event_target_map() -> Dict[str, Tuple[str, ...]]:
    if not _EVENT_TARGET_CACHE:
        try:
            from services.rotation_eval.eval_scope import (
                event_target as _et)
            _EVENT_TARGET_CACHE.update(
                {k: tuple(v) for k, v in _et().items()})
        except Exception:  # noqa: BLE001 — 评估模块不可用时退回空表
            pass
    return _EVENT_TARGET_CACHE

def _json(v: Any) -> Dict[str, Any]:
    if isinstance(v, dict):
        return v
    return {}

def _climax(prior3: Dict[str, float], stage: str, heat: float,
            crowd: float, break_pct: float) -> Tuple[float, str]:
    # 11 档里"高潮"是多档集合（climax + 高位冲高），按角色求和
    p = prob_sum(prior3, "climax")
    if in_role(stage, "hot"):
        p += 0.10
    if heat >= 0.75:
        p += 0.08
    if crowd >= 0.70:
        p += 0.08
    if break_pct >= 0.70:
        p += 0.06
    p = min(0.95, max(0.0, p))
    level = "high" if p >= 0.30 else ("mid" if p >= 0.15 else "low")
    return round(p, 4), level
