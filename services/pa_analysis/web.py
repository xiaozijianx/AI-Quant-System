# -*- coding: utf-8 -*-
"""页面层业务：配置 / 行情帧 / 两阶段分析 SSE 流 / 记录列表。

routes/pa_analysis 只做参数绑定，逻辑全在这里。

设计要点（对应上游 PA_Agent GUI 的几处关键行为）：

1. **快照冻结**：上游在点"提交分析"时冻结 K 线，保证模型看到的数据与图上
   显示的一致。这里用 ``_frame_cache`` 缓存最近一次 build 的 KlineFrame，
   ``/frame`` 与 ``/stream`` 共用同一份（TTL 内），避免图上和模型看到的
   不是同一批 K 线。
2. **增量事件流**：编排器是同步 Python（内部用 OpenAI 流式接口），这里把
   回调塞进线程安全的 asyncio.Queue，转成 SSE：
   start → frame → event → reasoning/content（增量）→ result → done。
3. **取消**：浏览器断开 SSE 时置 CancelToken，编排器在下一个检查点退出，
   并照常落 partial 记录（与上游"取消也留档"一致）。
4. **用量提示**：一次分析 10~16 万 input token（阶段二会重发阶段一全文 +
   多份策略提示词），页面上必须显式告知，不能让人以为只花了一点钱。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any, AsyncIterator, Callable
from zoneinfo import ZoneInfo

from . import RECORDS_DIR, profiles
from .datafeed import (
    DEFAULT_BARS_BY_TF,
    TIMEFRAMES,
    DataFeedError,
    build_frame,
    frame_summary,
)
from . import prefs
from .web_frame import (  # noqa: E402
    DEFAULT_BARS,
    MAX_BARS,
    MIN_BARS,
    _bar_date,
    _clamp_bars,
    _frame_or_build,
    _lookup_snapshot,
    _register_snapshot,
    _snapshot_id,
    bar_status_payload,
    candles_payload,
    frame_limits,
    frame_payload,
)
from .web_stream import (  # noqa: E402
    _sse,
    _safe_provider,
    _stream_analysis,
    _stream_chat,
    _stream_demo,
    _stream_resume,
    chat_stream_response,
    demo_stream_response,
    resume_stream_response,
    stream_response,
)
from .provider import (
    ProviderNotConfigured,
    api_key_configured,
    build_settings,
    list_options,
    load_provider,
)
from .runner import (
    DEFAULT_INCREMENTAL_THRESHOLD,
    PARunner,
    AnalysisNotConfigured,
    normalize_mode,
)
from .concurrency import AnalysisBusy, snapshot as concurrency_snapshot
from .web_records import (
    _empty_settings,
    _light_runner,
    chat_open_payload,
    cost_payload,
    demo_open_payload,
    demo_records_payload,
    notify_config_payload,
    notify_send_payload,
    record_payload,
    records_payload,
    resume_plan_payload,
    writeback_payload,
)

logger = logging.getLogger(__name__)



# ── REST 负载 ─────────────────────────────────────────────────────────────────


def config_payload() -> dict[str, Any]:
    """页面初始化：可用周期 + 当前模型（脱敏）+ 最近分析过的标的。"""
    provider = None
    configured = False
    # 页面级选中（不与会话绑定）：空 = 跟随系统默认 provider
    selected_alias = prefs.provider_alias()
    try:
        snap = load_provider(selected_alias or None)
        provider = snap.public()
        provider["selected_alias"] = snap.alias
        settings = build_settings(snap.alias)
        configured = api_key_configured(settings)
    except ProviderNotConfigured as exc:
        provider = {"error": str(exc)}
    except Exception as exc:  # noqa: BLE001 —— 配置损坏不应让页面白屏
        logger.warning("读取模型配置失败: %s", exc)
        provider = {"error": str(exc)}

    try:
        providers = list_options(selected=selected_alias)
    except Exception as exc:  # noqa: BLE001
        logger.warning("列出模型配置失败: %s", exc)
        providers = []

    recent: list[dict[str, Any]] = []
    try:
        files = sorted(RECORDS_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)[:20]
        for path in files:
            data = json.loads(path.read_text(encoding="utf-8"))
            meta = data.get("meta") or {}
            if not meta.get("symbol"):
                continue
            item = {"symbol": meta.get("symbol", ""), "timeframe": meta.get("timeframe", "")}
            if item not in recent:
                recent.append(item)
    except Exception:  # noqa: BLE001
        recent = []
    # 明细缓存里已经落过盘的大票兜底几个常用标的，避免空列表
    defaults = [{"symbol": "600519.SH", "timeframe": "1d"}]
    for item in defaults:
        if item not in recent and len(recent) < 12:
            recent.append(item)

    # 数据源探活（只读、不抛异常）：日线 PG / 分钟线 miniQMT / 兜底 AkShare
    try:
        from . import xtdata_source

        qmt_info = xtdata_source.describe()
    except Exception:  # noqa: BLE001
        qmt_info = {"available": False, "error": "适配器不可用"}

    return {
        "configured": configured,
        "provider": provider,
        "providers": providers,
        "selected_alias": selected_alias,
        "timeframes": [{"value": k, "label": v} for k, v in TIMEFRAMES.items()],
        "defaults": {
            "symbol": "600519.SH",
            "timeframe": "1d",
            "bars": DEFAULT_BARS_BY_TF.get("1d", DEFAULT_BARS),
            "stance": "balanced",
        },
        "bars_by_timeframe": dict(DEFAULT_BARS_BY_TF),
        "bars_range": {"min": MIN_BARS, "max": MAX_BARS, "default": DEFAULT_BARS},
        # 上游语义：新增已收盘 K 线 ≤ 阈值自动增量；0 = 关闭自动增量
        "incremental_threshold": DEFAULT_INCREMENTAL_THRESHOLD,
        "ui": prefs.ui(),
        "policy": _policy_payload(),
        "validation": _validation_payload(),
        "experience": _experience_payload(),
        "concurrency": concurrency_snapshot(),
        "data_sources": {
            "daily": "PostgreSQL trade_stock_daily（前复权）",
            # AkShare 兜底拿到的是不复权价，别在页面上统一标「前复权」骗自己
            "minute": "miniQMT xtdata（前复权）" if qmt_info.get("available") else "AkShare（不复权，兜底）",
            "qmt": qmt_info,
            "adjust": "日线前复权 · 分钟按实际数据源（每帧的「复权」以图表数据条为准）",
        },
        "stances": [
            {"value": "conservative", "label": "保守"},
            {"value": "balanced", "label": "均衡"},
            {"value": "aggressive", "label": "激进"},
            # 审核项 A1：上游枚举是 extreme_aggressive；写成 very_aggressive 会被
            # normalize_stance 静默降级为 conservative（最激进档变成最保守档）。
            {"value": "extreme_aggressive", "label": "极度激进"},
        ],
        "recent_symbols": recent[:12],
    }


def incremental_payload(
    symbol: str,
    timeframe: str = "1d",
    bars: Any = None,
    *,
    snapshot_id: str | None = None,
    threshold: int = DEFAULT_INCREMENTAL_THRESHOLD,
    profile: str = "624",
) -> dict[str, Any]:
    """增量分析预检：有没有上次记录、这次能复用多少根新增 K 线。

    只读记录 + 读帧，不调用模型；页面切标的/周期、改阈值时调用。
    返回的 ``auto`` 表示「按当前阈值，这次提交会不会自动走增量」。
    """
    n = _clamp_bars(bars, timeframe)
    frame = _lookup_snapshot(snapshot_id, symbol=symbol, timeframe=timeframe)
    if frame is None:
        frame = _frame_or_build(symbol, timeframe, n, refresh=False)
    status = _light_runner(profile).incremental_status(frame, threshold)
    status["snapshot_id"] = _snapshot_id(frame)
    status["symbol"] = symbol
    status["timeframe"] = timeframe
    return status


# ── SSE：跑一次两阶段分析 ─────────────────────────────────────────────────────


def _policy_payload() -> dict[str, Any]:
    """执行层规则开关（当前一条：交易区间 + 无方向 → 不下单）。"""
    try:
        from . import policy

        return {
            "range_neutral_gate": policy.enabled(),
            "range_neutral_gate_label": "交易区间内无方向时强制不下单",
            "range_neutral_gate_note": policy.GATE_REASON,
        }
    except Exception:  # noqa: BLE001
        return {"range_neutral_gate": True}


def policy_payload(range_neutral_gate: bool) -> dict[str, Any]:
    """切换执行层闸门并持久化（关掉 = 与上游逐字一致的行为）。"""
    prefs.set_range_neutral_gate(range_neutral_gate)
    return {"ok": True, "policy": _policy_payload()}


def _validation_payload() -> dict[str, Any]:
    """校验强度开关（P1-4）：coherence 三项是否参与校验。"""
    try:
        return {
            "coherence_checks": prefs.coherence_checks(),
            "coherence_checks_label": "严格一致性校验（coherence 三项）",
            "coherence_checks_note": (
                "开启后：跨字段一致性、trace 与 K 线对应关系、订单与 trace 语义一致性"
                "都参与校验，不通过会触发定向重试（多花 token、多等时间）；"
                "关闭 = 与上游默认行为逐字一致。"
            ),
        }
    except Exception:  # noqa: BLE001
        return {"coherence_checks": False}


def validation_payload(coherence_checks: bool) -> dict[str, Any]:
    """切换校验强度并持久化。"""
    prefs.set_coherence_checks(coherence_checks)
    return {"ok": True, "validation": _validation_payload()}


def _experience_payload() -> dict[str, Any]:
    """经验库现状（P1-1）：开关 + 每个周期位置有多少条已结案案例。"""
    from . import experience

    try:
        st = experience.status()
    except Exception as exc:  # noqa: BLE001
        logger.warning("读取经验库失败: %s", exc)
        st = {"total": 0, "by_state": {}, "ready_states": [], "ready": False,
              "min_cases_per_state": experience.MIN_CASES_PER_STATE}
    enabled = prefs.experience_enabled()
    return {
        "enabled": enabled,
        "usable": bool(enabled and st.get("ready")),
        "label": "注入经验库案例（同周期位置的历史成败）",
        "note": (
            "阶段二会附上 3 条同周期位置、方向/形态最接近的历史案例（成功与失败都放），"
            "只作对照，不得据此改写独立判断。同一周期位置不足 5 条时自动不注入。"
        ),
        "total": int(st.get("total") or 0),
        "min_cases_per_state": int(st.get("min_cases_per_state") or 0),
        "ready_states": st.get("ready_states") or [],
        "by_state": st.get("by_state") or {},
    }


def experience_payload(*, enabled: bool | None = None, rebuild: bool = False) -> dict[str, Any]:
    """切换经验库注入 / 重建案例库（重建完全离线，不调模型）。"""
    result: dict[str, Any] = {"ok": True}
    if enabled is not None:
        prefs.set_experience_enabled(enabled)
    if rebuild:
        from . import experience

        result["rebuild"] = experience.build()
    result["experience"] = _experience_payload()
    return result


def provider_payload(alias: str) -> dict[str, Any]:
    """切换页面使用的模型并记住（不与会话绑定）。

    返回切换后的模型摘要 + 可用列表；``alias`` 传空字符串 = 恢复跟随系统默认。
    """
    value = prefs.set_provider_alias(alias)
    try:
        snap = load_provider(value or None)
        provider = snap.public()
        provider["selected_alias"] = snap.alias
        configured = api_key_configured(build_settings(snap.alias))
    except ProviderNotConfigured as exc:
        provider = {"error": str(exc)}
        configured = False
    return {
        "ok": True,
        "selected_alias": value,
        "provider": provider,
        "configured": configured,
        "providers": list_options(selected=value),
    }
