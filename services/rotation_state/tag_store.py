# -*- coding: utf-8 -*-
"""Q8 组合判断标签的存取约定（2026-11-30 结构清理）.

命名的坑
--------
`rotation_score_daily.decision_tag_v2` 里的 ``v2`` 指"第二代判定算法写入的列"，
**不是**词表代次。历史行里同一列混着四代词表（见 ``tag_era``）：
era1 强度观察/忽略/无事件、era2 +事件观察/重点观察/风险优先/待确认、
era3 +机会观察/强势机会、era4 机会/强势机会/中性观察/谨慎。

因此：
- 展示标签时必须同时给出 ``tag_era`` 提示，跨期比较要谨慎；
- ``tag_version`` 列的值恒为 ``v2``，不能当版本或代次使用，新代码不要再读；
- ``decision_tag`` 是更早的旧列，只在 ``decision_tag_v2`` 为空时回落。
"""
from __future__ import annotations

from typing import Any, Dict, Optional

# 当前算法写入的列（列名沿用, 语义见模块 docstring）
TAG_COLUMN = "decision_tag_v2"
LEGACY_TAG_COLUMN = "decision_tag"
LEGACY_VERSION_COLUMN = "tag_version"


def tag_of(row: Any) -> Optional[str]:
    """从含两列的记录/映射里取标签：优先新列，再回落旧列，空串视作 None。"""
    def _get(key: str) -> Optional[str]:
        value = None
        if isinstance(row, dict):
            value = row.get(key)
        else:
            value = getattr(row, key, None)
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    return _get(TAG_COLUMN) or _get(LEGACY_TAG_COLUMN)
