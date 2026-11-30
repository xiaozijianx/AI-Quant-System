# -*- coding: utf-8 -*-
"""
routes/factor/mining/common.py -- 因子挖掘公共路由

目前包含各挖掘引擎共用的任务状态查询。
"""
from __future__ import annotations

from fastapi import APIRouter

router = APIRouter()


@router.get("/mining/status")
def factor_mining_status(kind: str = ""):
    """查询后台挖掘任务状态 (RL 实时续接)

    页面切换/关闭后，后台线程继续跑；重开页面轮询此接口即可拿到：
      - status: running / done / error
      - progress / result / error / history(最近事件流)
    """
    from lib.factor_mining_jobs import get_status
    if not kind:
        return {"found": False, "error": "缺少 kind (rl)"}
    st = get_status(kind)
    if st is None:
        return {"found": False}
    return {"found": True, "job": st}


@router.post("/mining/stop")
def factor_mining_stop(kind: str = ""):
    """停止后台挖掘任务 (中断/卡死时解锁页面)

    双重语义:
      1. 置位协作停止标志: 线程存活时, 挖掘循环在下一个代边界收尾,
         返回已完成代数的结果 (部分结果仍会持久化, 重进页面可恢复);
      2. 立即清除任务槽位: 页面状态即刻解锁, 不再被轮询续接拉回"挖掘中"
         (线程在 CUDA 层挂死、永远到不了代边界时, 这是唯一的解锁手段;
         挂死线程随进程退出回收, 不影响新的挖掘任务)。
    """
    from lib.factor_mining_jobs import request_stop, clear_job
    if not kind:
        return {"found": False, "error": "缺少 kind (rl)"}
    found = request_stop(kind)
    clear_job(kind)
    return {"found": found, "stopped": True}
