# -*- coding: utf-8 -*-
"""状态卡 HMM 11 档影子通道(只读 trade_rotation_state_hmm, 只写 *_hmm 列)。

从 ``state_card`` 抽出(2026-11-30)。不做六档/B1 计算, 只把 HMM 的
当前档位/概率/停留天数同步进卡片表, 供训练与审计使用。
"""
from __future__ import annotations

import json
from datetime import date as _date, timedelta as _td
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from psycopg2.extras import Json, execute_values

from services.rotation.rotation_core import execute_query, get_connection
from services.rotation_state import stage_vocab as V
from services.rotation_state.signals import _bucket

HMM_KEYS = V.STAGE_KEYS

# ---------------------------------------------------------------------------
# P3: HMM 11 档通道(影子口径). 只读 trade_rotation_state_hmm, 只写 *_hmm 列,
# 不参与 v2 / B1 的任何主口径计算, 保留作对照与回滚。
# ---------------------------------------------------------------------------
HMM_TABLE = "trade_rotation_state_hmm"
HMM_PRIOR_START = "2025-01-13"   # 与 hmm_state.SAMPLE_START 一致
HMM_PRIOR_MIN_N = 20             # 桶内样本不足时退化到"档位", 再退化到全局


def _ensure_table() -> None:
    """卡片表建表/补列(延迟导入, 避免 card_store 的旧接口 re-export 形成环)."""
    from .card_store import ensure_table
    ensure_table()



def _hmm_cum(start: str = HMM_PRIOR_START, end: str = "") -> Dict[str, Any]:
    """按交易日累计的转移计数, 只统计结果已经实现的样本.

    d 日的 n1 是 d+1 的状态, 预测 t 时只能用 d+1 <= t 的样本, 所以
    次日先验取 cum[t-1]、3 日先验取 cum[t-3]。
    key 编码: bucket * 121 + from_state * 11 + to_state。
    """
    sql = ("SELECT trade_date::text AS d, entity_key, state_id_stable AS s, "
           "state_days FROM " + HMM_TABLE + " WHERE entity_type = 'concept'")
    if end:
        sql += " AND trade_date BETWEEN %s AND %s"
        args: Tuple[Any, ...] = (start, end)
    else:
        sql += " AND trade_date >= %s"
        args = (start,)
    rows = execute_query(sql + " ORDER BY entity_key, trade_date", args)
    if not rows:
        return {}
    df = pd.DataFrame.from_records(rows)
    df["s"] = df["s"].astype(int)
    df["n1"] = df.groupby("entity_key")["s"].shift(-1)
    df["n3"] = df.groupby("entity_key")["s"].shift(-3)
    df["bk"] = df["state_days"].map(_bucket)
    buckets = sorted(df["bk"].unique().tolist())
    bmap = {b: i for i, b in enumerate(buckets)}
    dates = sorted(df["d"].unique().tolist())
    dmap = {d: i for i, d in enumerate(dates)}
    nb, ns = len(buckets), 11
    acc1 = np.zeros((len(dates), nb * ns * ns))
    acc3 = np.zeros((len(dates), nb * ns * ns))
    di = df["d"].map(dmap).values
    bi = df["bk"].map(bmap).values
    sv = df["s"].values
    for col, acc in (("n1", acc1), ("n3", acc3)):
        ok = df[col].notna().values
        tgt = df[col][ok].astype(int).values
        key = bi[ok] * ns * ns + sv[ok] * ns + tgt
        np.add.at(acc, (di[ok], key), 1.0)
    return {"dates": dates, "dmap": dmap, "bmap": bmap, "nb": nb,
            "cum1": acc1.cumsum(axis=0), "cum3": acc3.cumsum(axis=0)}


def _hmm_row_vec(row: np.ndarray, nb: int, bi: int, s: int) -> np.ndarray:
    ns = 11
    base = bi * ns * ns + s * ns
    return row[base:base + ns]


def _hmm_probs(cum: Dict[str, Any], date: str, bucket: str,
               s: int) -> Tuple[Optional[Dict[str, float]],
                                Optional[Dict[str, float]]]:
    """(次日分布, 3 日分布), 键是 11 档英文键; 无可信样本时返回 None."""
    idx = cum["dmap"].get(date)
    if idx is None:
        return None, None
    nb, ns = cum["nb"], 11
    bi = cum["bmap"].get(bucket, 0)
    out: List[Optional[Dict[str, float]]] = []
    for cumm, lag in ((cum["cum1"], 1), (cum["cum3"], 3)):
        i = idx - lag
        if i < 0:
            out.append(None)
            continue
        row = cumm[i]
        vec = _hmm_row_vec(row, nb, bi, s)
        if vec.sum() < HMM_PRIOR_MIN_N:
            vec = np.zeros(ns)
            for b in range(nb):
                vec += _hmm_row_vec(row, nb, b, s)
        if vec.sum() < HMM_PRIOR_MIN_N:
            vec = row.reshape(-1, ns).sum(axis=0)
        total = float(vec.sum())
        if total <= 0:
            out.append(None)
            continue
        out.append({HMM_KEYS[j]: round(float(vec[j]) / total, 6)
                    for j in range(ns) if vec[j] > 0})
    return out[0], out[1]


def sync_hmm_card(date: str,
                  cum: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """把 HMM 11 档的当前档/后验/天数/转移先验写到状态卡 *_hmm 列.

    幂等: 只覆盖 *_hmm 六列, 不读不改 v2 与 B1 的任何字段。
    `cum` 可由调用方传入以复用累计计数(历史回填时避免重复扫全表)。
    注意: p_next1_hmm/p_next3_hmm 留给 Q2 的 ML 主口径(predict_range 结果),
    这里只写 p_next1_hmm_prior/p_next3_hmm_prior —— 转移先验是佐证口径,
    与模型预测分开存, 否则"模型说会去哪"和"历史同类怎么走"分不开。
    """
    _ensure_table()
    cum = cum if cum is not None else _hmm_cum(end=date)
    if not cum:
        return {"ok": False, "reason": "no hmm history", "rows": 0, "date": date}
    rows = execute_query(
        """
        SELECT entity_key, state_id_stable AS s, state_prob, state_days
        FROM """ + HMM_TABLE + """
        WHERE entity_type = 'concept' AND trade_date = %s
        """, (date,))
    values = []
    for r in rows:
        if r.get("s") is None:
            continue
        s = int(r["s"])
        days = int(r["state_days"] or 0)
        p1, p3 = _hmm_probs(cum, date, _bucket(days), s)
        values.append((date, r["entity_key"], HMM_KEYS[s],
                       float(r["state_prob"]) if r.get("state_prob") is not None
                       else None,
                       days, json.dumps(p1, ensure_ascii=False) if p1 else None,
                       json.dumps(p3, ensure_ascii=False) if p3 else None))
    if not values:
        return {"ok": False, "reason": "no hmm rows", "rows": 0, "date": date}
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            execute_values(cur, """
                UPDATE rotation_state_card_daily c
                SET current_state_hmm = v.state_key,
                    state_prob_hmm = v.prob,
                    state_days_hmm = v.days,
                    p_next1_hmm_prior = v.p1::jsonb,
                    p_next3_hmm_prior = v.p3::jsonb,
                    hmm_status = COALESCE(NULLIF(c.hmm_status, ''), 'active')
                FROM (VALUES %s) AS v(trade_date, concept_code, state_key,
                                      prob, days, p1, p3)
                WHERE c.trade_date = v.trade_date::date
                  AND c.concept_code = v.concept_code
            """, values, page_size=500,
                template="(%s::date, %s, %s, %s, %s, %s, %s)")
            n = cur.rowcount
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "date": date, "rows": len(values), "updated": n}


def sync_q2_hmm(date: str, m1: Optional[Dict[str, Any]] = None,
                m3: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """把 Q2 的 11 档 ML 预测写进 p_next1_hmm / p_next3_hmm(主口径).

    m1/m3 是 state_model.predict_range 的返回体, 传进来可一次算多日复用;
    缺省时现场对 [date-10, date] 预测(路径特征需要前几日, 单日窗口会缺特征)。
    与 sync_hmm_card 的分工: 这里写模型预测, 那里写转移先验, 两者不互相覆盖。
    """
    _ensure_table()
    if m1 is None or m3 is None:
        from services.rotation_ml.state_model import predict_range
        from datetime import date as _date, timedelta as _td

        ymd = [_date.fromisoformat(date) - _td(days=10), _date.fromisoformat(date)]
        span = (ymd[0].isoformat(), ymd[1].isoformat())
        m1 = m1 if m1 is not None else predict_range(span[0], span[1], 1)
        m3 = m3 if m3 is not None else predict_range(span[0], span[1], 3)
    d1 = (m1 or {}).get("probs", {}).get(date) or {}
    d3 = (m3 or {}).get("probs", {}).get(date) or {}
    if not d1 and not d3:
        return {"ok": False, "reason": "no model probs", "date": date, "rows": 0}
    values = [
        (date, code,
         json.dumps(d1[code], ensure_ascii=False) if code in d1 else None,
         json.dumps(d3[code], ensure_ascii=False) if code in d3 else None)
        for code in sorted(set(d1) | set(d3))
    ]
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            execute_values(cur, """
                UPDATE rotation_state_card_daily c
                SET p_next1_hmm = COALESCE(v.p1::jsonb, c.p_next1_hmm),
                    p_next3_hmm = COALESCE(v.p3::jsonb, c.p_next3_hmm),
                    hmm_status = COALESCE(NULLIF(c.hmm_status, ''), 'active')
                FROM (VALUES %s) AS v(trade_date, concept_code, p1, p3)
                WHERE c.trade_date = v.trade_date::date
                  AND c.concept_code = v.concept_code
            """, values, page_size=500,
                template="(%s::date, %s, %s, %s)")
            n = cur.rowcount
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "date": date, "rows": len(values), "updated": n}


def backfill_hmm_card(start: str = "", end: str = "") -> Dict[str, Any]:
    """历史回填 *_hmm 列: 一次建累计转移计数, 再逐日写(幂等, 只碰 *_hmm 列).

    累计计数是 cumsum, cum[t-1] 只依赖 <= t-1 的样本, 所以一份建到 end 的
    cum 可以安全地给所有历史日复用。
    """
    _ensure_table()
    if not end:
        row = execute_query(
            "SELECT MAX(trade_date)::text AS d FROM rotation_state_card_daily")[0]
        end = row["d"]
    if not end:
        return {"ok": False, "reason": "empty card table"}
    cum = _hmm_cum(end=end)
    if not cum:
        return {"ok": False, "reason": "no hmm history"}
    sql = ("SELECT DISTINCT trade_date::text AS d FROM rotation_state_card_daily "
           "WHERE trade_date <= %s")
    args: List[Any] = [end]
    if start:
        sql += " AND trade_date >= %s"
        args.append(start)
    days = [r["d"] for r in execute_query(sql + " ORDER BY 1", tuple(args))]
    total = 0
    for d in days:
        total += sync_hmm_card(d, cum=cum).get("updated") or 0
    return {"ok": True, "days": len(days), "rows": total,
            "start": days[0] if days else None, "end": end}
