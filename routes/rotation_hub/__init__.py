# -*- coding: utf-8 -*-
"""轮动中心 API (薄路由).

业务逻辑在 services/rotation_hub (编排) 与 services/rotation_state (派生状态)。
"""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Query

from services.dragon_review.query import _clean_nan
from services.rotation.rotation_store import CONCEPT_STORE
from services.rotation_hub.entity import (
    build_entity,
    build_entity_timeline,
    invalidate_entity_cache,
)
from services.rotation_hub.events import load_event_list
from services.rotation_hub.health import build_health, invalidate_health_cache
from services.rotation_hub.market_breadth import invalidate_market_breadth_cache
from services.rotation_hub.overview import (
    build_overview,
    compact_overview,
    invalidate_overview_cache,
)
from services.rotation_hub.registry import get_registry
from services.rotation_hub.signal_registry import (
    load as load_signal_registry,
    resolve as resolve_question,
    resolve_all as resolve_all_signals,
)
from services.rotation_eval import acceptance as _acceptance
from services.rotation_hub.timeline import build_timeline
from services.rotation_state.concept_snapshot import SNAPSHOT_WORKER
from services.rotation_state.store import get_available_dates
from services.rotation_state.store import get_latest_date as state_latest_date
from services.rotation_state.worker import STATE_WORKER

from .evaluation import router as evaluation_router

router = APIRouter()
router.include_router(evaluation_router)


@router.get("/overview")
def overview(
    date: Optional[str] = Query(None, description="日期 YYYY-MM-DD, 为空取最新"),
    entity_type: str = Query("concept", description="实体类型: concept"),
    compact: Optional[str] = Query(
        None, description="分段输出: summary / table / section3, 为空返回完整响应"),
):
    """市场状态 + 强势主线 + 发酵/退潮 + 风险 + 数据健康."""
    try:
        # 分段请求跳过健康/广度慢计算, 两者由页面异步接口补齐
        data = build_overview(date=date, section=compact)
        return _clean_nan(compact_overview(data, compact))
    except Exception as e:
        return _clean_nan({"ok": False, "message": f"{type(e).__name__}: {e}"})


@router.get("/events")
def events(
    date: Optional[str] = Query(None, description="日期 YYYY-MM-DD, 为空取最新"),
    days: int = Query(5, ge=1, le=20, description="回看交易日数"),
    event_type: Optional[str] = Query(
        None, description="事件类型 E1/E4/E2/E3/B2/B1a/B3, 为空取全部"),
    limit: int = Query(500, ge=1, le=2000, description="条目上限"),
):
    """事件浏览: Q6 事件流的全量列表, 供页面抽屉查看."""
    try:
        return _clean_nan(load_event_list(date, days, event_type, limit))
    except Exception as e:
        return _clean_nan({"ok": False, "message": f"{type(e).__name__}: {e}"})


@router.get("/market-breadth")
def market_breadth(
    date: Optional[str] = Query(None, description="日期 YYYY-MM-DD, 为空取最新"),
):
    """市场广度单独加载: 避免首屏等待全市场成员与行情扫描."""
    from services.rotation_hub.market_breadth import compute_market_breadth
    try:
        d = date or state_latest_date()
        if not d:
            return {"ok": False, "message": "暂无状态数据"}
        return _clean_nan(compute_market_breadth(d))
    except Exception as e:
        return {"ok": False, "message": f"{type(e).__name__}: {e}"}


@router.get("/timeline")
def timeline(
    view: str = Query("concept-strength", description="concept-strength / concept-sentiment"),
    days: int = Query(20, ge=1, le=60),
    end_date: Optional[str] = Query(None, description="截止日期 YYYY-MM-DD"),
):
    try:
        return _clean_nan(build_timeline(view=view, days=days, end_date=end_date))
    except Exception as e:
        return _clean_nan({"ok": False, "view": view, "has_data": False,
                           "message": f"{type(e).__name__}: {e}"})


@router.get("/entity")
def entity(
    entity_type: str = Query("concept", description="实体类型: concept"),
    entity_key: str = Query(..., description="概念编码"),
    date: Optional[str] = Query(None, description="日期 YYYY-MM-DD"),
):
    try:
        return _clean_nan(build_entity(entity_type=entity_type,
                                       entity_key=entity_key, date=date))
    except Exception as e:
        return _clean_nan({"ok": False, "message": f"{type(e).__name__}: {e}"})


@router.get("/entity/timeline")
def entity_timeline(
    entity_key: str = Query(..., description="概念编码"),
    days: int = Query(60, ge=1, le=250, description="回看交易日数"),
    date: Optional[str] = Query(None, description="截止日期 YYYY-MM-DD"),
):
    """概念多轨历史; 详情页时间线专用, 每轨返回问题域与视野元数据."""
    try:
        return _clean_nan(build_entity_timeline(entity_key=entity_key,
                                                days=days, end_date=date))
    except Exception as e:
        return _clean_nan({"ok": False, "message": f"{type(e).__name__}: {e}"})


@router.get("/health")
def health():
    """数据健康诊断; 概览页已内嵌同一份数据, 该接口供外部巡检使用."""
    try:
        return _clean_nan(build_health())
    except Exception as e:
        return _clean_nan({"ok": False, "message": f"{type(e).__name__}: {e}"})


@router.get("/registry")
def registry():
    """视图/指标元数据; 诊断用, 页面视图清单以 app.js 为准."""
    return _clean_nan(get_registry())


@router.get("/signal-registry")
def signal_registry(
    question: Optional[str] = Query(None, description="问题域编号, 为空返回全部"),
    force: bool = Query(False, description="跳过缓存立即重读"),
):
    """S10 信号注册表: 每个问题域的主口径与全部已登记格子."""
    try:
        if force:
            load_signal_registry(force=True)
        if question:
            return _clean_nan(resolve_question(question.strip()))
        return _clean_nan(resolve_all_signals())
    except Exception as e:
        return _clean_nan({"ok": False, "message": f"{type(e).__name__}: {e}"})


@router.get("/acceptance")
def get_acceptance(limit: int = Query(60, ge=1, le=240)):
    """每日验收快照 (P5 日报版): 最近 N 天的四段指标趋势."""
    res = _acceptance.load(limit)
    return _clean_nan(res)


@router.get("/status")
def status():
    return _clean_nan(STATE_WORKER.get_status())


@router.get("/snapshot-status")
def snapshot_status():
    return _clean_nan(SNAPSHOT_WORKER.get_status())


@router.post("/snapshot-rebuild")
def snapshot_rebuild(
    days: int = Query(20, ge=1, le=250),
    end_date: Optional[str] = Query(None, description="截止日期 YYYY-MM-DD"),
):
    """只重建选定区间的统一快照 (强度/RRG/统一分)."""
    return _clean_nan(SNAPSHOT_WORKER.start_rebuild(days=days, end_date=end_date))


@router.post("/snapshot-refresh")
def snapshot_refresh(date: Optional[str] = Query(None, description="日期 YYYY-MM-DD")):
    return _clean_nan(SNAPSHOT_WORKER.start_refresh(trade_date=date))


@router.get("/available-dates")
def available_dates(days: int = Query(60, ge=1, le=250)):
    """可用交易日; 诊断/外部调用, 页面日期来自 timeline/overview 返回值."""
    dates = get_available_dates(days=days)
    if not dates:
        dates = sorted(CONCEPT_STORE.get_available_dates(days=days))
    return {"dates": dates}


def _invalidate_hub_caches() -> None:
    """刷新/重建入口统一清缓存, 避免概览、健康与广度继续返回旧结果."""
    invalidate_overview_cache()
    invalidate_health_cache()
    invalidate_market_breadth_cache()
    invalidate_entity_cache()


@router.post("/refresh")
def refresh(date: Optional[str] = Query(None, description="日期 YYYY-MM-DD, 为空取最新")):
    _invalidate_hub_caches()
    return _clean_nan(STATE_WORKER.start_refresh(trade_date=date))


@router.post("/rebuild")
def rebuild(days: int = Query(20, ge=1, le=250),
            end_date: Optional[str] = Query(None, description="截止日期 YYYY-MM-DD")):
    """只重建选定的最近 N 个交易日, 不默认重建全部历史."""
    _invalidate_hub_caches()
    return _clean_nan(STATE_WORKER.start_rebuild(days=days, end_date=end_date))


@router.post("/sector-membership/snapshot")
def sector_membership_snapshot(date: Optional[str] = Query(None, description="日期 YYYY-MM-DD, 为空取最新")):
    from services.rotation_state.membership import snapshot_sector_members
    _invalidate_hub_caches()
    return snapshot_sector_members(date or "")


@router.post("/stop")
def stop():
    """停止当前后台任务; 页面暂无按钮, 供人工干预/脚本调用."""
    return _clean_nan(STATE_WORKER.stop_current_job())
