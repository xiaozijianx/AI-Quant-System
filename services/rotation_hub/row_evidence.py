# -*- coding: utf-8 -*-
"""P1 事实层影子证据: Q1 结构冲突 / Q4a 微观脆弱 / Q6 事件质量.

只写 rotation_signal_daily, 不改任何主口径:
- q1_structure_conflict: 弱阶段但封板结构活跃, 或强阶段但结构缺失;
- q4a_micro_fragility: 炸板率/开板次数/首封时间的当日截面脆弱分;
- q6_event_quality: E1/B1a/B3 事件内的封板与两融质量证据。

这些信号只用于详情证据与后续行体检, 不进入 Q1/Q4a/Q6 的主排序。
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
from psycopg2.extras import Json, execute_values

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation.rotation_core import execute_query, get_connection  # noqa: E402
from services.rotation_state.versions import MAIN as STATE_VERSION  # noqa: E402
from services.rotation_state.versions import is_hmm  # noqa: E402

# 事件口径随状态口径走: hmm11 下读 evt_v7(11 档靶子), 否则 evt_v6
EVENT_VERSION = "evt_v7" if is_hmm() else "evt_v6"

SIGNAL_KEYS = ("q1_structure_conflict", "q4a_micro_fragility",
               "q6_event_quality", "q3b_evidence_3d", "q5c_struct_3d")
MICRO_KEYS = ("seal_n", "seal_rate", "fail_rate", "open_times_med",
              "first_seal_min", "margin_net_ratio", "touch_n", "lhb_n")
# 阶段集合随状态口径走。六档写的是人工规则阶段名, 11 档下 ebb/diverge 不存在,
# 直接沿用会让"弱阶段/结构证据"这两个佐证静默命中 0 行(2026-11-27 修)。
# 11 档的对应关系取自 STATE_ROLES 的 PROJECTION_11_TO_6: ebb←mid_shrink,
# diverge←mid_diverge/high_stall。
if is_hmm():
    WEAK_STAGES = ("ice", "mid_shrink", "mid_diverge", "high_stall")
    Q5C_STRUCT_STAGES = ("advance", "mid_diverge", "high_stall")
else:
    WEAK_STAGES = ("ice", "unknown", "ebb", "diverge")
    Q5C_STRUCT_STAGES = ("advance", "diverge")
EVENT_TYPES = ("E1", "B1a", "B3")
_REGISTRY_READY = False


def _ensure_registry_once() -> None:
    global _REGISTRY_READY
    if _REGISTRY_READY:
        return
    from .signal_registry import ensure_table as ensure_registry_table
    ensure_registry_table()
    rows = [
        ("q1_structure_conflict", "Q1", "rule", "structure_conflict", 0,
         "enum", "shadow", "corroborate",
         {"role": "佐证: 弱阶段结构活跃/强阶段结构缺失",
          "audit": "弱阶段 seal_n>=2 组 3 日启动 17.18% vs 9.16%"}),
        ("q4a_micro_fragility", "Q4a", "xsec", "risk_score", 0,
         "percentile", "shadow", "corroborate",
         {"role": "佐证: 炸板率/开板次数/首封时间的截面脆弱分",
          "direction": "越高越脆弱"}),
        ("q6_event_quality", "Q6", "event", "event_quality", 0,
         "score", "shadow", "corroborate",
         {"role": "佐证: B1a/B3 退潮确认强度; E1 不评质量",
          "audit": "B1a/B3: 高组 5 日退潮 57.7%/62.3% vs 低组 39.5%/40.3%",
          "not_for_sort": True}),
        ("q3b_evidence_3d", "Q3b", "xsec", "start_probability", 3,
         "percentile", "shadow", "corroborate",
         {"role": "佐证: ice 阶段封板结构证据",
          "audit": "ice seal_n+touch_n 综合 lift 1.49, 分半同向"}),
        ("q5c_struct_3d", "Q5c", "xsec", "future_burst", 3,
         "percentile", "shadow", "corroborate",
         {"role": "佐证: advance/diverge 阶段结构证据",
          "audit": "structure+LHB 综合 lift 2.01, 分半同向"}),
    ]
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            for key, q, algo, target, horizon, scale, status, role, ev in rows:
                cur.execute(
                    """
                    INSERT INTO rotation_signal_registry
                        (signal_key, question, algorithm, target, horizon, scale,
                         status, is_primary, source_table, source_field,
                         source_filter, owner_stage, evidence, updated_at, role)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, false,
                            'rotation_signal_daily', 'value',
                            %s::jsonb, 'P1', %s::jsonb, now(), %s)
                    ON CONFLICT (signal_key) DO UPDATE SET
                        question = EXCLUDED.question,
                        algorithm = EXCLUDED.algorithm,
                        target = EXCLUDED.target,
                        horizon = EXCLUDED.horizon,
                        scale = EXCLUDED.scale,
                        status = EXCLUDED.status,
                        source_table = EXCLUDED.source_table,
                        source_field = EXCLUDED.source_field,
                        source_filter = EXCLUDED.source_filter,
                        owner_stage = EXCLUDED.owner_stage,
                        evidence = EXCLUDED.evidence,
                        updated_at = now()
                    """, (key, q, algo, target, horizon, scale, status,
                          Json({"signal_key": key}), Json(ev), role))
        conn.commit()
    finally:
        conn.close()
    _REGISTRY_READY = True


def _stages(date: str) -> Dict[str, str]:
    rows = execute_query(
        f"""
        SELECT entity_key, stage FROM trade_rotation_state_stage_v2
        WHERE trade_date = %s AND state_version = '{STATE_VERSION}'
          AND entity_type = 'concept'
        """, (date,))
    return {str(r["entity_key"]): str(r["stage"] or "") for r in rows}


def _micro(date: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT concept_code, feature_key, value
        FROM rotation_feature_micro_daily
        WHERE trade_date = %s AND feature_key = ANY(%s)
        """, (date, list(MICRO_KEYS)))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["concept_code"] = df["concept_code"].astype(str)
    df["value"] = pd.to_numeric(df["value"], errors="coerce")
    return df.pivot_table(index="concept_code", columns="feature_key",
                          values="value").reset_index()


def _events(date: str) -> Dict[str, str]:
    rows = execute_query(
        """
        SELECT concept_code, event_type FROM rotation_event_label
        WHERE trade_date = %s AND event_version = %s
          AND event_type = ANY(%s)
        """, (date, EVENT_VERSION, list(EVENT_TYPES)))
    return {str(r["concept_code"]): str(r["event_type"]) for r in rows}


def _rank(s: pd.Series) -> pd.Series:
    return s.rank(pct=True)


def _fragility(df: pd.DataFrame) -> List[Tuple]:
    if df.empty:
        return []
    work = df.copy()
    parts = []
    if "fail_rate" in work.columns:
        parts.append(_rank(work["fail_rate"]))
    if "open_times_med" in work.columns:
        parts.append(_rank(work["open_times_med"]))
    if "first_seal_min" in work.columns:
        # 首封越晚风险越高, 方向与排名一致
        parts.append(_rank(work["first_seal_min"]))
    if not parts:
        return []
    work["fragility"] = pd.concat(parts, axis=1).mean(axis=1)
    out: List[Tuple] = []
    for r in work.itertuples():
        if pd.isna(r.fragility):
            continue
        v = float(r.fragility)
        label = "高" if v >= 0.8 else ("中" if v >= 0.5 else "低")
        out.append((
            str(r.concept_code), round(v, 4), label,
            Json({"fail_rate": None if pd.isna(getattr(r, "fail_rate", None))
                  else round(float(r.fail_rate), 4),
                  "open_times_med": None if pd.isna(getattr(r, "open_times_med", None))
                  else round(float(r.open_times_med), 4),
                  "first_seal_min": None if pd.isna(getattr(r, "first_seal_min", None))
                  else round(float(r.first_seal_min), 1),
                  "role": "佐证: 结构性脆弱, 不进入主风险分"})))
    return out


def _event_quality(micro: pd.DataFrame, events: Dict[str, str]) -> List[Tuple]:
    if micro.empty or not events:
        return []
    m = micro.set_index("concept_code")
    out: List[Tuple] = []
    for code, etype in events.items():
        # E1 的质量方向非单调 (低组启动 45.5%, 中组 17.5%), 不评质量
        if etype == "E1":
            continue
        if code not in m.index:
            continue
        row = m.loc[code]
        conds = []
        if pd.notna(row.get("fail_rate")):
            conds.append(("fail_rate<=0.5", float(row["fail_rate"]) <= 0.5))
        if pd.notna(row.get("margin_net_ratio")):
            conds.append(("margin_net_ratio>0",
                          float(row["margin_net_ratio"]) > 0))
        if not conds:
            continue
        score = sum(1 for _, ok in conds if ok) / len(conds)
        label = "强" if score >= 0.67 else ("中" if score >= 0.34 else "弱")
        out.append((
            code, round(score, 4), label,
            Json({"event_type": etype,
                  "conditions": {k: bool(v) for k, v in conds},
                  "role": "佐证: 退潮确认强度, 不参与排序"})))
    return out


def _rank_mean(work: pd.DataFrame, cols: Tuple[str, ...]) -> pd.Series:
    """按当日截面取分位均值; 缺失列跳过, 不填 0."""
    parts = []
    for c in cols:
        if c in work.columns and work[c].notna().any():
            parts.append(work[c].rank(pct=True))
    if not parts:
        return pd.Series(float("nan"), index=work.index)
    return pd.concat(parts, axis=1).mean(axis=1)


def _stage_evidence(micro: pd.DataFrame, stages: Dict[str, str],
                    target_stages: Tuple[str, ...], key: str,
                    cols: Tuple[str, ...]) -> List[Tuple]:
    if micro.empty:
        return []
    codes = {c for c, s in stages.items() if s in target_stages}
    work = micro[micro["concept_code"].isin(codes)].copy()
    if work.empty:
        return []
    work["score"] = _rank_mean(work, cols)
    out: List[Tuple] = []
    for r in work.itertuples():
        if pd.isna(r.score):
            continue
        v = float(r.score)
        label = "高" if v >= 0.8 else ("中" if v >= 0.5 else "低")
        out.append((str(r.concept_code), key, round(v, 4), label,
                    Json({"stage": stages.get(str(r.concept_code)),
                          "features": list(cols),
                          "role": "佐证: 阶段内结构证据"})))
    return out


def build_day(date: str) -> Dict[str, Any]:
    """重建单日三条事实证据; 只删本模块的三类键."""
    _ensure_registry_once()
    stages = _stages(date)
    micro = _micro(date)
    micro_map = (micro.set_index("concept_code").to_dict("index")
                 if not micro.empty else {})
    rows: List[Tuple] = []

    # Q1 结构冲突
    for code, stage in stages.items():
        m = micro_map.get(code) or {}
        seal_n = m.get("seal_n")
        if seal_n is None or pd.isna(seal_n):
            continue
        seal_n = float(seal_n)
        if stage in WEAK_STAGES and seal_n >= 2:
            rows.append((code, "q1_structure_conflict", 1.0, "active",
                         Json({"stage": stage, "seal_n": seal_n,
                               "role": "弱阶段结构活跃"})))
        # 强阶段结构缺失的后续退潮缺口仅 0.75pp, 不写入, 避免噪声

    # Q4a 微观脆弱
    for code, value, label, ev in _fragility(micro):
        rows.append((code, "q4a_micro_fragility", value, label, ev))

    # Q6 事件质量
    for code, value, label, ev in _event_quality(micro, _events(date)):
        rows.append((code, "q6_event_quality", value, label, ev))

    # Q3b ice 结构证据; Q5c advance/diverge 结构证据
    for code, key, value, label, ev in _stage_evidence(
            micro, stages, ("ice",), "q3b_evidence_3d",
            ("seal_n", "touch_n")):
        rows.append((code, key, value, label, ev))
    for code, key, value, label, ev in _stage_evidence(
            micro, stages, Q5C_STRUCT_STAGES, "q5c_struct_3d",
            ("lhb_n", "seal_n", "touch_n")):
        rows.append((code, key, value, label, ev))

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                DELETE FROM rotation_signal_daily
                WHERE trade_date = %s AND signal_key = ANY(%s)
                """, (date, list(SIGNAL_KEYS)))
            if rows:
                execute_values(
                    cur,
                    """
                    INSERT INTO rotation_signal_daily
                        (trade_date, entity_type, entity_code, signal_key,
                         value, value_text, status, as_of, evidence)
                    VALUES %s
                    """,
                    [(date, "concept", code, key, value, text, "shadow",
                      date, ev) for code, key, value, text, ev in rows],
                    page_size=1000)
        conn.commit()
    finally:
        conn.close()
    counts: Dict[str, int] = {}
    for _, key, _, _, _ in rows:
        counts[key] = counts.get(key, 0) + 1
    return {"ok": True, "date": date, "rows": len(rows), "counts": counts}


def build_range(start: str, end: str) -> Dict[str, Any]:
    rows = execute_query(
        """
        SELECT DISTINCT trade_date::text AS d FROM trade_stock_daily
        WHERE trade_date BETWEEN %s AND %s ORDER BY d
        """, (start, end))
    total: Dict[str, int] = {}
    days = 0
    for r in rows:
        d = str(r["d"])[:10]
        res = build_day(d)
        days += 1
        for k, v in (res.get("counts") or {}).items():
            total[k] = total.get(k, 0) + int(v)
    return {"ok": True, "start": start, "end": end, "days": days,
            "counts": total}


__all__ = ["SIGNAL_KEYS", "build_day", "build_range"]
