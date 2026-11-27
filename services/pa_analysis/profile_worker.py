# -*- coding: utf-8 -*-
"""PA profile 子进程 worker（P0 隔离骨架）。

为什么必须是子进程
------------------
上游 6.16 / 6.24 都以顶层包名 ``pa_agent`` 发布。Python 的 ``sys.modules`` 与
``sys.path`` 是进程级全局状态，同一进程无法可靠地加载两套同名包；一旦先 import
了其中一套，另一套的 ``pa_agent.*`` 会命中缓存。对比模式因此必须让每个 profile
在自己的子进程里 import 自己的 vendor 树。

本文件在 **probe** 模式刻意不 import ``services.pa_analysis``（其 ``__init__`` 会
插入 6.24 的 vendor）；在 **analyze** 模式下先设置 ``PA_PROFILE`` 与三个目录环境
变量，再 import ``services.pa_analysis.runner``，包初始化会因此跳过 6.24 vendor。
只认命令行传入的 ``--vendor`` / ``--prompts`` / ``--experience`` / ``--profile``。

协议
----
stdin: 一个 JSON 对象，字段见 ``docs/PA双版本并排-阶段计划.md`` 第 4 节。
stdout:
  - probe：最后一行一个 JSON 对象；
  - analyze：逐行 JSON 事件（event/reasoning/content/warn/result/error），
    最后一行是 result 或 error。运行日志一律走 stderr。
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import inspect
import json
import math
import os
import sys
import time
import traceback
import types
from pathlib import Path
from typing import Any

_PROFILE_ARG = ""
_VENDOR_ARG = ""
_PROMPTS_ARG = ""
_EXPERIENCE_ARG = ""
_EVENT_STREAM: Any = None
_PROJECT_ROOT = Path(__file__).resolve().parents[2]


def _canonical(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _install_qt_stub_if_needed() -> None:
    """6.16 的非 GUI 模块（util/event_bus、ai/session_ledger）直接 import PyQt6。

    上游是 PyQt 桌面应用；本机没有 PyQt6。worker 在 import 前注入一个最小
    ``PyQt6.QtCore`` 兼容层，行为与 6.24 vendor 的 ``util/qtcompat.py`` 一致：
    信号只做同步回调，QObject 忽略 parent。这样不需要改 third_party 源码。
    """
    if importlib.util.find_spec("PyQt6") is not None:
        return

    class Signal:
        def __init__(self, *types_: Any) -> None:
            self._slots: list[Any] = []

        def connect(self, slot: Any) -> None:
            if slot not in self._slots:
                self._slots.append(slot)

        def disconnect(self, slot: Any | None = None) -> None:
            if slot is None:
                self._slots.clear()
            elif slot in self._slots:
                self._slots.remove(slot)

        def emit(self, *args: Any) -> None:
            for slot in list(self._slots):
                try:
                    slot(*args)
                except Exception:  # noqa: BLE001 —— 与 qtcompat 一致：订阅者异常不打断发布者
                    pass

    class QObject:
        def __init__(self, parent: Any = None) -> None:
            self._parent = parent

    class QThread:
        def __init__(self, parent: Any = None) -> None:
            self._parent = parent

        def start(self) -> None:
            return None

        def exec(self) -> None:
            return None

    def pyqtSignal(*types_: Any) -> Signal:  # noqa: N802 —— 保持上游命名
        return Signal(*types_)

    qtcore = types.ModuleType("PyQt6.QtCore")
    qtcore.QObject = QObject
    qtcore.QThread = QThread
    qtcore.pyqtSignal = pyqtSignal
    qtcore.Signal = Signal

    pyqt6 = types.ModuleType("PyQt6")
    pyqt6.QtCore = qtcore
    sys.modules.setdefault("PyQt6", pyqt6)
    sys.modules.setdefault("PyQt6.QtCore", qtcore)


def _messages_text(messages: Any) -> str:
    """把 PromptAssembler 返回的 messages 归一成可哈希文本。"""
    if isinstance(messages, str):
        return messages
    parts: list[str] = []
    if isinstance(messages, (list, tuple)):
        for msg in messages:
            if isinstance(msg, dict):
                content = msg.get("content")
            else:
                content = getattr(msg, "content", None)
            if isinstance(content, str):
                parts.append(content)
            elif content is not None:
                parts.append(json.dumps(content, ensure_ascii=False, sort_keys=True))
            elif isinstance(msg, str):
                parts.append(msg)
            else:
                parts.append(str(msg))
    elif messages is not None:
        parts.append(str(messages))
    return "\n\n".join(parts)


def _build_frame(pa_agent: Any, frame_payload: dict[str, Any]) -> Any:
    from pa_agent.data.base import IndicatorBundle, KlineBar, KlineFrame

    raw_bars = frame_payload.get("bars") or []
    if not isinstance(raw_bars, list) or not raw_bars:
        raise ValueError("frame.bars 不能为空")

    bars: list[Any] = []
    for idx, raw in enumerate(raw_bars):
        if not isinstance(raw, dict):
            raise ValueError(f"frame.bars[{idx}] 不是对象")
        bars.append(
            KlineBar(
                seq=int(raw.get("seq") if raw.get("seq") is not None else idx + 1),
                ts_open=float(raw["ts_open"]),
                open=float(raw["open"]),
                high=float(raw["high"]),
                low=float(raw["low"]),
                close=float(raw["close"]),
                volume=float(raw.get("volume") or 0.0),
                amount=float(raw.get("amount") or 0.0),
                pct_chg=(float(raw["pct_chg"]) if raw.get("pct_chg") is not None else None),
                closed=bool(raw.get("closed", True)),
            )
        )

    indicators = frame_payload.get("indicators") or {}
    ema20 = [float(x) for x in (indicators.get("ema20") or [])]
    atr14 = [float(x) for x in (indicators.get("atr14") or [])]
    if len(ema20) != len(bars):
        ema20 = [math.nan] * len(bars)
    if len(atr14) != len(bars):
        atr14 = [math.nan] * len(bars)

    kwargs: dict[str, Any] = {
        "symbol": str(frame_payload.get("symbol") or "000001.SZ"),
        "timeframe": str(frame_payload.get("timeframe") or "1d"),
        "bars": tuple(bars),
        "indicators": IndicatorBundle(ema20=tuple(ema20), atr14=tuple(atr14)),
        "snapshot_ts_local_ms": int(frame_payload.get("snapshot_ts_local_ms") or 0),
    }
    # 6.24 的 KlineFrame 多了 gaps/quality（本地补丁），6.16 没有；按签名过滤。
    signature = inspect.signature(KlineFrame).parameters
    if "gaps" in signature and frame_payload.get("gaps") is not None:
        kwargs["gaps"] = tuple(frame_payload.get("gaps") or ())
    if "quality" in signature and frame_payload.get("quality") is not None:
        kwargs["quality"] = frame_payload.get("quality")
    return KlineFrame(**{k: v for k, v in kwargs.items() if k in signature})


def _detect_capabilities(
    *,
    profile: str,
    prompt_dir: Path,
    settings: Any,
    two_stage_cls: Any,
) -> dict[str, Any]:
    sig = inspect.signature(two_stage_cls.__init__)
    has_extra_gate = "extra_gate" in sig.parameters
    has_structure_flip = hasattr(settings.general, "structure_flip_cooldown_bars")
    pattern_files = [p.name for p in prompt_dir.glob("*.txt") if "文件23" in p.name or "文件28" in p.name]
    return {
        "extra_gate": bool(has_extra_gate),
        "structure_flip": bool(has_structure_flip),
        "pattern_files_23_28": bool(pattern_files),
        "next_cycle_prediction": True,
        "native_prompt_set": profile,
    }


def _emit(event: dict[str, Any]) -> None:
    """把一条事件写到真正的 stdout（analyze 模式使用）。"""
    stream = _EVENT_STREAM or sys.stdout
    try:
        stream.write(json.dumps(event, ensure_ascii=False, default=str) + "\n")
        stream.flush()
    except Exception:  # noqa: BLE001 —— 父进程提前关闭管道时不要拖垮分析
        pass


def _run_analyze(
    *,
    profile: str,
    frame_payload: dict[str, Any],
    options: dict[str, Any],
    prompts: Path,
    experience: Path,
    records_dir: str = "",
) -> dict[str, Any]:
    """在子进程内跑完整两阶段分析，并把事件逐行写 stdout。

    与 probe 的隔离方式一致：先把 ``PA_PROFILE`` / 目录环境变量设好，再 import
    ``services.pa_analysis``；包初始化看到 616 就不会再插入 6.24 vendor。
    """
    if str(_PROJECT_ROOT) not in sys.path:
        sys.path.insert(0, str(_PROJECT_ROOT))

    records_path = Path(
        records_dir
        or options.get("records_dir")
        or (Path(_VENDOR_ARG).resolve().parent / "records_616")
    )
    records_path.mkdir(parents=True, exist_ok=True)

    os.environ["PA_PROFILE"] = profile
    os.environ["PA_PROMPTS_DIR"] = str(prompts)
    os.environ["PA_EXPERIENCE_DIR"] = str(experience)
    os.environ["PA_RECORDS_DIR"] = str(records_path)
    # 只在子进程内改 sys.path；父进程不受影响。
    sys.path.insert(0, str(Path(_VENDOR_ARG).resolve()))

    from services.pa_analysis.provider import build_settings  # noqa: PLC0415
    from services.pa_analysis.runner import PARunner, _experience_entries  # noqa: PLC0415

    alignment = str(options.get("alignment") or "system")
    exp_override = options.get("experience_max_entries")
    if exp_override is None and alignment != "native":
        exp_override = _experience_entries()

    bars_payload = frame_payload.get("bars") or []
    settings = build_settings(
        options.get("provider_alias") or None,
        bar_count=len(bars_payload),
        stance=options.get("stance") or "balanced",
        experience_max_entries=exp_override,
        profile=profile,
        alignment=alignment,
        reasoning_effort=options.get("reasoning_effort"),
        thinking=options.get("thinking"),
    )
    runner = PARunner(
        settings=settings,
        records_dir=records_path,
        prompt_dir=prompts,
        experience_dir=experience,
        profile=profile,
        alignment=alignment,
        thinking=options.get("thinking"),
        reasoning_effort=options.get("reasoning_effort"),
    )
    frame = _build_frame(None, frame_payload)

    def on_event(name: str, label: str) -> None:
        _emit({"type": "event", "name": name, "label": label})

    def on_reasoning(stage: str, text: str) -> None:
        _emit({"type": "reasoning", "stage": stage, "text": text})

    def on_content(stage: str, text: str) -> None:
        _emit({"type": "content", "stage": stage, "text": text})

    def on_warn(text: str, kind: str = "") -> None:
        _emit({"type": "warn", "text": text, "kind": kind})

    # 主页面走 6.16 时也要遵守页面的 auto/force/full 与增量阈值；
    # 对比模式仍由调用方显式传 mode=full、log_trade=False。
    mode = str(options.get("mode") or "full")
    try:
        threshold = int(options.get("incremental_threshold") or 10)
    except (TypeError, ValueError):
        threshold = 10
    log_trade = bool(options.get("log_trade", False))
    result = runner.analyze(
        frame,
        on_event=on_event,
        on_reasoning=on_reasoning,
        on_content=on_content,
        on_warn=on_warn,
        mode=mode,
        incremental_threshold=threshold,
        as_of=str(options.get("as_of") or ""),
        log_trade=log_trade,
    )
    _emit({"type": "result", "view": result.view, "record_path": str(result.record_path or "")})
    return {
        "ok": True,
        "profile": profile,
        "streamed": True,
        "record_path": str(result.record_path or ""),
        "records_dir": str(records_path),
    }


def _run_resume(
    *,
    profile: str,
    record_id: str,
    options: dict[str, Any],
    prompts: Path,
    experience: Path,
    records_dir: str,
) -> dict[str, Any]:
    """在 6.16 子进程里重跑阶段二。"""
    from services.pa_analysis.provider import build_settings  # noqa: PLC0415
    from services.pa_analysis.runner import PARunner  # noqa: PLC0415

    if not record_id:
        raise ValueError("缺少 record_id")
    records_path = Path(records_dir).resolve()
    records_path.mkdir(parents=True, exist_ok=True)
    alignment = str(options.get("alignment") or "system")
    settings = build_settings(
        options.get("provider_alias") or None,
        bar_count=100,
        stance=options.get("stance") or "balanced",
        profile=profile,
        alignment=alignment,
        reasoning_effort=options.get("reasoning_effort"),
    )
    runner = PARunner(
        settings=settings,
        records_dir=records_path,
        prompt_dir=prompts,
        experience_dir=experience,
        profile=profile,
        alignment=alignment,
    )

    def on_event(name: str, label: str) -> None:
        _emit({"type": "event", "name": name, "label": label})

    def on_reasoning(stage: str, text: str) -> None:
        _emit({"type": "reasoning", "stage": stage, "text": text})

    def on_content(stage: str, text: str) -> None:
        _emit({"type": "content", "stage": stage, "text": text})

    def on_warn(text: str, kind: str = "") -> None:
        _emit({"type": "warn", "text": text, "kind": kind})

    result = runner.resume(
        record_id,
        on_event=on_event,
        on_reasoning=on_reasoning,
        on_content=on_content,
        on_warn=on_warn,
    )
    _emit(
        {
            "type": "result",
            "view": result.get("view") or {},
            "record_path": str(result.get("path") or ""),
            "resumed": bool(result.get("resumed")),
            "error": result.get("error") or "",
        }
    )
    return {"ok": True, "profile": profile, "streamed": True}


def _run_chat(
    *,
    profile: str,
    record_id: str,
    message: str,
    options: dict[str, Any],
    prompts: Path,
    experience: Path,
    records_dir: str,
) -> dict[str, Any]:
    """在 6.16 子进程里跑一轮追问。

    主进程不能 import 6.16 的 ``pa_agent``，所以追问会话也必须在 worker 内
    建立。每轮都是一次性进程：``open_session`` 会从 ``.followups.jsonl`` 回灌
    历史，因此多轮追问仍然连续。
    """
    from services.pa_analysis import chat as chat_mod  # noqa: PLC0415
    from services.pa_analysis import datafeed  # noqa: PLC0415
    from services.pa_analysis.provider import build_settings  # noqa: PLC0415
    from services.pa_analysis.runner import PARunner  # noqa: PLC0415

    if not record_id:
        raise ValueError("缺少 record_id")
    text = str(message or "").strip()
    if not text:
        raise ValueError("追问内容为空")

    records_path = Path(records_dir).resolve()
    records_path.mkdir(parents=True, exist_ok=True)
    alignment = str(options.get("alignment") or "system")
    settings = build_settings(
        options.get("provider_alias") or None,
        bar_count=100,
        stance=options.get("stance") or "balanced",
        profile=profile,
        alignment=alignment,
        reasoning_effort=options.get("reasoning_effort"),
    )
    runner = PARunner(
        settings=settings,
        records_dir=records_path,
        prompt_dir=prompts,
        experience_dir=experience,
        profile=profile,
        alignment=alignment,
    )
    session = chat_mod.open_session(record_id, runner, records_path)
    meta = getattr(session.record, "meta", None)
    symbol = str(getattr(meta, "symbol", "") or "")
    timeframe = str(getattr(meta, "timeframe", "") or "1d")
    bar_count = int(getattr(meta, "bar_count", 0) or 0) or 100

    table = ""
    try:
        frame = datafeed.build_frame(symbol, timeframe, bar_count)
        from pa_agent.ai.prompt_assembler import PromptAssembler  # type: ignore[import-not-found]

        table = PromptAssembler._render_kline_table(frame)  # noqa: SLF001
    except Exception:  # noqa: BLE001 —— 行情刷新失败不阻断追问，与主页面同语义
        table = ""
    session.set_snapshot_fn((lambda: table) if table else None)

    _emit(
        {
            "type": "start",
            "record_id": record_id,
            "symbol": symbol,
            "timeframe": timeframe,
            "bar_count": bar_count,
            "kline_chars": len(table),
            "profile": profile,
        }
    )

    def on_reasoning(chunk: str) -> None:
        if chunk:
            _emit({"type": "reasoning", "text": chunk})

    def on_content(chunk: str) -> None:
        if chunk:
            _emit({"type": "content", "text": chunk})

    try:
        from pa_agent.util.threading import CancelToken  # type: ignore[import-not-found]

        cancel_token: Any = CancelToken()
    except Exception:  # noqa: BLE001
        cancel_token = None

    reply = session.send(
        text,
        cancel_token=cancel_token,
        on_reasoning=on_reasoning,
        on_content=on_content,
    )
    usage = getattr(reply, "usage", None)
    _emit(
        {
            "type": "reply",
            "content": getattr(reply, "content", "") or "",
            "reasoning": getattr(reply, "reasoning_content", "") or "",
            "usage": {
                "prompt_tokens": int(getattr(usage, "prompt_tokens", 0) or 0),
                "cached_prompt_tokens": int(getattr(usage, "cached_prompt_tokens", 0) or 0),
                "completion_tokens": int(getattr(usage, "completion_tokens", 0) or 0),
                "total_tokens": int(getattr(usage, "total_tokens", 0) or 0),
            },
        }
    )
    return {"ok": True, "profile": profile, "streamed": True}


def _run(req: dict[str, Any]) -> dict[str, Any]:
    started = time.perf_counter()
    profile = str(req.get("profile") or _PROFILE_ARG)
    frame_payload = req.get("frame") or {}
    options = req.get("options") or {}

    if not _VENDOR_ARG or not _PROMPTS_ARG:
        raise ValueError("缺少 --vendor / --prompts")
    vendor = Path(_VENDOR_ARG).resolve()
    prompts = Path(_PROMPTS_ARG).resolve()
    if not (vendor / "pa_agent" / "__init__.py").is_file():
        raise FileNotFoundError(f"vendor 下没有 pa_agent: {vendor}")
    if not prompts.is_dir():
        raise FileNotFoundError(f"prompt_dir 不存在: {prompts}")

    action = str(options.get("action") or "").lower()
    if action in {"analyze", "chat", "resume"}:
        # 所有 worker 动作都要能 import services.*，并把当前 profile 的 vendor
        # 放到 pa_agent 解析最前面；chat/resume 不会经过 _run_analyze 的初始化。
        if str(_PROJECT_ROOT) not in sys.path:
            sys.path.insert(0, str(_PROJECT_ROOT))
        vendor_path = str(Path(_VENDOR_ARG).resolve())
        if vendor_path not in sys.path:
            sys.path.insert(0, vendor_path)
        experience = Path(_EXPERIENCE_ARG).resolve() if _EXPERIENCE_ARG else (prompts.parent / "experience")
        records_dir = str(req.get("records_dir") or options.get("records_dir") or "")
        os.environ["PA_PROFILE"] = profile
        os.environ["PA_PROMPTS_DIR"] = str(prompts)
        os.environ["PA_EXPERIENCE_DIR"] = str(experience)
        if records_dir:
            os.environ["PA_RECORDS_DIR"] = records_dir
        _install_qt_stub_if_needed()
        if action == "chat":
            return _run_chat(
                profile=profile,
                record_id=str(options.get("record_id") or ""),
                message=str(options.get("message") or ""),
                options=options,
                prompts=prompts,
                experience=experience,
                records_dir=records_dir,
            )
        if action == "resume":
            return _run_resume(
                profile=profile,
                record_id=str(options.get("record_id") or ""),
                options=options,
                prompts=prompts,
                experience=experience,
                records_dir=records_dir,
            )
        return _run_analyze(
            profile=profile,
            frame_payload=frame_payload,
            options=options,
            prompts=prompts,
            experience=experience,
            records_dir=records_dir,
        )

    # 只把当前 profile 的 vendor 放进来；父进程的 sys.path 不继承。
    sys.path.insert(0, str(vendor))
    _install_qt_stub_if_needed()
    import pa_agent  # noqa: PLC0415 —— 必须在 sys.path 注入之后
    from pa_agent.ai.prompt_assembler import PromptAssembler  # noqa: PLC0415
    from pa_agent.config.settings import Settings  # noqa: PLC0415
    from pa_agent.orchestrator.two_stage import TwoStageOrchestrator  # noqa: PLC0415

    frame = _build_frame(pa_agent, frame_payload)
    settings = Settings()

    result: dict[str, Any] = {
        "ok": True,
        "request_id": req.get("request_id", ""),
        "profile": profile,
        "package_file": str(Path(pa_agent.__file__).resolve()),
        "assembler_file": str(Path(PromptAssembler.__module__ and sys.modules[PromptAssembler.__module__].__file__).resolve()),
        "two_stage_file": str(Path(sys.modules[TwoStageOrchestrator.__module__].__file__).resolve()),
        "prompt_dir": str(prompts),
        "prompt_count": len(list(prompts.rglob("*.txt"))),
        "frame_sha256": _sha256_text(_canonical(frame_payload)),
        "settings": {
            "experience_max_entries": int(getattr(settings.prompt, "experience_max_entries", -1)),
            "experience_max_chars_per_entry": int(getattr(settings.prompt, "experience_max_chars_per_entry", -1)),
            "reasoning_effort": str(getattr(settings.provider, "reasoning_effort", "")),
            "analysis_bar_count": int(getattr(settings.general, "analysis_bar_count", -1)),
            "keep_analysis": bool(getattr(settings.general, "keep_analysis", False)),
            "alert_on_order_opportunity": bool(getattr(settings.general, "alert_on_order_opportunity", False)),
        },
        "capabilities": _detect_capabilities(
            profile=profile,
            prompt_dir=prompts,
            settings=settings,
            two_stage_cls=TwoStageOrchestrator,
        ),
    }

    if options.get("build_prompts", True):
        assembler = PromptAssembler(prompts, None, prompt_settings=settings.prompt)
        messages = assembler.build_stage1(frame)
        prompt_text = _messages_text(messages)
        result["prompt_chars"] = len(prompt_text)
        result["prompt_sha256"] = _sha256_text(prompt_text)
        result["prompt_message_count"] = len(messages) if isinstance(messages, (list, tuple)) else 1
        result["prompt_head"] = prompt_text[:160]

    result["elapsed_ms"] = round((time.perf_counter() - started) * 1000, 1)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PA profile worker (stdin JSON -> stdout JSON)")
    parser.add_argument("--vendor", required=True, help="含 pa_agent/ 的目录")
    parser.add_argument("--prompts", required=True, help="prompt_engineering 目录")
    parser.add_argument("--profile", default="", help="profile id，仅用于回填")
    parser.add_argument("--experience", default="", help="experience 目录；空=prompts 同级 experience")
    args = parser.parse_args(argv)

    global _VENDOR_ARG, _PROMPTS_ARG, _PROFILE_ARG, _EXPERIENCE_ARG, _EVENT_STREAM
    _VENDOR_ARG = args.vendor
    _PROMPTS_ARG = args.prompts
    _PROFILE_ARG = args.profile
    _EXPERIENCE_ARG = args.experience

    # 防止上游 logging/print 污染 stdout 协议。
    real_stdout = sys.stdout
    _EVENT_STREAM = real_stdout
    sys.stdout = sys.stderr

    try:
        raw = sys.stdin.read()
        if not raw.strip():
            raise ValueError("stdin 为空")
        req = json.loads(raw)
        if not isinstance(req, dict):
            raise ValueError("stdin 必须是 JSON 对象")
        response = _run(req)
        code = 0
    except BaseException as exc:  # noqa: BLE001 —— worker 必须把失败也变成 JSON
        response = {
            "ok": False,
            "request_id": "",
            "profile": _PROFILE_ARG,
            "error": f"{type(exc).__name__}: {exc}",
            "traceback": traceback.format_exc(),
        }
        code = 1
    finally:
        sys.stdout = real_stdout

    if not response.get("streamed"):
        real_stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
        real_stdout.flush()
    return code


if __name__ == "__main__":
    raise SystemExit(main())
