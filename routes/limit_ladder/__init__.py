# -*- coding: utf-8 -*-
"""涨停天梯页面 API (薄路由).

提供:
- GET /api/limit-ladder/matrix           涨停天梯矩阵 (一天一列: 板数阶梯 -> 该层全部涨停股)
- GET /api/limit-ladder/entity-history   某板块/概念近 N 日涨停家数与最高板走势
- GET /api/limit-ladder/available-dates  有数据的交易日

业务逻辑在 services/ladder/。个股详情复用 /api/dragon-review/stock-detail。
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Query

from services.dragon_review.query import _clean_nan
from services.ladder import (
    DEFAULT_DAYS,
    DEFAULT_HISTORY_DAYS,
    MAX_DAYS,
    MAX_HISTORY_DAYS,
    build_ladder,
    entity_history,
    get_available_dates,
)
# 天梯新参数常量透出 (矩阵行固定板数 / 概念过滤口径 / 归属维度 / 排序口径 / 多归属K / 父级块门槛)
from services.ladder.core import (
    CAP_BOARD,
    DEFAULT_GROUP_MIN_SIZE,
    DEFAULT_MULTI_K,
    MAX_GROUP_MIN_SIZE,
    MAX_MULTI_K,
    MIN_CONCEPT_LIMIT_UP,
    MIN_CONCEPT_MEMBER,
    MODES,
    SORT_MODES,
)

router = APIRouter()


@router.get("/matrix")
def matrix(
    days: int = Query(DEFAULT_DAYS, ge=1, le=MAX_DAYS, description="回溯展示的交易日数"),
    end_date: Optional[str] = Query(None, description="截止日期 YYYY-MM-DD, 为空取最新交易日"),
    concept_source: str = Query("loose", description="概念口径: loose(原始标签) / strict(强相关)"),
    mode: str = Query("concept", description="归属维度: concept(只用概念) / sector(只用申万二级) / topic(只用题材识别结果)"),
    sort_mode: str = Query("limit_up",
                           description="排序口径: limit_up(当日涨停家数) / score(轮动强度得分) / composite(轮动综合得分)"),
    multi_k: int = Query(DEFAULT_MULTI_K, ge=1, le=MAX_MULTI_K,
                         description="概念页每只股票最多进入最强的 K 个概念分区"),
    group_min_size: int = Query(DEFAULT_GROUP_MIN_SIZE, ge=1, le=MAX_GROUP_MIN_SIZE,
                                description="按概念/按板块视图: 块内股票数 >= N 才独立成块, 不足的并入其他块"),
):
    """涨停天梯矩阵: 一天一列, 列内按板数从高到低, 每层内按归属分区聚簇."""
    try:
        return _clean_nan(build_ladder(days=days, end_date=end_date,
                                       concept_source=concept_source,
                                       mode=mode, sort_mode=sort_mode, multi_k=multi_k,
                                       group_min_size=group_min_size))
    except Exception as e:
        return _clean_nan({"ok": False, "has_data": False,
                           "message": f"{type(e).__name__}: {e}"})


@router.get("/entity-history")
def entity_history_api(
    kind: str = Query("sector", description="sector / concept / topic"),
    name: str = Query(..., description="板块名或概念名"),
    days: int = Query(DEFAULT_HISTORY_DAYS, ge=5, le=MAX_HISTORY_DAYS),
    concept_source: str = Query("loose", description="概念口径: loose / strict"),
):
    """某板块/概念近 N 个交易日的涨停家数(柱)与最高板(线)."""
    try:
        return _clean_nan(entity_history(kind=kind, name=name, days=days,
                                         concept_source=concept_source))
    except Exception as e:
        return _clean_nan({"ok": False, "has_data": False,
                           "message": f"{type(e).__name__}: {e}"})


@router.get("/available-dates")
def available_dates(days: int = Query(60, ge=1, le=250)):
    """返回 dragon_limit_up_daily 中已有的最近 N 个交易日."""
    return {"dates": get_available_dates(days=days)}
