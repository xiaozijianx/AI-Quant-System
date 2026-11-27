# -*- coding: utf-8 -*-
"""R4.5 启动标签: 预注册, 训练前锁定.

S1: 未来 5 个交易日核心票等权组合收益 >= +8% (与 R3.7 T1 门槛一致)。
S2: 未来 5 个交易日内出现 E_core 事件 (>=2 核心票同日严格首板)。
两个标签分别写 label_type='S' / 'S2', horizon=5。
默认 label_version='s_v1' 用于复现旧启动模型; v3 生产口径使用 's_v2'。
只写 rotation_outcome_label, 不改事件表与状态表。
"""
from __future__ import annotations

from datetime import date as _date
from datetime import timedelta
from typing import Any, Dict, List, Tuple

import numpy as np
import pandas as pd
from psycopg2.extras import execute_values

from services.rotation.rotation_core import get_connection
from services.rotation_eval.core_ignition import (
    _build_events,
    _core_index,
    _flag,
    _load_core,
    _load_limits,
)
from services.rotation_eval.ebb_pipeline import ensure_tables
from services.rotation_eval.event_eval import _load_close

LABEL_VERSION = "s_v1"
LABEL_TYPE = "S"
LABEL_TYPE_S2 = "S2"
HORIZON = 5
S1_MIN_RET5 = 0.08
BUFFER_DAYS = 45


def _insert(label_type: str, rows: List[Tuple[Any, ...]], start: str, end: str,
            label_version: str) -> None:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                "DELETE FROM rotation_outcome_label WHERE label_version=%s "
                "AND label_type=%s AND trade_date BETWEEN %s AND %s",
                (label_version, label_type, start, end))
            if rows:
                execute_values(cur, """
                    INSERT INTO rotation_outcome_label
                    (label_version, label_type, trade_date, concept_code, horizon,
                     outcome, is_positive)
                    VALUES %s
                """, rows, page_size=1000,
                    template="(%s, %s, %s, %s, %s, %s, %s)")
        conn.commit()
    finally:
        conn.close()


def build_labels(start: str, end: str,
                 label_version: str = LABEL_VERSION) -> Dict[str, Any]:
    """构建 S1/S2 启动标签; 幂等, 先删同版本同区间再写."""
    ensure_tables()
    y, m, d = (int(x) for x in start.split("-"))
    buffer_start = (_date(y, m, d) - timedelta(days=BUFFER_DAYS)).isoformat()
    close = _load_close(buffer_start, end)
    if close.empty:
        return {"ok": False, "message": "概念指数数据为空"}

    nodes, by_stock, _, by_concept = _load_core()
    core_idx = _core_index(nodes, by_concept, list(close.index),
                           backfill_first_node=True)
    if core_idx.empty:
        return {"ok": False, "message": "核心票指数为空"}
    fwd5 = core_idx.shift(-HORIZON) / core_idx - 1.0

    pos = {str(x): i for i, x in enumerate(close.index)}
    lu = _load_limits(start, end)
    events = _flag(_build_events(nodes, by_stock, lu), "E_core", pos)
    ev_pos: Dict[str, List[int]] = {}
    for r in events.itertuples():
        ev_pos.setdefault(str(r.concept_code), []).append(pos[str(r.trade_date)])

    dates = [str(x) for x in close.index if start <= str(x) <= end]
    n_dates = len(close.index)
    s1_rows: List[Tuple[Any, ...]] = []
    s2_rows: List[Tuple[Any, ...]] = []
    for dt in dates:
        i = pos[dt]
        for code in core_idx.columns:
            v = fwd5.at[dt, code] if dt in fwd5.index else np.nan
            if pd.notna(v):
                ret = round(float(v), 6)
                s1_rows.append((label_version, LABEL_TYPE, dt, str(code),
                                HORIZON, ret, bool(ret >= S1_MIN_RET5)))
            if i + HORIZON < n_dates:
                hit = any(i < p <= i + HORIZON for p in ev_pos.get(str(code), []))
                s2_rows.append((label_version, LABEL_TYPE_S2, dt, str(code),
                                HORIZON, 1.0 if hit else 0.0, bool(hit)))

    _insert(LABEL_TYPE, s1_rows, start, end, label_version)
    _insert(LABEL_TYPE_S2, s2_rows, start, end, label_version)
    return {
        "ok": True, "label_version": label_version, "start": start, "end": end,
        "s1_rows": len(s1_rows),
        "s1_positives": sum(1 for r in s1_rows if r[6]),
        "s2_rows": len(s2_rows),
        "s2_positives": sum(1 for r in s2_rows if r[6]),
        "s1_min_ret5": S1_MIN_RET5,
    }


def load_label_dataset(start: str, end: str,
                       label_version: str = LABEL_VERSION) -> pd.DataFrame:
    """读取 S1 标签, 供训练与评估复用."""
    from services.rotation.rotation_core import execute_query
    rows = execute_query(
        """
        SELECT trade_date, concept_code, outcome, is_positive
        FROM rotation_outcome_label
        WHERE label_version=%s AND label_type=%s AND horizon=%s
          AND trade_date BETWEEN %s AND %s
        """,
        (label_version, LABEL_TYPE, HORIZON, start, end),
    )
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["y"] = df["is_positive"].astype(int)
    return df
