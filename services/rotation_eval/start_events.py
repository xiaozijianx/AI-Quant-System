# -*- coding: utf-8 -*-
"""R3 启动事件候选: S1 价量共振 / S2 广度加速 / S3 状态升级.

只做候选构建与双窗校验; 事件写入独立版本 evt_v5_start, 不被生产消费。
"""
from __future__ import annotations

import hashlib
from datetime import date as _date
from datetime import timedelta
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from psycopg2.extras import Json, execute_values

from services.rotation.rotation_core import execute_query, get_connection
from services.rotation.table_router import rotation_table, state_table
from .event_eval import _load_close
from .eval_scope import stage_source
from .events import EVENT_VERSION
from .event_validation import BUCKETS, _outcome_panel

START_VERSION = "evt_v5_start"
PARAM_SET = "r3_v1"
COOLDOWN_DAYS = 10

DIAG_WIN = ("2026-08-03", "2026-09-15")
VAL_WIN = ("2026-09-16", "2026-10-30")
FORMAL_WIN = ("2026-08-03", "2026-10-30")

OUTCOME_FIELDS = {"close_idx", "outcome", "fwd5", "fwd10"}

DEF_FIELDS = {
    "S1": {"mom10_z", "rs20_z", "vol_ratio_z", "ma20_slope", "stage_v2"},
    "S2": {"breadth_up_ratio", "breadth_ma20_ratio", "mom10_z", "stage_v2"},
    "S3": {"stage_v2"},
    "E1": {"member_count", "new_first_board"},
    "E2": {"stage", "breadth_up_ratio", "breadth_ma20_ratio"},
    "E4": {"close_idx"},
}

_INSERT_SQL = """
INSERT INTO rotation_event_label
    (event_version, param_set, trade_date, concept_code, concept_name,
     event_type, event_family, trigger_value, stage, stage_days, is_backfilled)
VALUES %s
ON CONFLICT (event_version, param_set, trade_date, concept_code, event_type)
DO NOTHING
"""


def _py(v: Any) -> Any:
    """把 numpy 类型转成 JSON 可写类型."""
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


def _load_panel(start: str, end: str) -> pd.DataFrame:
    """状态 + 轮动价量字段 + 当前口径的阶段序列; 含 shift 派生列."""
    y, m, d = (int(x) for x in start.split("-"))
    buffer_start = (_date(y, m, d) - timedelta(days=20)).isoformat()
    stage_tbl, stage_ver = stage_source()
    rows = execute_query(
        f"""
        SELECT s.trade_date, s.entity_key AS concept_code, s.entity_name,
               s.member_count, s.breadth_up_ratio, s.breadth_ma20_ratio,
               r.mom10_z, r.rs20_z, r.vol_ratio_z, r.ma20_slope,
               v.stage AS stage_v2, v.stage_label, v.stage_days AS stage_days_v2
        FROM {state_table()} s
        JOIN {rotation_table()} r
          ON r.trade_date = s.trade_date AND r.concept_code = s.entity_key
        LEFT JOIN {stage_tbl} v
          ON v.trade_date = s.trade_date AND v.entity_key = s.entity_key
         AND v.state_version = %s
        WHERE s.entity_type = 'concept'
          AND s.trade_date >= %s AND s.trade_date <= %s
        ORDER BY s.entity_key, s.trade_date
        """,
        (stage_ver, buffer_start, end),
    )
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    for c in ("member_count", "breadth_up_ratio", "breadth_ma20_ratio",
              "mom10_z", "rs20_z", "vol_ratio_z", "ma20_slope", "stage_days_v2"):
        df[c] = pd.to_numeric(df[c], errors="coerce")
    df["stage_v2"] = df["stage_v2"].fillna("none").astype(str)
    df = df.sort_values(["concept_code", "trade_date"]).reset_index(drop=True)
    g = df.groupby("concept_code", sort=False)
    df["prev_v2"] = g["stage_v2"].shift(1)
    df["breadth_chg3"] = df["breadth_up_ratio"] - g["breadth_up_ratio"].shift(3)
    df["ma20_chg3"] = df["breadth_ma20_ratio"] - g["breadth_ma20_ratio"].shift(3)
    df = df[df["trade_date"] >= start].reset_index(drop=True)
    return df


def _mask_s1(df: pd.DataFrame) -> pd.Series:
    late = df["stage_v2"].isin(["advance", "climax"])
    return ((df["mom10_z"] >= 0.5) & (df["rs20_z"] >= 0.5)
            & (df["vol_ratio_z"] >= 0.5) & (df["ma20_slope"] > 0) & ~late)


def _mask_s2(df: pd.DataFrame) -> pd.Series:
    late = df["stage_v2"].isin(["advance", "climax"])
    return ((df["breadth_chg3"] >= 0.20) & (df["ma20_chg3"] >= 0.15)
            & (df["breadth_up_ratio"] >= 0.55) & (df["mom10_z"] >= 0)
            & (df["member_count"] >= 10) & ~late)


def _mask_s3(df: pd.DataFrame) -> pd.Series:
    upgrade = ((df["prev_v2"].eq("repair") & df["stage_v2"].eq("ferment"))
               | (df["prev_v2"].eq("ferment") & df["stage_v2"].eq("advance")))
    return (upgrade & (df["breadth_up_ratio"] >= 0.50)
            & (df["member_count"] >= 10))


_MASKS = {"S1": _mask_s1, "S2": _mask_s2, "S3": _mask_s3}


def _trigger_value(df: pd.DataFrame, idx: int, candidate: str) -> Dict[str, Any]:
    r = df.iloc[idx]
    if candidate == "S1":
        return {"mom10_z": _py(r["mom10_z"]), "rs20_z": _py(r["rs20_z"]),
                "vol_ratio_z": _py(r["vol_ratio_z"]),
                "ma20_slope": _py(r["ma20_slope"]),
                "stage_v2": str(r["stage_v2"])}
    if candidate == "S2":
        return {"breadth_chg3": _py(r["breadth_chg3"]),
                "ma20_chg3": _py(r["ma20_chg3"]),
                "breadth_up_ratio": _py(r["breadth_up_ratio"]),
                "mom10_z": _py(r["mom10_z"]),
                "stage_v2": str(r["stage_v2"])}
    return {"prev_v2": str(r["prev_v2"]), "stage_v2": str(r["stage_v2"]),
            "breadth_up_ratio": _py(r["breadth_up_ratio"])}


def _cooldown_events(df: pd.DataFrame, mask: pd.Series,
                     candidate: str, cooldown: int = COOLDOWN_DAYS) -> pd.DataFrame:
    """同概念同候选 10 个交易日冷却, 取首次触发日."""
    out: List[Dict[str, Any]] = []
    hit_df = df.assign(_hit=mask.fillna(False))
    for _, g in hit_df.groupby("concept_code", sort=False):
        g = g.sort_values("trade_date")
        last: Optional[int] = None
        for i, (pos, hit) in enumerate(zip(g.index, g["_hit"])):
            if not bool(hit):
                continue
            if last is not None and i - last < cooldown:
                continue
            out.append({
                "trade_date": g.at[pos, "trade_date"],
                "concept_code": g.at[pos, "concept_code"],
                "concept_name": g.at[pos, "entity_name"],
                "event_type": candidate,
                "event_family": "start",
                "trigger_value": _trigger_value(df, pos, candidate),
                "stage": g.at[pos, "stage_v2"],
                "stage_days": int(g.at[pos, "stage_days_v2"])
                if pd.notna(g.at[pos, "stage_days_v2"]) else None,
            })
            last = i
    return pd.DataFrame(out)


def _load_controls(start: str, end: str) -> pd.DataFrame:
    """现成的 E1/E2/E4 事件, 作对照组."""
    rows = execute_query(
        """
        SELECT trade_date, concept_code, concept_name, event_type,
               event_family, trigger_value, stage, stage_days
        FROM rotation_event_label
        WHERE event_version = %s AND event_type IN ('E1', 'E2', 'E4')
          AND trade_date >= %s AND trade_date <= %s
        ORDER BY concept_code, trade_date
        """, (EVENT_VERSION, start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    return df


def build_start_events(start: str = FORMAL_WIN[0],
                       end: str = FORMAL_WIN[1]) -> Dict[str, Any]:
    """构建三个候选与对照组事件."""
    panel = _load_panel(start, end)
    if panel.empty:
        return {"ok": False, "message": "窗口内无面板数据"}
    candidates = {}
    for name, fn in _MASKS.items():
        candidates[name] = _cooldown_events(panel, fn(panel), name)
    controls = _load_controls(start, end)
    return {"ok": True, "panel": panel, "candidates": candidates,
            "controls": controls}


def _lookup(excess: pd.DataFrame, event: pd.Series) -> Optional[float]:
    d, c = event["trade_date"], event["concept_code"]
    if d in excess.index and c in excess.columns:
        v = excess.at[d, c]
        if pd.notna(v):
            return float(v)
    return None


def _window_stats(events: pd.DataFrame, excess: pd.DataFrame,
                  start: str, end: str) -> Dict[str, Any]:
    sub = events[(events["trade_date"] >= start) & (events["trade_date"] <= end)]
    vals = [v for v in (_lookup(excess, r) for _, r in sub.iterrows())
            if v is not None]
    arr = np.asarray(vals) if vals else np.array([])
    return {
        "events": int(len(sub)),
        "with_outcome": int(len(arr)),
        "mean": round(float(arr.mean()), 4) if len(arr) else None,
        "median": round(float(np.median(arr)), 4) if len(arr) else None,
        "positive_share": round(float((arr > 0).mean()), 4) if len(arr) else None,
    }


def _size_stats(events: pd.DataFrame, panel: pd.DataFrame,
                start: str, end: str) -> Dict[str, Any]:
    sub = events[(events["trade_date"] >= start) & (events["trade_date"] <= end)]
    avg_mc = panel.groupby("concept_code")["member_count"].mean()
    counts = sub.groupby("concept_code").size()
    df = pd.DataFrame({"n": counts}).join(avg_mc, how="left")
    corr = None
    if len(df) >= 5 and df["member_count"].nunique() > 1:
        corr = float(df["n"].corr(df["member_count"]))
    buckets = []
    for name, lo, hi in BUCKETS:
        codes = avg_mc[(avg_mc >= lo) & (avg_mc < hi)].index
        b = sub[sub["concept_code"].isin(codes)]
        buckets.append({"bucket": name, "concepts": int(len(codes)),
                        "events": int(len(b))})
    return {
        "size_corr": round(corr, 4) if corr is not None else None,
        "buckets": buckets,
        "every_bucket": all(b["events"] > 0 for b in buckets),
    }


def _event_hash(events: pd.DataFrame) -> str:
    h = hashlib.md5()
    for r in events.sort_values(["trade_date", "concept_code"]).itertuples():
        h.update(f"{r.trade_date}|{r.concept_code}|{r.event_type}".encode("utf-8"))
    return h.hexdigest()


def validate_start_events(start: str = FORMAL_WIN[0],
                          end: str = FORMAL_WIN[1],
                          include_controls: bool = True) -> Dict[str, Any]:
    """双窗校验, 10 日超额为主判定, 5 日只作辅助."""
    built = build_start_events(start, end)
    if not built.get("ok"):
        return built
    panel = built["panel"]
    excess10 = _outcome_panel(start, end)
    close = _load_close((pd.Timestamp(start) - pd.Timedelta(days=45)).strftime("%Y-%m-%d"), end)
    ret5 = close.shift(-5) / close - 1
    excess5 = ret5.sub(ret5.mean(axis=1), axis=0)

    def evaluate(name: str, events: pd.DataFrame, independent: bool) -> Dict[str, Any]:
        if events.empty:
            return {"events": 0, "passed": False, "checks": {"has_events": False}}
        diag = _window_stats(events, excess10, *DIAG_WIN)
        val = _window_stats(events, excess10, *VAL_WIN)
        diag5 = _window_stats(events, excess5, *DIAG_WIN)
        val5 = _window_stats(events, excess5, *VAL_WIN)
        size = _size_stats(events, panel, *FORMAL_WIN)
        h1 = _event_hash(events)
        h2 = _event_hash(build_start_events(start, end)["candidates"].get(name)
                         if name in _MASKS else events)
        checks = {
            "diag_ge_15": diag["with_outcome"] >= 15,
            "val_ge_15": val["with_outcome"] >= 15,
            "diag_mean_pos": diag["mean"] is not None and diag["mean"] > 0,
            "val_mean_pos": val["mean"] is not None and val["mean"] > 0,
            "diag_pos_share": diag["positive_share"] is not None
            and diag["positive_share"] >= 0.55,
            "val_pos_share": val["positive_share"] is not None
            and val["positive_share"] >= 0.55,
            "size_corr": size["size_corr"] is not None
            and abs(size["size_corr"]) < 0.15,
            "every_bucket": size["every_bucket"],
            "independent": independent,
            "reproducible": h1 == h2,
        }
        return {
            "events": int(len(events)),
            "diag": diag,
            "val": val,
            "diag_5d": diag5,
            "val_5d": val5,
            "size": size,
            "checks": checks,
            "passed": all(checks.values()),
            "hash": h1,
        }

    out = {"ok": True, "version": START_VERSION, "param_set": PARAM_SET,
           "start": start, "end": end,
           "diag_window": list(DIAG_WIN), "val_window": list(VAL_WIN),
           "candidates": {}, "controls": {}}
    for name, events in built["candidates"].items():
        independent = not (DEF_FIELDS.get(name, set()) & OUTCOME_FIELDS)
        out["candidates"][name] = evaluate(name, events, independent)
    if include_controls and not built["controls"].empty:
        for name in ("E1", "E2", "E4"):
            sub = built["controls"][built["controls"]["event_type"] == name]
            independent = not (DEF_FIELDS.get(name, set()) & OUTCOME_FIELDS)
            out["controls"][name] = evaluate(name, sub, independent)
    out["note"] = "10 日超额为主判定; 5 日仅辅助; 事件尾部缺结果不计入"
    return out


def save_start_events(events: pd.DataFrame) -> int:
    """写候选事件表 (独立版本, 不被生产读取)."""
    if events.empty:
        return 0
    rows = [
        (
            START_VERSION, PARAM_SET, r.trade_date, r.concept_code,
            r.concept_name, r.event_type, r.event_family,
            Json(r.trigger_value), r.stage, r.stage_days, True,
        )
        for r in events.itertuples(index=False)
    ]
    conn = get_connection()
    try:
        with conn.cursor() as cursor:
            execute_values(cursor, _INSERT_SQL, rows, page_size=500)
        conn.commit()
    finally:
        conn.close()
    return len(rows)


def _merge_candidates(built: Dict[str, Any]) -> pd.DataFrame:
    frames = [v for v in built["candidates"].values() if not v.empty]
    return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()
