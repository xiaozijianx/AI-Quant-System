# -*- coding: utf-8 -*-
"""组合判断(decision_tag)的口径代次.

为什么需要它: ``decision_tag`` 是**逐日由当时的代码写入**的历史列, 标签词表随
Q8 规则改版换过几次。``tag_version`` 全部写成 ``v2``, 不能当代次用(见 P3 盘库:
``decision_tag_v2`` 与 ``decision_tag`` 有 43,818 行不同, 且两列都按月漂移)。

处理原则(用户 2026-11-29 定): **不回填历史**——重算旧日期的标签等于用今天的
规则编造当时没有的判断。改为在接口/页面标注"该日标签是哪一代口径", 让阅读者
知道 2026-10 之前的标签与今天的不是同一套词表, 跨月比较标签要小心。

代次划分来自实测(``SELECT date_trunc('month', trade_date), decision_tag,
COUNT(*)``, 2026-01-26 ~ 2026-11-27):

- era1 2026-01 ~ 04: 强度观察 / 忽略 / 无事件
- era2 2026-05 ~ 09: 增加 事件观察 / 重点观察 / 风险优先 / 待确认
- era3 2026-10:       增加 机会观察 / 强势机会(旧"机会轴"时代)
- era4 2026-11 起:    机会 / 强势机会 / 中性观察 / 谨慎(当前定义)

注意: 这是**日期区间**映射, 不是从标签值反推。同一日期可能因为重跑而混有
相邻代次的标签(极少), 此时以日期区间为准并在 note 里说明。
"""
from __future__ import annotations

from datetime import date as _date
from typing import Any, Dict, List, Optional

# (起始日, 结束日(不含), 代号, 说明)
TAG_ERAS = (
    ("2026-01-26", "2026-05-01", "era1", "初版: 强度观察/忽略/无事件"),
    ("2026-05-01", "2026-10-01", "era2", "加入事件观察/重点观察/风险优先/待确认"),
    ("2026-10-01", "2026-11-01", "era3", "旧机会轴: 机会观察/强势机会"),
    ("2026-11-01", "9999-12-31", "era4", "当前: 机会/强势机会/中性观察/谨慎"),
)

CURRENT_ERA = TAG_ERAS[-1][2]


def _norm(d: Any) -> str:
    return str(d)[:10]


def era_of(d: Any) -> Dict[str, str]:
    """某交易日属于哪一代标签口径."""
    day = _norm(d)
    for start, end, key, label in TAG_ERAS:
        if start <= day < end:
            return {"key": key, "label": label, "since": start,
                    "current": key == CURRENT_ERA}
    return {"key": "unknown", "label": "未知代次", "since": None, "current": False}


def era_key(d: Any) -> Optional[str]:
    e = era_of(d)
    return None if e["key"] == "unknown" else e["key"]


def describe() -> List[Dict[str, str]]:
    """给文档/接口用的完整代次表."""
    return [{"key": k, "start": s, "end": None if e.startswith("9999") else e,
             "label": lbl, "current": k == CURRENT_ERA}
            for s, e, k, lbl in TAG_ERAS]


def note_for(d: Any) -> str:
    e = era_of(d)
    if e["key"] == "unknown":
        return "该日早于标签口径记录范围"
    if e["current"]:
        return "当前标签口径(%s)" % e["key"]
    return ("历史标签口径(%s, %s); 与今天的词表不同, 跨期比较请谨慎"
            % (e["key"], e["label"]))
