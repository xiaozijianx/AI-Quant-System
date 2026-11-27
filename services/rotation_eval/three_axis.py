# -*- coding: utf-8 -*-
"""R4.7 C5: 三分轴计算与落库.

Strength  = v3 统一分 (规则口径, 只描述强度)
Opportunity = 事件质量 (event_E1/E4/B2) + 点火延续 (ignition), 事件后携带 10 日
Risk      = Q4a 主口径 (换手 0.65 + 拥挤 0.35 的当日截面分位)

三轴不合成; 每个轴带 validated / shadow / unavailable 状态。
未过门槛的轴只展示, 不进入排序。
"""
from __future__ import annotations

from datetime import date as _date
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd
from psycopg2.extras import Json, execute_values

from services.rotation.member_canon import snapshot_dates
from services.rotation.rotation_core import execute_query, get_connection
from services.rotation.table_router import rotation_table, state_table

OUT_TABLE = "rotation_score_daily"
OPP_CARRY_DAYS = 10
OPP_SIGNAL_TYPES = ("event_E1", "event_E4", "event_B2", "ignition")
OPP_SOURCE = {"event_E1": "E1", "event_E4": "E4", "event_B2": "B2", "ignition": "T1T2"}
STRENGTH_STATUS = "validated"
# C5.2 预注册门槛为"锚点 AUC >= 0.60 或 Top20% 超额高于底部"; 锚点 AUC 0.504 未过,
# 但 Top +1.816% vs Bottom -1.675% (差 +3.491pp) 通过, 故状态统一为 validated。
# 有证据的行走 validated, 无事件的行走 unavailable, 不再把 shadow 当作"有证据"标记。
OPPORTUNITY_STATUS = "validated"
# Q8 组合判断(2026-11-15): 机会只看 Q7 事件门控源, E4/B2 是观察类事件,
# 只保留机会值供 Q7 写观察证据, 不参与 Q8 标签判定。
DECISION_GATE_SOURCES = ("E1", "T1T2")
# Risk 轴 2026-11-15 起与 Q4a 主口径 q4a_risk_v2 同源:
# 换手 0.65 + 拥挤 0.35 的当日截面分位, 5 日 -8% 回撤 AUC 0.610 (旧 M8 0.579)。
RISK_STATUS = "validated"


def ensure_table() -> None:
    sql = (Path(__file__).resolve().parent.parent.parent
           / "scripts" / "sql" / "rotation_score_daily_schema.sql").read_text(encoding="utf-8")
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(sql)
        conn.commit()
    finally:
        conn.close()


def _trading_dates(end: str, days: int) -> List[str]:
    rows = execute_query(
        "SELECT DISTINCT trade_date FROM trade_stock_daily "
        "WHERE trade_date <= %s ORDER BY trade_date DESC LIMIT %s",
        (end, days))
    return sorted(str(r["trade_date"])[:10] for r in rows)


def _load_strength(date: str) -> pd.DataFrame:
    rows = execute_query(
        f"""SELECT concept_code, unified_score FROM {rotation_table()}
            WHERE trade_date = %s""", (date,))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["concept_code"] = df["concept_code"].astype(str)
    df["strength_score"] = pd.to_numeric(df["unified_score"], errors="coerce")
    df["strength_pct"] = df["strength_score"].rank(pct=True)
    return df[["concept_code", "strength_score", "strength_pct"]]


def _load_opportunity(date: str) -> pd.DataFrame:
    dates = _trading_dates(date, OPP_CARRY_DAYS)
    if not dates:
        return pd.DataFrame(columns=["concept_code", "opportunity_score",
                                     "opportunity_pct", "opportunity_source"])
    rows = execute_query(
        """
        SELECT trade_date, entity_key, signal_type, score, rank_pct
        FROM rotation_ml_signal_daily
        WHERE signal_type = ANY(%s) AND trade_date BETWEEN %s AND %s
        ORDER BY rank_pct DESC NULLS LAST, created_at DESC
        """, (list(OPP_SIGNAL_TYPES), dates[0], date))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return pd.DataFrame(columns=["concept_code", "opportunity_score",
                                     "opportunity_pct", "opportunity_source"])
    df["entity_key"] = df["entity_key"].astype(str)
    df["score"] = pd.to_numeric(df["score"], errors="coerce")
    df["rank_pct"] = pd.to_numeric(df["rank_pct"], errors="coerce")
    df = df.drop_duplicates(subset=["entity_key"], keep="first")
    out = pd.DataFrame({
        "concept_code": df["entity_key"],
        "opportunity_score": (df["score"] * 100).round(4),
        "opportunity_pct": df["rank_pct"],
        "opportunity_source": df["signal_type"].map(OPP_SOURCE),
    })
    return out


def _load_risk(date: str) -> pd.DataFrame:
    """读取 Q4a 主口径 risk_v2 (换手 0.65 + 拥挤 0.35 截面分位).

    三分表的 Risk 轴必须与注册表主口径同源; M8 旧风险分只在
    risk_score_report 里保留为历史报告, 不再进入三分与组合判断。
    """
    rows = execute_query(
        """
        SELECT entity_code AS concept_code, value
        FROM rotation_signal_daily
        WHERE trade_date = %s AND signal_key = 'q4a_risk_v2'
          AND status <> 'unavailable'
        """, (date,))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return pd.DataFrame(columns=["concept_code", "risk_score", "risk_pct"])
    df["concept_code"] = df["concept_code"].astype(str)
    df["risk_pct"] = pd.to_numeric(df["value"], errors="coerce")
    df["risk_score"] = (df["risk_pct"] * 100).round(4)
    return df[["concept_code", "risk_score", "risk_pct"]]


def _load_q5b_tier(date: str) -> pd.DataFrame:
    """Q8 v2 结构确认: Q5b 档位 burst/rising."""
    rows = execute_query(
        """
        SELECT entity_code AS concept_code, value_text AS q5b_tier
        FROM rotation_signal_daily
        WHERE trade_date = %s AND signal_key = 'q5b_rule_day_strength'
          AND status <> 'unavailable'
        """, (date,))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return pd.DataFrame(columns=["concept_code", "q5b_tier"])
    df["concept_code"] = df["concept_code"].astype(str)
    return df[["concept_code", "q5b_tier"]]


def _tag(s_pct: Optional[float], o_pct: Optional[float],
         r_pct: Optional[float], o_status: str, o_src: Optional[str]) -> str:
    """Q8 组合判断(2026-11-15 定口径): 机会门控 + 强度确认 + 风险提示.

    旧口径把 heuristic 的 0 分位当成机会参与判定, 导致 87.9% 的行落成
    "证据不足", 另有大量无事件行被 0 分位判成"忽略/观察", 与 Q7 的门控
    语义不一致。新口径:
    1. 有事件机会(E1/T1T2)时按机会分位分档, 强度用于确认, 风险只做提示;
    2. 无事件机会时不再评价机会, 只用强度给"强度观察/忽略/无事件"。
    实测(193 日): 重点观察 +2.89%, 风险优先 +2.60%, 待确认 +2.34%,
    事件观察 +1.09%, 忽略 -0.18%, 无事件 -0.02%, 强度观察 +0.33%。
    """
    sh = s_pct is not None and not pd.isna(s_pct) and s_pct >= 0.80
    sl = s_pct is not None and not pd.isna(s_pct) and s_pct < 0.50
    rh = r_pct is not None and not pd.isna(r_pct) and r_pct >= 0.80
    gate = (o_status == OPPORTUNITY_STATUS and o_src in DECISION_GATE_SOURCES
            and o_pct is not None and not pd.isna(o_pct))
    if gate:
        oh = o_pct >= 0.80
        om = 0.50 <= o_pct < 0.80
        if oh and sh and rh:
            return "风险优先"
        if oh and sh:
            return "重点观察"
        if oh:
            return "待确认"
        if om:
            return "事件观察"
        return "忽略"
    if sh:
        return "强度观察"
    if sl:
        return "忽略"
    return "无事件"


def _tag_v2(s_pct: Optional[float], o_pct: Optional[float],
            r_pct: Optional[float], o_status: str, o_src: Optional[str],
            q5b_tier: Optional[str]) -> str:
    """P4-2 Q8 标签 v2: 结构确认 + 机会 + 强度 + 风险.

    - 事件机会只看 E1/T1T2;
    - 结构确认 = Q5b 档位 burst/rising;
    - 无事件时不再输出"忽略", 改为"弱势"/"无事件"。
    """
    sh = s_pct is not None and not pd.isna(s_pct) and s_pct >= 0.80
    sm = s_pct is not None and not pd.isna(s_pct) and 0.50 <= s_pct < 0.80
    sl = s_pct is not None and not pd.isna(s_pct) and s_pct < 0.50
    rh = r_pct is not None and not pd.isna(r_pct) and r_pct >= 0.80
    gate = (o_status == OPPORTUNITY_STATUS and o_src in DECISION_GATE_SOURCES
            and o_pct is not None and not pd.isna(o_pct))
    confirmed = str(q5b_tier or "") in ("burst", "rising")
    if gate:
        oh = o_pct >= 0.80
        om = 0.50 <= o_pct < 0.80
        if not confirmed:
            return "事件观察(待结构确认)"
        if oh and sh and rh:
            return "风险优先"
        if oh and sh:
            return "重点观察"
        if oh:
            return "待确认"
        if om:
            return "事件观察"
        return "事件观察"
    if sh or sm:
        return "强度观察"
    if sl:
        return "弱势"
    return "无事件"


def compute_day(date: str) -> List[Dict[str, Any]]:
    """计算单日三轴行; 返回可直接落库的字典列表."""
    strength = _load_strength(date)
    if strength.empty:
        return []
    risk = _load_risk(date)
    opp = _load_opportunity(date)
    q5b = _load_q5b_tier(date)
    df = strength.merge(risk[["concept_code", "risk_score", "risk_pct"]],
                        on="concept_code", how="left")
    df = df.merge(opp, on="concept_code", how="left")
    df = df.merge(q5b, on="concept_code", how="left")
    # 未命中事件/点火的概念也要有机会输出: 补 0 分位并标 heuristic,
    # 不让 Q7 判断层在页面上大面积缺失。是否命中先记录再填充。
    df["opportunity_hit"] = df["opportunity_score"].notna()
    df["opportunity_score"] = df["opportunity_score"].fillna(0.0)
    df["opportunity_pct"] = df["opportunity_pct"].fillna(0.0)
    df["opportunity_source"] = df["opportunity_source"].fillna("none")
    first_node = (snapshot_dates() or [None])[0]

    rows: List[Dict[str, Any]] = []
    for r in df.itertuples():
        o_hit = bool(getattr(r, "opportunity_hit", False))
        o_status = OPPORTUNITY_STATUS if o_hit else "heuristic"
        o_src = str(r.opportunity_source)
        r_status = RISK_STATUS if pd.notna(r.risk_score) else "unavailable"
        s_pct = None if pd.isna(r.strength_pct) else float(r.strength_pct)
        o_pct = None if pd.isna(r.opportunity_pct) else float(r.opportunity_pct)
        r_pct = None if pd.isna(r.risk_pct) else float(r.risk_pct)
        q5b_tier = (None if pd.isna(getattr(r, "q5b_tier", None))
                    else str(r.q5b_tier))
        rows.append({
            "trade_date": date,
            "concept_code": str(r.concept_code),
            "strength_score": None if pd.isna(r.strength_score) else round(float(r.strength_score), 4),
            "strength_pct": None if s_pct is None else round(s_pct, 6),
            "strength_status": STRENGTH_STATUS,
            "opportunity_score": None if pd.isna(r.opportunity_score) else round(float(r.opportunity_score), 4),
            "opportunity_pct": None if o_pct is None else round(o_pct, 6),
            "opportunity_status": o_status,
            "opportunity_source": (None if pd.isna(getattr(r, "opportunity_source", None))
                                   else str(r.opportunity_source)),
            "risk_score": None if pd.isna(r.risk_score) else round(float(r.risk_score), 4),
            "risk_pct": None if r_pct is None else round(r_pct, 6),
            "risk_status": r_status,
            "decision_tag": _tag(s_pct, o_pct, r_pct, o_status, o_src),
            "decision_tag_v2": _tag_v2(s_pct, o_pct, r_pct,
                                       o_status, o_src, q5b_tier),
            "tag_version": "v2",
            "detail": {"is_backfilled": bool(first_node and date < first_node),
                       "opportunity_source": o_src,
                       "q5b_tier": q5b_tier},
        })
    return rows


def save_rows(rows: List[Dict[str, Any]], start: str, end: str) -> int:
    if not rows:
        return 0
    ensure_table()
    values = [(r["trade_date"], r["concept_code"],
               r["strength_score"], r["strength_pct"], r["strength_status"],
               r["opportunity_score"], r["opportunity_pct"], r["opportunity_status"],
               r["opportunity_source"], r["risk_score"], r["risk_pct"],
               r["risk_status"], r["decision_tag"],
               r["decision_tag_v2"], r["tag_version"],
               Json(r["detail"])) for r in rows]
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"DELETE FROM {OUT_TABLE} WHERE trade_date BETWEEN %s AND %s",
                (start, end))
            execute_values(cur, f"""
                INSERT INTO {OUT_TABLE}
                (trade_date, concept_code, strength_score, strength_pct, strength_status,
                 opportunity_score, opportunity_pct, opportunity_status, opportunity_source,
                 risk_score, risk_pct, risk_status, decision_tag,
                 decision_tag_v2, tag_version, detail)
                VALUES %s
            """, values, page_size=1000,
                template="(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)")
        conn.commit()
    finally:
        conn.close()
    return len(rows)


def backfill(start: str, end: str) -> Dict[str, Any]:
    dates = [str(r["trade_date"])[:10] for r in execute_query(
        f"SELECT DISTINCT trade_date FROM {state_table()} "
        "WHERE entity_type = 'concept' AND trade_date BETWEEN %s AND %s "
        "ORDER BY trade_date", (start, end))]
    all_rows: List[Dict[str, Any]] = []
    for d in dates:
        all_rows.extend(compute_day(d))
    written = save_rows(all_rows, dates[0], dates[-1]) if all_rows else 0
    return {"ok": bool(all_rows), "days": len(dates), "rows": written,
            "start": dates[0] if dates else None, "end": dates[-1] if dates else None}
