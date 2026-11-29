"""结构分 vs 截面分的分歧标记.

背景: 档位结构分(`_hmm_up10`)只依赖 11 档, 同档位内是常数; q7x 截面分在档位内
还能排序, 这是它唯一新增的信息。但两者标定不同: 结构分是全历史转移先验(约 0.3~0.8),
截面分是当日截面模型(强市整日抬升), 直接相减会得到"全市场都在分歧"的假象
(2026-11-27 实测 323 行里 207 行差 >= +0.15)。

因此分歧标记不比较绝对差值, 而是比较"同档位内的截面排序": 同一档位里截面分
前 20% 记 stronger, 后 20% 记 weaker。这正好对应"档位一样, 谁更可能往上走"。
"""
from __future__ import annotations

from typing import Dict, List

STRONG_Q = 0.80
WEAK_Q = 0.20


def rank_within_stage(rows: List[dict], stage_key: str = "current_stage",
                      value_key: str = "up10_xsec") -> List[dict]:
    """给每行写 `up10_rank_in_stage`(0~1, 档内分位) 与 `up10_flag`(stronger/weaker/None)."""
    groups: Dict[str, List[dict]] = {}
    for r in rows:
        v = r.get(value_key)
        if v is None:
            r["up10_rank_in_stage"] = None
            r["up10_flag"] = None
            continue
        groups.setdefault(str(r.get(stage_key) or ""), []).append(r)
    for members in groups.values():
        members.sort(key=lambda x: float(x[value_key]))
        n = len(members)
        for i, r in enumerate(members):
            r["up10_rank_in_stage"] = (i / (n - 1)) if n > 1 else None
            rank = r["up10_rank_in_stage"]
            if rank is None:
                r["up10_flag"] = None
            elif rank >= STRONG_Q:
                r["up10_flag"] = "stronger"
            elif rank <= WEAK_Q:
                r["up10_flag"] = "weaker"
            else:
                r["up10_flag"] = None
    return rows
