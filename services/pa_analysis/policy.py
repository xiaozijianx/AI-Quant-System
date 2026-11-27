"""执行层策略：在 AI 输出之后、下单之前生效的「程序规则」。

与提示词的分工
--------------
提示词负责「让模型想对」，本模块负责「模型想错时不让它下单」。
上游 PA_Agent 已经有这种机制——``gate_result=wait/unknown`` 时直接跳过阶段二
模型调用、由程序合成「不下单」结果。本模块把那道闸门的条件补全成可配置规则。

当前规则（G）
------------
``交易区间 + 方向 neutral → 不下单``

依据不是数据挖掘，而是上游自己的策略文件 ``震荡区间交易策略.txt``：

* ``direction=neutral：不下单（wait）``
* ``中间 1/3：不交易``
* ``禁止中部交易、禁止追突破（含高潮棒）``

回放实测（见 docs/价格行为分析-P2历史回放.md 第八节）：100 个案例里，
区间内 6 笔成交有 5 笔亏损，其中 4 笔是「阶段一判 neutral、阶段二照样开仓」；
加上这道闸门后总 R 从 +6.50 升到 +9.18（扣费后 +3.57 → +6.64）。

开关
----
``agent_config/pa_analysis.json`` 的 ``range_neutral_gate``（默认 ``true``）。
关掉即回到与上游逐字一致的行为。
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

GATE_SWITCH_KEY = "range_neutral_gate"
GATE_REASON = "交易区间内阶段一判「无方向」，按《震荡区间交易策略》不下单"


def enabled() -> bool:
    """闸门是否开启（读页面偏好文件，缺省开启）。"""
    try:
        from . import prefs

        return bool(prefs.get(GATE_SWITCH_KEY, True))
    except Exception:  # 偏好读不出来时按开启处理：宁可少下单
        return True


def range_neutral_gate(stage1_json: dict[str, Any]) -> str | None:
    """阶段一通过后的附加闸门：命中则返回原因字符串，未命中返回 None。

    只读阶段一已校验过的字段，不碰阶段二，也不改任何提示词。
    """
    if not isinstance(stage1_json, dict):
        return None
    cycle = str(stage1_json.get("cycle_position") or "").strip().lower()
    direction = str(stage1_json.get("direction") or "").strip().lower()
    if cycle == "trading_range" and direction == "neutral":
        return GATE_REASON
    return None


def build_gate() -> Any:
    """给编排器用的闭包：开闸则返回规则函数，关闸返回 None。"""
    if not enabled():
        return None

    def _gate(stage1_json: dict[str, Any]) -> str | None:
        reason = range_neutral_gate(stage1_json)
        if reason:
            logger.info("extra gate hit: %s", reason)
        return reason

    return _gate
