# -*- coding: utf-8 -*-
"""状态卡模块的配置常量(自 state_card 拆出, 供 state_card / card_inputs 共用)。

只放纯常量, 不放计算; 这样取数层与计算层都不用反向依赖 state_card。
"""

# P5 影子期(ebb_v20261105_v3)模型版本号, 卡片列 p_ebb_10d 取数用
P5_VERSIONS = ("ebb_v20261105_v3_10", "ebb_v20261105_v3_20")

# 卡片使用的生产事件契约版本, 与"启动"事件集合(E1 事件 + E5 破位反转)
CARD_EVENT_VERSION = "evt_v7"
CARD_START_EVENTS = ("E1", "E5")
