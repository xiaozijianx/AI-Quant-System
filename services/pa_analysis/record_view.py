# -*- coding: utf-8 -*-
"""记录 → 页面视图的纯函数。

从 ``runner.py`` 抽出，避免「跑分析」和「记录展示」两件事继续长在同一个
1100+ 行模块里；本模块不 import ``runner``，只依赖提示词目录与上游
``pa_agent`` 的只读接口，可被 web/demo/resume/compare 独立复用。
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from . import PROMPT_DIR

logger = logging.getLogger(__name__)


def _first(mapping: dict[str, Any], *keys: str, default: Any = None) -> Any:
    for key in keys:
        if key in mapping and mapping[key] not in (None, "", [], {}):
            return mapping[key]
    return default


def prompt_composition(raw: dict[str, Any]) -> dict[str, Any]:
    """量一次阶段二提示词里各部分的字符占比（P1-8，纯离线、0 token）。

    用途是回答「450 KB 策略库到底灌进去多少」：上游默认
    ``stage2_load_full_strategy_library=False``，只按路由结果加载；
    这里把实际字符数摊开给调试 tab 看，避免凭感觉猜成本。

    返回 ``{}`` 表示这次没有阶段二（闸门短路或失败）。
    """
    if not isinstance(raw, dict):
        return {}
    messages = raw.get("stage2_messages") or []
    if not messages:
        return {}
    system = ""
    user = ""
    for msg in messages:
        content = str(msg.get("content") or "")
        if msg.get("role") == "system" and not system:
            system = content
        elif len(content) > len(user):
            user = content
    files = list(raw.get("strategy_files_used") or [])
    file_chars = 0
    for name in files:
        try:
            path = Path(PROMPT_DIR) / str(name)
            if path.exists():
                file_chars += len(path.read_text(encoding="utf-8", errors="ignore"))
        except Exception:  # noqa: BLE001
            continue
    total = len(system) + len(user)
    table_chars = sum(
        len(line) + 1 for line in user.splitlines() if line.strip().startswith("|")
    )
    return {
        "prompt_chars": total,
        "system_chars": len(system),
        "user_chars": len(user),
        "strategy_files": len(files),
        "strategy_chars": file_chars,
        "strategy_pct": round(100.0 * file_chars / total, 1) if total else 0.0,
        "table_chars": table_chars,
        "table_pct": round(100.0 * table_chars / total, 1) if total else 0.0,
        "library_chars": _library_chars(),
    }


_LIBRARY_CACHE: dict[str, tuple[float, int]] = {}


def _library_chars() -> int:
    """整个提示词库的字符数（缓存 1 小时，只用来做占比参照）。"""
    now = time.time()
    cached = _LIBRARY_CACHE.get("v")
    if cached is not None and now - cached[0] < 3600:
        return cached[1]
    total = 0
    try:
        for path in Path(PROMPT_DIR).rglob("*.txt"):
            total += len(path.read_text(encoding="utf-8", errors="ignore"))
    except Exception as exc:  # noqa: BLE001
        logger.debug("统计提示词库大小失败: %s", exc)
    _LIBRARY_CACHE["v"] = (now, total)
    return total


def _record_id(record: Any) -> str:
    """用 basename 规则反推记录 id（与落盘文件名一致）。"""
    try:
        from pa_agent.records.pending_writer import _build_basename  # type: ignore[import-not-found]

        return _build_basename(record)
    except Exception:  # noqa: BLE001 —— dict 走不通时按 meta 手拼，规则同上
        pass
    try:
        data = record if isinstance(record, dict) else record.model_dump()
        meta = data.get("meta") or {}
        ts_ms = meta.get("timestamp_local_ms")
        symbol = meta.get("symbol") or ""
        timeframe = meta.get("timeframe") or ""
        if ts_ms is None or not symbol:
            return ""
        stamp = datetime.utcfromtimestamp(int(ts_ms) / 1000) + timedelta(hours=8)
        return f"{stamp.strftime('%Y-%m-%d_%H-%M-%S')}_{symbol}_{timeframe}"
    except Exception:  # noqa: BLE001
        return ""


def _prompt_files(raw: dict[str, Any]) -> dict[str, list[str]]:
    """上游「调试」tab：阶段一/二加载了哪些 .txt（上游 `stage1_prompt_txt_files` 等）。"""
    import pa_agent.ai.prompt_assembler as pa_assembler  # type: ignore[import-not-found]

    s1 = raw.get("stage1_diagnosis") or {}
    strategy_files = list(raw.get("strategy_files_used") or [])
    direction = str(s1.get("direction") or "")
    out: dict[str, list[str]] = {"stage1": [], "stage2": []}
    try:
        out["stage1"] = list(pa_assembler.stage1_prompt_txt_files())
    except Exception:  # noqa: BLE001
        out["stage1"] = []
    try:
        out["stage2"] = list(
            pa_assembler.stage2_prompt_txt_files(strategy_files, direction=direction)
        )
    except Exception:  # noqa: BLE001
        out["stage2"] = strategy_files
    return out


def _trader_equation(dec: dict[str, Any], direction: str) -> dict[str, Any]:
    """上游「决策」tab 的交易者方程：R:R、胜率、TP1 是否 ≥ 1.0R。

    上游口径：TP1 用于 1.0–1.5R 的交易者方程，TP2 不参与方程。
    """
    try:
        entry = float(dec.get("entry_price") or 0)
        stop = float(dec.get("stop_loss_price") or 0)
        tp1 = float(dec.get("take_profit_price") or 0)
        tp2 = float(dec.get("take_profit_price_2") or 0)
    except (TypeError, ValueError):
        return {}
    order_direction = str(dec.get("order_direction") or "")
    order_type = str(dec.get("order_type") or "")
    if not (entry and stop and tp1) or entry == stop:
        return {}
    risk = abs(entry - stop)
    reward1 = abs(tp1 - entry)
    reward2 = abs(tp2 - entry) if tp2 else 0.0
    rr = reward1 / risk if risk else 0.0
    # 方向一致性：做多应 sl < entry < tp1；做空相反
    side = order_direction or ("long" if tp1 > entry else "short")
    if "空" in side or side.lower() in ("short", "sell"):
        consistent = stop > entry > tp1
    else:
        consistent = stop < entry < tp1
    win_rate = dec.get("estimated_win_rate")
    try:
        win_rate_val = float(win_rate) if win_rate is not None and win_rate != "" else None
    except (TypeError, ValueError):
        win_rate_val = None
    return {
        "order_type": order_type,
        "order_direction": side,
        "entry": entry,
        "stop": stop,
        "tp1": tp1,
        "tp2": tp2 or None,
        "risk": round(risk, 4),
        "reward1": round(reward1, 4),
        "reward2": round(reward2, 4) if reward2 else None,
        "rr": round(rr, 2),
        "rr_tp2": round(reward2 / risk, 2) if (risk and reward2) else None,
        "win_rate": win_rate_val,
        "consistent": consistent,
        "passed": bool(consistent and rr >= 1.0),
    }


def record_to_view(record: Any) -> dict[str, Any]:
    """把 AnalysisRecord 压成页面直接可渲染的结构。"""
    try:
        raw = record.model_dump()
    except Exception:  # noqa: BLE001 —— 兼容 dict
        raw = dict(record or {})

    meta = raw.get("meta") or {}
    s1 = raw.get("stage1_diagnosis") or {}
    s2 = raw.get("stage2_decision") or {}
    usage = raw.get("usage_total") or {}
    exception = raw.get("exception") or {}

    terminal = s2.get("terminal") or {}
    # 上游把下单字段收在 stage2_decision.decision 里（与 stage1 顶层平铺不同）
    dec = s2.get("decision") or {}
    return {
        "symbol": meta.get("symbol", ""),
        "timeframe": meta.get("timeframe", ""),
        "bar_count": meta.get("bar_count", 0),
        "timestamp": meta.get("timestamp_local_iso", ""),
        "stance": meta.get("decision_stance", ""),
        "incremental_new_bar_count": meta.get("incremental_new_bar_count") or 0,
        "provider": meta.get("ai_provider") or {},
        "stage1": {
            "cycle_position": s1.get("cycle_position", ""),
            "alternative_cycle_position": s1.get("alternative_cycle_position"),
            "direction": s1.get("direction", ""),
            "gate_result": s1.get("gate_result", ""),
            "diagnosis_confidence": s1.get("diagnosis_confidence"),
            "spike_stage": s1.get("spike_stage"),
            "market_phase": s1.get("market_phase"),
            "detected_patterns": s1.get("detected_patterns", []) or [],
            "key_signals": s1.get("key_signals", []) or [],
            "risk_warning": s1.get("risk_warning", "") or "",
            # 上游「决策」面板与图表叠加用的结构位（字符串或 “a-b” 区间）
            "support_levels": s1.get("support_levels", []) or [],
            "resistance_levels": s1.get("resistance_levels", []) or [],
            "gate_trace": s1.get("gate_trace", []) or [],
            "bar_by_bar_summary": s1.get("bar_by_bar_summary", []) or [],
        },
        "stage2": {
            "order_type": _first(dec, "order_type", default="") or _first(s2, "order_type", default="") or "",
            "order_direction": _first(dec, "order_direction", default="") or "",
            "entry_price": _first(dec, "entry_price"),
            "stop_loss_price": _first(dec, "stop_loss_price"),
            "take_profit_price": _first(dec, "take_profit_price"),
            "take_profit_price_2": _first(dec, "take_profit_price_2"),
            "entry_rule": _first(dec, "entry_rule", default="") or "",
            "invalidation_condition": _first(dec, "invalidation_condition", default="") or "",
            "trade_confidence": _first(dec, "trade_confidence", default=_first(s2, "trade_confidence")),
            "reasoning": _first(dec, "reasoning", default="") or "",
            "key_factors": dec.get("key_factors", []) or [],
            "watch_points": _first(dec, "watch_points", default="") or "",
            "risk_assessment": _first(dec, "risk_assessment", default="") or "",
            "terminal_outcome": terminal.get("outcome", "") if isinstance(terminal, dict) else "",
            "terminal_label": terminal.get("label", "") if isinstance(terminal, dict) else "",
            "decision_trace": s2.get("decision_trace", []) or [],
        },
        "strategy_files_used": raw.get("strategy_files_used", []) or [],
        "experience_loaded": [
            e.get("path") or e.get("file") or str(e)
            for e in (raw.get("experience_loaded") or [])
        ],
        # 上游「调试」tab：阶段一/二加载的提示词文件清单
        "prompt_files": _prompt_files(raw),
        # P1-8：阶段二提示词的字符构成（系统提示 / 策略文件 / K 线表各占多少）
        "composition": prompt_composition(raw),
        # 上游「未来走势预期」tab：上游默认关闭 next_bar_prediction，所以这里常常是 None
        "next_bar_prediction": s2.get("next_bar_prediction"),
        "next_cycle_prediction": s2.get("next_cycle_prediction"),
        # 上游「决策」tab 的交易者方程：TP1 需 ≥ 1.0R 才算通过
        "equation": _trader_equation(dec, s1.get("direction", "")),
        # 页面上用它去 /records/{id} 拉「原始」tab 需要的大字段
        "record_id": _record_id(raw),
        "usage": {
            "input": usage.get("input_tokens") or usage.get("prompt_tokens") or 0,
            "cached": usage.get("cached_input_tokens") or usage.get("cached_prompt_tokens") or 0,
            "output": usage.get("output_tokens") or usage.get("completion_tokens") or 0,
        },
        "exception": {
            "category": exception.get("category", ""),
            "message": exception.get("message", ""),
            "stage": exception.get("stage", ""),
        }
        if exception
        else None,
        "raw": raw,
    }
