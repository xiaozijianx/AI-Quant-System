# -*- coding: utf-8 -*-
"""状态口径常量（2026-11-28 起只有一套口径：HMM 11 档）.

历史背景：系统曾并存三套状态定义——B1 复合标签（结构轴 x 趋势轴 12 类）、
state_v2 六阶段人工定义（ice/ebb/diverge/ferment/advance/climax）、
HMM 11 档（位置 x 行为）。2026-11-28 用户决定「旧的不要了，只靠 git 回滚，
前后端都只要一套口径」，因此本模块不再读环境变量、不再有回滚开关：

- 状态读取唯一入口：``v_rotation_state_current``（见 table_router.state_table）；
- 状态版本唯一值：``hmm11``（trade_rotation_state_stage_v2.state_version）；
- 旧版本（state_b1 / state_v2）的代码与数据已删除，回滚只能 checkout 历史提交。

2026-11-30 结构清理：``is_hmm()`` / ``is_six_stage()`` / ``b1_main_enabled()``
等恒真/恒假的兼容壳已删除（生产代码无调用方），调用方直接用常量即可。
"""
from __future__ import annotations

# 唯一状态口径；STATE_VERSION 为历史呼叫方的命名，值相同。
STATE_MAIN: str = "hmm11"
MAIN: str = "hmm11"
HMM_VERSION: str = "hmm11"
STATE_VERSION: str = "hmm11"

# 口径名 → 展示文案（日志/健康检查用）
LABELS = {HMM_VERSION: "HMM11档"}
