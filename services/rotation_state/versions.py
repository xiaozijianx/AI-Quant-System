# -*- coding: utf-8 -*-
"""状态层主口径开关 (唯一入口).

系统里曾经并存三个开关: registry 的 primary、ROTATION_STATE_B1、ROTATION_STATE。
现在收敛成一个环境变量 ROTATION_STATE, 三个取值:

- state_b1  结构轴 x 趋势轴的复合标签 (12 类), 2026-11-26 之前的线上默认;
- state_v2  六阶段人工定义 (ice/ebb/diverge/ferment/advance/climax);
- hmm11     HMM 11 档 (位置 x 行为), **2026-11-26 P6 起的线上默认**.

派生关系 (只在这一处定义, 别处一律 import, 不要再读环境变量):

- STATE_MAIN  界面/接口对外呈现的状态口径;
- MAIN        从 trade_rotation_state_stage_v2 读哪一版 state_version;
              B1 的结构轴本身就是 state_v2, 所以 state_b1 -> state_v2;
- B1_MAIN     页面是否把 *_b1 加法列当主口径.

进程内定版, 切换需重启; 没登记过的值直接报错, 避免"改了环境变量但页面
还是老口径"的静默回退.

回滚: ROTATION_STATE=state_b1 回到 B1 复合标签, ROTATION_STATE=state_v2 回到六阶段,
ROTATION_STATE_B1=v2 是旧开关, 仅在没有显式设置 ROTATION_STATE 时作为兼容入口保留.
"""
from __future__ import annotations

import os
from typing import Tuple

# 六阶段人工定义状态
PROD_VERSION = "state_v2"
# HMM 11 档 (迁移目标)
HMM_VERSION = "hmm11"
# B1 复合标签 (结构轴 x 趋势轴)
B1_VERSION = "state_b1"

# 对外可选的主口径 (顺序即默认优先级, 默认取第一个)
# 2026-11-26 P6: 线上默认从 B1 复合标签切到 HMM 11 档; 回滚用 ROTATION_STATE=state_b1
KNOWN_MAIN: Tuple[str, ...] = (HMM_VERSION, B1_VERSION, PROD_VERSION)

ENV_KEY = "ROTATION_STATE"
# 旧开关, 仅做兼容: 值为 v2/off 时等价于 ROTATION_STATE=state_v2
LEGACY_B1_KEY = "ROTATION_STATE_B1"


def _resolve_main() -> str:
    raw = (os.getenv(ENV_KEY) or "").strip().lower()
    if not raw:
        legacy = (os.getenv(LEGACY_B1_KEY) or "").strip().lower()
        if legacy in ("v2", "off", "false", "0", "no"):
            return PROD_VERSION
        return KNOWN_MAIN[0]
    if raw not in KNOWN_MAIN:
        raise ValueError(
            f"未知的状态口径 {raw!r} (来自环境变量 {ENV_KEY}), "
            f"可选: {', '.join(KNOWN_MAIN)}"
        )
    return raw


# 界面/接口对外呈现的状态口径
STATE_MAIN: str = _resolve_main()

# B1 的结构轴就是 state_v2, 所以 B1 口径下仍读 state_v2 的标签
MAIN: str = PROD_VERSION if STATE_MAIN in (B1_VERSION, PROD_VERSION) else HMM_VERSION

# 页面是否以 B1 加法列为主
B1_MAIN: bool = STATE_MAIN == B1_VERSION

# stage 表里已知的全部 state_version
KNOWN_VERSIONS: Tuple[str, ...] = (PROD_VERSION, HMM_VERSION, B1_VERSION)

# 与主口径并存、但尚不参与决策的版本
SHADOW: Tuple[str, ...] = tuple(v for v in KNOWN_VERSIONS if v != MAIN)

LABELS = {
    PROD_VERSION: "六阶段",
    HMM_VERSION: "HMM11档",
    B1_VERSION: "B1复合",
}


def is_hmm(version: str = "") -> bool:
    """是否 HMM 11 档口径."""
    return (version or MAIN) == HMM_VERSION


def is_six_stage(version: str = "") -> bool:
    """是否六阶段口径 (下游事件/先验/模型按它写死的那个)."""
    return (version or MAIN) == PROD_VERSION


def b1_main_enabled() -> bool:
    """页面与接口是否以 B1 为主口径 (等价于 STATE_MAIN == state_b1)."""
    return B1_MAIN


def describe() -> str:
    """一行说明当前口径, 便于日志与健康检查."""
    return (f"state_main={STATE_MAIN}({LABELS.get(STATE_MAIN, '?')}) "
            f"stage_version={MAIN} b1={B1_MAIN}")
