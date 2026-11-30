# -*- coding: utf-8 -*-
"""题材识别服务.

对外接口:
    run_hotspot(trade_date)       -> async, API 调用
    run_hotspot_sync(trade_date)  -> 同步, CLI 调用
"""
from services.hotspot.agent import run_hotspot, run_hotspot_sync  # noqa: F401

__all__ = ["run_hotspot", "run_hotspot_sync"]
