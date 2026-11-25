# -*- coding: utf-8 -*-
"""L2 状态统计: 11 档转移矩阵、多步概率、预期停留与退潮概率.

只读 trade_rotation_state_hmm 的稳定标签, 产出两张统计表:
- trade_rotation_state_transition: 1/3/10 日多步转移概率
- trade_rotation_state_stage_stat: 各档占比、停留、自持、退潮吸收概率
不改生产链路, 不训练模型。
"""
from __future__ import annotations

from typing import Any, Dict, List, Tuple

import numpy as np
import pandas as pd
from psycopg2.extras import execute_values

from services.rotation.rotation_core import execute_query, get_connection
from services.rotation_state.stage_hmm import STAGE_LABELS, STAGE_STABILITY

STAGE_VERSION = "hmm11"
MODEL_VERSION = "hmm_state_v2"
TABLE_TR = "trade_rotation_state_transition"
TABLE_ST = "trade_rotation_state_stage_stat"
HORIZONS = (1, 3, 10)
K = 11
# 退潮目标: 位置回到低位且无热点, 即冰点与中位缩量
EBB_TARGETS = (0, 3)


def ensure_tables() -> None:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {TABLE_TR} (
                    state_version varchar(16) NOT NULL,
                    from_stage    integer     NOT NULL,
                    to_stage      integer     NOT NULL,
                    horizon       integer     NOT NULL,
                    prob          numeric(8,6) NOT NULL,
                    sample_n      integer     NOT NULL,
                    updated_at    timestamptz DEFAULT now(),
                    PRIMARY KEY (state_version, from_stage, to_stage, horizon)
                )
                """
            )
            cur.execute(
                f"""
                CREATE TABLE IF NOT EXISTS {TABLE_ST} (
                    state_version varchar(16) NOT NULL,
                    stage         integer     NOT NULL,
                    stage_label   varchar(32),
                    share         numeric(8,6),
                    dwell_mean    numeric(8,2),
                    dwell_median  numeric(8,2),
                    self_keep     numeric(8,6),
                    stability     numeric(8,6),
                    p_ebb_10      numeric(8,6),
                    ebb_scope     varchar(8),
                    sample_n      integer,
                    updated_at    timestamptz DEFAULT now(),
                    PRIMARY KEY (state_version, stage)
                )
                """
            )
            cur.execute(
                f"ALTER TABLE {TABLE_ST} "
                f"ADD COLUMN IF NOT EXISTS ebb_scope varchar(8)"
            )
        conn.commit()
    finally:
        conn.close()


def _load(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT entity_key AS code, trade_date::text AS d, state_id_stable AS s
        FROM trade_rotation_state_hmm
        WHERE model_version = %s AND entity_type = 'concept'
          AND trade_date BETWEEN %s AND %s
        ORDER BY entity_key, trade_date
        """, (MODEL_VERSION, start, end))
    df = pd.DataFrame.from_records(rows)
    if not df.empty:
        df["s"] = df["s"].astype(int)
    return df


def _counts(df: pd.DataFrame) -> np.ndarray:
    cm = np.zeros((K, K))
    for _, gg in df.groupby("code", sort=False):
        a = gg["s"].values
        np.add.at(cm, (a[:-1], a[1:]), 1)
    return cm


def _absorb_prob(P: np.ndarray, targets: Tuple[int, ...],
                 horizon: int = 10) -> np.ndarray:
    """未来 horizon 日内至少进入一次目标档的概率.

    遍历链的最终吸收概率恒为 1, 没有区分度, 因此改用 N 步内首次命中:
    1 - (在非目标子链上走满 horizon 步仍未离开的概率)。
    """
    mask = np.isin(np.arange(K), targets)
    out = np.ones(K)
    idx = np.where(~mask)[0]
    Q = P[np.ix_(idx, idx)]
    p_no = np.linalg.matrix_power(Q, horizon).sum(axis=1)
    out[idx] = np.clip(1.0 - p_no, 0.0, 1.0)
    return out


def _dwell(df: pd.DataFrame) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """返回各档段长均值、中位数、样本数."""
    segs: Dict[int, List[int]] = {s: [] for s in range(K)}
    for _, gg in df.groupby("code", sort=False):
        a = gg["s"].values
        st = 0
        for i in range(1, len(a)):
            if a[i] != a[st]:
                segs[int(a[st])].append(i - st)
                st = i
        segs[int(a[st])].append(len(a) - st)
    mean = np.zeros(K)
    med = np.zeros(K)
    cnt = np.zeros(K, dtype=int)
    for s in range(K):
        v = np.array(segs[s]) if segs[s] else np.array([1])
        mean[s] = v.mean()
        med[s] = float(np.median(v))
        cnt[s] = len(v)
    return mean, med, cnt


def _ebb_scope(s: int) -> str:
    """退潮概率的适用范围: 低位档已在低位, 谈退潮没有意义."""
    if s in (6, 7, 8, 9, 10):
        return "high"
    if s in (4, 5):
        return "mid"
    return "na"


def run(start: str, end: str) -> Dict[str, Any]:
    ensure_tables()
    df = _load(start, end)
    if df.empty:
        return {"ok": False, "message": "区间内没有 HMM 稳定标签"}

    cm = _counts(df)
    row_sum = cm.sum(axis=1, keepdims=True)
    P = np.divide(cm, row_sum, out=np.zeros_like(cm), where=row_sum > 0)
    # 无样本行退回自持, 避免多步概率出现空行
    for i in range(K):
        if row_sum[i, 0] == 0:
            P[i, i] = 1.0

    tr_rows = []
    for h in HORIZONS:
        Ph = np.linalg.matrix_power(P, h)
        for i in range(K):
            for j in range(K):
                tr_rows.append((STAGE_VERSION, i, j, h,
                                round(float(Ph[i, j]), 6), int(cm[i].sum())))

    p_ebb = _absorb_prob(P, EBB_TARGETS)
    dwell_mean, dwell_med, seg_n = _dwell(df)
    share = df["s"].value_counts(normalize=True).reindex(
        range(K), fill_value=0.0).values

    st_rows = []
    for s in range(K):
        st_rows.append((
            STAGE_VERSION, s, STAGE_LABELS[s],
            round(float(share[s]), 6), round(float(dwell_mean[s]), 2),
            round(float(dwell_med[s]), 2), round(float(P[s, s]), 6),
            STAGE_STABILITY.get(s, 0.0), round(float(p_ebb[s]), 6),
            _ebb_scope(s), int(seg_n[s]),
        ))

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(f"DELETE FROM {TABLE_TR} WHERE state_version = %s",
                        (STAGE_VERSION,))
            execute_values(
                cur,
                f"""INSERT INTO {TABLE_TR}
                    (state_version, from_stage, to_stage, horizon, prob, sample_n)
                    VALUES %s""", tr_rows, page_size=500)
            cur.execute(f"DELETE FROM {TABLE_ST} WHERE state_version = %s",
                        (STAGE_VERSION,))
            execute_values(
                cur,
                f"""INSERT INTO {TABLE_ST}
                    (state_version, stage, stage_label, share, dwell_mean,
                     dwell_median, self_keep, stability, p_ebb_10, ebb_scope,
                     sample_n)
                    VALUES %s""", st_rows, page_size=200)
        conn.commit()
    finally:
        conn.close()

    return {"ok": True, "version": STAGE_VERSION, "rows_transition": len(tr_rows),
            "rows_stat": len(st_rows), "start": start, "end": end,
            "self_keep": {STAGE_LABELS[s]: round(float(P[s, s]), 3) for s in range(K)},
            "p_ebb_10": {STAGE_LABELS[s]: round(float(p_ebb[s]), 3) for s in range(K)},
            "dwell_mean": {STAGE_LABELS[s]: round(float(dwell_mean[s]), 2) for s in range(K)}}
