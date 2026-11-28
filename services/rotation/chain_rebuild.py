# -*- coding: utf-8 -*-
"""概念链路重算: 修正指数 -> 轮动排名 -> 统一快照 -> 状态派生.

从 scripts/rebuild_concept_chain.py 迁移到服务层, 供页面「重建选中周期」
与命令行手动采集共用同一套生产口径, 避免两处实现分叉。
不做任何原始指数混算。
"""
from __future__ import annotations

from collections import defaultdict

from services.rotation.dimension import CONCEPT
from services.rotation.rotation_core import (
    concept_index_mode,
    concept_index_table,
    execute_query,
    rank_with_phase,
)
from services.rotation.rotation_store import CONCEPT_STORE
from services.rotation_eval.concept_index_corrected import build_corrected_index
from services.rotation_state.compute import compute_history
from services.rotation_state.concept_snapshot import compute_snapshot, save_snapshot
from services.rotation_state.store import save_day as save_state_day


def _dates(start: str, end: str) -> list:
    """取区间内已有指数数据的交易日."""
    if end is None:
        rows = execute_query(
            f"SELECT MAX(trade_date) AS d FROM {concept_index_table()}")
        end = str(rows[0]["d"])[:10] if rows and rows[0]["d"] else None
    if not end:
        return []
    rows = execute_query(
        f"""
        SELECT DISTINCT trade_date
        FROM {concept_index_table()}
        WHERE trade_date >= %s AND trade_date <= %s
        ORDER BY trade_date
        """,
        (start, end),
    )
    return [str(r["trade_date"])[:10] for r in rows]


def _prev_close(table: str, start: str):
    """增量构建前, 取区间前一交易日的收盘点位, 保证指数连续."""
    if not start:
        return None
    rows = execute_query(
        f"SELECT MAX(trade_date) AS d FROM {table} WHERE trade_date < %s",
        (start,))
    prev = str(rows[0]["d"])[:10] if rows and rows[0]["d"] else None
    if not prev:
        return None
    rows = execute_query(
        f"SELECT concept_code, close_idx FROM {table} "
        "WHERE trade_date = %s AND close_idx > 0", (prev,))
    return {str(r["concept_code"]): float(r["close_idx"]) for r in rows}


def _build_index(start: str, end: str):
    """按当前生产口径构建修正指数; v3 走严格 E(t), v2 保留宽成员回滚."""
    mode = concept_index_mode()
    table = concept_index_table()
    base = _prev_close(table, start)
    if mode == "corrected_v3":
        return build_corrected_index(
            start=start, end=end, version="civ3", table=table,
            strict_members=True, base_close=base)
    if mode == "corrected_v2":
        return build_corrected_index(
            start=start, end=end, version="civ2", table=table,
            strict_members=False, base_close=base)
    return {"ok": False, "message": f"当前指数口径不支持重建: {mode}"}


def rebuild(start: str = "2026-04-14", end: str = None,
            warmup: int = 60, skip_index: bool = False) -> dict:
    """重建概念全链路; 返回结构化结果, 供 CLI 与手动采集任务复用."""
    result = {"steps": {}}
    if not skip_index:
        result["steps"]["index"] = _build_index(start, end)

    dates = _dates(start, end)
    if not dates:
        result["ok"] = False
        result["message"] = "区间内无概念指数数据"
        return result

    # 1) 轮动排名: 强度/RS/量能/阶段与旧综合分
    rank_rows = 0
    rank_dates = 0
    empty_dates = []
    for d in dates:
        df = rank_with_phase(CONCEPT, level=2, end_date=d,
                             lookback_days=CONCEPT.lookback_default, top_n=None)
        if df.empty:
            empty_dates.append(d)
            continue
        rank_rows += CONCEPT_STORE.save_day(df, d, level=2)
        rank_dates += 1
    result["steps"]["rotation"] = {
        "dates": rank_dates, "rows": rank_rows, "empty_dates": empty_dates,
    }

    # 2) 状态派生: 广度/生命周期/情绪/阶段 (统一分需要状态侧的情绪与拥挤度)
    snap_dates = [d for d in dates if d not in empty_dates]
    state_rows = compute_history(snap_dates, warmup_days=warmup)
    if state_rows:
        by_date = defaultdict(list)
        for r in state_rows:
            by_date[r["trade_date"]].append(r)
        saved_state = 0
        for d in snap_dates:
            save_state_day(by_date.get(d, []), d)
            saved_state += len(by_date.get(d, []))
    else:
        saved_state = 0
    result["steps"]["state"] = {"rows": len(state_rows), "saved": saved_state}

    # 3) 统一快照: 强度分/RRG/统一分/排名
    snap_rows = compute_snapshot(snap_dates)
    saved_snap = 0
    if snap_rows:
        by_date = defaultdict(list)
        for r in snap_rows:
            by_date[r["trade_date"]].append(r)
        for d in snap_dates:
            saved_snap += save_snapshot(by_date.get(d, []))
    result["steps"]["snapshot"] = {
        "dates": len(snap_dates), "rows": len(snap_rows), "saved": saved_snap,
    }

    # 4) 快照回写趋势状态后, 二次派生状态, 保证 advance/climax 等趋势类阶段可用。
    #    首次状态计算发生在快照之前, 此时轮动表尚无 trend_state, 需要补这一次。
    state_rows2 = compute_history(snap_dates, warmup_days=warmup)
    saved_state2 = 0
    if state_rows2:
        by_date2 = defaultdict(list)
        for r in state_rows2:
            by_date2[r["trade_date"]].append(r)
        for d in snap_dates:
            save_state_day(by_date2.get(d, []), d)
            saved_state2 += len(by_date2.get(d, []))
    result["steps"]["state_pass2"] = {
        "rows": len(state_rows2), "saved": saved_state2,
    }

    result["ok"] = True
    result["start"] = dates[0]
    result["end"] = dates[-1]
    return result
