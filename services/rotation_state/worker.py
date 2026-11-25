# -*- coding: utf-8 -*-
"""概念状态派生后台任务 (状态表重建/单日刷新).

沿用轮动 worker 的交互语义: 状态写入 JSON 文件, 页面可轮询;
页面关闭不影响后台计算。P1 只计算 concept 实体。
"""
from __future__ import annotations

import json
import threading
import time
import traceback
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from .compute import compute_history, get_concept_dates
from .store import save_day

DATA_DIR = Path(__file__).resolve().parent.parent.parent / "data"
STATUS_FILE = DATA_DIR / "rotation_state_status.json"
# 短区间重建时预热 60 个交易日, 保证 5/20 日窗口与阶段连续性
REBUILD_WARMUP_DAYS = 60


def _atomic_write_json(path: Path, data: dict) -> None:
    """原子写 JSON, Windows 下对 PermissionError 做短暂重试."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{datetime.now().strftime('%H%M%S')}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    for _ in range(5):
        try:
            tmp.replace(path)
            return
        except PermissionError:
            time.sleep(0.02)
    # 最后兜底: 直接覆写
    path.write_text(tmp.read_text(encoding="utf-8"), encoding="utf-8")
    tmp.unlink(missing_ok=True)


class StateWorker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._running = False
        self._job_type: Optional[str] = None
        self._progress = 0
        self._total = 0
        self._last_status = "idle"
        self._message = "暂无状态数据, 请点击“重建状态”"
        self._started_at: Optional[str] = None
        self._stop_requested = False

    def _status(self) -> dict:
        with self._lock:
            return {
                "running": self._running,
                "job_type": self._job_type,
                "progress": self._progress,
                "total": self._total,
                "last_status": self._last_status,
                "message": self._message,
                "started_at": self._started_at,
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            }

    def _write(self) -> None:
        _atomic_write_json(STATUS_FILE, self._status())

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

    def _check_stop(self) -> bool:
        with self._lock:
            return self._stop_requested

    def _run(self, dates: List[str]) -> None:
        try:
            rows = compute_history(dates, warmup_days=REBUILD_WARMUP_DAYS)
            by_date = defaultdict(list)
            for r in rows:
                by_date[r["trade_date"]].append(r)
            for i, d in enumerate(dates, start=1):
                if self._check_stop():
                    self._set(running=False, last_status="stopped",
                              message=f"已停止, 完成 {i - 1}/{len(dates)}")
                    return
                save_day(by_date.get(d, []), d)
                self._set(progress=i, message=f"{d} 完成 ({i}/{len(dates)})")
            self._set(running=False, last_status="success",
                      message=f"状态重建完成, 共 {len(dates)} 个交易日")
        except Exception as e:
            traceback.print_exc()
            self._set(running=False, last_status="error", message=f"状态计算失败: {e}")

    def start_rebuild(self, days: int = 20,
                      end_date: Optional[str] = None) -> dict:
        with self._lock:
            if self._running:
                return {"ok": False, "error": "已有状态任务在运行, 请等待完成"}
            self._running = True
            self._stop_requested = False

        dates = get_concept_dates(days=days, end_date=end_date)
        if not dates:
            self._set(running=False, last_status="error",
                      message="轮动结果表暂无概念数据, 请先计算概念轮动")
            return {"ok": False, "error": "轮动结果表暂无概念数据"}

        self._set(job_type="rebuild", progress=0, total=len(dates),
                  last_status="running", started_at=datetime.now().isoformat(timespec="seconds"),
                  message=f"开始重建概念状态 {dates[0]} ~ {dates[-1]} 共 {len(dates)} 日")
        t = threading.Thread(target=self._run, args=(dates,), daemon=True)
        t.start()
        return {"ok": True, "message": f"已启动状态重建, 共 {len(dates)} 个交易日"}

    def start_refresh(self, trade_date: Optional[str] = None) -> dict:
        dates = get_concept_dates(days=1, end_date=trade_date)
        if not dates:
            return {"ok": False, "error": "未找到可计算的概念轮动日期"}
        # 以轮动结果表实际存在的最近日期为准, 避免非交易日传入空计算
        d = dates[-1]
        dates = [d]
        with self._lock:
            if self._running:
                return {"ok": False, "error": "已有状态任务在运行, 请等待完成"}
            self._running = True
            self._stop_requested = False
        self._set(job_type="refresh", progress=0, total=1,
                  last_status="running", started_at=datetime.now().isoformat(timespec="seconds"),
                  message=f"开始刷新概念状态 {d}")
        t = threading.Thread(target=self._run, args=(dates,), daemon=True)
        t.start()
        return {"ok": True, "message": f"已启动状态刷新: {d}"}

    def stop_current_job(self) -> dict:
        with self._lock:
            if not self._running:
                return {"ok": False, "error": "没有正在运行的状态任务"}
            self._stop_requested = True
        return {"ok": True, "message": "已请求停止状态任务"}


STATE_WORKER = StateWorker()
