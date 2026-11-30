# -*- coding: utf-8 -*-
"""11 档状态词表的唯一定义（英文键）。

单一口径（2026-11-28 起）后，全系统只有 HMM 11 档状态：

- 六阶段人工定义（ice/ebb/diverge/ferment/advance/climax）与 B1 复合标签已删除；
- 落库仍在 ``trade_rotation_state_stage_v2``（历史表名），版本列 ``state_version='hmm11'``；
- ``stage_hmm.py`` 里的 ``STAGE_KEYS`` / ``STAGE_LABELS`` 是按 state_id(0..10) 编号的
  历史落库格式，保留用于拟合与落表；页面/接口/评估一律用本模块的英文键，
  避免每个模块各写一遍 ``{int_key: english}`` 的翻译。

两个顺序不同，别混：

- ``STAGE_ORDER``：按 state_id 的自然顺序，图例、分布、矩阵列都用它；
- ``STAGE_LADDER``：强弱序（涨跌方向上的位置），迁移方向判断用它。
"""
from __future__ import annotations

from typing import Dict, Tuple

# 自然顺序（= stage_hmm.STAGE_KEYS 的 0..10）
STAGE_ORDER: Tuple[str, ...] = (
    "ice", "low_shift", "low_start", "mid_shrink", "mid_diverge", "mid_limit",
    "advance", "climax", "high_stall", "high_flat", "high_spike",
)

# 强弱序：ice 最弱 → climax 最强（Q3b/Q4b 的"走高/走低"与 Q7 的迁移方向用它）
STAGE_LADDER: Tuple[str, ...] = (
    "ice", "low_shift", "low_start", "mid_shrink", "mid_diverge", "mid_limit",
    "high_stall", "high_flat", "advance", "high_spike", "climax",
)

STAGE_LABELS: Dict[str, str] = {
    "ice": "冰点",
    "low_shift": "低位异动",
    "low_start": "低位启动",
    "mid_shrink": "中位缩量",
    "mid_diverge": "中位分歧",
    "mid_limit": "中位涨停",
    "advance": "主升",
    "climax": "高潮",
    "high_stall": "高位滞涨",
    "high_flat": "高位横盘",
    "high_spike": "高位冲高",
}

# 落库格式（历史 state_id 0..10）的兼容视图：stage_hmm 拟合/落表仍按整数编号，
# 读出来要翻译成英文键时用它，保证与 STAGE_ORDER 同序、不另造一份枚举。
STAGE_KEYS: Dict[int, str] = {i: k for i, k in enumerate(STAGE_ORDER)}
STAGE_LABELS_BY_IDX: Dict[int, str] = {i: STAGE_LABELS[k] for i, k in enumerate(STAGE_ORDER)}

# 位置分块：图例分组、前端色阶按低/中/强/高分块
STAGE_BLOCK: Dict[str, str] = {
    "ice": "low", "low_shift": "low", "low_start": "low",
    "mid_shrink": "mid", "mid_diverge": "mid", "mid_limit": "mid",
    "advance": "strong", "climax": "strong",
    "high_stall": "high", "high_flat": "high", "high_spike": "high",
}

# 编排/排序用：自然顺序的序号即"优先级"，越靠后越强
STAGE_PRIORITY: Dict[str, int] = {k: i for i, k in enumerate(STAGE_ORDER)}
STAGE_LADDER_RANK: Dict[str, int] = {k: i for i, k in enumerate(STAGE_LADDER)}

# 每档一个 CSS class（templates/rotation_hub.html 里同名浅底深字样式）
STAGE_CLASS: Dict[str, str] = {k: "stage-%s" % k for k in STAGE_ORDER}

# 兼容旧引用名（代码里仍有 `STAGES` 的地方按自然顺序取）
STAGES = STAGE_ORDER


def label_of(stage: object) -> str:
    """档名 → 中文名；未知档原样返回，避免把 None 变成 "-"。"""
    key = str(stage or "")
    return STAGE_LABELS.get(key, key)


def class_of(stage: object) -> str:
    """档名 → CSS class；未知档统一 stage-na。"""
    return STAGE_CLASS.get(str(stage or ""), "stage-na")


def priority_of(stage: object) -> int:
    """档名 → 自然顺序序号；未知档 -1（排在最后）。"""
    return STAGE_PRIORITY.get(str(stage or ""), -1)


def ladder_rank(stage: object) -> int:
    """档名 → 强弱序名次；未知档 -1。"""
    return STAGE_LADDER_RANK.get(str(stage or ""), -1)
