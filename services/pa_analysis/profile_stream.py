"""按 profile 跑主页面分析。

6.24 仍在主进程内跑；6.16 必须起子进程，因为同一个进程里只能存在一套
``pa_agent`` 顶层包。这里把上游 ``/stream`` 的 SSE 事件翻译成主页面已经在
消费的那一套（start / frame / event / reasoning / content / warn / result /
error / done），前端因此不需要区分厂商。
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import time
from typing import Any, AsyncIterator

from . import profiles
from . import worker_proxy
from .runner import normalize_mode


async def stream_profile(
    *,
    profile: str = "624",
    symbol: str,
    timeframe: str = "1d",
    bars: Any = None,
    stance: str = "balanced",
    alias: str | None = None,
    snapshot_id: str | None = None,
    mode: str = "auto",
    incremental_threshold: int = 10,
    wait_close: bool = False,
    alignment: str = "system",
    thinking: bool | None = None,
    reasoning_effort: str | None = None,
) -> AsyncIterator[str]:
    """主页面统一入口：624 走进程内，其余走 worker。"""
    spec = profiles.get_profile(profile)
    if spec.id == "624":
        from . import web  # 延迟导入，避免环

        async for chunk in web._stream_analysis(  # noqa: SLF001 - 同模块族
            symbol=symbol,
            timeframe=timeframe,
            bars=bars,
            stance=stance,
            alias=alias,
            snapshot_id=snapshot_id,
            mode=mode,
            incremental_threshold=incremental_threshold,
            wait_close=wait_close,
            alignment=alignment,
            thinking=thinking,
            reasoning_effort=reasoning_effort,
        ):
            yield chunk
        return

    async for chunk in _stream_worker(
        spec=spec,
        symbol=symbol,
        timeframe=timeframe,
        bars=bars,
        stance=stance,
        alias=alias,
        snapshot_id=snapshot_id,
        mode=mode,
        incremental_threshold=incremental_threshold,
        wait_close=wait_close,
        alignment=alignment,
        thinking=thinking,
        reasoning_effort=reasoning_effort,
    ):
        yield chunk


async def stream_chat(
    *,
    profile: str = "624",
    record_id: str,
    message: str,
    alias: str | None = None,
    alignment: str = "system",
) -> AsyncIterator[str]:
    """追问也按 profile 分流；6.16 在 worker 内建立会话。"""
    spec = profiles.get_profile(profile)
    if spec.id == "624":
        from . import web  # 延迟导入，避免环

        async for chunk in web._stream_chat(record_id, message, profile):  # noqa: SLF001
            yield chunk
        return

    from . import web

    started = time.time()
    request = {
        "request_id": f"chat-{spec.id}-{int(started * 1000)}",
        "profile": spec.id,
        "records_dir": str(spec.records_dir),
        "options": {
            "action": "chat",
            "record_id": record_id,
            "message": message,
            "provider_alias": alias or "",
            "alignment": alignment,
        },
    }
    proc: subprocess.Popen[bytes] | None = None
    saw_reply = False
    saw_error = False

    try:
        proc, stderr_tail = worker_proxy.start_worker(
            spec.id, request, command=_worker_command(spec.id)
        )
        assert proc.stdout is not None

        while True:
            raw = await asyncio.to_thread(proc.stdout.readline)
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            kind = str(data.pop("type", "") or "").strip()
            if kind == "reply":
                saw_reply = True
                yield web._sse("reply", data)  # noqa: SLF001
            elif kind in {"start", "reasoning", "content", "error"}:
                if kind == "error":
                    saw_error = True
                yield web._sse(kind, data)  # noqa: SLF001
            elif data.get("ok") is False:
                saw_error = True
                yield web._sse(  # noqa: SLF001
                    "error",
                    {"message": str(data.get("error") or "6.16 追问失败"), "kind": "chat"},
                )

        returncode = await asyncio.to_thread(proc.wait)
        if not saw_reply and not saw_error:
            detail = "\n".join(stderr_tail[-8:]) or f"worker 退出码 {returncode}"
            yield web._sse(  # noqa: SLF001
                "error", {"message": f"6.16 追问进程失败：{detail}", "kind": "chat"}
            )
    except Exception as exc:  # noqa: BLE001
        yield web._sse(  # noqa: SLF001
            "error", {"message": f"启动 6.16 追问进程失败：{exc}", "kind": "chat"}
        )
    finally:
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass
        yield web._sse("done", {"elapsed": round(time.time() - started, 1), "profile": spec.id})  # noqa: SLF001


async def stream_resume(
    *,
    profile: str = "624",
    record_id: str,
    alias: str | None = None,
    alignment: str = "system",
) -> AsyncIterator[str]:
    """只重跑阶段二；6.16 同样在 worker 内执行。"""
    spec = profiles.get_profile(profile)
    if spec.id == "624":
        from . import web

        async for chunk in web._stream_resume(record_id):  # noqa: SLF001
            yield chunk
        return

    from . import compare, web

    started = time.time()
    request = {
        "request_id": f"resume-{spec.id}-{int(started * 1000)}",
        "profile": spec.id,
        "records_dir": str(spec.records_dir),
        "options": {
            "action": "resume",
            "record_id": record_id,
            "provider_alias": alias or "",
            "alignment": alignment,
        },
    }
    proc: subprocess.Popen[bytes] | None = None
    saw_result = False
    saw_error = False

    try:
        proc, stderr_tail = worker_proxy.start_worker(
            spec.id, request, command=_worker_command(spec.id)
        )
        assert proc.stdout is not None

        while True:
            raw = await asyncio.to_thread(proc.stdout.readline)
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            kind = str(data.pop("type", "") or "").strip()
            if kind == "result":
                saw_result = True
                yield web._sse(  # noqa: SLF001
                    "result",
                    {
                        "view": compare._compact_view(data.get("view") or {}),  # noqa: SLF001
                        "record_path": data.get("record_path") or "",
                        "resumed": bool(data.get("resumed")),
                        "error": data.get("error") or "",
                    },
                )
            elif kind in {"event", "reasoning", "content", "warn", "error"}:
                if kind == "error":
                    saw_error = True
                yield web._sse(kind, data)  # noqa: SLF001
            elif data.get("ok") is False:
                saw_error = True
                yield web._sse(  # noqa: SLF001
                    "error",
                    {"message": str(data.get("error") or "6.16 续跑失败"), "kind": "resume"},
                )

        returncode = await asyncio.to_thread(proc.wait)
        if not saw_result and not saw_error:
            detail = "\n".join(stderr_tail[-8:]) or f"worker 退出码 {returncode}"
            yield web._sse(  # noqa: SLF001
                "error", {"message": f"6.16 续跑进程失败：{detail}", "kind": "resume"}
            )
    except Exception as exc:  # noqa: BLE001
        yield web._sse(  # noqa: SLF001
            "error", {"message": f"启动 6.16 续跑进程失败：{exc}", "kind": "resume"}
        )
    finally:
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass
        yield web._sse("done", {"elapsed": round(time.time() - started, 1), "profile": spec.id})  # noqa: SLF001


def _worker_command(profile: str) -> tuple[list[str], dict[str, str]]:
    return worker_proxy.worker_command(profile)


async def _stream_worker(
    *,
    spec: Any,
    symbol: str,
    timeframe: str,
    bars: Any,
    stance: str,
    alias: str | None,
    snapshot_id: str | None,
    mode: str,
    incremental_threshold: int,
    wait_close: bool,
    alignment: str,
    thinking: bool | None = None,
    reasoning_effort: str | None = None,
) -> AsyncIterator[str]:
    from . import compare, web

    started = time.time()
    mode_value = normalize_mode(mode)
    limit = web._clamp_bars(bars, timeframe)  # noqa: SLF001
    waited = False

    if wait_close:
        from .datafeed import bar_clock

        try:
            clock = bar_clock(timeframe)
        except Exception:  # noqa: BLE001
            clock = {"seconds": 0}
        if int(clock.get("seconds") or 0) > 0:
            waited = True
            yield web._sse(  # noqa: SLF001
                "waiting",
                {
                    **clock,
                    "message": f"等待 {clock.get('close_at_text') or ''} 这根 K 线收盘后开始分析",
                },
            )
            while True:
                clock = bar_clock(timeframe)
                remain = int(clock.get("seconds") or 0)
                if remain <= 0:
                    break
                step = 1 if remain <= 60 else (5 if remain <= 300 else 30)
                await asyncio.sleep(min(step, remain))
            yield web._sse(  # noqa: SLF001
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

    frame = (
        None
        if waited
        else web._lookup_snapshot(  # noqa: SLF001
            snapshot_id, symbol=symbol, timeframe=timeframe
        )
    )
    frozen = frame is not None
    try:
        if frame is None:
            frame = await asyncio.to_thread(
                web._frame_or_build, symbol, timeframe, limit, refresh=waited  # noqa: SLF001
            )
    except Exception as exc:  # noqa: BLE001
        yield web._sse("error", {"message": f"取行情失败: {exc}", "kind": "data"})  # noqa: SLF001
        yield web._sse("done", {"elapsed": round(time.time() - started, 1)})  # noqa: SLF001
        return

    quality = getattr(frame, "quality", None) or {}
    light = web._light_runner(spec.id)  # noqa: SLF001
    try:
        inc_status = await asyncio.to_thread(light.incremental_status, frame, incremental_threshold)
    except Exception:  # noqa: BLE001
        inc_status = {}

    provider: dict[str, Any] = {}
    try:
        provider = web.load_provider(alias).public()
    except Exception:  # noqa: BLE001
        provider = {}

    yield web._sse(  # noqa: SLF001
        "start",
        {
            "symbol": symbol,
            "timeframe": timeframe,
            "bars": len(getattr(frame, "bars", []) or []),
            "stance": stance,
            "mode": mode_value,
            "incremental": inc_status,
            "provider": provider,
            "snapshot_id": web._snapshot_id(frame),  # noqa: SLF001
            "frozen": frozen,
            "waited": waited,
            "quality": quality,
            "latest_ts_open": int(
                getattr((getattr(frame, "bars", []) or [None])[0], "ts_open", 0) or 0
            ),
            "profile": spec.id,
            "alignment": alignment,
            "thinking": thinking,
            "reasoning_effort": reasoning_effort or "",
        },
    )
    if not frozen and not waited:
        yield web._sse(  # noqa: SLF001
            "warn",
            {
                "message": "未取到冻结快照（可能页面停留过久），已按当前行情重建；"
                "本次分析的 K 线可能与图上显示的不完全一致。"
            },
        )
    for text in quality.get("warnings", []) or []:
        yield web._sse("warn", {"message": text, "kind": "data"})  # noqa: SLF001

    yield web._sse(  # noqa: SLF001
        "frame",
        {
            "summary": {**web.frame_summary(frame), **web.frame_limits(frame)},
            "candles": web.candles_payload(frame),
            "snapshot_id": web._snapshot_id(frame),  # noqa: SLF001
            "frozen": frozen,
            "quality": quality,
        },
    )

    request = {
        "request_id": f"stream-{spec.id}-{int(started * 1000)}",
        "profile": spec.id,
        "frame": compare.frame_to_payload(frame),
        "records_dir": str(spec.records_dir),
        "options": {
            "action": "analyze",
            "stance": stance,
            "provider_alias": alias or "",
            "alignment": alignment,
            "thinking": thinking,
            "reasoning_effort": reasoning_effort or "",
            "mode": mode_value,
            "incremental_threshold": incremental_threshold,
            "log_trade": True,
        },
    }
    proc: subprocess.Popen[bytes] | None = None
    saw_result = False
    saw_error = False

    try:
        proc, stderr_tail = worker_proxy.start_worker(
            spec.id, request, command=_worker_command(spec.id)
        )
        assert proc.stdout is not None

        while True:
            raw = await asyncio.to_thread(proc.stdout.readline)
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            kind = str(data.pop("type", "") or "").strip()
            if kind == "result":
                saw_result = True
                yield web._sse(  # noqa: SLF001
                    "result",
                    {
                        "view": compare._compact_view(data.get("view") or {}),  # noqa: SLF001
                        "record_path": data.get("record_path") or "",
                        "profile": spec.id,
                        "alignment": alignment,
                    },
                )
            elif kind in {"event", "reasoning", "content", "warn", "error"}:
                if kind == "error":
                    saw_error = True
                yield web._sse(kind, data)  # noqa: SLF001
            elif kind == "done":
                yield web._sse("done", data)  # noqa: SLF001
            elif data.get("ok") is False:
                saw_error = True
                yield web._sse(  # noqa: SLF001
                    "error",
                    {
                        "message": str(data.get("error") or "6.16 worker 失败"),
                        "kind": "analysis",
                    },
                )

        returncode = await asyncio.to_thread(proc.wait)
        if not saw_result and not saw_error:
            detail = "\n".join(stderr_tail[-8:]) or f"worker 退出码 {returncode}"
            yield web._sse(  # noqa: SLF001
                "error", {"message": f"6.16 分析进程失败：{detail}", "kind": "analysis"}
            )
    except Exception as exc:  # noqa: BLE001
        yield web._sse(  # noqa: SLF001
            "error", {"message": f"启动 6.16 分析进程失败：{exc}", "kind": "analysis"}
        )
    finally:
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass
        yield web._sse(  # noqa: SLF001
            "done",
            {"elapsed": round(time.time() - started, 1), "profile": spec.id},
        )
