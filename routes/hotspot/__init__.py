# -*- coding: utf-8 -*-
"""题材识别 API (薄路由).

数据采集完成后由 services/collection 调用 POST /api/hotspot/run,
主进程执行 Agent, 会话写入共享 SessionManager, 前端历史对话可见。
"""
from __future__ import annotations

from fastapi import APIRouter, Query

from services.hotspot.agent import run_hotspot
from services.hotspot.data import recent_trade_dates

router = APIRouter()


@router.post("/run")
async def run_hotspot_api(
    date: str | None = Query(None, description="交易日 YYYY-MM-DD; 不传则取最近 days 天"),
    days: int = Query(1, ge=1, le=10, description="跑最近 N 个交易日"),
):
    dates = [date] if date else recent_trade_dates(days)
    if not dates:
        return {"ok": False, "error": "没有可运行的交易日"}

    runs = []
    for d in dates:
        runs.append(await run_hotspot(d))
    return {"ok": True, "runs": runs}
