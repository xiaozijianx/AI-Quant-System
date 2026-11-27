# -*- coding: utf-8 -*-
"""M5 事件标签: 定义、构建、落库.

evt_v1 七类事件 (启动 E1-E4, 退潮 B1-B3), 统一按 episode 计数:
- 同一概念同一事件类型最短间隔 COOLDOWN_DAYS 个交易日;
- 事件日 = 首次触发日;
- 只用当日及以前数据, 不含未来信息;
- 参数写入 param_set 与 trigger_value, 可复现。
"""
from __future__ import annotations

import hashlib
import json
from datetime import date as _date
from datetime import timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from psycopg2.extras import Json, execute_values

from services.rotation.rotation_core import (
    concept_index_table,
    execute_query,
    get_connection,
)
from services.rotation.table_router import rotation_table, state_table
from services.rotation_state.versions import is_hmm

EVENT_VERSION = "evt_v5"
PARAM_SET = "default"
COOLDOWN_DAYS = 10
SIGNAL_START = "2026-07-31"   # 评估信号起点: 剔除权重回溯段
DEFAULT_START = "2026-07-03"  # 成员快照首日
BUFFER_DAYS = 45              # 事件判定预热: E4 需 10 日冷区 + 5 日收益

# 生产口径的事件版本: 读数/评估一律用它。
# evt_v5 是 2026-11-13 就停更的实验集, 评估页读它等于看一份过期快照。
# 注意: build_events() 的默认 version 仍是 EVENT_VERSION —— 那是"重建实验集"的入口,
# 不能因为切口径就把实验集写到生产版本上去。
PRODUCTION_EVENT_VERSION = "evt_v7" if is_hmm() else "evt_v6"

EVENT_FAMILY = {
    "E1": "start", "E2": "start", "E3": "observe", "E4": "start",
    "B1a": "ebb", "B1b": "ebb", "B2": "ebb", "B3": "ebb",
}

DEFAULT_PARAMS: Dict[str, Dict[str, Any]] = {
    "E1": {
        "small_members_max": 40, "small_min_nf": 3, "small_min_ratio": 0.15,
        "mid_members_max": 80, "mid_min_nf": 5, "mid_min_ratio": 0.08,
        "large_min_nf": 8, "large_min_ratio": 0.04,
        "market_breadth_max": None,
    },
    "E2": {"breadth_min": 0.6, "ma20_min": 0.5, "require_ma20_rising": True,
           "prev_stage": ["ice", "diverge"]},
    "E3": {"breadth_min": 0.5},
    "E4": {"cold_days": 10, "cold_rank": 0.30, "hot_rank": 0.50, "breadth_min": 0.5},
    "B1a": {},
    "B1b": {"min_stage_days": 5},
    "B2": {"crowd_min": 0.9, "breadth_chg3_q": 0.10, "min_members": 20},
    "B3": {"drop_pct": 0.98, "prev_limit_up_min": 3},
}

_NUM_COLS = [
    "stage_days", "new_first_board", "limit_up_count", "lianban_count",
    "member_count", "break_count", "breadth_up_ratio", "breadth_ma20_ratio",
    "crowding_pct", "sentiment_score",
]


# ============================================================
# 数据加载
# ============================================================

def _trading_dates(start: str, end: str) -> List[str]:
    rows = execute_query(
        """
        SELECT DISTINCT trade_date FROM trade_stock_daily
        WHERE trade_date BETWEEN %s AND %s ORDER BY trade_date
        """,
        (start, end),
    )
    return [str(r["trade_date"])[:10] for r in rows]


def _load_panel(start: str, end: str) -> pd.DataFrame:
    """状态 + 轮动字段, 用于事件判定; 含前一日派生列."""
    y, m, d = (int(x) for x in start.split("-"))
    buffer_start = (_date(y, m, d) - timedelta(days=BUFFER_DAYS)).isoformat()
    rows = execute_query(
        f"""
        SELECT s.trade_date, s.entity_key AS concept_code, s.entity_name,
               s.stage, s.stage_days, s.new_first_board, s.limit_up_count,
               s.lianban_count, s.member_count, s.break_count, s.breadth_up_ratio,
               s.breadth_ma20_ratio, s.crowding_pct, s.sentiment_score,
               r.trend_state
        FROM {state_table()} s
        JOIN {rotation_table()} r
          ON r.trade_date = s.trade_date AND r.concept_code = s.entity_key
        WHERE s.trade_date BETWEEN %s AND %s AND s.entity_type = 'concept'
        ORDER BY s.entity_key, s.trade_date
        """,
        (buffer_start, end),
    )
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["stage"] = df["stage"].astype(str)
    df["trend_state"] = df["trend_state"].astype(str)
    for c in _NUM_COLS:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    g = df.groupby("concept_code", sort=False)
    df["prev_stage"] = g["stage"].shift(1)
    df["prev_trend"] = g["trend_state"].shift(1)
    df["prev_ma20_breadth"] = g["breadth_ma20_ratio"].shift(1)
    df["prev_breadth"] = g["breadth_up_ratio"].shift(1)
    df["prev_limit_up"] = g["limit_up_count"].shift(1)
    df["nf_ratio"] = df["new_first_board"] / df["member_count"]
    df["size_bucket"] = pd.cut(df["member_count"], [0, 40, 80, 999],
                               labels=["small", "mid", "large"])
    df["breadth_chg3"] = df["breadth_up_ratio"] - g["breadth_up_ratio"].shift(3)
    df["breadth_chg3_q10"] = g["breadth_chg3"].transform(
        lambda x: x.rolling(20, min_periods=10).quantile(0.10))
    df["lu_drop_share"] = (df["prev_limit_up"] - df["limit_up_count"]) / df["member_count"]
    df["lu_drop_pct_bucket"] = df.groupby(
        ["trade_date", "size_bucket"], observed=False)["lu_drop_share"].rank(pct=True)
    df["crowding_pct_bucket"] = df.groupby(
        ["trade_date", "size_bucket"], observed=False)["crowding_pct"].rank(pct=True)
    # 市场广度: 当日概念广度中位数, 用于事件的 regime 条件
    df["market_breadth"] = df.groupby("trade_date")["breadth_up_ratio"].transform("median")
    return df


def _load_index_returns(start: str, end: str) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """返回 (收盘面板, 5 日超额收益面板), 用于 E4 冷门反转."""
    y, m, d = (int(x) for x in start.split("-"))
    buffer_start = (_date(y, m, d) - timedelta(days=BUFFER_DAYS)).isoformat()
    rows = execute_query(
        f"""
        SELECT trade_date, concept_code, close_idx
        FROM {concept_index_table()}
        WHERE trade_date BETWEEN %s AND %s AND close_idx > 0
        """,
        (buffer_start, end),
    )
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return pd.DataFrame(), pd.DataFrame()
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["close_idx"] = pd.to_numeric(df["close_idx"], errors="coerce")
    panel = df.pivot(index="trade_date", columns="concept_code", values="close_idx").sort_index()
    ret5 = panel.pct_change(5)
    excess = ret5.sub(ret5.median(axis=1), axis=0)
    return panel, excess


def _load_backfilled_map(start: str, end: str) -> set:
    rows = execute_query(
        f"""
        SELECT trade_date, concept_code FROM {concept_index_table()}
        WHERE trade_date BETWEEN %s AND %s AND is_backfilled = TRUE
        """,
        (start, end),
    )
    return {(str(r["trade_date"])[:10], str(r["concept_code"])) for r in rows}


# ============================================================
# 事件判定
# ============================================================

def _py(v: Any) -> Any:
    """numpy / pandas 标量转 Python, 保证 JSON 可序列化."""
    if v is None:
        return None
    if isinstance(v, (np.integer,)):
        return int(v)
    if isinstance(v, (np.floating,)):
        return None if pd.isna(v) else round(float(v), 6)
    if isinstance(v, (np.bool_,)):
        return bool(v)
    if isinstance(v, float):
        return None if pd.isna(v) else round(v, 6)
    return v


def _e1_mask(df: pd.DataFrame, p: Dict[str, Any]) -> pd.Series:
    small = ((df["member_count"] < p["small_members_max"])
             & (df["new_first_board"] >= p["small_min_nf"])
             & (df["nf_ratio"] >= p["small_min_ratio"]))
    mid = ((df["member_count"] >= p["small_members_max"])
           & (df["member_count"] < p["mid_members_max"])
           & (df["new_first_board"] >= p["mid_min_nf"])
           & (df["nf_ratio"] >= p["mid_min_ratio"]))
    large = ((df["member_count"] >= p["mid_members_max"])
             & (df["new_first_board"] >= p["large_min_nf"])
             & (df["nf_ratio"] >= p["large_min_ratio"]))
    mask = small | mid | large
    # 可选 regime 条件: 只在市场广度低于阈值时触发, 默认 None 不启用
    if p.get("market_breadth_max") is not None:
        mask = mask & (df["market_breadth"] < p["market_breadth_max"])
    return mask


def _e2_mask(df: pd.DataFrame, p: Dict[str, Any]) -> pd.Series:
    prev_ok = df["prev_stage"].isin(p["prev_stage"])
    rising = (df["breadth_ma20_ratio"] > df["prev_ma20_breadth"])
    return ((df["stage"] == "ferment") & (df["stage_days"] <= 1) & prev_ok
            & (df["breadth_up_ratio"] >= p["breadth_min"])
            & (df["breadth_ma20_ratio"] >= p["ma20_min"])
            & rising.fillna(False))


def _e3_mask(df: pd.DataFrame, p: Dict[str, Any]) -> pd.Series:
    return ((df["trend_state"] == "improving")
            & (df["prev_trend"] == "lagging")
            & (df["breadth_up_ratio"] >= p["breadth_min"]))


def _b1a_mask(df: pd.DataFrame) -> pd.Series:
    """首次进入 climax; ebb 免确认后不再与退潮混在一个事件里."""
    return ((df["stage"] == "climax")
            & ~df["prev_stage"].isin(["climax", "ebb"]))


def _b1b_mask(df: pd.DataFrame, p: Dict[str, Any]) -> pd.Series:
    """ebb 且已持续 >= min_stage_days 日; 单日退潮不记事件."""
    return ((df["stage"] == "ebb")
            & (df["stage_days"] >= p["min_stage_days"]))


def _b2_mask(df: pd.DataFrame, p: Dict[str, Any]) -> pd.Series:
    """热度拥挤背离; min_members 声明 B2 的最小规模范围.

    10-19 成员桶拥挤分位不稳定且样本少, 不纳入 B2 定义。
    """
    return ((df["member_count"] >= p.get("min_members", 20))
            & (df["crowding_pct_bucket"] >= p["crowd_min"])
            & (df["breadth_chg3"] <= df["breadth_chg3_q10"]))


def _b3_mask(df: pd.DataFrame, p: Dict[str, Any]) -> pd.Series:
    return ((df["lu_drop_pct_bucket"] >= p["drop_pct"])
            & (df["prev_limit_up"] >= p["prev_limit_up_min"]))


def _e4_events(excess: pd.DataFrame, breadth_map: Dict[Tuple[str, str], float],
               start: str, end: str,
               p: Dict[str, Any]) -> List[Tuple[str, str, Dict[str, Any]]]:
    """连续 cold_days 处于 5 日超额后 cold_rank, 之后首次进入前 hot_rank 且广度达标."""
    if excess.empty:
        return []
    rank_pct = excess.rank(axis=1, pct=True)
    cold = rank_pct <= p["cold_rank"]
    cold_streak = cold.rolling(p["cold_days"], min_periods=p["cold_days"]).sum() >= p["cold_days"]
    hot = rank_pct >= p["hot_rank"]
    out: List[Tuple[str, str, Dict[str, Any]]] = []
    for code in excess.columns:
        armed = False
        cold_run = 0
        for d in excess.index:
            if d < start or d > end:
                continue
            cs = cold_streak.at[d, code]
            if pd.notna(cs) and bool(cs):
                armed = True
                cold_run = p["cold_days"]
            else:
                hs = hot.at[d, code]
                if not (armed and pd.notna(hs) and bool(hs)):
                    continue
                breadth = breadth_map.get((str(code), d))
                if breadth is None or breadth < p["breadth_min"]:
                    continue
                out.append((str(code), d, {
                    "cold_days": cold_run,
                    "excess_rank": _py(rank_pct.at[d, code]),
                    "ret5_excess": _py(excess.at[d, code]),
                    "breadth_up_ratio": _py(breadth),
                }))
                armed = False
                cold_run = 0
    return out


def _cooldown(rows: List[Tuple[str, str]], date_index: Dict[str, int],
              cooldown: int = COOLDOWN_DAYS) -> List[Tuple[str, str]]:
    """同一概念同类型事件间隔不足 cooldown 的剔除."""
    last: Dict[str, int] = {}
    kept: List[Tuple[str, str]] = []
    for code, d in sorted(rows, key=lambda x: (x[0], x[1])):
        if d not in date_index:
            continue
        i = date_index[d]
        if i - last.get(code, -10**9) >= cooldown:
            kept.append((code, d))
            last[code] = i
    return kept


def build_event_labels(start: Optional[str] = None, end: Optional[str] = None,
                       params: Optional[Dict[str, Dict[str, Any]]] = None,
                       save: bool = True, version: str = EVENT_VERSION,
                       return_rows: bool = False) -> Dict[str, Any]:
    """构建事件标签; 幂等: 先删同版本同参数集同区间再写.

    version 用于版本隔离: 正式层 evt_v3 不受近似层 evt_v3_approx 影响。
    return_rows=True 时额外返回 rows_data, 供参数敏感性扫描复用, 不影响原有字段。
    """
    start = start or DEFAULT_START
    end = end or _latest_state_date()
    p = params or DEFAULT_PARAMS
    df = _load_panel(start, end)
    if df.empty:
        return {"ok": False, "message": "状态数据为空"}
    panel, excess = _load_index_returns(start, end)
    date_index = {d: i for i, d in enumerate(sorted(df["trade_date"].unique()))}
    backfilled = _load_backfilled_map(start, end)
    breadth_map = {
        (str(r.concept_code), str(r.trade_date)): _py(r.breadth_up_ratio)
        for r in df.itertuples()
    }

    masks = {
        "E1": _e1_mask(df, p["E1"]),
        "E2": _e2_mask(df, p["E2"]),
        "E3": _e3_mask(df, p["E3"]),
        "B1a": _b1a_mask(df),
        "B1b": _b1b_mask(df, p["B1b"]),
        "B2": _b2_mask(df, p["B2"]),
        "B3": _b3_mask(df, p["B3"]),
    }
    rows: List[Dict[str, Any]] = []
    for etype, mask in masks.items():
        sub = df[mask.fillna(False)]
        hits = [(str(r.concept_code), str(r.trade_date)) for r in sub.itertuples()]
        hits = _cooldown(hits, date_index)
        fields = sub.drop_duplicates(["concept_code", "trade_date"]).set_index(
            ["concept_code", "trade_date"])
        for code, d in hits:
            if d < start or d > end:
                continue
            x = fields.loc[(code, d)]
            trigger = {k: _py(x.get(k)) for k in (
                "new_first_board", "lianban_count", "limit_up_count",
                "stage", "prev_stage", "stage_days", "breadth_up_ratio",
                "breadth_ma20_ratio", "prev_ma20_breadth", "crowding_pct",
                "sentiment_score", "prev_breadth", "prev_limit_up",
                "trend_state", "prev_trend")}
            trigger["params"] = p[etype]
            rows.append({
                "trade_date": d, "concept_code": code,
                "concept_name": str(x.get("entity_name") or ""),
                "event_type": etype, "event_family": EVENT_FAMILY[etype],
                "trigger_value": trigger, "stage": str(x.get("stage") or ""),
                "stage_days": _py(x.get("stage_days")),
                "is_backfilled": (d, code) in backfilled,
            })

    e4_raw = _e4_events(excess, breadth_map, start, end, p["E4"])
    e4_hits = _cooldown([(c, d) for c, d, _ in e4_raw], date_index)
    e4_map = {(c, d): v for c, d, v in e4_raw}
    for code, d in e4_hits:
        if d < start or d > end:
            continue
        x = df[(df["concept_code"] == code) & (df["trade_date"] == d)]
        trigger = dict(e4_map.get((code, d), {}))
        trigger["params"] = p["E4"]
        rows.append({
            "trade_date": d, "concept_code": code,
            "concept_name": (str(x.iloc[0]["entity_name"]) if not x.empty else ""),
            "event_type": "E4", "event_family": "start",
            "trigger_value": trigger,
            "stage": (str(x.iloc[0]["stage"]) if not x.empty else ""),
            "stage_days": (_py(x.iloc[0]["stage_days"]) if not x.empty else None),
            "is_backfilled": (d, code) in backfilled,
        })

    rows.sort(key=lambda r: (r["trade_date"], r["event_type"], r["concept_code"]))
    key_text = "\n".join(
        f"{r['event_type']}|{r['trade_date']}|{r['concept_code']}" for r in rows)
    rows_hash = hashlib.md5(key_text.encode("utf-8")).hexdigest() if rows else ""
    if save:
        save_events(rows, start, end, version)
    summary: Dict[str, Any] = {etype: 0 for etype in EVENT_FAMILY}
    concepts: Dict[str, set] = {etype: set() for etype in EVENT_FAMILY}
    for r in rows:
        summary[r["event_type"]] += 1
        concepts[r["event_type"]].add(r["concept_code"])
    return {
        "ok": True, "version": version, "param_set": PARAM_SET,
        "start": start, "end": end, "rows": len(rows),
        "events": summary,
        "concepts": {k: len(v) for k, v in concepts.items()},
        "rows_hash": rows_hash,
        **({"rows_data": rows} if return_rows else {}),
    }


def _latest_state_date() -> str:
    rows = execute_query(f"SELECT MAX(trade_date) AS d FROM {state_table()}")
    return str(rows[0]["d"])[:10] if rows and rows[0]["d"] else DEFAULT_START


# ============================================================
# 落库
# ============================================================

_INSERT_SQL = """
INSERT INTO rotation_event_label
    (event_version, param_set, trade_date, concept_code, concept_name,
     event_type, event_family, trigger_value, stage, stage_days,
     is_backfilled)
VALUES %s
"""


def ensure_table() -> None:
    sql_path = Path(__file__).resolve().parent.parent.parent / "scripts" / "sql" / "rotation_event_label_schema.sql"
    sql = sql_path.read_text(encoding="utf-8")
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(sql)
        conn.commit()
    finally:
        conn.close()


def save_events(rows: List[Dict[str, Any]], start: str, end: str,
                version: str = EVENT_VERSION, param_set: str = PARAM_SET) -> int:
    ensure_table()
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            cursor.execute(
                """
                DELETE FROM rotation_event_label
                WHERE event_version = %s AND param_set = %s
                  AND trade_date BETWEEN %s AND %s
                """,
                (version, param_set, start, end),
            )
            if rows:
                values = [(
                    version, param_set, r["trade_date"], r["concept_code"],
                    r["concept_name"], r["event_type"], r["event_family"],
                    Json(r["trigger_value"]), r["stage"], r["stage_days"],
                    r["is_backfilled"],
                ) for r in rows]
                execute_values(cursor, _INSERT_SQL, values,
                               template="(%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s)",
                               page_size=500)
        conn.commit()
    finally:
        conn.close()
    return len(rows)


def load_events(version: str = None, param_set: str = PARAM_SET,
                start: Optional[str] = None, end: Optional[str] = None) -> pd.DataFrame:
    version = version or PRODUCTION_EVENT_VERSION
    sql = """
        SELECT trade_date, concept_code, concept_name, event_type, event_family,
               trigger_value, stage, stage_days, is_backfilled
        FROM rotation_event_label
        WHERE event_version = %s AND param_set = %s
    """
    params: List[Any] = [version, param_set]
    if start:
        sql += " AND trade_date >= %s"
        params.append(start)
    if end:
        sql += " AND trade_date <= %s"
        params.append(end)
    rows = execute_query(sql, tuple(params))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    return df
