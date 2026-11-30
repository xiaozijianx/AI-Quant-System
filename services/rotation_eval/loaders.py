# -*- coding: utf-8 -*-
"""轮动评估层共用的数据加载器.

目前只收**源码逐字相同**的实现(2026-11-30 P1 审计时逐份比对):
- `load_close`: concept_index 的收盘指数宽表(行=交易日, 列=概念)。
  原 `event_eval._load_close` 与 `event_diagnosis._load_close` 完全一致, 合并到这里。

没有合并的(比对后确认有实质差异, 强行合并会改变行为, 记录在此避免再次误判):
- `_load_limit_up`: alias_audit / concept_index_corrected / state_consistency 三份 SQL
  窗口与过滤条件不同; member_filter / member_state_impact 接受 `dates: List[str]`;
  member_quality 的那份返回 DataFrame 而非 `Dict[str, set]`。
- `_load_returns`: member_* 三份字段与窗口不同; axis_validation 的一份是对 `dates`
  列表求未来收益, 语义不同。
- `_auc`: event_eval / micro_features 接 `pd.Series`, axis_validation / q7x 接
  `np.ndarray`, risk_breakdown 接 DataFrame + 列名, 标量/列式返回都不同。
"""
from __future__ import annotations

import pandas as pd

from services.rotation.rotation_core import concept_index_table, execute_query


def load_close(start: str, end: str) -> pd.DataFrame:
    """概念指数收盘宽表: 行=交易日, 列=概念, 值=close_idx(剔除 <=0)."""
    rows = execute_query(
        f"""
        SELECT trade_date, concept_code, close_idx
        FROM {concept_index_table()}
        WHERE trade_date BETWEEN %s AND %s AND close_idx > 0
        """,
        (start, end),
    )
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return pd.DataFrame()
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["close_idx"] = pd.to_numeric(df["close_idx"], errors="coerce")
    return df.pivot(index="trade_date", columns="concept_code",
                    values="close_idx").sort_index()


# 兼容旧私有名
_load_close = load_close

__all__ = ["load_close", "_load_close"]
