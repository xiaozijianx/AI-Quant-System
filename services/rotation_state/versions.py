# -*- coding: utf-8 -*-
"""状态口径常量（2026-11-28 起只有一套口径：HMM 11 档）.

历史背景：系统曾并存三套状态定义——B1 复合标签（结构轴 x 趋势轴 12 类）、
state_v2 六阶段人工定义（ice/ebb/diverge/ferment/advance/climax）、
HMM 11 档（位置 x 行为）。2026-11-28 用户决定「旧的不要了，只靠 git 回滚，
前后端都只要一套口径」，因此本模块不再读环境变量、不再有回滚开关：

- 状态读取唯一入口：``v_rotation_state_current``（见 table_router.state_table）；
- 状态版本唯一值：``hmm11``（trade_rotation_state_stage_v2.state_version）；
- 旧版本（state_b1 / state_v2）的代码与数据已删除，回滚只能 checkout 历史提交。

保留 ``is_hmm()`` 等函数名只是为了让调用方无需一次性改名；它们恒为 True/False，
不再有分支意义。
"""
from __future__ import annotations

from typing import Tuple

# 唯一状态口径
STATE_MAIN: str = "hmm11"
MAIN: str = "hmm11"
HMM_VERSION: str = "hmm11"

# 兼容旧名字：调用方传入的版本号一律按当前口径处理
PROD_VERSION: str = "hmm11"
STATE_VERSION: str = "hmm11"
B1_VERSION: str = "state_b1"

KNOWN_VERSIONS: Tuple[str, ...] = (HMM_VERSION,)
SHADOW: Tuple[str, ...] = ()

LABELS = {HMM_VERSION: "HMM11档"}

B1_MAIN: bool = False


def is_hmm(version: str = "") -> bool:
    """恒为 True：系统只有 HMM 11 档一套状态口径。"""
    return True


def is_six_stage(version: str = "") -> bool:
    """恒为 False：六阶段定义已删除。"""
    return False


def b1_main_enabled() -> bool:
    """恒为 False：B1 复合标签已删除。"""
    return False


def describe() -> str:
    """一行说明当前口径，便于日志与健康检查。"""
    return f"state_main={STATE_MAIN}(HMM11档) stage_version={MAIN}"
