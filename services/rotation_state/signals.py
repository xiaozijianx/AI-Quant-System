# -*- coding: utf-8 -*-
"""轮动状态的纯原语: 档位字母表、停留天数分桶、档位分布先验、结构上行迁移概率.

这些原语原先分散在 `rotation_hub.state_card`(ALPHABET/_bucket/_dist) 与
`rotation_eval.three_axis`(_hmm_up10), 造成 hub 与 eval 互相 import、只能靠
函数内 import 绕开循环依赖(2026-11-30 P1)。

放在 rotation_state 层后:
- hub(state_card/overview/entity) 与 eval(state_prior_eval/observation/axis_validation)
  都只向下依赖本层;
- `_hmm_up10` 只有一份实现(原先 transition 表查询在 three_axis 与 stage_stats 各一套)。

注意: 这里只放**无业务语义副作用**的纯函数/缓存, 不做落库。
"""
from __future__ import annotations

from typing import Dict, Optional, Tuple

from services.rotation.rotation_core import execute_query

from .stage_hmm import STAGE_KEYS
from .stage_vocab import STAGE_ORDER
from .state_roles import HMM_LADDER
from .versions import MAIN as STATE_VERSION

# 11 档英文键, 自然序(state_id 0..10)。_dist 的兜底必须用它建键,
# 否则缺键会让整片先验归零(静默错, 2026-11-27 踩过)。
ALPHABET: Tuple[str, ...] = tuple(STAGE_ORDER)

# Q7 结构机会轴的观察视野: "未来 10 日是否上行到更强档"
HMM_OPP_HORIZON = 10

_HMM_UP10_CACHE: Optional[Dict[str, float]] = None


def _bucket(stage_days: Optional[float]) -> str:
    """停留天数分桶: 0-2 / 3-5 / 6-10 / 11+."""
    d = 0 if stage_days is None else int(stage_days)
    if d <= 2:
        return "0-2"
    if d <= 5:
        return "3-5"
    if d <= 10:
        return "6-10"
    return "11+"


def _dist(counts: Dict[Tuple[str, str, str], int],
          counts_stage: Dict[Tuple[str, str], int],
          counts_global: Dict[str, int],
          stage: str, bucket: str) -> Dict[str, float]:
    """按 (档位, 天数桶) 的转移计数算下一期分布, 样本不足逐级回退."""
    base = {s: counts.get((stage, bucket, s), 0) for s in ALPHABET}
    if sum(base.values()) < 20:
        base = {s: counts_stage.get((stage, s), 0) for s in ALPHABET}
    if sum(base.values()) < 50:
        base = {s: counts_global.get(s, 0) for s in ALPHABET}
    vals = {s: base[s] + 0.5 for s in ALPHABET}
    total = sum(vals.values())
    return {s: round(v / total, 4) for s, v in vals.items()}


def hmm_up10() -> Dict[str, float]:
    """各 11 档"未来 10 日走高到更强档"的转移先验概率(进程内缓存).

    from/to 在 transition 表里存的是 int 编号(0..10), 必须先经 STAGE_KEYS
    折成英文档名, 否则 rank 比较会静默失配(踩过)。

    11 档全部显式给值: 最高档(climax)上方没有更强档, 结构上恒为 0.0。
    以前这里只放"有上扬转移的档", climax 靠 dict 默认值 0 兜底, 读代码
    时会误以为是"数据缺失"(2026-11-30 修)。
    """
    global _HMM_UP10_CACHE
    if _HMM_UP10_CACHE is not None:
        return _HMM_UP10_CACHE
    rank = {s: i for i, s in enumerate(HMM_LADDER)}
    rows = execute_query(
        """
        SELECT from_stage, to_stage, prob
        FROM trade_rotation_state_transition
        WHERE state_version = %s AND horizon = %s
        """, (STATE_VERSION, HMM_OPP_HORIZON))
    acc: Dict[str, float] = {s: 0.0 for s in HMM_LADDER}
    for r in rows:
        try:
            fs = STAGE_KEYS.get(int(r["from_stage"]))
            ts = STAGE_KEYS.get(int(r["to_stage"]))
        except (TypeError, ValueError):
            continue
        if not fs or not ts or fs not in rank or ts not in rank:
            continue
        if rank[ts] > rank[fs]:
            acc[fs] = acc.get(fs, 0.0) + float(r["prob"])
    _HMM_UP10_CACHE = acc
    return acc


# 兼容旧函数名(调用方按私有名引用过), 新代码请直接用 hmm_up10。
_hmm_up10 = hmm_up10

__all__ = ["ALPHABET", "HMM_OPP_HORIZON", "_bucket", "_dist", "hmm_up10", "_hmm_up10"]
