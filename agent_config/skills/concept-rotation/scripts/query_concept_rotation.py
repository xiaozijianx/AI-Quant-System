#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""概念轮动查询脚本.

三种模式:
    matrix  - 查询最近 N 个交易日每日 Top N 概念排名矩阵
    detail  - 查询给定概念(名称或代码)的最新明细 + 历史排名 + 指数K线 + 相关股票
    stock   - 给定股票代码, 先查其高关联度概念, 再查该概念详情

复用 services/rotation/rotation_store 的查询函数, 不依赖 HTTP 服务。
"""
from __future__ import annotations
import sys
import json
import argparse
from pathlib import Path

# 添加项目根目录到 sys.path
PROJECT_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(PROJECT_ROOT))

import pandas as pd
from services.rotation.rotation_store import CONCEPT_STORE
from services.rotation.rotation_core import execute_query
from services.rotation.table_router import rotation_table, state_table
from services.rotation_state.stage_hmm import (
    STAGE_KEYS as _HMM_KEYS, STAGE_LABELS as _HMM_LABELS,
)

_STAGE_LABELS = {_HMM_KEYS[k]: _HMM_LABELS[k] for k in _HMM_KEYS}

# 概念维度存储实例; 脚本内以简名复用其查询方法
load_matrix = CONCEPT_STORE.load_matrix
get_detail = CONCEPT_STORE.get_detail
get_concept_history = CONCEPT_STORE.get_history
get_concept_index = CONCEPT_STORE.get_item_index
get_top_relevant_stocks = CONCEPT_STORE.get_top_relevant_stocks
get_available_dates = CONCEPT_STORE.get_available_dates

# 指标中文含义 (输出时附带, 帮助 LLM 理解数值方向)
# Z-score 指标均为截面标准化: 0=全部概念均值, 正值=强于均值, 负值=弱于均值
INDICATOR_MEANINGS = {
    "mom10_z": "10日动量Z-score(截面)，正值表示该概念动量强于全部概念均值",
    "rs20_z": "20日相对强度Z-score(截面)，正值表示超额收益强于全部概念均值",
    "vol_ratio_z": "量能比Z-score(5日/20日均量，截面)，正值表示放量程度强于全部概念均值",
    "roc_20": "20日涨跌幅(%)，正值表示上涨",
    "ma20_slope": "MA20斜率(10日线性回归)，正值表示上升趋势",
    "ma20_accel": "MA20加速度(斜率变化)，正值表示趋势加速",
    "macd_hist": "MACD柱状值(DIF-DEA)，正值表示多头",
    "hist_delta": "MACD柱变化(当日-前日)，正值表示动能增强",
    "unified_score": "统一综合分(0~100)，趋势55% + 情绪45% - 风险10%",
    "strength_score": "优化强度分，MOM10/20/60 + RS20/60 + VOL 加权Z-score",
    "trend_state": "RRG趋势状态：leading领先 / weakening疲软 / improving改善 / lagging滞后",
    "lifecycle_stage": "11 档状态(HMM)：冰点/低位异动/低位启动/中位缩量/中位分歧/中位涨停/高位滞涨/高位横盘/主升/高位冲高/高潮",
    "confidence": "生命周期置信度(0~1)，由数据覆盖度与信号一致度构成",
}

TREND_LABELS = {
    "leading": "领先",
    "weakening": "疲软",
    "improving": "改善",
    "lagging": "滞后",
}



def _state_map(dates, codes=None) -> dict:
    if not dates:
        return {}
    sql = (
        "SELECT trade_date, entity_key, stage, stage_reason, confidence, "
        "breadth_up_ratio, breadth_ma20_ratio, breadth_coverage, data_quality "
        f"FROM {state_table()} "
        "WHERE entity_type='concept' AND calc_source='strict' AND trade_date IN %s "
        "ORDER BY trade_date"
    )
    params = [tuple(dates)]
    if codes:
        sql += " AND entity_key IN %s"
        params.append(tuple(codes))
    rows = execute_query(sql, tuple(params))
    return {(str(r["trade_date"]), str(r["entity_key"])): r for r in rows}


def _state_fields(st) -> dict:
    if not st:
        return {
            "lifecycle_stage": None, "lifecycle_stage_desc": None,
            "confidence": None, "stage_reason": None,
            "breadth_up_pct": None, "breadth_ma20_pct": None,
            "breadth_coverage_pct": None, "data_gaps": [],
        }
    stage = st.get("stage")
    dq = st.get("data_quality") or {}
    gaps = []
    if dq.get("breadth_missing"):
        gaps.append("广度缺失")
    cov = _num(st.get("breadth_coverage"))
    if cov is not None and cov < 0.6:
        gaps.append("广度覆盖不足")
    if dq.get("trend_missing"):
        gaps.append("趋势缺失")
    return {
        "lifecycle_stage": stage,
        "lifecycle_stage_desc": _STAGE_LABELS.get(stage, stage or ""),
        "confidence": _num(st.get("confidence")),
        "stage_reason": st.get("stage_reason"),
        "breadth_up_pct": round(_num(st.get("breadth_up_ratio")) * 100, 1)
                          if _num(st.get("breadth_up_ratio")) is not None else None,
        "breadth_ma20_pct": round(_num(st.get("breadth_ma20_ratio")) * 100, 1)
                            if _num(st.get("breadth_ma20_ratio")) is not None else None,
        "breadth_coverage_pct": round(cov * 100, 1) if cov is not None else None,
        "data_gaps": gaps,
    }

def _num(v):
    if v is None:
        return None
    try:
        f = float(v)
        if pd.isna(f):
            return None
        return round(f, 4)
    except (TypeError, ValueError):
        return None


def _int(v):
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _stock_name(code: str) -> str:
    """从 trade_stock_status 查股票名称, 支持带/不带后缀."""
    rows = execute_query(
        "SELECT stock_name FROM trade_stock_status WHERE stock_code = %s",
        (code,))
    if rows and rows[0]["stock_name"]:
        return rows[0]["stock_name"]
    # 精确匹配不到 → 尝试常见后缀
    for suffix in _suffix_order(code):
        rows = execute_query(
            "SELECT stock_name FROM trade_stock_status WHERE stock_code = %s",
            (f"{_normalize_stock_code(code)}{suffix}",))
        if rows and rows[0]["stock_name"]:
            return rows[0]["stock_name"]
    return code


def _normalize_stock_code(raw: str) -> str:
    """提取裸代码 (去掉交易所后缀)."""
    code = raw.strip().upper()
    for suffix in (".SH", ".SZ", ".BJ"):
        if code.endswith(suffix):
            return code[: -len(suffix)]
    return code


def _suffix_order(code: str) -> list:
    """根据股票代码首位确定后缀尝试顺序, 避免同名不同后缀匹配错误 (如 000001.SZ vs 000001.SH)."""
    code = code.strip().upper()
    if code and code[0] in ("0", "3"):
        return [".SZ", ".SH", ".BJ"]
    if code and code[0] in ("5", "6"):
        return [".SH", ".SZ", ".BJ"]
    return [".SH", ".SZ", ".BJ"]


def _resolve_concept_code(concept: str) -> tuple:
    """将概念名称解析为 concept_code, 若输入已是代码则直接返回。返回 (code, name)"""
    # 先按 concept_code 精确匹配
    rows = execute_query(
        f"SELECT concept_code, concept_name FROM {rotation_table()} "
        "WHERE concept_code = %s LIMIT 1",
        (concept,))
    if rows:
        return rows[0]["concept_code"], rows[0]["concept_name"]

    # 按概念名称精确匹配
    rows = execute_query(
        f"SELECT concept_code, concept_name FROM {rotation_table()} "
        "WHERE concept_name = %s LIMIT 1",
        (concept,))
    if rows:
        return rows[0]["concept_code"], rows[0]["concept_name"]

    # 模糊匹配名称
    rows = execute_query(
        f"SELECT concept_code, concept_name FROM {rotation_table()} "
        "WHERE concept_name LIKE %s LIMIT 1",
        (f"%{concept}%",))
    if rows:
        return rows[0]["concept_code"], rows[0]["concept_name"]

    return None, None


# ============================================================
# 模式A: 轮动矩阵
# ============================================================

def mode_matrix(days: int, top_n: int) -> dict:
    df = load_matrix(days=days, top_n=top_n, by_unified=True)
    if df.empty:
        return {"ok": False, "error": f"最近 {days} 个交易日无概念轮动数据"}

    dates = [str(x) for x in df["trade_date"].astype(str).unique().tolist()]
    codes = [str(x) for x in df["concept_code"].astype(str).unique().tolist()]
    state_by = _state_map(dates, codes)

    data = []
    for trade_date, group in df.groupby("trade_date", sort=False):
        dkey = str(trade_date)
        concepts = []
        for _, row in group.iterrows():
            code = str(row.get("concept_code", ""))
            trend = row.get("trend_state")
            st = state_by.get((dkey, code))
            concepts.append({
                "rank": _int(row.get("composite_rank")),
                "unified_rank": _int(row.get("unified_rank")),
                "concept_code": code,
                "concept": row.get("concept_name", ""),
                "source": row.get("source_prefix", ""),
                "score": _num(row.get("score")),
                "strength_score": _num(row.get("strength_score")),
                "composite_score": _num(row.get("composite_score")),
                "unified_score": _num(row.get("unified_score")),
                "phase": row.get("phase", ""),
                "trend_state": trend,
                "trend_state_desc": TREND_LABELS.get(trend, trend or ""),
                **_state_fields(st),
            })
        data.append({"date": dkey, "top_concepts": concepts})

    return {
        "ok": True,
        "mode": "matrix",
        "days": days,
        "top_n": top_n,
        "date_count": len(data),
        "data": data,
    }


# ============================================================
# 模式B: 单概念详情
# ============================================================

def mode_detail(concept: str, days: int) -> dict:
    concept_code, concept_name = _resolve_concept_code(concept)
    if not concept_code:
        return {"ok": False, "error": f"概念 '{concept}' 未找到, 请确认概念名称或代码。可用模式A查看当前上榜概念"}

    dates = get_available_dates(days=1)
    if not dates:
        return {"ok": False, "error": "无可用交易日数据"}
    latest = dates[0]

    detail = get_detail(concept_code, latest)
    if not detail:
        return {"ok": False, "error": f"概念 '{concept_name}'({concept_code}) 在 {latest} 无数据"}

    state_row = _state_map([latest], [concept_code]).get((latest, concept_code))
    trend = detail.get("trend_state")
    detail_out = {
        "trade_date": str(detail.get("trade_date", "")),
        "concept_code": detail.get("concept_code", ""),
        "concept_name": detail.get("concept_name", ""),
        "source_prefix": detail.get("source_prefix", ""),
        "rank": _int(detail.get("rank")),
        "composite_rank": _int(detail.get("composite_rank")),
        "unified_rank": _int(detail.get("unified_rank")),
        "score": _num(detail.get("score")),
        "strength_score": _num(detail.get("strength_score")),
        "composite_score": _num(detail.get("composite_score")),
        "unified_score": _num(detail.get("unified_score")),
        "phase": detail.get("phase", ""),
        "phase_desc": detail.get("phase_desc", ""),
        "trend_state": trend,
        "trend_state_desc": TREND_LABELS.get(trend, trend or ""),
        **_state_fields(state_row),
        "member_count": _int(detail.get("member_count")),
        "indicators": {
            "mom10_z": {"value": _num(detail.get("mom10_z")), "meaning": INDICATOR_MEANINGS["mom10_z"]},
            "rs20_z": {"value": _num(detail.get("rs20_z")), "meaning": INDICATOR_MEANINGS["rs20_z"]},
            "vol_ratio_z": {"value": _num(detail.get("vol_ratio_z")), "meaning": INDICATOR_MEANINGS["vol_ratio_z"]},
            "roc_20": {"value": _num(detail.get("roc_20")), "meaning": INDICATOR_MEANINGS["roc_20"]},
            "ma20_slope": {"value": _num(detail.get("ma20_slope")), "meaning": INDICATOR_MEANINGS["ma20_slope"]},
            "ma20_accel": {"value": _num(detail.get("ma20_accel")), "meaning": INDICATOR_MEANINGS["ma20_accel"]},
            "macd_hist": {"value": _num(detail.get("macd_hist")), "meaning": INDICATOR_MEANINGS["macd_hist"]},
            "hist_delta": {"value": _num(detail.get("hist_delta")), "meaning": INDICATOR_MEANINGS["hist_delta"]},
        },
    }

    # 近 N 日历史排名走势
    hist_df = get_concept_history(concept_code, days=days)
    history = []
    if not hist_df.empty:
        for _, r in hist_df.iterrows():
            history.append({
                "date": r.get("trade_date", ""),
                "composite_rank": _int(r.get("composite_rank")),
                "unified_rank": _int(r.get("unified_rank")),
                "score": _num(r.get("score")),
                "strength_score": _num(r.get("strength_score")),
                "unified_score": _num(r.get("unified_score")),
                "phase": r.get("phase", ""),
                "trend_state": r.get("trend_state"),
            })

    # 概念指数K线 (近1年, 取最近60条)
    idx_df = get_concept_index(concept_code, years=1)
    index_kline = []
    if not idx_df.empty:
        recent = idx_df.tail(60)
        for _, r in recent.iterrows():
            index_kline.append({
                "date": r.get("trade_date", ""),
                "close_idx": _num(r.get("close_idx")),
                "change_pct": _num(r.get("change_pct")),
                "total_amount": _num(r.get("total_amount")),
            })

    # 相关性最高的5只股票
    relevant = []
    for item in get_top_relevant_stocks(concept_name, latest, limit=5):
        relevant.append({
            "code": item.get("stock_code", ""),
            "name": _stock_name(item.get("stock_code", "")),
            "total_score": _num(item.get("total_score")),
            "corr_score": _num(item.get("corr_score")),
            "leader_score": _num(item.get("leader_score")),
        })

    return {
        "ok": True,
        "mode": "detail",
        "concept": concept_name,
        "concept_code": concept_code,
        "latest_date": latest,
        "detail": detail_out,
        "history_days": len(history),
        "history": history,
        "index_kline_count": len(index_kline),
        "index_kline": index_kline,
        "relevant_stocks": relevant,
    }


# ============================================================
# 模式C: 股票 -> 高关联概念 -> 详情
# ============================================================

def mode_stock(stock_code: str, days: int) -> dict:
    # 1. 精确匹配
    rows = _query_stock_concepts(stock_code)
    # 2. 精确匹配不到 → 尝试常见后缀
    if not rows and "." not in stock_code:
        for suffix in _suffix_order(stock_code):
            rows = _query_stock_concepts(f"{stock_code.strip().upper()}{suffix}")
            if rows:
                stock_code = f"{stock_code.strip().upper()}{suffix}"  # 更新为实际匹配的代码
                break

    if not rows:
        return {"ok": False, "error": f"股票 {stock_code} 未在 concept_stock_relevance 中找到高关联概念, 请确认代码是否正确"}

    # 查询所有高相关概念的详情
    concept_details = []
    for r in rows:
        detail_result = mode_detail(r["concept_name"], days=days)
        if detail_result.get("ok"):
            concept_details.append({
                "concept": r["concept_name"],
                "total_score": _num(r.get("total_score")),
                "rank_in_stock": _int(r.get("rank_in_stock")),
                "detail": detail_result.get("detail"),
                "history": detail_result.get("history", []),
                "index_kline": detail_result.get("index_kline", []),
                "relevant_stocks": detail_result.get("relevant_stocks", []),
            })

    return {
        "ok": True,
        "mode": "stock",
        "stock_code": stock_code,
        "stock_name": _stock_name(stock_code),
        "concept_count": len(concept_details),
        "concept_details": concept_details,
    }


def _query_stock_concepts(code: str) -> list:
    """查询股票高关联概念, 返回原始行列表."""
    return execute_query(
        """
        SELECT DISTINCT concept_name, total_score, corr_score, leader_score, rank_in_stock
        FROM concept_stock_relevance
        WHERE stock_code = %s
          AND calc_date = (
              SELECT MAX(calc_date) FROM concept_stock_relevance WHERE stock_code = %s
          )
          AND rank_in_stock <= 5
        ORDER BY total_score DESC NULLS LAST
        LIMIT 5
        """,
        (code, code))


# ============================================================
# 入口
# ============================================================

def main():
    parser = argparse.ArgumentParser(description="概念轮动查询")
    parser.add_argument("--mode", choices=["matrix", "detail", "stock"], default="matrix",
                        help="查询模式: matrix=轮动矩阵, detail=单概念详情, stock=股票反查高关联概念")
    parser.add_argument("--days", type=int, default=20, help="回溯交易日数 (默认20)")
    parser.add_argument("--top-n", type=int, default=15, help="matrix模式每日Top N (默认15)")
    parser.add_argument("--concept", type=str, default="", help="detail模式的概念名称或代码 (如 'AI算力' 或 'BK1234')")
    parser.add_argument("--stock", type=str, default="", help="stock模式的股票代码 (支持带或不带后缀, 如 600519.SH / 600519)")
    args = parser.parse_args()

    if args.mode == "matrix":
        result = mode_matrix(days=args.days, top_n=args.top_n)
    elif args.mode == "detail":
        if not args.concept:
            result = {"ok": False, "error": "detail模式需要 --concept 参数"}
        else:
            result = mode_detail(concept=args.concept, days=args.days)
    else:  # stock
        if not args.stock:
            result = {"ok": False, "error": "stock模式需要 --stock 参数"}
        else:
            result = mode_stock(stock_code=args.stock, days=args.days)

    print(json.dumps(result, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
