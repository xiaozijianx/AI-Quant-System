# -*- coding: utf-8 -*-
"""问题域与算法族契约: 统一信号信封, 禁止跨算法族比较.

本模块只定义常量与构造器, 不改变任何现有计算与接口行为。
页面与服务层通过信封读取信号, 不再自行拼装字段。

设计约束 (见 docs/概念轮动-问题域与算法族对齐方案.md):
- 每个问题域只有一个主口径可以参与排序, 其余为佐证;
- 当期判定与未来概率分字段, 禁止 max 合成;
- 未来概率统一为 0-1 校准概率, 必须带 target 与 horizon;
- 当期分数统一为 0-100 分位或原始计数, 不与概率混排;
- 问题域按语义分层: 事实 fact / 预测 forecast / 判断 judgment,
  判断层由前两层派生, 可信度不得高于任何输入 (见 depends_on);
- 问题域只规定"问什么", 不规定"看几天": horizon 属于算法口径,
  同一问题下不同算法可自选窗口, 由注册表登记 (horizon_mode=algorithm)。
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, Optional, Tuple

# ------------------------------------------------------------
# 问题域
# ------------------------------------------------------------
Q_MARKET_REGIME = "Q0"      # 市场整体处在什么状态 (第一段落点, 概念级之外的唯一市场级问题)
Q_CURRENT_STAGE = "Q1"      # 当前处在哪个阶段
Q_NEXT_STAGE = "Q2"         # 未来会进入哪个阶段
Q_START_NOW = "Q3a"         # 今天是否已经启动
Q_START_NEXT3 = "Q3b"       # 未来 3 日是否可能启动
Q_RISK_NOW = "Q4a"          # 今天是否有风险标记
Q_RISK_EBB = "Q4b"          # 未来是否进入退潮阶段
Q_RISK_DRAWDOWN = "Q4c"     # 未来是否出现大幅回撤
Q_STRENGTH_XSEC = "Q5a"     # 今天在市场上排第几
Q_STRENGTH_DAY = "Q5b"      # 今天是否在爆发
Q_STRENGTH_BURST = "Q5c"    # 未来 3 日是否出现爆发
Q_EVENT_TRUTH = "Q6"        # 事后确认事件真值
Q_OPPORTUNITY = "Q7"        # 值不值得做 (判断层)
Q_DECISION = "Q8"           # 组合层面怎么定 (判断层)
# 变化语义并入 Q1: 跳级/反复作为阶段的派生形态, 不再单独立问题域。

# ------------------------------------------------------------
# 语义层: 判断层由事实层与预测层派生, 不允许绕过输入自证可信度
# ------------------------------------------------------------
LAYER_FACT = "fact"             # 现在/今天: 状态、强度、事件、风险、变化
LAYER_FORECAST = "forecast"     # 往后: 阶段演化、启动、退潮、回撤
LAYER_JUDGMENT = "judgment"     # 值不值得: 机会、组合判断

LAYERS = (LAYER_FACT, LAYER_FORECAST, LAYER_JUDGMENT)

# ------------------------------------------------------------
# 算法族
# ------------------------------------------------------------
ALGO_RULE = "rule"              # 规则阈值
ALGO_XSEC = "xsec"              # 截面聚合
ALGO_PRIOR = "prior"            # 历史条件先验
ALGO_ML = "ml"                  # 监督学习
ALGO_EVENT = "event"            # 事件标签
ALGO_ENSEMBLE = "ensemble"      # 同口径成员综合

ALGORITHMS = (ALGO_RULE, ALGO_XSEC, ALGO_PRIOR, ALGO_ML, ALGO_EVENT,
              ALGO_ENSEMBLE)

# ------------------------------------------------------------
# 可信度
# ------------------------------------------------------------
STATUS_VALIDATED = "validated"        # 已通过门槛, 可参与排序
STATUS_SHADOW = "shadow"              # 只读展示, 不参与排序
STATUS_EXPERIMENTAL = "experimental"  # 实验, 门槛未过
STATUS_HEURISTIC = "heuristic"        # 规则或先验兜底
STATUS_STALE = "stale"                # 口径过期, 仅存档
STATUS_UNAVAILABLE = "unavailable"    # 无证据, 该格子当日无输出(不是填 0)

STATUSES = (STATUS_VALIDATED, STATUS_SHADOW, STATUS_EXPERIMENTAL,
            STATUS_HEURISTIC, STATUS_STALE, STATUS_UNAVAILABLE)

# 可信度层级: 数值越小越优先; 页面按此决定视觉主次
STATUS_RANK = {
    STATUS_VALIDATED: 0,
    STATUS_SHADOW: 1,
    STATUS_EXPERIMENTAL: 2,
    STATUS_HEURISTIC: 3,
    STATUS_STALE: 4,
    STATUS_UNAVAILABLE: 5,
}

# ------------------------------------------------------------
# 度量尺度
# ------------------------------------------------------------
SCALE_PROBABILITY = "probability"  # 0-1 校准概率
SCALE_PERCENTILE = "percentile"     # 0-100 分位
SCALE_COUNT = "count"               # 原始计数
SCALE_SCORE = "score"               # 加权分
SCALE_ENUM = "enum"                 # 类别枚举, 如阶段、事件类型

SCALES = (SCALE_PROBABILITY, SCALE_PERCENTILE, SCALE_COUNT, SCALE_SCORE,
          SCALE_ENUM)

# ------------------------------------------------------------
# 问题域定义表
# ------------------------------------------------------------
# primary 为主口径, secondary 为佐证; 主口径可参与排序, 佐证只做方向标注。
QUESTION_SPECS: Dict[str, Dict[str, Any]] = {
    # 市场级状态: 回答"今天大环境处在什么阶段", 是 Q1 在指数层面的对应物。
    # 2026-11-11 起六维投票为主口径, 涨停/晋级率/断板规则分档降为佐证。
    Q_MARKET_REGIME: {
        "label": "市场状态",
        "layer": LAYER_FACT,
        "target": "market_regime",
        "horizon": 0,
        "scale": SCALE_ENUM,
        # 2026-11-11 六维投票升为主口径, 规则分档降为佐证
        "primary": ALGO_XSEC,
        "secondary": (ALGO_RULE, ALGO_EVENT, ALGO_PRIOR),
    },
    Q_CURRENT_STAGE: {
        "label": "当前阶段",
        "layer": LAYER_FACT,
        "target": "current_stage",
        "horizon": 0,
        "scale": SCALE_ENUM,
        "primary": ALGO_RULE,
        "secondary": (),
    },
    Q_NEXT_STAGE: {
        "label": "未来阶段分布",
        "layer": LAYER_FORECAST,
        "target": "stage_distribution",
        "horizon": 3,
        "scale": SCALE_PROBABILITY,
        "primary": ALGO_ML,
        "secondary": (ALGO_PRIOR,),
    },
    Q_START_NOW: {
        "label": "当期启动",
        "layer": LAYER_FACT,
        "target": "start_now",
        "horizon": 0,
        "scale": SCALE_PROBABILITY,
        # 2026-11-12 行体检后切到事件 E1, 规则点火降为佐证
        "primary": ALGO_EVENT,
        "secondary": (ALGO_RULE, ALGO_XSEC),
        # 直接上游: E1 来自 Q6 事件真值
        "depends_on": (Q_EVENT_TRUTH,),
    },
    # 问题域只规定"问什么", 不规定"看几天": 各算法族可自选口径。
    # 当前 ML 用 5 日收益标签, 阶段转移与先验用 3 日, 都算回答本问题;
    # 页面按主口径信号的 horizon 展示, 不写死天数。
    Q_START_NEXT3: {
        "label": "未来启动概率",
        "layer": LAYER_FORECAST,
        "target": "start_probability",
        "horizon": None,
        "horizon_mode": "algorithm",
        "scale": SCALE_PROBABILITY,
        "primary": ALGO_ML,
        "secondary": (ALGO_PRIOR,),
        # 直接上游: Q3b 是 Q2 阶段分布的派生, 不再把 Q2 的上游重复计入
        "depends_on": (Q_NEXT_STAGE,),
    },
    # 风险强度本身即带标记含义 (分位越高越危险), 标记明细降为 evidence,
    # 不再让 count 口径的标记数充当主口径。
    Q_RISK_NOW: {
        "label": "当期风险强度",
        "layer": LAYER_FACT,
        "target": "risk_score",
        "horizon": 0,
        "scale": SCALE_PERCENTILE,
        "primary": ALGO_RULE,
        "secondary": (ALGO_EVENT,),
    },
    Q_RISK_EBB: {
        "label": "进入退潮阶段",
        "layer": LAYER_FORECAST,
        # 2026-11-13 切 3 日: n3 P(ebb) 为主口径, 10 日 P5 停写
        "target": "stage_ebb",
        "horizon": 3,
        "scale": SCALE_PROBABILITY,
        "primary": ALGO_ML,
        "secondary": (ALGO_PRIOR, ALGO_RULE),
        # 直接上游: Q4b 是 Q2 的 P(ebb); Q1 通过 Q2 间接进入, 不重复计入
        "depends_on": (Q_NEXT_STAGE,),
    },
    Q_RISK_DRAWDOWN: {
        "label": "大幅回撤",
        "layer": LAYER_FORECAST,
        # 2026-11-13 切 5 日 -8%: Q4a 风险分箱校准为主口径, 20 日 P5 停用
        "target": "drawdown_5d",
        "horizon": 5,
        "scale": SCALE_PROBABILITY,
        "primary": ALGO_PRIOR,
        "secondary": (ALGO_RULE, ALGO_ML),
        # 直接上游: Q4c 是 Q4a 风险分的分箱校准
        "depends_on": (Q_RISK_NOW,),
    },
    Q_STRENGTH_XSEC: {
        "label": "截面综合强度",
        "layer": LAYER_FACT,
        "target": "unified_score",
        "horizon": 0,
        # 统一分是 0-100 加权分, 不是分位; 分位请用 strength_pct 另立目标
        "scale": SCALE_SCORE,
        "primary": ALGO_XSEC,
        "secondary": (),
    },
    Q_STRENGTH_DAY: {
        "label": "当日爆发强度",
        "layer": LAYER_FACT,
        "target": "day_strength",
        "horizon": 0,
        "scale": SCALE_SCORE,
        "primary": ALGO_RULE,
        "secondary": (),
    },
    # Q5c 只回答"未来是否爆发", 与 Q5b 的当期事实分开;
    # 主口径是档位x阶段桶的历史条件概率, Q2 高潮概率作方向佐证。
    Q_STRENGTH_BURST: {
        "label": "未来爆发概率",
        "layer": LAYER_FORECAST,
        "target": "future_burst",
        "horizon": 3,
        "scale": SCALE_PROBABILITY,
        "primary": ALGO_PRIOR,
        "secondary": (ALGO_ML,),
        # 直接上游: 阶段桶来自 Q1, 档位来自 Q5b
        "depends_on": (Q_CURRENT_STAGE, Q_STRENGTH_DAY),
    },
    Q_EVENT_TRUTH: {
        "label": "事件真值",
        "layer": LAYER_FACT,
        "target": "event_label",
        "horizon": 0,
        "scale": SCALE_ENUM,
        "primary": ALGO_EVENT,
        "secondary": (),
    },
    # 判断层: 机会由启动 (当期/未来)、强度、未来爆发、风险共同支撑, 不引入新信息。
    # 2026-11-15 复核: 规则合成相对单用强度无实质增量, 且弱势段反向, 已降为佐证;
    # 主口径改为事件门控(E1/T1T2), 机会稀疏输出, 无事件日明确为无机会。
    # 事件内 AUC 0.670、头部超额 +2.28pp、胜率 69%, 覆盖约 3.9%;
    # 依赖的 Q3a 为 shadow, 故本行可信度记 shadow。
    Q_OPPORTUNITY: {
        "label": "机会",
        "layer": LAYER_JUDGMENT,
        "target": "opportunity_score",
        "horizon": 0,
        "scale": SCALE_PERCENTILE,
        "primary": ALGO_EVENT,
        # 2026-11-15 事件门控后不再使用 Q5c 爆发分, 依赖只看启动/强度/风险
        "secondary": (ALGO_RULE, ALGO_XSEC),
        "depends_on": (Q_START_NOW, Q_START_NEXT3, Q_STRENGTH_XSEC, Q_RISK_NOW),
    },
    # 组合判断: 在机会之上叠加强度与风险, 输出可执行的行动标签。
    Q_DECISION: {
        "label": "组合判断",
        "layer": LAYER_JUDGMENT,
        "target": "decision_tag",
        "horizon": 0,
        "scale": SCALE_ENUM,
        "primary": ALGO_RULE,
        "secondary": (),
        "depends_on": (Q_OPPORTUNITY, Q_STRENGTH_XSEC, Q_RISK_NOW),
    },
}

# 主口径表: 问题域 -> 算法族, 供服务层与页面快速查询
PRIMARY_ALGORITHM: Dict[str, str] = {
    q: spec["primary"] for q, spec in QUESTION_SPECS.items()
}


def spec(question: str) -> Dict[str, Any]:
    """读取问题域定义; 未登记的问题域直接报错, 不静默兜底."""
    if question not in QUESTION_SPECS:
        raise KeyError(f"未登记的问题域: {question}")
    return QUESTION_SPECS[question]


def is_primary(question: str, algorithm: str) -> bool:
    """判断某算法族是否为该问题域的主口径."""
    return PRIMARY_ALGORITHM.get(question) == algorithm


def comparable(q1: str, a1: str, q2: str, a2: str) -> bool:
    """两个信号是否可直接比较: 仅同一问题域且同为该问题域主口径时成立."""
    if q1 != q2:
        return False
    return is_primary(q1, a1) and is_primary(q2, a2)


def depends_on(question: str) -> Tuple[str, ...]:
    """判断层问题的输入依赖; 事实层与预测层返回空元组."""
    return tuple(spec(question).get("depends_on") or ())


def worst_status(statuses: Iterable[str]) -> str:
    """判断层可信度取依赖项最差档: 不允许高于任何输入, 也不允许自证."""
    known = [s for s in statuses if s in STATUS_RANK]
    if not known:
        return STATUS_UNAVAILABLE
    return max(known, key=lambda s: STATUS_RANK[s])


def envelope(question: str, algorithm: str, value: Optional[float],
             as_of: str, status: str, evidence: Optional[Dict[str, Any]] = None,
             target: Optional[str] = None, horizon: Optional[int] = None,
             scale: Optional[str] = None) -> Dict[str, Any]:
    """构造统一信号信封.

    value 为 None 时表示无输出, 用 status 与 evidence 说明原因;
    target / horizon / scale 缺省取问题域定义值, 允许同一问题域的
    不同算法族使用各自视野 (例如退潮 10 日与 20 日)。
    """
    s = spec(question)
    if algorithm not in ALGORITHMS:
        raise ValueError(f"未登记的算法族: {algorithm}")
    if status not in STATUSES:
        raise ValueError(f"未登记的可信度: {status}")
    # horizon_mode=algorithm 的问题域不设默认视野, 必须由调用方显式声明
    if horizon is not None:
        h = int(horizon)
    elif s.get("horizon") is None:
        raise ValueError(
            f"问题域 {question} 的视野由算法声明, 调用方必须显式传 horizon")
    else:
        h = int(s["horizon"])
    return {
        "question": question,
        "algorithm": algorithm,
        "layer": s["layer"],
        "target": target or s["target"],
        "horizon": h,
        "value": None if value is None else float(value),
        "scale": scale or s["scale"],
        "status": status,
        "as_of": as_of,
        "evidence": evidence or {},
    }


__all__ = [
    "Q_MARKET_REGIME",
    "Q_CURRENT_STAGE", "Q_NEXT_STAGE", "Q_START_NOW", "Q_START_NEXT3",
    "Q_RISK_NOW", "Q_RISK_EBB", "Q_RISK_DRAWDOWN",
    "Q_STRENGTH_XSEC", "Q_STRENGTH_DAY", "Q_STRENGTH_BURST", "Q_EVENT_TRUTH",
    "Q_OPPORTUNITY", "Q_DECISION",
    "LAYER_FACT", "LAYER_FORECAST", "LAYER_JUDGMENT", "LAYERS",
    "ALGO_RULE", "ALGO_XSEC", "ALGO_PRIOR", "ALGO_ML", "ALGO_EVENT",
    "ALGO_ENSEMBLE", "ALGORITHMS", "STATUSES", "STATUS_RANK", "SCALES",
    "STATUS_VALIDATED", "STATUS_SHADOW", "STATUS_EXPERIMENTAL",
    "STATUS_HEURISTIC", "STATUS_STALE", "STATUS_UNAVAILABLE",
    "QUESTION_SPECS", "PRIMARY_ALGORITHM",
    "spec", "is_primary", "comparable", "depends_on", "worst_status",
    "envelope",
]
