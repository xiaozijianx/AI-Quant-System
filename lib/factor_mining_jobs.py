# -*- coding: utf-8 -*-
"""
通用后台挖掘任务注册表 (RL / 未来扩展)

设计目标:
  - 页面切换/关闭不杀后台线程 (线程独立);
  - 任意时刻、任意页面可查询当前任务状态/进度/结果 (重连/恢复);
  - 同 kind 新任务会替换旧任务 (旧结果仍由 factor_eval_result 持久化, 不丢失);
  - 每个 kind 只保留最近一个任务 (单实例), 不同 kind 互不影响。
"""
import threading
import time
import uuid
from typing import Any, Dict, Optional

_jobs: Dict[str, Dict[str, Any]] = {}
_lock = threading.Lock()
_HISTORY_LIMIT = 20000


def start_job(kind: str) -> str:
    """登记一个新任务 (覆盖同 kind 的旧任务), 返回本次任务的实例 id

    实例 id 用于并发保护: 同 kind 新任务会替换旧任务, 旧任务线程后续的
    publish/finish_job 若携带旧实例 id 会被忽略, 避免把旧任务的事件/结果
    写入新任务的槽位 (双 tab 并发挖掘场景)。
    注意: 若携带旧实例 id 的 finish 被忽略, 槽位保留新任务状态, 属预期。
    """
    instance_id = uuid.uuid4().hex
    with _lock:
        _jobs[kind] = {
            "kind": kind,
            "instance_id": instance_id,
            "status": "running",       # running / done / error
            "progress": None,
            "result": None,
            "error": None,
            "history": [],
            "stop_event": threading.Event(),  # 协作式停止标志 (挖掘循环每代检查)
            "started_at": time.time(),
            "updated_at": time.time(),
        }
        return instance_id


def get_stop_event(kind: str) -> Optional[threading.Event]:
    """获取当前任务的协作式停止标志 (挖掘线程每代检查, 置位后当前代跑完即收尾)"""
    with _lock:
        j = _jobs.get(kind)
        return j.get("stop_event") if j else None


def request_stop(kind: str) -> bool:
    """请求停止任务: 置位停止标志并返回任务是否存在

    置位后挖掘线程在下一个代边界自然收尾 (返回已完成代数的结果);
    线程在 CUDA 层挂死等无法到达代边界的场景, 由调用方配合 clear_job 解锁页面。
    """
    with _lock:
        j = _jobs.get(kind)
        if not j:
            return False
        j["stop_event"].set()
        j["updated_at"] = time.time()
        return True


def publish(kind: str, event: str, payload: Any, instance_id: Optional[str] = None) -> None:
    """任务在运行中广播事件 (progress/restart/elite/gene/migration 等)

    instance_id 可选: 传入时只有与当前槽位任务实例一致才写入
    (旧任务不得污染新任务槽位); None 表示按 kind 直接写入 (向后兼容)。
    """
    with _lock:
        j = _jobs.get(kind)
        if not j:
            return
        if instance_id is not None and j["instance_id"] != instance_id:
            return
        j["updated_at"] = time.time()
        if event == "progress":
            j["progress"] = payload
        j["history"].append({"event": event, "data": payload})
        if len(j["history"]) > _HISTORY_LIMIT:
            j["history"] = j["history"][-_HISTORY_LIMIT:]


def finish_job(kind: str, result: Optional[Any], error: Optional[str] = None,
               instance_id: Optional[str] = None) -> None:
    with _lock:
        j = _jobs.get(kind)
        if not j:
            return
        if instance_id is not None and j["instance_id"] != instance_id:
            return
        j["status"] = "error" if error else "done"
        j["result"] = result
        j["error"] = error
        j["updated_at"] = time.time()


def get_status(kind: str) -> Optional[Dict[str, Any]]:
    with _lock:
        j = _jobs.get(kind)
        if not j:
            return None
        return {
            "kind": kind,
            "instance_id": j["instance_id"],
            "status": j["status"],
            "progress": j["progress"],
            "result": j["result"],
            "error": j["error"],
            "history": list(j["history"]),
            "started_at": j["started_at"],
            "updated_at": j["updated_at"],
        }


def clear_job(kind: str) -> None:
    with _lock:
        _jobs.pop(kind, None)