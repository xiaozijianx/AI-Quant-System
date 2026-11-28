# -*- coding: utf-8 -*-
"""M1 概念统一快照: 优化强度分 + RRG 趋势状态 + 统一综合分.

只更新 trade_concept_rotation_daily 的新增字段, 不改旧 score/composite_score/phase,
保证旧概念轮动页、天梯排序在 M1 阶段不受影响。
"""
from __future__ import annotations

import json
import math
import threading
import time
import traceback
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd
from psycopg2.extras import Json, execute_values

from services.rotation.rotation_core import (
    build_market_benchmark,
    concept_index_table,
    execute_query,
    get_connection,
)
from services.rotation.table_router import rotation_table, state_write_table

from .compute import _pct_rank, get_concept_dates
from .store import load_timeline

SNAPSHOT_VERSION = "m2_civ1"  # 统一分 v2: 全部基于修正概念指数 L1
DATA_DIR = Path(__file__).resolve().parent.parent.parent / "data"
STATUS_FILE = DATA_DIR / "concept_snapshot_status.json"

# 强度因子权重 (VOL 从旧 0.5/2.5 降到 0.15, 降低与动量的共线影响)
_STRENGTH_WEIGHTS = {
    "mom10": 0.25,
    "mom20": 0.20,
    "mom60": 0.15,
    "rs20": 0.15,
    "rs60": 0.10,
    "vol": 0.15,
}
# 统一分权重 (M2: 广度可用时纳入; 缺失时回退 M1 的热度+龙头)
_TREND_WEIGHTS = {"strength": 0.60, "trend_state": 0.40}
_SENTIMENT_WEIGHTS_WITH_BREADTH = {"heat": 0.50, "breadth": 0.30, "leader": 0.20}
_SENTIMENT_WEIGHTS_NO_BREADTH = {"heat": 0.70, "leader": 0.30}
_UNIFIED_WEIGHTS = {"trend": 0.55, "sentiment": 0.45, "risk": 0.10}


# ============================================================
# 数据加载
# ============================================================

def _load_index_panel(end_date: str) -> Dict[str, pd.DataFrame]:
    rows = execute_query(
        f"""
        SELECT trade_date, concept_code, close_idx, total_amount
        FROM {concept_index_table()}
        WHERE trade_date <= %s AND close_idx > 0
        ORDER BY concept_code, trade_date ASC
        """,
        (end_date,),
    )
    if not rows:
        return {}
    df = pd.DataFrame(rows)
    df["trade_date"] = pd.to_datetime(df["trade_date"])
    df["close_idx"] = pd.to_numeric(df["close_idx"], errors="coerce")
    df["total_amount"] = pd.to_numeric(df["total_amount"], errors="coerce")
    panel: Dict[str, pd.DataFrame] = {}
    for code, g in df.groupby("concept_code"):
        g = g.set_index("trade_date").sort_index()
        g = g.rename(columns={"close_idx": "close", "total_amount": "amount"})
        panel[str(code)] = g[["close", "amount"]]
    return panel


def _load_rotation_rows(dates: List[str]) -> List[Dict[str, Any]]:
    if not dates:
        return []
    return execute_query(
        f"""
        SELECT trade_date, concept_code, concept_name, member_count,
               score, composite_score, phase
        FROM {rotation_table()}
        WHERE trade_date IN %s
        ORDER BY trade_date ASC, composite_rank ASC
        """,
        (tuple(dates),),
    )


# ============================================================
# 因子与 RRG
# ============================================================

def _winsorized_z(s: pd.Series) -> pd.Series:
    s = pd.to_numeric(s, errors="coerce")
    if s.notna().sum() < 2:
        return pd.Series(0.0, index=s.index)
    lo, hi = s.quantile(0.025), s.quantile(0.975)
    s = s.clip(lo, hi)
    sd = s.std()
    if sd == 0 or pd.isna(sd):
        return pd.Series(0.0, index=s.index)
    return (s - s.mean()) / sd


def _factor_frame(df: pd.DataFrame, bench_close: pd.Series) -> pd.DataFrame:
    close = df["close"]
    amount = df["amount"]
    b = bench_close.reindex(close.index)
    out = pd.DataFrame(index=close.index)
    out["mom10"] = close.pct_change(10)
    out["mom20"] = close.pct_change(20)
    out["mom60"] = close.pct_change(60)
    out["rs20"] = close.pct_change(20) - b.pct_change(20)
    out["rs60"] = close.pct_change(60) - b.pct_change(60)
    out["vol"] = amount.rolling(5).mean() / amount.rolling(20).mean()

    rs = close / b
    ratio_raw = 100.0 * rs / rs.rolling(60).mean()
    mom_raw = 100.0 * ratio_raw / ratio_raw.rolling(20).mean()
    out["rrg_ratio"] = ratio_raw.rolling(5).mean()
    out["rrg_momentum"] = mom_raw.rolling(5).mean()
    out["ma60"] = close.rolling(60).mean()
    out["close"] = close
    # MA60 不足时 trend_filter 记为缺失, 不能记成 False
    out["trend_filter"] = close.gt(out["ma60"]).where(out["ma60"].notna(), np.nan)
    return out


def _trend_state(ratio: Optional[float], momentum: Optional[float]) -> Optional[str]:
    if ratio is None or momentum is None or pd.isna(ratio) or pd.isna(momentum):
        return None
    if ratio >= 100 and momentum >= 100:
        return "leading"
    if ratio >= 100 and momentum < 100:
        return "weakening"
    if ratio < 100 and momentum >= 100:
        return "improving"
    return "lagging"


def _rank(series: pd.Series) -> pd.Series:
    return series.rank(ascending=False, method="min")


def _safe_float(v: Any) -> Optional[float]:
    """NaN/Inf/None 统一转 None, 保证 JSONB 合法."""
    if v is None:
        return None
    try:
        x = float(v)
    except Exception:
        return None
    if math.isnan(x) or math.isinf(x):
        return None
    return x


def _round(v: Any, digits: int = 4) -> Optional[float]:
    x = _safe_float(v)
    return round(x, digits) if x is not None else None


# ============================================================
# 计算
# ============================================================

def compute_snapshot(dates: List[str]) -> List[Dict[str, Any]]:
    dates = sorted(str(d) for d in dates)
    if not dates:
        return []
    end_date = dates[-1]
    panel = _load_index_panel(end_date)
    if not panel:
        return []
    bench = build_market_benchmark(panel)
    if bench.empty:
        return []
    bench_close = bench["close"]

    rotation_rows = _load_rotation_rows(dates)
    if not rotation_rows:
        return []
    rotation_by_date: Dict[str, Dict[str, Dict[str, Any]]] = defaultdict(dict)
    for r in rotation_rows:
        rotation_by_date[str(r["trade_date"])][str(r["concept_code"])] = r

    state_rows = load_timeline(dates)
    state_by: Dict[tuple, Dict[str, Any]] = {}
    for r in state_rows:
        state_by[(str(r["trade_date"]), str(r["entity_key"]))] = r

    target_set = set(dates)
    records: List[Dict[str, Any]] = []
    for code, df in panel.items():
        if df.empty or len(df) < 25:
            continue
        f = _factor_frame(df, bench_close)
        sub = f.reindex(pd.to_datetime(dates))
        for d, row in sub.iterrows():
            dkey = d.strftime("%Y-%m-%d")
            if dkey not in target_set:
                continue
            rot = rotation_by_date.get(dkey, {}).get(code)
            if not rot:
                continue
            records.append({
                "trade_date": dkey,
                "concept_code": code,
                "concept_name": rot.get("concept_name") or code,
                "member_count": int(rot.get("member_count") or 0),
                "legacy_composite_score": float(rot["composite_score"]) if rot.get("composite_score") is not None else None,
                "mom10": row.get("mom10"),
                "mom20": row.get("mom20"),
                "mom60": row.get("mom60"),
                "rs20": row.get("rs20"),
                "rs60": row.get("rs60"),
                "vol": row.get("vol"),
                "rrg_ratio": row.get("rrg_ratio"),
                "rrg_momentum": row.get("rrg_momentum"),
                "trend_filter": (bool(row["trend_filter"])
                                 if not pd.isna(row.get("trend_filter", np.nan)) else None),
            })

    by_date: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for x in records:
        by_date[x["trade_date"]].append(x)

    out: List[Dict[str, Any]] = []
    for dkey in dates:
        rows = by_date.get(dkey, [])
        if not rows:
            continue
        df = pd.DataFrame(rows)
        # 强度因子: 缩尾 z + 加权
        for f in _STRENGTH_WEIGHTS:
            df[f"z_{f}"] = _winsorized_z(df[f])
        df["strength_raw"] = sum(df[f"z_{f}"] * w for f, w in _STRENGTH_WEIGHTS.items())
        df["strength_pct"] = _pct_rank(df["strength_raw"].tolist())
        df["strength_pct"] = [x * 100 if x is not None else None for x in df["strength_pct"]]

        # RRG 状态分
        df["trend_raw"] = (0.60 * (df["rrg_ratio"] - 100) + 0.40 * (df["rrg_momentum"] - 100))
        trend_vals = [None if pd.isna(x) else float(x) for x in df["trend_raw"].tolist()]
        df["trend_state_pct"] = [x * 100 if x is not None else None
                                 for x in _pct_rank(trend_vals)]
        df["trend_state"] = [
            _trend_state(r["rrg_ratio"], r["rrg_momentum"]) for _, r in df.iterrows()
        ]

        # 情绪分: 热度 + 龙头 (M1 暂无广度)
        heat = []
        leader = []
        crowding = []
        breadth_vals = []
        breadth_up = []
        breadth_ma = []
        breadth_cov = []
        state_ok = []
        for _, r in df.iterrows():
            st = state_by.get((dkey, str(r["concept_code"])))
            if st and st.get("sentiment_score") is not None:
                heat.append(float(st["sentiment_score"]) * 100)
                state_ok.append(True)
            else:
                heat.append(None)
                state_ok.append(False)
            if st and st.get("highest_board") is not None:
                leader.append(float(st["highest_board"]))
            else:
                leader.append(None)
            crowding.append(float(st["crowding_pct"]) if st and st.get("crowding_pct") is not None else None)
            up = _safe_float(st.get("breadth_up_ratio")) if st else None
            ma = _safe_float(st.get("breadth_ma20_ratio")) if st else None
            cov = _safe_float(st.get("breadth_coverage")) if st else None
            breadth_vals.append(0.5 * up + 0.5 * ma
                                if up is not None and ma is not None and cov is not None and cov >= 0.6
                                else None)
            breadth_up.append(up)
            breadth_ma.append(ma)
            breadth_cov.append(cov)
        df["heat_pct"] = heat
        df["breadth_up_ratio"] = breadth_up
        df["breadth_ma20_ratio"] = breadth_ma
        df["breadth_coverage"] = breadth_cov
        df["leader_raw"] = leader
        df["leader_pct"] = [x * 100 if x is not None else None
                            for x in _pct_rank(df["leader_raw"].tolist())]
        df["crowding_pct"] = crowding
        df["breadth_raw"] = breadth_vals
        df["breadth_pct"] = [x * 100 if x is not None else None
                             for x in _pct_rank(breadth_vals)]

        for idx, r in df.iterrows():
            strength_pct = _safe_float(r["strength_pct"])
            trend_pct = _safe_float(r["trend_state_pct"])
            if strength_pct is not None and trend_pct is not None:
                trend_score = (_TREND_WEIGHTS["strength"] * strength_pct
                               + _TREND_WEIGHTS["trend_state"] * trend_pct)
            elif strength_pct is not None:
                trend_score = strength_pct
            elif trend_pct is not None:
                trend_score = trend_pct
            else:
                trend_score = None

            heat_pct = _safe_float(r["heat_pct"])
            leader_pct = _safe_float(r["leader_pct"])
            breadth_pct = _safe_float(r["breadth_pct"])
            use_breadth = breadth_pct is not None
            weights = (_SENTIMENT_WEIGHTS_WITH_BREADTH if use_breadth
                       else _SENTIMENT_WEIGHTS_NO_BREADTH)
            comps = {"heat": heat_pct, "breadth": breadth_pct, "leader": leader_pct}
            avail = [(v, weights[k]) for k, v in comps.items()
                     if k in weights and v is not None]
            if avail:
                sentiment_score = sum(v * w for v, w in avail) / sum(w for _, w in avail)
            else:
                sentiment_score = None

            crowding_pct = _safe_float(r["crowding_pct"])
            if trend_score is not None and sentiment_score is not None:
                risk_penalty = (_UNIFIED_WEIGHTS["risk"] * (crowding_pct * 100)
                                if crowding_pct is not None else 0.0)
                unified = (_UNIFIED_WEIGHTS["trend"] * trend_score
                           + _UNIFIED_WEIGHTS["sentiment"] * sentiment_score
                           - risk_penalty)
                unified = max(0.0, min(100.0, unified))
            else:
                unified = None

            detail = {
                "version": SNAPSHOT_VERSION,
                "weights": {
                    "trend": _UNIFIED_WEIGHTS["trend"],
                    "sentiment": _UNIFIED_WEIGHTS["sentiment"],
                    "risk": _UNIFIED_WEIGHTS["risk"],
                    "sentiment_heat": weights.get("heat"),
                    "sentiment_breadth": weights.get("breadth"),
                    "sentiment_leader": weights.get("leader"),
                    "breadth_used": use_breadth,
                },
                "components": {
                    "strength_pct": strength_pct,
                    "trend_state_pct": trend_pct,
                    "trend_score": trend_score,
                    "heat_pct": heat_pct,
                    "breadth_pct": breadth_pct,
                    "breadth_up_ratio": _safe_float(r["breadth_up_ratio"]),
                    "breadth_ma20_ratio": _safe_float(r["breadth_ma20_ratio"]),
                    "breadth_coverage": _safe_float(r["breadth_coverage"]),
                    "leader_pct": leader_pct,
                    "sentiment_score": sentiment_score,
                },
                "availability": {
                    "rrg": trend_pct is not None,
                    "state": bool(state_ok[idx]),
                    "breadth": use_breadth,
                    "mom60": not pd.isna(r["mom60"]),
                    "mom20": not pd.isna(r["mom20"]),
                    "vol": not pd.isna(r["vol"]),
                    "trend_filter": not pd.isna(r["trend_filter"]),
                    "m2_note": ("广度可用, Sentiment=热度+广度+龙头"
                                if use_breadth else
                                "广度缺失, Sentiment 回退为热度+龙头"),
                },
            }
            trend_filter = r["trend_filter"]
            out.append({
                "trade_date": dkey,
                "concept_code": str(r["concept_code"]),
                "strength_score": _round(r["strength_raw"], 6),
                "strength_pct": _round(strength_pct, 4),
                "rrg_ratio": _round(r["rrg_ratio"], 4),
                "rrg_momentum": _round(r["rrg_momentum"], 4),
                # 趋势状态缺失时写 NULL, 避免 pandas 的 NaN 落成字符串 'NaN'
                "trend_state": (None if pd.isna(r["trend_state"]) else r["trend_state"]),
                "trend_state_pct": _round(trend_pct, 4),
                "trend_filter": (None if pd.isna(trend_filter) else bool(trend_filter)),
                "trend_score": _round(trend_score, 4),
                "unified_score": _round(unified, 4),
                "unified_rank": None,
                "legacy_composite_score": _safe_float(r["legacy_composite_score"]),
                "snapshot_version": SNAPSHOT_VERSION,
                "snapshot_detail": detail,
            })

        # 统一排名
        scored = [x for x in out if x["trade_date"] == dkey and x["unified_score"] is not None]
        scored.sort(key=lambda x: x["unified_score"], reverse=True)
        for i, x in enumerate(scored, start=1):
            x["unified_rank"] = i

    return out


# ============================================================
# 写入
# ============================================================

_UPDATE_SQL = """
UPDATE trade_concept_rotation_daily AS t SET
    strength_score = v.strength_score,
    strength_pct = v.strength_pct,
    rrg_ratio = v.rrg_ratio,
    rrg_momentum = v.rrg_momentum,
    trend_state = v.trend_state,
    trend_state_pct = v.trend_state_pct,
    trend_filter = v.trend_filter,
    trend_score = v.trend_score,
    unified_score = v.unified_score,
    unified_rank = v.unified_rank,
    legacy_composite_score = v.legacy_composite_score,
    snapshot_version = v.snapshot_version,
    snapshot_detail = v.snapshot_detail,
    snapshot_updated_at = NOW()
FROM (VALUES %s) AS v(
    trade_date, concept_code, strength_score, strength_pct, rrg_ratio, rrg_momentum,
    trend_state, trend_state_pct, trend_filter, trend_score, unified_score, unified_rank,
    legacy_composite_score, snapshot_version, snapshot_detail
)
WHERE t.trade_date = v.trade_date AND t.concept_code = v.concept_code
"""

_TEMPLATE = (
    "(%s::date, %s::varchar, %s::numeric, %s::numeric, %s::numeric, %s::numeric, "
    "%s::varchar, %s::numeric, %s::boolean, %s::numeric, %s::numeric, %s::integer, "
    "%s::numeric, %s::varchar, %s::jsonb)"
)

# 快照写入趋势状态后, 回写状态表的 trend_missing 标记,
# 保证状态层"先算状态、后算快照"的顺序不会留下永久失真的质量标记
_REFRESH_DQ_SQL = """
UPDATE trade_rotation_state_daily AS s
SET data_quality = jsonb_set(COALESCE(s.data_quality, '{}'::jsonb),
                             '{trend_missing}',
                             to_jsonb(r.trend_state IS NULL))
FROM trade_concept_rotation_daily AS r
WHERE s.trade_date = r.trade_date
  AND s.entity_key = r.concept_code
  AND s.entity_type = 'concept'
  AND r.trade_date = %s
"""


def save_snapshot(rows: List[Dict[str, Any]]) -> int:
    if not rows:
        return 0
    by_date: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in rows:
        by_date[r["trade_date"]].append(r)
    conn = get_connection()
    cursor = conn.cursor()
    try:
        total = 0
        for dkey, items in by_date.items():
            values = [(
                r["trade_date"], r["concept_code"], r["strength_score"], r["strength_pct"],
                r["rrg_ratio"], r["rrg_momentum"], r["trend_state"], r["trend_state_pct"],
                r["trend_filter"], r["trend_score"], r["unified_score"], r["unified_rank"],
                r["legacy_composite_score"], r["snapshot_version"], Json(r["snapshot_detail"]),
            ) for r in items]
            update_sql = _UPDATE_SQL.replace("trade_concept_rotation_daily",
                                             rotation_table())
            execute_values(cursor, update_sql, values, template=_TEMPLATE)
            # 同步刷新状态表的质量标记, 使 trend_missing 与真实趋势状态一致
            refresh_sql = _REFRESH_DQ_SQL \
                .replace("trade_rotation_state_daily", state_write_table()) \
                .replace("trade_concept_rotation_daily", rotation_table())
            cursor.execute(refresh_sql, (dkey,))
            total += len(values)
        conn.commit()
        return total
    finally:
        cursor.close()
        conn.close()


# ============================================================
# 后台任务
# ============================================================

def _atomic_write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{datetime.now().strftime('%H%M%S')}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    for _ in range(5):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            time.sleep(0.02)
    path.write_text(tmp.read_text(encoding="utf-8"), encoding="utf-8")
    tmp.unlink(missing_ok=True)


class ConceptSnapshotWorker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running = False
        self._job_type: Optional[str] = None
        self._progress = 0
        self._total = 0
        self._last_status = "idle"
        self._message = "暂无统一快照, 请点击重建"

    def _status(self) -> dict:
        with self._lock:
            return {
                "running": self._running,
                "job_type": self._job_type,
                "progress": self._progress,
                "total": self._total,
                "last_status": self._last_status,
                "message": self._message,
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            }

    def _write(self) -> None:
        _atomic_write(STATUS_FILE, self._status())

    def _set(self, **kwargs) -> None:
        with self._lock:
            for k, v in kwargs.items():
                setattr(self, f"_{k}", v)
        self._write()

    def get_status(self) -> dict:
        if not STATUS_FILE.exists():
            return self._status()
        try:
            return json.loads(STATUS_FILE.read_text(encoding="utf-8"))
        except Exception:
            return self._status()

    def _run(self, dates: List[str]) -> None:
        try:
            rows = compute_snapshot(dates)
            by_date: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
            for r in rows:
                by_date[r["trade_date"]].append(r)
            for i, d in enumerate(dates, start=1):
                save_snapshot(by_date.get(d, []))
                self._set(progress=i, message=f"{d} 快照完成 ({i}/{len(dates)})")
            self._set(running=False, last_status="success",
                      message=f"统一快照完成, 共 {len(dates)} 个交易日")
        except Exception as e:
            traceback.print_exc()
            self._set(running=False, last_status="error", message=f"快照计算失败: {e}")

    def start_rebuild(self, days: int = 20, end_date: Optional[str] = None) -> dict:
        with self._lock:
            if self._running:
                return {"ok": False, "error": "已有快照任务在运行, 请等待完成"}
            self._running = True
        dates = get_concept_dates(days=days, end_date=end_date)
        if not dates:
            self._set(running=False, last_status="error", message="概念轮动表暂无数据")
            return {"ok": False, "error": "概念轮动表暂无数据"}
        self._set(job_type="rebuild", progress=0, total=len(dates),
                  last_status="running", message=f"开始重建统一快照 {dates[0]} ~ {dates[-1]} 共 {len(dates)} 日")
        t = threading.Thread(target=self._run, args=(dates,), daemon=True)
        t.start()
        return {"ok": True, "message": f"已启动统一快照重建, 共 {len(dates)} 个交易日"}

    def start_refresh(self, trade_date: Optional[str] = None) -> dict:
        dates = get_concept_dates(days=1, end_date=trade_date)
        if not dates:
            return {"ok": False, "error": "未找到可计算的概念轮动日期"}
        d = dates[-1]
        with self._lock:
            if self._running:
                return {"ok": False, "error": "已有快照任务在运行"}
            self._running = True
        self._set(job_type="refresh", progress=0, total=1,
                  last_status="running", message=f"开始刷新统一快照 {d}")
        t = threading.Thread(target=self._run, args=([d],), daemon=True)
        t.start()
        return {"ok": True, "message": f"已启动统一快照刷新: {d}"}


SNAPSHOT_WORKER = ConceptSnapshotWorker()
