# -*- coding: utf-8 -*-
"""SSE 流程：两阶段分析 / 追问 / 演示回放 / 断点续跑。

从 web.py 抽出。web.py 继续负责 REST 负载与页面配置，并在顶部重导出这里的
stream_* 入口，routes/profile_stream 的 import 不变。
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from typing import Any, AsyncIterator

from . import RECORDS_DIR, prefs, profiles
from .concurrency import AnalysisBusy
from .datafeed import DataFeedError, frame_summary
from .provider import (
    ProviderNotConfigured,
    api_key_configured,
    build_settings,
    load_provider,
)
from .runner import (
    DEFAULT_INCREMENTAL_THRESHOLD,
    PARunner,
    AnalysisNotConfigured,
    normalize_mode,
)
from .web_frame import (
    DEFAULT_BARS,
    _clamp_bars,
    _frame_or_build,
    _lookup_snapshot,
    _register_snapshot,
    _snapshot_id,
    candles_payload,
    frame_limits,
)

logger = logging.getLogger(__name__)

# 等待 K 线收盘：每 30s 重推一次剩余时间；超过这个秒数就不等了（正常一根最长 5.5 小时）
WAIT_HEARTBEAT_SECONDS = 30
MAX_WAIT_SECONDS = 8 * 3600



class _WaitCancelled(Exception):
    """等收盘期间用户点了「取消」：由工作线程捕获后结束 SSE。"""


def _wait_for_bar_close(push: Any, cancel_token: Any, timeframe: str) -> bool:
    """等「正在形成的这根」收盘，返回是否真的等过。

    上游语义（gui/main_window.py:2068 ``_arm_wait_for_bar_close``)：先把未完成的根
    等收盘再抓数据。这里把阻塞逻辑收拢成一个函数，便于单测与以后换成后台任务；
    ``push`` 是 SSE 事件回调，``cancel_token`` 由前端「取消」触发。

    返回 ``False`` 表示无需等待（已收盘 / 午休 / 非交易日 / 时钟明显异常），
    调用方照常用最新已收盘 K 线分析。
    """
    from .datafeed import bar_clock

    try:
        clock = bar_clock(timeframe)
    except Exception:  # noqa: BLE001 —— 时钟不可用就当不等待
        logger.exception("计算 K 线收盘时刻失败")
        clock = {"seconds": 0}
    seconds = int(clock.get("seconds") or 0)
    # 正常最多等一根（日线 ≤ 5.5 小时）。真等出 8 小时说明时钟/日历串了，
    # 与其把线程挂一夜，不如按「已收盘」直接跑，并把原因告诉用户。
    if seconds > MAX_WAIT_SECONDS:
        push(
            "warn",
            {
                "message": (
                    f"距离下一个 K 线收盘还有 {seconds // 3600} 小时，"
                    "按当前时钟判断不像盘中；本次不等待，直接用最新已收盘 K 线分析。"
                ),
                "kind": "wait",
            },
        )
        seconds = 0
    elif clock.get("calendar") == "estimated" and seconds > 1800:
        # 审核项 M3：官方休市安排还没公布时（例如 2027 年起 chinese_calendar
        # 未覆盖），日期只能按「工作日 = 交易日」估算；若当天其实是节假日，
        # 傻等半个小时以上是纯浪费（线程占着、用户盯着倒计时）。
        push(
            "warn",
            {
                "message": (
                    "当天休市安排尚未公布（按工作日估算为交易日），不会长时间等待；"
                    "本次直接用最新已收盘 K 线分析。"
                ),
                "kind": "wait",
            },
        )
        seconds = 0
    if seconds <= 0 and clock.get("phase") in ("auction_open", "pre_session"):
        # 集合竞价/开盘前：日线已经能看到「今天这根在形成」，分钟线还没有当根
        push(
            "warn",
            {
                "message": (
                    f"现在是{clock.get('phase_text') or '开盘前'}，还没有正在形成的 K 线；"
                    "本次直接用上一交易日最后一根分析。"
                ),
                "kind": "wait",
            },
        )
    if seconds <= 0:
        return False

    push(
        "waiting",
        {**clock, "message": f"等待 {clock.get('close_at_text') or ''} 这根 K 线收盘后开始分析"},
    )
    last_push = time.monotonic()
    last_phase = clock.get("phase")
    while True:
        if cancel_token is not None and getattr(cancel_token, "is_set", lambda: False)():
            push("error", {"message": "已取消等待 K 线收盘", "kind": "cancelled"})
            raise _WaitCancelled()
        clock = bar_clock(timeframe)
        remain = int(clock.get("seconds") or 0)
        if remain <= 0:
            break
        # 每 30s 重推一次剩余时间：前端本地倒计时会漂（休眠、切标签页），
        # 也要让用户看到「从竞价等到开盘」这类时段变化
        now_mono = time.monotonic()
        if now_mono - last_push >= WAIT_HEARTBEAT_SECONDS or clock.get("phase") != last_phase:
            last_push = now_mono
            last_phase = clock.get("phase")
            push(
                "waiting",
                {
                    **clock,
                    "message": (
                        f"等待 {clock.get('close_at_text') or ''} 这根 K 线收盘后开始分析"
                        + (f"（当前：{clock.get('phase_text')}）" if clock.get("phase_text") else "")
                    ),
                },
            )
        step = 1 if remain <= 60 else (5 if remain <= 300 else 30)
        time.sleep(min(step, remain))
    push(
        "waiting",
        {
            "timeframe": timeframe,
            "seconds": 0,
            "close_at": "",
            "close_at_text": "",
            "next_day": False,
            "already_closed": True,
            "in_session": False,
            "message": "K 线已收盘，开始抓取数据",
        },
    )
    return True


def _sse(event: str, payload: Any) -> str:
    body = json.dumps(payload, ensure_ascii=False, default=str)
    return f"event: {event}\ndata: {body}\n\n"


def _sse_view(view: Any) -> dict[str, Any]:
    """结果视图：进 SSE 之前摘掉 ``raw``。

    审核项 P0-1：starlette 的 GZipMiddleware 默认排除 ``text/event-stream``，
    SSE 是明文；而 ``record_to_view`` 会把整份记录放进 ``view["raw"]``
    （实测最大 855KB，占一次 result 事件 875KB 的 98%）。页面从不用事件里的
    raw —— 调试页的「原始请求/响应」是 ``loadRaw()`` 单独打 ``/records/{id}``
    取的，所以这条通路只传结论视图。
    """
    if not isinstance(view, dict):
        return {}
    out = dict(view)
    out.pop("raw", None)
    return out


class _SseBridge:
    """把工作线程的事件安全地桥接到当前事件循环的 SSE 生成器。"""

    def __init__(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.queue: asyncio.Queue[tuple[str, Any] | None] = asyncio.Queue()
        self.started = time.time()

    def push(self, event: str, payload: Any) -> None:
        self.loop.call_soon_threadsafe(self.queue.put_nowait, (event, payload))

    def finish(self) -> None:
        self.loop.call_soon_threadsafe(self.queue.put_nowait, None)

    def start(self, worker: Any, name: str) -> None:
        threading.Thread(target=worker, name=name, daemon=True).start()

    async def drain(self) -> AsyncIterator[str]:
        while True:
            item = await self.queue.get()
            if item is None:
                return
            event, payload = item
            yield _sse(event, payload)


def stream_response(
    *,
    symbol: str,
    timeframe: str = "1d",
    bars: Any = None,
    stance: str = "balanced",
    alias: str | None = None,
    snapshot_id: str | None = None,
    mode: str = "auto",
    incremental_threshold: int = DEFAULT_INCREMENTAL_THRESHOLD,
    wait_close: bool = False,
    profile: str = "624",
    alignment: str = "system",
    thinking: bool | None = None,
    reasoning_effort: str | None = None,
) -> AsyncIterator[str]:
    """返回 SSE 异步生成器（FastAPI StreamingResponse 直接吃）。

    ``alias`` 留空时用**页面记住的模型**（``agent_config/pa_analysis.json``），
    再留空才跟系统默认——不与会话绑定。
    """
    spec = profiles.get_profile(profile)
    resolved_alias = (alias or "").strip() or (prefs.provider_alias() or None)
    if spec.id != "624":
        from .profile_stream import stream_profile

        return stream_profile(
            profile=spec.id,
            symbol=symbol,
            timeframe=timeframe,
            bars=bars,
            stance=stance,
            alias=resolved_alias,
            snapshot_id=snapshot_id,
            mode=mode,
            incremental_threshold=incremental_threshold,
            wait_close=wait_close,
            alignment=alignment,
            thinking=thinking,
            reasoning_effort=reasoning_effort,
        )
    return _stream_analysis(
        symbol=symbol,
        timeframe=timeframe,
        bars=bars,
        stance=stance,
        alias=resolved_alias,
        snapshot_id=snapshot_id,
        mode=mode,
        incremental_threshold=incremental_threshold,
        wait_close=wait_close,
        alignment=alignment,
        thinking=thinking,
        reasoning_effort=reasoning_effort,
    )


async def _stream_analysis(
    *,
    symbol: str,
    timeframe: str,
    bars: Any,
    stance: str,
    alias: str | None,
    snapshot_id: str | None = None,
    mode: str = "auto",
    incremental_threshold: int = DEFAULT_INCREMENTAL_THRESHOLD,
    wait_close: bool = False,
    alignment: str = "system",
    thinking: bool | None = None,
    reasoning_effort: str | None = None,
) -> AsyncIterator[str]:
    mode_value = normalize_mode(mode)
    bridge = _SseBridge()
    push = bridge.push
    finish = bridge.finish

    limit = _clamp_bars(bars, timeframe)
    # 审核项 M7：取消令牌必须在工作线程之外创建。以前它在 worker 里 import + new，
    # 若客户端在 worker 真正启动前就断开，生成器 finally 拿到的是 None，
    # 「取消」永远传不进去 —— 模型调用照跑、照计费、照落记录。
    try:
        from pa_agent.util.threading import CancelToken  # type: ignore[import-not-found]

        cancel_token: Any = CancelToken()
    except Exception:  # noqa: BLE001
        cancel_token = None

    def _run_worker() -> None:
        try:
            settings = build_settings(
                alias, bar_count=limit, stance=stance, alignment=alignment,
                thinking=thinking, reasoning_effort=reasoning_effort,
            )
        except ProviderNotConfigured as exc:
            push("error", {"message": str(exc), "kind": "config"})
            finish()
            return
        except Exception as exc:  # noqa: BLE001
            push("error", {"message": f"模型配置不可用: {exc}", "kind": "config"})
            finish()
            return

        if not api_key_configured(settings):
            push("error", {"message": "当前模型没有配置 API Key，请先在「系统 → 模型」里补全", "kind": "config"})
            finish()
            return

        # 上游语义（gui/main_window.py:2068 _arm_wait_for_bar_close）：先把「正在
        # 形成的这根」等收盘，再抓最新 K 线做快照。miniQMT 不返回未完成根，所以
        # 这里等价于「等到下一个时段边界」，边界之外（已收盘/午休/非交易日）立即提交。
        try:
            waited = wait_close and _wait_for_bar_close(push, cancel_token, timeframe)
        except _WaitCancelled:
            finish()
            return

        # 审核项 A2：优先复用图表侧冻结的快照；拿不到才重建，并在事件里说明。
        # 等待过收盘就作废旧快照 —— 等的就是新数据。
        frame = None if waited else _lookup_snapshot(
            snapshot_id, symbol=symbol, timeframe=timeframe
        )
        frozen = frame is not None
        try:
            if frame is None:
                frame = _frame_or_build(symbol, timeframe, limit, refresh=waited)
        except DataFeedError as exc:
            push("error", {"message": str(exc), "kind": "data"})
            finish()
            return
        except Exception as exc:  # noqa: BLE001
            logger.exception("构建 K 线帧失败")
            push("error", {"message": f"取行情失败: {exc}", "kind": "data"})
            finish()
            return

        quality = getattr(frame, "quality", None) or {}
        runner = PARunner(
            settings=settings,
            alignment=alignment,
            thinking=thinking,
            reasoning_effort=reasoning_effort,
        )
        # 预检始终跑：auto 模式要据此决定「这次能不能增量」，页面也要显示提示
        inc_status: dict[str, Any] = {}
        try:
            inc_status = runner.incremental_status(frame, incremental_threshold)
        except Exception:  # noqa: BLE001 —— 预检失败不该阻断分析
            logger.exception("增量预检失败")
            inc_status = {}
        push(
            "start",
            {
                "symbol": symbol,
                "timeframe": timeframe,
                "bars": len(getattr(frame, "bars", []) or []),
                "stance": stance,
                "mode": mode_value,
                "incremental": inc_status,
                "provider": load_provider(alias).public() if _safe_provider(alias) else {},
                "snapshot_id": _snapshot_id(frame),
                "frozen": frozen,
                "waited": waited,
                "quality": quality,
                "thinking": bool(getattr(settings.provider, "thinking", True)),
                "reasoning_effort": str(getattr(settings.provider, "reasoning_effort", "") or ""),
                # 「持续跟踪分析」用：本次提交实际分析到的「最新已收盘 K 线」开盘时间。
                # 前端拿它当哨兵；分析期间又有新棒收盘时，done 后还能再触发一次。
                "latest_ts_open": int(getattr((getattr(frame, "bars", []) or [None])[0], "ts_open", 0) or 0),
            },
        )
        # 等过收盘就是故意重建的，不要报「快照缺失」
        if not frozen and not waited:
            push(
                "warn",
                {
                    "message": "未取到冻结快照（可能页面停留过久），已按当前行情重建；"
                    "本次分析的 K 线可能与图上显示的不完全一致。",
                },
            )
        # 数据质检告警：停牌补行占比 / 尾端陈旧等，提示「这次分析建立在什么数据上」
        for text in quality.get("warnings", []) or []:
            push("warn", {"message": text, "kind": "data"})

        push(
            "frame",
            {
                "summary": {**frame_summary(frame), **frame_limits(frame)},
                "candles": candles_payload(frame),
                "snapshot_id": _snapshot_id(frame),
                "frozen": frozen,
                "quality": quality,
            },
        )

        def on_event(name: str, label: str) -> None:
            push("event", {"name": name, "label": label})

        def on_warn(text: str, kind: str) -> None:
            push("warn", {"message": text, "kind": kind or "incremental"})

        def on_reasoning(stage: str, text: str) -> None:
            if text:
                push("reasoning", {"stage": stage, "text": text})

        def on_content(stage: str, text: str) -> None:
            if text:
                push("content", {"stage": stage, "text": text})

        try:
            result = runner.analyze(
                frame,
                on_event=on_event,
                on_reasoning=on_reasoning,
                on_content=on_content,
                cancel_token=cancel_token,
                mode=mode_value,
                incremental_threshold=incremental_threshold,
                on_warn=on_warn,
            )
            payload = result.to_dict()
            payload["view"] = _sse_view(payload.get("view"))
            push("result", payload)
        except AnalysisNotConfigured as exc:
            push("error", {"message": str(exc), "kind": "config"})
        except AnalysisBusy as exc:
            # 并发闸排队超时：明确告诉用户「没抢到槽位」，不要伪装成分析失败
            push("error", {"message": str(exc), "kind": "busy"})
        except Exception as exc:  # noqa: BLE001
            logger.exception("两阶段分析失败")
            push("error", {"message": f"分析失败: {exc}", "kind": "analysis"})
        finally:
            finish()

    def worker() -> None:
        # 审核项 M4：worker 里任何漏出去的异常都不能让 bridge 永不 finish ——
        # 否则 SSE 一直挂着，前端停在「分析中」，用户只能刷新页面。
        # finish() 只是往队列塞结束标记，重复调用无害。
        try:
            _run_worker()
        except Exception as exc:  # noqa: BLE001
            logger.exception("分析工作线程异常退出")
            try:
                push("error", {"message": f"分析中断: {exc}", "kind": "internal"})
            except Exception:  # noqa: BLE001
                pass
        finally:
            try:
                finish()
            except Exception:  # noqa: BLE001
                pass

    bridge.start(worker, "pa-analysis")

    try:
        async for chunk in bridge.drain():
            yield chunk
        yield _sse("done", {"elapsed": round(time.time() - bridge.started, 1)})
    finally:
        # 客户端断开 → 通知编排器在下一个检查点退出（照常落 partial 记录）
        try:
            if cancel_token is not None:
                cancel_token.set()
        except Exception:  # noqa: BLE001
            pass


def _safe_provider(alias: str | None) -> bool:
    try:
        load_provider(alias)
        return True
    except Exception:  # noqa: BLE001
        return False


# ── 分析后自由追问（C7） ──────────────────────────────────────────────────────


def chat_stream_response(
    record_id: str, message: str, profile: str = "624"
) -> AsyncIterator[str]:
    """返回追问 SSE 异步生成器（由路由套 StreamingResponse，与 /stream 一致）。"""
    if profiles.get_profile(profile).id != "624":
        from . import profile_stream

        return profile_stream.stream_chat(
            profile=profile, record_id=record_id, message=message
        )
    return _stream_chat(record_id, message, profile)


async def _stream_chat(
    record_id: str, message: str, profile: str = "624"
) -> AsyncIterator[str]:
    """一轮追问的 SSE 流。

    与上游 ``snapshot_klines_for_followup`` 对齐：**先把这一轮要用的 K 线刷新
    并冻结**（推 ``frame`` 事件给图表），再把同一张表交给模型；于是屏幕上看到
    的图和模型看到的表是同一份。
    """
    from .chat import ChatUnavailable, open_session

    spec = profiles.get_profile(profile)
    if spec.id != "624":
        yield _sse("error", {"message": "6.16 追问正在迁移到独立 worker，当前版本暂未开放", "kind": "chat"})
        yield _sse("done", {"elapsed": 0})
        return
    bridge = _SseBridge()
    push = bridge.push
    finish = bridge.finish

    text = (message or "").strip()
    cancel_token: Any = None

    def worker() -> None:
        nonlocal cancel_token
        try:
            from pa_agent.util.threading import CancelToken  # type: ignore[import-not-found]

            cancel_token = CancelToken()
        except Exception:  # noqa: BLE001
            cancel_token = None

        if not text:
            push("error", {"message": "追问内容为空", "kind": "input"})
            finish()
            return

        try:
            # 追问沿用页面选中的模型（不与会话绑定），与主分析保持一致
            settings = build_settings(prefs.provider_alias() or None)
        except ProviderNotConfigured as exc:
            push("error", {"message": str(exc), "kind": "config"})
            finish()
            return
        except Exception as exc:  # noqa: BLE001
            push("error", {"message": f"模型配置不可用: {exc}", "kind": "config"})
            finish()
            return

        if not api_key_configured(settings):
            push("error", {"message": "当前模型没有配置 API Key", "kind": "config"})
            finish()
            return

        runner = PARunner(settings=settings, records_dir=spec.records_dir, profile=spec.id)
        try:
            wrapper = open_session(record_id, runner, spec.records_dir)
        except ChatUnavailable as exc:
            push("error", {"message": str(exc), "kind": "chat"})
            finish()
            return
        except Exception as exc:  # noqa: BLE001
            logger.exception("建立追问会话失败")
            push("error", {"message": f"无法建立追问会话: {exc}", "kind": "chat"})
            finish()
            return

        meta = getattr(wrapper.record, "meta", None)
        symbol = str(getattr(meta, "symbol", "") or "")
        timeframe = str(getattr(meta, "timeframe", "") or "1d")
        bar_count = int(getattr(meta, "bar_count", 0) or 0) or DEFAULT_BARS

        # 1) 刷新并冻结本轮 K 线（上游：追问前刷新图表，之后冻结）
        table = ""
        try:
            frame = _frame_or_build(symbol, timeframe, bar_count, refresh=True)
            quality = getattr(frame, "quality", None) or {}
            snapshot = _register_snapshot(frame)
            push(
                "frame",
                {
                    "summary": {**frame_summary(frame), **frame_limits(frame)},
                    "candles": candles_payload(frame),
                    "snapshot_id": snapshot,
                    "frozen": True,
                    "quality": quality,
                },
            )
            for warn_text in quality.get("warnings", []) or []:
                push("warn", {"message": warn_text, "kind": "data"})
            parts = runner.chat_parts()
            assembler = parts.get("assembler")
            if assembler is not None:
                from pa_agent.ai.prompt_assembler import PromptAssembler  # type: ignore[import-not-found]

                table = PromptAssembler._render_kline_table(frame)  # noqa: SLF001
        except DataFeedError as exc:
            push("warn", {"message": f"行情刷新失败，沿用上一轮上下文: {exc}", "kind": "data"})
        except Exception as exc:  # noqa: BLE001
            logger.exception("追问的 K 线快照失败")
            push("warn", {"message": f"行情刷新失败，沿用上一轮上下文: {exc}", "kind": "data"})

        wrapper.set_snapshot_fn((lambda: table) if table else None)

        push(
            "start",
            {
                "record_id": record_id,
                "symbol": symbol,
                "timeframe": timeframe,
                "bar_count": bar_count,
                "kline_chars": len(table),
            },
        )

        def on_reasoning(chunk: str) -> None:
            if chunk:
                push("reasoning", {"text": chunk})

        def on_content(chunk: str) -> None:
            if chunk:
                push("content", {"text": chunk})

        try:
            reply = wrapper.send(
                text,
                cancel_token=cancel_token,
                on_reasoning=on_reasoning,
                on_content=on_content,
            )
            push(
                "reply",
                {
                    "content": reply.content,
                    "reasoning": reply.reasoning_content or "",
                    "usage": {
                        "prompt_tokens": reply.usage.prompt_tokens,
                        "cached_prompt_tokens": reply.usage.cached_prompt_tokens,
                        "completion_tokens": reply.usage.completion_tokens,
                        "total_tokens": reply.usage.total_tokens,
                    },
                    "totals": wrapper.usage,
                },
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("追问失败")
            push("error", {"message": f"追问失败: {exc}", "kind": "chat"})
        finally:
            finish()

    bridge.start(worker, "pa-chat")

    try:
        async for chunk in bridge.drain():
            yield chunk
        yield _sse("done", {"elapsed": round(time.time() - bridge.started, 1)})
    finally:
        try:
            if cancel_token is not None:
                cancel_token.set()
        except Exception:  # noqa: BLE001
            pass


# ── 通知（C10） ───────────────────────────────────────────────────────────────


# ── 演示模式（C9） ─────────────────────────────────────────────────────────────


def demo_stream_response(
    record_id: str | None = None, speed: float = 1.0, profile: str = "624"
) -> AsyncIterator[str]:
    """回放 SSE 生成器（由路由套 StreamingResponse，与 /stream 一致）。"""
    return _stream_demo(record_id, speed, profile)


async def _stream_demo(
    record_id: str | None, speed: float, profile: str = "624"
) -> AsyncIterator[str]:
    """按上游 DemoReplayer 的时序回放一条记录：不调用模型、不写新记录。"""
    from .demo import DemoUnavailable, pick_record, replay_steps

    started = time.time()
    try:
        rid, raw = pick_record(record_id, profiles.get_profile(profile).records_dir)
        steps = replay_steps(raw, rid)
    except DemoUnavailable as exc:
        yield _sse("error", {"message": str(exc), "kind": "demo"})
        yield _sse("done", {"elapsed": round(time.time() - started, 1), "demo": True})
        return

    pace = max(0.1, min(8.0, float(speed or 1.0)))
    for delay, event, payload in steps:
        if delay > 0:
            await asyncio.sleep(delay / pace)
        yield _sse(event, payload)
    yield _sse("done", {"elapsed": round(time.time() - started, 1), "demo": True})


# ── 断点续跑（P3-4） ──────────────────────────────────────────────────────────


def resume_stream_response(record_id: str, profile: str = "624") -> AsyncIterator[str]:
    """续跑 SSE 生成器（由路由套 StreamingResponse）。"""
    if profiles.get_profile(profile).id != "624":
        from . import profile_stream

        return profile_stream.stream_resume(profile=profile, record_id=record_id)
    return _stream_resume(record_id)


def _record_alias(raw: dict[str, Any]) -> str | None:
    """记录当时用的模型 alias（取不到就跟随页面记住的模型）。"""
    meta = raw.get("meta") or {}
    provider = meta.get("ai_provider")
    if isinstance(provider, str):
        try:
            provider = json.loads(provider)
        except Exception:  # noqa: BLE001
            provider = None
    if isinstance(provider, dict):
        for key in ("alias", "provider_alias", "name"):
            value = str(provider.get(key) or "").strip()
            if value:
                return value
    return None


async def _stream_resume(record_id: str) -> AsyncIterator[str]:
    """只重跑阶段二并原地补全记录：不重发阶段一，不新增记录。

    事件契约与 ``/stream`` 一致（event/reasoning/content/result/done），
    多一个 ``resume`` 事件说明「从哪续、省了多少」。
    """
    from .resume import ResumeUnavailable, raw_record, resume_plan

    try:
        from pa_agent.util.threading import CancelToken  # type: ignore[import-not-found]
    except Exception:  # noqa: BLE001
        CancelToken = None  # type: ignore[assignment]

    bridge = _SseBridge()
    push = bridge.push
    finish = bridge.finish
    cancel_token = CancelToken() if CancelToken is not None else None

    def worker() -> None:
        try:
            plan = resume_plan(RECORDS_DIR, record_id)
            raw = raw_record(RECORDS_DIR, record_id)
        except ResumeUnavailable as exc:
            push("error", {"message": str(exc), "kind": "resume"})
            push("done", {"elapsed": 0, "resumed": False})
            finish()
            return
        push(
            "start",
            {
                "record_id": plan["record_id"],
                "symbol": plan["symbol"],
                "timeframe": plan["timeframe"],
                "bars": plan["bar_count"],
                "resume": plan,
            },
        )
        if not plan["resumable"]:
            push("error", {"message": plan["reason"], "kind": "resume"})
            push("done", {"elapsed": round(time.time() - bridge.started, 1), "resumed": False})
            finish()
            return

        push(
            "resume",
            {
                "from_stage": plan["from_stage"],
                "prompt_cached": plan["prompt_cached"],
                "exception_stage": plan["exception_stage"],
                "message": "阶段一诊断已在记录里，本次只重跑阶段二"
                + ("（提示词与当初逐字一致）" if plan["prompt_cached"] else "（提示词按当前配置重装）"),
            },
        )

        alias = _record_alias(raw) or (prefs.provider_alias() or None)
        try:
            settings = build_settings(
                alias,
                bar_count=plan["bar_count"] or None,
                stance=str((raw.get("meta") or {}).get("decision_stance") or "balanced"),
            )
        except ProviderNotConfigured as exc:
            push("error", {"message": str(exc), "kind": "config"})
            push("done", {"elapsed": 0, "resumed": False})
            finish()
            return
        if not api_key_configured(settings):
            push("error", {"message": "当前模型没有配置 API Key，请先在「系统 → 模型」里补全", "kind": "config"})
            push("done", {"elapsed": 0, "resumed": False})
            finish()
            return

        runner = PARunner(settings=settings)

        def on_event(name: str, label: str) -> None:
            push("event", {"name": name, "label": label})

        def on_warn(text: str, kind: str) -> None:
            push("warn", {"message": text, "kind": kind or "resume"})

        def on_reasoning(stage: str, text: str) -> None:
            if text:
                push("reasoning", {"stage": stage, "text": text})

        def on_content(stage: str, text: str) -> None:
            if text:
                push("content", {"stage": stage, "text": text})

        try:
            result = runner.resume(
                plan["record_id"],
                on_event=on_event,
                on_reasoning=on_reasoning,
                on_content=on_content,
                cancel_token=cancel_token,
                on_warn=on_warn,
            )
            view = result.get("view") or {}
            push(
                "result",
                {
                    "view": _sse_view(view),
                    "resumed": bool(result.get("resumed")),
                    "resume_error": str(result.get("error") or ""),
                    "resume_usage": {
                        "calls": int(result.get("calls") or 0),
                        "delta": result.get("usage_delta") or {},
                        "total": result.get("usage_total") or {},
                    },
                },
            )
            if not result.get("resumed") and result.get("error"):
                push("error", {"message": str(result["error"]), "kind": "resume"})
        except Exception as exc:  # noqa: BLE001
            logger.exception("断点续跑失败")
            push("error", {"message": f"续跑失败: {exc}", "kind": "resume"})
        finally:
            push("done", {"elapsed": round(time.time() - bridge.started, 1)})
            finish()

    bridge.start(worker, "pa-resume")

    try:
        async for chunk in bridge.drain():
            yield chunk
    finally:
        try:
            cancel_token.set()
        except Exception:  # noqa: BLE001
            pass
