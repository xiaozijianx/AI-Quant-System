# -*- coding: utf-8 -*-
"""价格行为分析页的**页面级偏好**（不与会话绑定）。

为什么单独一个文件：AI 助手那边的模型是**会话维度**的（每个会话记自己的
provider），而本页是「选一次、之后一直用它」——两者语义不同，不能共用会话状态，
但配置来源相同（同一个 ``agent_config/providers.yaml``）。

存放：``agent_config/pa_analysis.json``（与 provider_default.json / pa_notify.json 同级）

字段：
    * ``provider_alias``      页面选中的模型配置别名（空 = 跟随系统默认）
    * ``range_neutral_gate``  执行层闸门：交易区间 + 无方向 → 不下单（默认 True）
    * ``coherence_checks``    严格一致性校验（上游 coherence 三项，**默认 True** = 有意偏离）
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any

from . import data_paths

logger = logging.getLogger(__name__)

PREFS_PATH = data_paths.CONFIG_DIR / "pa_analysis.json"

_DEFAULTS: dict[str, Any] = {
    "provider_alias": "",
    "range_neutral_gate": True,
    "coherence_checks": True,
    "experience_enabled": False,
    # 全局分析并发上限（含批量扫描、单票分析、追问），见 concurrency.py
    "max_concurrent": 2,
    # 排队最长等待秒数，超时给用户明确错误而不是静默卡住
    "queue_timeout_sec": 300,
    # Web 设置面板：页面级交互参数（不写入上游 settings）
    "live_refresh_ms": 3000,
    "demo_auto_delay_ms": 1400,
    "tree_play_ms": 750,
    "context_warning_pct": 80,
    "default_bars": 100,
}


def load() -> dict[str, Any]:
    """读取偏好；文件缺失或损坏都退回默认值（不抛错，页面不能因此白屏）。"""
    data = dict(_DEFAULTS)
    try:
        if PREFS_PATH.exists():
            raw = json.loads(PREFS_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for key, default in _DEFAULTS.items():
                    if key in raw:
                        data[key] = _coerce(default, raw[key])
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取页面偏好失败（用默认值）: %s", exc)
    return data


def _coerce(default: Any, value: Any) -> Any:
    """按默认值的类型收敛，避免 JSON 里写出 "false" 这种字符串。"""
    if isinstance(default, bool):
        if isinstance(value, str):
            return value.strip().lower() in ("1", "true", "yes", "on")
        return bool(value)
    if isinstance(default, int):
        try:
            return int(value)
        except Exception:  # noqa: BLE001
            return default
    return "" if value is None else str(value)


def get(key: str, fallback: Any = None) -> Any:
    """读单个字段（未知 key 返回 fallback）。"""
    if key not in _DEFAULTS:
        return fallback
    return load().get(key, fallback)


def save(**updates: Any) -> dict[str, Any]:
    """合并写入偏好（原子替换，避免半截文件）。"""
    data = load()
    for key, value in updates.items():
        if key in _DEFAULTS:
            data[key] = _coerce(_DEFAULTS[key], value)
    try:
        PREFS_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = PREFS_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, PREFS_PATH)
    except Exception as exc:  # noqa: BLE001
        logger.warning("写入页面偏好失败: %s", exc)
    return data


def provider_alias() -> str:
    """页面选中的模型别名；空字符串表示「跟随系统默认」。"""
    return str(load().get("provider_alias") or "").strip()


def set_provider_alias(alias: str) -> str:
    """记住页面选中的模型（传空字符串 = 恢复跟随系统默认）。"""
    value = (alias or "").strip()
    save(provider_alias=value)
    return value


def range_neutral_gate() -> bool:
    """执行层闸门开关。"""
    return bool(load().get("range_neutral_gate", True))


def set_range_neutral_gate(on: bool) -> bool:
    """切换执行层闸门，返回切换后的值。"""
    save(range_neutral_gate=bool(on))
    return bool(on)


def coherence_checks() -> bool:
    """严格一致性校验开关（上游 ``ValidationSettings`` 的 coherence 三项）。

    **默认 True**，与上游默认相反 —— 这是一处有意偏离（E 类，记入差异登记表）：
    离线复核 200 条真实记录 / 358 份阶段输出，严格校验只多拒了 1 份（0.28%），
    且拒的理由是 ``gate_trace[2].reason: boilerplate text not allowed``（决策节点写套话），
    正是可审计性该抓的问题；代价几乎为零。想逐字对齐上游就把它关掉。
    """
    return bool(load().get("coherence_checks", True))


def set_coherence_checks(on: bool) -> bool:
    """切换严格一致性校验，返回切换后的值。"""
    save(coherence_checks=bool(on))
    return bool(on)


def experience_enabled() -> bool:
    """是否把经验库案例注入阶段二提示词。

    **默认 False**，与上游 ``experience_max_entries=0`` 一致。打开需要两个条件：
    开关为真 **且** 目标周期位置至少有 ``MIN_CASES_PER_STATE``（5）条已结案案例，
    后者在 ``services/pa_analysis/experience.py::GatedExperienceReader`` 里强制执行。
    """
    return bool(load().get("experience_enabled", False))


def set_experience_enabled(on: bool) -> bool:
    """切换经验库注入，返回切换后的值。"""
    save(experience_enabled=bool(on))
    return bool(on)


_UI_DEFAULTS: dict[str, int] = {
    "live_refresh_ms": 3000,
    "demo_auto_delay_ms": 1400,
    "tree_play_ms": 750,
    "context_warning_pct": 80,
    "default_bars": 100,
}


def _clamp_int(value: Any, low: int, high: int, default: int) -> int:
    try:
        number = int(value)
    except Exception:  # noqa: BLE001
        return default
    return max(low, min(high, number))


def ui() -> dict[str, int]:
    """Web 设置面板的交互参数（带边界收敛，避免写出不可用值）。"""
    data = load()
    return {
        "live_refresh_ms": _clamp_int(data.get("live_refresh_ms"), 1000, 10000, 3000),
        "demo_auto_delay_ms": _clamp_int(data.get("demo_auto_delay_ms"), 300, 5000, 1400),
        "tree_play_ms": _clamp_int(data.get("tree_play_ms"), 300, 3000, 750),
        "context_warning_pct": _clamp_int(data.get("context_warning_pct"), 50, 95, 80),
        "default_bars": _clamp_int(data.get("default_bars"), 20, 5000, 100),
    }


def save_ui(**updates: Any) -> dict[str, int]:
    """保存 Web 设置；只接受已知字段，并按 ``ui()`` 的边界收敛。"""
    current = ui()
    for key in _UI_DEFAULTS:
        if key in updates and updates[key] is not None:
            current[key] = updates[key]
    save(**current)
    return ui()
