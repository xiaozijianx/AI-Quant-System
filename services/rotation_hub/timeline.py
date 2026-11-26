# -*- coding: utf-8 -*-
"""轮动中心时间线: 概念强度矩阵 + 概念生命周期矩阵."""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

import pandas as pd

from services.rotation.rotation_core import execute_query
from services.rotation.rotation_store import CONCEPT_STORE
from services.rotation.table_router import rotation_table
from services.rotation_state.model import STAGE_LABELS, STAGE_PRIORITY
from services.rotation_state.stage_hmm import STAGE_KEYS as _HMM_KEYS
from services.rotation_state.stage_hmm import STAGE_LABELS as _HMM_LABELS
from services.rotation_state.state_roles import PROJECTION_11_TO_6
from services.rotation_state.versions import HMM_VERSION, is_hmm
from services.rotation_state.store import (
    get_available_dates,
    load_snapshot,
    load_timeline,
)

from .day_strength import attach as attach_day_strength
from .burst_quality import attach as attach_burst_quality
from .state_label import attach_stage_label
from .structure import load_day as load_structure_day
from .structure import load_panel as load_structure_panel
from .utils import (
    f,
    i,
    merge_state_into_rotation,
    normalize_rotation,
    normalize_state,
    rank_pct,
    stage_priority,
)

HMM_MAIN = is_hmm()
HMM_LABELS = {_HMM_KEYS[k]: _HMM_LABELS[k] for k in _HMM_KEYS}


def _universe_counts(dates: List[str]) -> Dict[str, int]:
    if not dates:
        return {}
    rows = execute_query(
        f"""
        SELECT trade_date, COUNT(*) AS n
        FROM {rotation_table()}
        WHERE trade_date IN %s
        GROUP BY trade_date
        """,
        (tuple(dates),),
    )
    return {str(r["trade_date"]): int(r["n"]) for r in rows}


def _hmm_state_map(dates: List[str]) -> Dict[tuple, Dict[str, Any]]:
    """读取 11 档状态: 主口径切到 hmm11 时, 矩阵阶段取状态表的 hmm11 版本."""
    if not dates or not HMM_MAIN:
        return {}
    rows = execute_query(
        """
        SELECT trade_date::text AS d, entity_key AS concept_code,
               stage, stage_days, stage_label
        FROM trade_rotation_state_stage_v2
        WHERE state_version = %s AND entity_type = 'concept'
          AND trade_date IN %s
        """,
        (HMM_VERSION, tuple(dates)),
    )
    return {(str(r["d"])[:10], str(r["concept_code"])): r for r in rows}


def _apply_hmm(item: Dict[str, Any], row: Optional[Dict[str, Any]]) -> None:
    """用 11 档覆盖阶段字段; 档名/样式/排序都按 11 档给."""
    if not row:
        return
    stage = str(row.get("stage") or "unknown")
    item["stage"] = stage
    item["stage_label"] = HMM_LABELS.get(stage, stage)
    item["stage_class"] = "stage-" + PROJECTION_11_TO_6.get(stage, stage)
    item["stage_days"] = i(row.get("stage_days"))


def _b1_state_map(dates: List[str]) -> Dict[tuple, Dict[str, Any]]:
    """读取 B1 状态: 生命周期/强度视图的阶段统一取 B1 的结构轴."""
    if not dates:
        return {}
    rows = execute_query(
        """
        SELECT trade_date::text AS d, entity_key AS concept_code,
               state_b1, structure, state_b1_pending, days
        FROM trade_rotation_state_b1
        WHERE state_version = 'state_b1' AND entity_type = 'concept'
          AND trade_date IN %s
        """, (tuple(dates),))
    return {(str(r["d"])[:10], str(r["concept_code"])): r for r in rows}


def _apply_b1(item: Dict[str, Any], row: Optional[Dict[str, Any]]) -> None:
    """把 B1 结构覆盖到旧状态字段, 并附带复合标签供页面展示."""
    if not row:
        return
    structure = row.get("structure")
    if structure and structure != "unknown":
        item["stage"] = structure
        item["stage_label"] = STAGE_LABELS.get(str(structure), str(structure))
        item["stage_class"] = "stage-" + str(structure)
    elif structure == "unknown":
        # 未判断结构沿用灰色兜底, 不新增第 7 种图例
        item["stage"] = "unknown"
        item["stage_label"] = "未判断"
        item["stage_class"] = "stage-na"
    state_b1 = row.get("state_b1")
    if state_b1:
        item["state_b1"] = state_b1
        item["state_b1_label"] = STAGE_LABELS.get(str(state_b1), str(state_b1))
    item["state_b1_pending"] = row.get("state_b1_pending")
    item["state_b1_days"] = row.get("days")


def _rotation_rows(trade_date: str, limit: Optional[int] = None) -> List[Dict[str, Any]]:
    sql = f"""
        SELECT trade_date, concept_code, concept_name, source_prefix, member_count,
               rank, composite_rank, score, composite_score, phase,
               strength_score, strength_pct, rrg_ratio, rrg_momentum,
               trend_state, trend_state_pct, trend_filter, trend_score,
               unified_score, unified_rank, legacy_composite_score, snapshot_version
        FROM {rotation_table()}
        WHERE trade_date = %s
        ORDER BY COALESCE(unified_rank, composite_rank) ASC
    """
    params: List[Any] = [trade_date]
    if limit:
        sql += " LIMIT %s"
        params.append(limit)
    return execute_query(sql, tuple(params))


def build_concept_strength(days: int = 20,
                           end_date: Optional[str] = None) -> Dict[str, Any]:
    dates = sorted(CONCEPT_STORE.get_available_dates(days=days, end_date=end_date))
    if not dates:
        return {"ok": True, "view": "concept-strength", "has_data": False,
                "dates": [], "ranks": [], "cells": [], "table": [],
                "message": "所选区间暂无概念轮动数据"}

    # 每日 Top 25: 排名 × 日期 热力图
    rows = execute_query(
        f"""
        SELECT {CONCEPT_STORE._select_columns()}
        FROM {rotation_table()}
        WHERE trade_date IN %s
          AND COALESCE(unified_rank, composite_rank) <= 25
        ORDER BY trade_date ASC, COALESCE(unified_rank, composite_rank) ASC
        """,
        (tuple(dates),),
    )
    # 固定 cohort: 最后交易日 Top 25 的完整历史, 供状态轨迹矩阵
    cohort_rows = execute_query(
        f"""
        SELECT concept_code FROM {rotation_table()}
        WHERE trade_date = %s
          AND COALESCE(unified_rank, composite_rank) <= 25
        ORDER BY COALESCE(unified_rank, composite_rank) ASC
        """, (dates[-1],))
    cohort_codes = [str(r["concept_code"]) for r in cohort_rows]
    cohort_raw = []
    if cohort_codes:
        cohort_raw = execute_query(
            f"""
            SELECT {CONCEPT_STORE._select_columns()}
            FROM {rotation_table()}
            WHERE trade_date IN %s AND concept_code IN %s
            ORDER BY trade_date ASC, COALESCE(unified_rank, composite_rank) ASC
            """,
            (tuple(dates), tuple(cohort_codes)),
        )
    if not rows:
        return {"ok": True, "view": "concept-strength", "has_data": False,
                "dates": dates, "ranks": [], "cells": [], "table": [],
                "message": "统一快照尚未生成, 请先重建统一快照"}

    universe = _universe_counts(dates)
    # 矩阵单元格的涨停结构统一取 E(t) 重建口径
    sp = load_structure_panel(min(dates), max(dates))
    struct_map = ({(r.trade_date, str(r.concept_code)): r
                   for r in sp.itertuples(index=False)}
                  if not sp.empty else {})
    state_map = {}
    timeline_by_date: Dict[str, List[Dict[str, Any]]] = {}
    for r in load_timeline(dates):
        timeline_by_date.setdefault(str(r["trade_date"])[:10], []).append(r)
    for d, state_rows in timeline_by_date.items():
        for r in attach_stage_label(state_rows, d):
            state_map[(str(r["trade_date"])[:10], str(r["entity_key"]))] = normalize_state(r)
    # 阶段统一取 B1 的结构轴: 旧 7 类状态含"启动", 与 B1 的 6 类结构不一致
    b1_map = _b1_state_map(dates)
    # 主口径切到 11 档时, 后面的 _apply_hmm 会覆盖 B1 覆盖过的字段
    hmm_map = _hmm_state_map(dates)

    def make_cell(row: Dict[str, Any]) -> Dict[str, Any]:
        d = str(row["trade_date"])
        nr = normalize_rotation(row)
        code = str(row["concept_code"])
        st = state_map.get((d, code)) or {}
        s_row = struct_map.get((d, code))
        rk = nr.get("unified_rank") or nr.get("composite_rank")
        cell = {
            "date": d,
            "rank": rk,
            "concept_code": code,
            "concept_name": nr.get("concept_name"),
            "source_prefix": nr.get("source_prefix", ""),
            "score": nr.get("unified_score"),
            "composite_score": nr.get("legacy_composite_score"),
            "unified_score": nr.get("unified_score"),
            "legacy_composite_score": nr.get("legacy_composite_score"),
            "strength_score": nr.get("strength_score"),
            "strength_pct": nr.get("strength_pct"),
            "rrg_ratio": nr.get("rrg_ratio"),
            "rrg_momentum": nr.get("rrg_momentum"),
            "trend_state": nr.get("trend_state"),
            "trend_state_label": nr.get("trend_state_label"),
            "trend_state_class": nr.get("trend_state_class"),
            "trend_state_pct": nr.get("trend_state_pct"),
            "trend_filter": nr.get("trend_filter"),
            "trend_score": nr.get("trend_score"),
            "phase": nr.get("phase"),
            "member_count": nr.get("member_count"),
            "universe_count": universe.get(d),
            "rank_pct": round((rank_pct(rk, universe.get(d) or 0) or 0) * 100, 1),
            "stage": st.get("stage"),
            "stage_label": st.get("stage_label") or "-",
            "stage_class": st.get("stage_class") or "stage-na",
            "limit_up_count": (int(s_row.limit_up_count) if s_row
                               else st.get("limit_up_count", 0)),
            "highest_board": (int(s_row.highest_board) if s_row
                              else st.get("highest_board", 0)),
        }
        _apply_b1(cell, b1_map.get((d, code)))
        _apply_hmm(cell, hmm_map.get((d, code)))
        return cell

    cells = [make_cell(row) for row in rows]
    cohort_cells = [make_cell(row) for row in cohort_raw]

    ranks = sorted({c["rank"] for c in cells if c["rank"]})
    latest = dates[-1]
    rotation = _rotation_rows(latest, limit=30)
    state = {str(r["entity_key"]): r for r in load_snapshot(latest)}
    table = [
        merge_state_into_rotation(r, state.get(str(r["concept_code"])))
        for r in rotation
    ]
    # 强度页需要"当日爆发"这一维度, 复用概览同一口径, 不另算一套
    # 结构按 E(t) 重建: 用结构表覆盖状态表计数, 保证与信号表一致
    struct_day = load_structure_day(latest)
    for r in table:
        s_row = struct_day.get(str(r.get("concept_code")))
        if not s_row:
            continue
        r["limit_up_count"] = s_row["limit_up_count"]
        r["new_first_board"] = s_row["new_first_board"]
        r["lianban_count"] = s_row["lianban_count"]
        r["highest_board"] = s_row["highest_board"]
        r["prev_limit_up_count"] = s_row["prev_limit_up_count"]
        r["promotion_rate"] = s_row["promotion_rate"]
        r["break_count"] = s_row["break_count"]
        r["leader_name"] = s_row["leader_name"]
        r["leader_board"] = s_row["leader_board"]
    attach_day_strength(table)
    attach_burst_quality(table, latest)
    # 最新日表格的阶段也切到 B1 结构轴
    for r in table:
        _apply_b1(r, b1_map.get((latest, str(r.get("concept_code")))))
        _apply_hmm(r, hmm_map.get((latest, str(r.get("concept_code")))))
    latest_universe = universe.get(latest) or len(rotation)
    for r in table:
        rk = r.get("unified_rank") or r.get("composite_rank")
        r["rank_pct"] = round((rank_pct(rk, latest_universe) or 0) * 100, 1)

    return {
        "ok": True,
        "view": "concept-strength",
        "has_data": True,
        "date": latest,
        "dates": dates,
        "ranks": ranks,
        "cells": cells,
        "cohort_cells": cohort_cells,
        "cohort_codes": cohort_codes,
        "table": table,
        "universe": universe,
    }


def build_concept_sentiment(days: int = 20,
                            end_date: Optional[str] = None) -> Dict[str, Any]:
    dates = get_available_dates(days=days, end_date=end_date)
    if not dates:
        return {"ok": True, "view": "concept-sentiment", "has_data": False,
                "dates": [], "concepts": [], "cells": [], "scatter": [], "table": [],
                "message": "状态表暂无数据, 请先点击“重建状态”"}

    latest = dates[-1]
    # 阶段统一取 B1 的结构轴, 避免生命周期页继续使用旧 7 类状态
    b1_map = _b1_state_map(dates)
    # 结构列统一取 E(t) 重建口径
    struct_day = load_structure_day(latest)
    snapshot = attach_stage_label(load_snapshot(latest), latest)
    for r in snapshot:
        _apply_b1(r, b1_map.get((latest, str(r["entity_key"]))))
    rotation = _rotation_rows(latest)
    rotation_by_code = {str(r["concept_code"]): r for r in rotation}
    universe = len(rotation)

    def _lu(code: str, fallback: int) -> int:
        s_row = struct_day.get(str(code))
        return s_row["limit_up_count"] if s_row else fallback

    def _fill_struct(item: Dict[str, Any], code: Any) -> None:
        s_row = struct_day.get(str(code))
        if not s_row:
            return
        item["limit_up_count"] = s_row["limit_up_count"]
        item["new_first_board"] = s_row["new_first_board"]
        item["lianban_count"] = s_row["lianban_count"]
        item["highest_board"] = s_row["highest_board"]
        item["promotion_rate"] = s_row["promotion_rate"]
        item["promotion_pct"] = (None if s_row["promotion_rate"] is None
                                 else round(s_row["promotion_rate"] * 100, 1))
        item["break_count"] = s_row["break_count"]
        item["leader_name"] = s_row["leader_name"]
        item["leader_board"] = s_row["leader_board"]

    # 选入矩阵的概念: 阶段优先 + 情绪分
    ordered = sorted(
        [r for r in snapshot if str(r["entity_key"]) in rotation_by_code],
        key=lambda r: (stage_priority(r.get("stage") or ""),
                       f(r.get("sentiment_score")) or 0,
                       _lu(r.get("entity_key"), i(r.get("limit_up_count"))),
                       r.get("entity_name") or ""),
        reverse=True,
    )
    selected = ordered[:20]
    selected_codes = {str(r["entity_key"]) for r in selected}

    concepts = [
        merge_state_into_rotation(rotation_by_code[str(r["entity_key"])], r)
        for r in selected
    ]
    for c in concepts:
        c["rank_pct"] = round((rank_pct(c["composite_rank"], universe) or 0) * 100, 1)
        _fill_struct(c, c.get("concept_code"))
        _apply_b1(c, b1_map.get((latest, str(c.get("concept_code")))))

    timeline_rows = load_timeline(dates)
    # 生命周期单元格跨多日: 按 (日期, 概念) 取结构, 不能拿最新日覆盖历史
    sp_hist = load_structure_panel(min(dates), max(dates))
    hist_map = ({(r.trade_date, str(r.concept_code)): r
                 for r in sp_hist.itertuples(index=False)}
                if not sp_hist.empty else {})
    cells = []
    for r in timeline_rows:
        code = str(r["entity_key"])
        if code not in selected_codes:
            continue
        s = normalize_state(r)
        cell = {
            "date": s["trade_date"],
            "concept_code": code,
            "concept_name": s["concept_name"],
            "stage": s["stage"],
            "stage_label": s["stage_label"],
            "limit_up_count": s["limit_up_count"],
            "highest_board": s["highest_board"],
            "promotion_pct": s["promotion_pct"],
            "break_count": s["break_count"],
            "amount_ratio_pct": s["amount_ratio_pct"],
            "sentiment_pct": s["sentiment_pct"],
            "breadth_up_pct": s["breadth_up_pct"],
            "breadth_ma20_pct": s["breadth_ma20_pct"],
            "breadth_coverage_pct": s["breadth_coverage_pct"],
            "confidence_pct": s["confidence_pct"],
            "data_gaps": s["data_gaps"],
            "leader_name": s["leader_name"],
            "risk_flags": s["risk_flags"],
            "risk_labels": s["risk_labels"],
        }
        _apply_b1(cell, b1_map.get((str(s["trade_date"])[:10], code)))
        cells.append(cell)
    for c in cells:
        s_row = hist_map.get((str(c.get("date"))[:10], str(c.get("concept_code"))))
        if not s_row:
            continue
        c["limit_up_count"] = int(s_row.limit_up_count)
        c["highest_board"] = int(s_row.highest_board)
        c["promotion_pct"] = (None if pd.isna(s_row.promotion_rate)
                              else round(float(s_row.promotion_rate) * 100, 1))
        c["break_count"] = int(s_row.break_count)
        c["leader_name"] = s_row.leader_name

    scatter = []
    for r in snapshot:
        code = str(r["entity_key"])
        rot = rotation_by_code.get(code)
        if not rot:
            continue
        s = normalize_state(r)
        trend_pct = f(rot.get("trend_score"))
        if trend_pct is None:
            trend_pct = (rank_pct(i(rot.get("composite_rank")), universe) or 0) * 100
        item = {
            "concept_code": code,
            "concept_name": s["concept_name"],
            "stage": s["stage"],
            "stage_label": s["stage_label"],
            "stage_class": s["stage_class"],
            "trend_pct": round(trend_pct, 1),
            "sentiment_pct": s["sentiment_pct"],
            "member_count": s["member_count"],
            "limit_up_count": s["limit_up_count"],
            "highest_board": s["highest_board"],
            "composite_rank": i(rot.get("composite_rank")),
            "amount_ratio_pct": s["amount_ratio_pct"],
            "breadth_up_pct": s["breadth_up_pct"],
            "breadth_coverage_pct": s["breadth_coverage_pct"],
            "confidence_pct": s["confidence_pct"],
        }
        _apply_b1(item, b1_map.get((latest, code)))
        scatter.append(item)
    for c in scatter:
        _fill_struct(c, c.get("concept_code"))

    table = [
        merge_state_into_rotation(rotation_by_code[str(r["entity_key"])], r)
        for r in ordered[:30]
    ]
    for r in table:
        r["rank_pct"] = round((rank_pct(r["composite_rank"], universe) or 0) * 100, 1)
        _fill_struct(r, r.get("concept_code"))
        _apply_b1(r, b1_map.get((latest, str(r.get("concept_code")))))

    return {
        "ok": True,
        "view": "concept-sentiment",
        "has_data": True,
        "date": latest,
        "dates": dates,
        "concepts": concepts,
        "cells": cells,
        "scatter": scatter,
        "table": table,
        "universe": universe,
    }


_TIMELINE_TTL = 300.0
_TIMELINE_MAX = 64
_TIMELINE_CACHE: Dict[Any, Any] = {}


def build_timeline(view: str = "concept-strength", days: int = 20,
                   end_date: Optional[str] = None) -> Dict[str, Any]:
    """时间线入口: 按 (view, days, end_date) 缓存 5 分钟, 日更后最多 5 分钟自然过期."""
    key = (view, days, end_date)
    now = time.time()
    item = _TIMELINE_CACHE.get(key)
    if item and now - item[0] < _TIMELINE_TTL:
        return item[1]
    if view == "concept-sentiment":
        data = build_concept_sentiment(days=days, end_date=end_date)
    else:
        data = build_concept_strength(days=days, end_date=end_date)
    _TIMELINE_CACHE[key] = (now, data)
    while len(_TIMELINE_CACHE) > _TIMELINE_MAX:
        oldest = min(_TIMELINE_CACHE,
                     key=lambda k: _TIMELINE_CACHE[k][0])
        _TIMELINE_CACHE.pop(oldest, None)
    return data
