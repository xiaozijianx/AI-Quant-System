"""Qt 兼容层 —— 把上游 PyQt6 的信号机制降级为纯 Python 实现。

上游 pa_agent 是 PyQt6 桌面应用，EventBus / SessionTokenLedger / RefreshLoop
都继承 QObject 并用 pyqtSignal 做跨组件通信。本系统把它搬进 FastAPI 服务后
没有 Qt 运行时，因此在这里提供同名的最小实现：

    Signal     —— 可 connect / disconnect / emit 的信号对象
    QObject    —— 接受 parent 参数的空基类
    QThread    —— 基于 threading.Thread 的等价物

调用方代码（.emit(...) / .connect(...)）无需改动。
"""
from __future__ import annotations

import threading
from typing import Any, Callable


class Signal:
    """pyqtSignal 的最小替代：同步回调列表。"""

    def __init__(self, *types: Any) -> None:
        self._types = types
        self._slots: list[Callable[..., Any]] = []
        self._lock = threading.RLock()

    def connect(self, slot: Callable[..., Any]) -> None:
        with self._lock:
            if slot not in self._slots:
                self._slots.append(slot)

    def disconnect(self, slot: Callable[..., Any] | None = None) -> None:
        with self._lock:
            if slot is None:
                self._slots.clear()
            elif slot in self._slots:
                self._slots.remove(slot)

    def emit(self, *args: Any) -> None:
        with self._lock:
            slots = list(self._slots)
        for slot in slots:
            try:
                slot(*args)
            except Exception:  # noqa: BLE001 —— 单个订阅者异常不能打断发布者
                import logging

                logging.getLogger(__name__).exception("signal slot failed")

    def __len__(self) -> int:
        return len(self._slots)


def pyqtSignal(*types: Any) -> Signal:  # noqa: N802 —— 保持上游命名
    return Signal(*types)


class QObject:
    """占位 QObject：上游只用到 parent 透传，这里接受并忽略。"""

    def __init__(self, parent: Any = None) -> None:
        self._parent = parent


class QThread(threading.Thread):
    """占位 QThread：按标准线程启动，保留 start()/exec() 语义。"""

    def __init__(self, parent: Any = None) -> None:
        super().__init__(daemon=True)
        self._parent = parent

    def exec(self) -> None:  # 上游可能调用事件循环，这里直接跑 run()
        self.run()
