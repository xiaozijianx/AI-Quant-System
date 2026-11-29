# -*- coding: utf-8 -*-
"""每日验收快照 (P5 日报版).

每天一键采集跑完后追加一行: 最近 N 个交易日的四段指标 (见 p5_report)
+ 本次链路各步骤耗时/成败 + 各链路缺日清单. 表结构一行一天, 便于看趋势.

设计取舍
--------
* 窗口固定 N=20 个交易日: 指标是"最近一个月"的滚动结果, 与当天的绝对好坏无关,
  每天都能算, 不会因为某天没有可退潮对象而整天缺失 (缺日单独记在 data_gaps).
* 口径固定 hmm11: 每日任务在 `ROTATION_STATE` 未被外部改写时强制 hmm11,
  避免主口径将来回滚后历史曲线断层 (payload 里记 state_version 可回溯).
* 只写不读主表: 失败一律吞掉返回 ok=False, 不影响一键采集的成败判定.
"""
from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional

from services.rotation.rotation_core import execute_query, get_connection
from services.rotation_state.versions import MAIN as STATE_VERSION

TABLE = "rotation_acceptance_daily"
N_DAYS = 20

_DDL = """
CREATE TABLE IF NOT EXISTS rotation_acceptance_daily (
    trade_date   date PRIMARY KEY,
    state_version varchar(16) NOT NULL,
    event_version varchar(16),
    window_start date NOT NULL,
    window_end   date NOT NULL,
    payload      jsonb NOT NULL,
    steps        jsonb,
    elapsed_sec  numeric(8,1),
    created_at   timestamptz NOT NULL DEFAULT now()
);
"""


def _q(sql: str, params: tuple = ()) -> List[Any]:
    return execute_query(sql, params)


def ensure_table() -> None:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(_DDL)
        conn.commit()
    finally:
        conn.close()


def trading_days(end: Optional[str] = None, n: int = N_DAYS) -> List[str]:
    """最近 n 个有 HMM 状态的交易日 (升序)."""
    sql = ("SELECT DISTINCT trade_date::text AS d "
           "FROM trade_rotation_state_hmm WHERE entity_type='concept'")
    params: tuple = ()
    if end:
        sql += " AND trade_date <= %s"
        params = (end,)
    sql += " ORDER BY d DESC LIMIT %s"
    rows = _q(sql, params + (n,))
    return sorted(r["d"] for r in rows)


def _dates_of(sql: str, params: tuple) -> set:
    try:
        return {str(r["d"])[:10] for r in _q(sql, params) if r.get("d")}
    except Exception:  # noqa: BLE001
        return set()


def _gaps(days: List[str], end: str) -> Dict[str, Any]:
    """各链路在窗口内缺哪些日子 —— 用来区分"指标差"和"数据没到"."""
    start = days[0]
    span = (start, end)
    checks = {
        "hmm状态": ("SELECT DISTINCT trade_date::text AS d "
                 "FROM trade_rotation_state_hmm WHERE entity_type='concept' "
                 "AND trade_date BETWEEN %s AND %s", span),
        "11档状态": ("SELECT DISTINCT trade_date::text AS d "
                  "FROM trade_rotation_state_stage_v2 WHERE entity_type='concept' "
                  "AND state_version=%s AND trade_date BETWEEN %s AND %s",
                  (STATE_VERSION, start, end)),
        "卡片Q1Q2": ("SELECT DISTINCT trade_date::text AS d FROM "
                   "rotation_state_card_daily WHERE p_next1_hmm IS NOT NULL "
                   "AND trade_date BETWEEN %s AND %s", span),
        "Q3b": ("SELECT DISTINCT trade_date::text AS d FROM "
                "rotation_signal_daily WHERE signal_key='q3b_n3_start' "
                "AND value IS NOT NULL AND trade_date BETWEEN %s AND %s", span),
        "Q4b": ("SELECT DISTINCT trade_date::text AS d FROM "
                "rotation_signal_daily WHERE signal_key='q4b_n3_ebb' "
                "AND value IS NOT NULL AND trade_date BETWEEN %s AND %s", span),
        "Q5c": ("SELECT DISTINCT trade_date::text AS d FROM "
                "rotation_signal_daily WHERE signal_key='q5c_hmm_ml_burst_3d' "
                "AND value IS NOT NULL AND trade_date BETWEEN %s AND %s", span),
        "evt_v7": ("SELECT DISTINCT trade_date::text AS d FROM "
                   "rotation_event_label WHERE event_version='evt_v7' "
                   "AND trade_date BETWEEN %s AND %s", span),
    }
    out: Dict[str, Any] = {}
    for name, (sql, params) in checks.items():
        have = _dates_of(sql, params)
        miss = [d for d in days if d not in have]
        if name == "Q4b" and miss:
            # Q4b 是条件信号: 当天没有任何概念处在"高位可退潮"的档位时, 全市场都为空,
            # 这是正确结果而不是链路缺口(否则每个空仓日都会被记成"Q4b 缺数据")。
            elig = _dates_of(
                "SELECT DISTINCT trade_date::text AS d FROM trade_rotation_state_stage_v2 "
                "WHERE entity_type='concept' AND state_version=%s "
                "AND trade_date BETWEEN %s AND %s AND stage IN "
                "('mid_limit','advance','climax','high_stall','high_flat','high_spike')",
                (STATE_VERSION, start, end))
            miss = [d for d in miss if d in elig]
        if name == "evt_v7" and miss:
            # 事件表只在"当日真的触发了事件"时写行, 零事件日就是没有行, 不能算缺口。
            # 改成看"标签最长跑到哪一天": 只要跑到窗口末尾之前的某一天, 中间的空日都属正常。
            last = max(have) if have else ""
            miss = [d for d in miss if d > last]
        out[name] = {"有": len(days) - len(miss), "共": len(days),
                     "缺": miss}
    return out


def _flat(payload: Dict[str, Any]) -> Dict[str, Any]:
    """把四段里最常用的几个数拍平, 方便接口/图表用."""
    a = payload.get("A_状态层", {}).get("hmm11", {})
    b = payload.get("B_Q2次日", {})
    c = payload.get("C_Q3b_Q4b", {})
    d = payload.get("D_Q5c", {})
    q3b = c.get("q3b_n3_start", {}) or {}
    q4b = c.get("q4b_n3_ebb", {}) or {}
    return {
        "unknown占比": a.get("unknown占比"),
        "换档率": a.get("换档率"),
        "停留中位": a.get("停留中位"),
        "Q2top1": b.get("hmm_top1命中"),
        "Q2logloss": b.get("hmm_logloss"),
        "Q3b预测": q3b.get("预测均值"),
        "Q3b实际": q3b.get("实际频率"),
        "Q3b样本": q3b.get("样本"),
        "Q4b预测": q4b.get("预测均值"),
        "Q4b实际": q4b.get("实际频率"),
        "Q4b样本": q4b.get("样本"),
        "Q5c预测": d.get("预测均值"),
        "Q5c实际": d.get("实际爆发率"),
        "Q5ctop10": d.get("top10%命中"),
        "Q5clift": d.get("top10%lift"),
    }


def build_and_save(end: Optional[str] = None,
                   steps_summary: Optional[Dict[str, Any]] = None,
                   elapsed: Optional[float] = None) -> Dict[str, Any]:
    """算最近 N 日指标并存一行. 失败返回 ok=False, 不抛 (不阻断主链路)."""
    from services.rotation_eval import p5_report
    try:
        ensure_table()
        days = trading_days(end)
        if not days:
            return {"ok": False, "error": "没有可用的交易日"}
        start, last = days[0], days[-1]
        payload = p5_report.build_report(start, last)
        gaps = _gaps(days, last)
        payload["data_gaps"] = gaps
        payload["metrics"] = _flat(payload)
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO rotation_acceptance_daily "
                    "(trade_date, state_version, event_version, window_start, "
                    " window_end, payload, steps, elapsed_sec) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
                    "ON CONFLICT (trade_date) DO UPDATE SET "
                    " state_version=EXCLUDED.state_version, "
                    " event_version=EXCLUDED.event_version, "
                    " window_start=EXCLUDED.window_start, "
                    " window_end=EXCLUDED.window_end, payload=EXCLUDED.payload, "
                    " steps=EXCLUDED.steps, elapsed_sec=EXCLUDED.elapsed_sec, "
                    " created_at=now()",
                    (last, STATE_VERSION, "evt_v7", start, last,
                     json.dumps(payload, ensure_ascii=False, default=str),
                     json.dumps(steps_summary or {}, ensure_ascii=False,
                                default=str),
                     elapsed))
            conn.commit()
        finally:
            conn.close()
        return {"ok": True, "date": last, "window": [start, last],
                "metrics": payload["metrics"],
                "gaps": {k: v["缺"] for k, v in gaps.items() if v["缺"]}}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": "%s: %s" % (type(exc).__name__, exc)}


def patch_run(trade_date: str, steps_summary: Dict[str, Any],
              elapsed: Optional[float] = None) -> Dict[str, Any]:
    """补写本次链路的步骤耗时/总时长 (acceptance 自身跑完才知道自己的耗时)."""
    try:
        conn = get_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE rotation_acceptance_daily SET steps=%s, "
                    "elapsed_sec=COALESCE(%s, elapsed_sec) WHERE trade_date=%s",
                    (json.dumps(steps_summary or {}, ensure_ascii=False,
                                default=str), elapsed, trade_date))
            conn.commit()
        finally:
            conn.close()
        return {"ok": True}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc)}


def load(limit: int = 60) -> Dict[str, Any]:
    """按日期倒序取最近若干行 (供接口)."""
    try:
        ensure_table()
        rows = _q(
            "SELECT trade_date::text AS trade_date, state_version, event_version, "
            "window_start::text AS window_start, window_end::text AS window_end, "
            "payload->'metrics' AS metrics, steps, elapsed_sec "
            "FROM rotation_acceptance_daily ORDER BY trade_date DESC LIMIT %s",
            (limit,))
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": str(exc), "rows": []}
    return {"ok": True, "count": len(rows), "rows": rows}
