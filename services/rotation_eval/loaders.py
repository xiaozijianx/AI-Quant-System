# -*- coding: utf-8 -*-
"""轮动评估层共用的数据加载器.

目前只收**源码逐字相同**的实现(2026-11-30 P1 审计时逐份比对):
- `load_close`: concept_index 的收盘指数宽表(行=交易日, 列=概念)。
  原 `event_eval._load_close` 与 `event_diagnosis._load_close` 完全一致, 合并到这里。
- `load_limit_up`: 每日严格涨停股票集合(按交易日)。
  原 `member_filter._load_limit_up` 与 `member_state_impact._load_limit_up` 逐字相同,
  合并到这里(两者改为 import 别名, 函数名保持 `_load_limit_up` 以免外部引用失效)。

没有合并的(比对后确认有实质差异, 强行合并会改变行为, 记录在此避免再次误判):
- `_load_limit_up` 的其余四份: alias_audit / concept_index_corrected /
  state_consistency 的 SQL 窗口与过滤条件不同; member_quality 的那份返回
  DataFrame 而非 `Dict[str, set]`。
- `_load_returns`: member_* 三份字段与窗口不同; axis_validation 的一份是对 `dates`
  列表求未来收益, 语义不同。
- `_auc`: event_eval / micro_features 接 `pd.Series`, axis_validation / q7x 接
  `np.ndarray`, risk_breakdown 接 DataFrame + 列名, 标量/列式返回都不同。
"""
from __future__ import annotations

from typing import Dict, List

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


def load_limit_up(dates: List[str]) -> Dict[str, set]:
    """每日严格涨停的股票代码集合(按交易日)."""
    if not dates:
        return {}
    rows = execute_query(
        """
        SELECT trade_date, stock_code FROM dragon_limit_up_daily
        WHERE trade_date::text = ANY(%s) AND is_strict_limit_up = TRUE
        """,
        (dates,),
    )
    out: Dict[str, set] = {}
    for r in rows:
        out.setdefault(str(r["trade_date"])[:10], set()).add(r["stock_code"])
    return out
