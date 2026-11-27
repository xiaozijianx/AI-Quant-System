"""单票断点续跑（P3-4）：阶段一已产出诊断、阶段二失败时，只重跑阶段二。

为什么值得单独做
----------------
一次两阶段分析的 token 开销约 2/3 在阶段二之外的「读策略文件 + 长提示词」，
但真正会失败的位置以阶段二居多：

* 阶段二网络中断 / 超时（最常见的可恢复失败）；
* 阶段二 JSON 校验三次仍不过（重试能救回来一部分）；
* 用户在阶段二跑到一半点「取消」。

这几种情况下记录里已经保存了 ``stage1_diagnosis``（以及失败时的
``stage2_messages``）。重跑整个流程等于把阶段一再烧一遍；续跑只做阶段二。

省多少（实测口径，600584.SH 1h 一条）：那次全量共 157,028 输入，其中阶段一
57,396、阶段二 99,632 —— 续跑只花阶段二那一份，约省 1/3 输入；如果阶段二在
续跑时又触发一次定向重试，两份加起来可能接近全量，所以它是「省掉可省的」，
不是「一定会省一半」。

与上游的关系
------------
上游 GUI 没有「续跑」按钮，它的断点续跑是**批量扫描层**的「续跑未完成的票」
（``scripts/pa_scan``）。这里补的是单票层：复用上游同一套
``validate_with_retry`` / ``_stream_chat_resilient`` / ``PendingWriter``，
不复制它们的逻辑，也不修改 vendored 代码。

实现要点
--------
1. 提示词优先用记录里已保存的 ``stage2_messages``（失败时通常都在），保证
   「续跑看到的问题」与「当初跑的问题」逐字一致；只有阶段二还没开始时才
   重新装配一次。
2. 阶段一的消息与回复原样保留，续跑不重发。
3. 落盘沿用同一条记录的 basename → **原地补全**（record_id 不变，列表里
   不会多出一条），补全前把原先的失败摘要写进 ``records/resume/<id>.json``
   旁车，保留可追溯性。
4. 用量在旧 ``usage_total`` 上累加，不覆盖——这条记录的 token 花费 =
   阶段一 + 第一次失败 + 本次续跑。
"""

from __future__ import annotations

import inspect
import json
import logging
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

#: 续跑旁车目录（放在 records 下，与 validation/ 平级）
RESUME_DIRNAME = "resume"

#: 这些失败哪怕阶段一成功也不值得续跑
_NOT_RESUMABLE_EXCEPTIONS = {"insufficient_data"}


class ResumeUnavailable(RuntimeError):
    """续跑不可用（记录不存在 / 已经完成 / 断点在阶段一）。"""

    def __init__(self, message: str, *, reason: str = "") -> None:
        super().__init__(message)
        self.reason = reason


# ── 只读探测 ────────────────────────────────────────────────────────────────


def _record_path(records_dir: Any, record_id: str) -> Path:
    rid = str(record_id or "").strip()
    if not rid or ".." in rid or "/" in rid or "\\" in rid:
        raise ResumeUnavailable(f"记录 id 不合法：{record_id}", reason="bad_id")
    path = Path(records_dir) / f"{rid}.json"
    if not path.exists():
        raise ResumeUnavailable(
            f"找不到分析记录 {rid}（可能已被清理）", reason="record_missing"
        )
    return path


def raw_record(records_dir: Any, record_id: str) -> dict[str, Any]:
    """读取落盘记录原文（含 ``_partial_reason`` 之类私有键）。"""
    path = _record_path(records_dir, record_id)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        raise ResumeUnavailable(
            f"记录 {record_id} 无法解析：{exc}", reason="record_invalid"
        ) from exc


def resume_plan(records_dir: Any, record_id: str) -> dict[str, Any]:
    """判断一条记录能不能续跑，以及从哪一阶段续。

    只读，不装配模型、不消耗 token，可以在列表里逐条调用。
    """
    raw = raw_record(records_dir, record_id)
    meta = raw.get("meta") or {}
    exc = raw.get("exception") or {}
    s1 = raw.get("stage1_diagnosis") or {}
    s2 = raw.get("stage2_decision") or {}
    partial = str(raw.get("_partial_reason") or "")

    plan: dict[str, Any] = {
        "record_id": record_id,
        "symbol": str(meta.get("symbol") or ""),
        "timeframe": str(meta.get("timeframe") or ""),
        "bar_count": int(meta.get("bar_count") or 0),
        "timestamp": str(meta.get("timestamp_local_iso") or ""),
        "resumable": False,
        "from_stage": "",
        "reason": "",
        "prompt_cached": bool(raw.get("stage2_messages")),
        "partial_reason": partial,
        "exception_stage": str(exc.get("stage") or ""),
        "exception_type": str(exc.get("type") or ""),
        "exception_message": str(exc.get("message") or "")[:300],
    }

    if s2 and not exc:
        plan["reason"] = "这条记录已经完整，不需要续跑"
        return plan
    if str(exc.get("type") or "") in _NOT_RESUMABLE_EXCEPTIONS or str(
        exc.get("stage") or ""
    ) == "preflight":
        plan["reason"] = "数据不足（K 线不够/未通过预检），续跑不会改变结果"
        return plan
    if not s1:
        plan["reason"] = "阶段一没有产出诊断，只能整条重跑（续跑不会更省）"
        return plan

    plan.update(
        {
            "resumable": True,
            "from_stage": "stage2",
            "reason": "阶段一诊断已保存，只重跑阶段二",
        }
    )
    return plan


# ── 续跑执行 ────────────────────────────────────────────────────────────────


def _notify(
    callback: Callable[[str, str], None] | None, text: str, kind: str = ""
) -> None:
    if callback is None:
        return
    try:
        callback(text, kind)
    except Exception:  # noqa: BLE001 —— 提示失败不能影响续跑
        logger.debug("resume warn callback failed", exc_info=True)


def _sidecar_path(records_dir: Any, record_id: str) -> Path:
    path = Path(records_dir) / RESUME_DIRNAME / f"{record_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _save_in_place(
    writer: Any, record: Any, records_dir: Any, record_id: str
) -> Path:
    """``writer.save_full`` 之后把文件收回「原来那条记录的文件名」。

    ``save_full`` 用 ``meta.timestamp_local_ms`` 推文件名；老记录（文件名还是
    ``%m`` 月份 bug 时代生成的）推出来的名字和现有文件不一致，不处理就会变成
    「续跑产生了一条新记录、旧的部分记录还在」。这里统一收回到原文件上。

    关键：续跑产物不能先写进记录目录再 ``unlink``。若推出来的文件名恰好撞上另一条
    已存在的记录（例如同一时间戳的 partial），那个 ``unlink`` 会删掉真实记录。
    真实 ``PendingWriter`` 有 ``_pending_dir``，先写到临时目录，再复制回原文件名。
    """
    source = Path(records_dir) / f"{record_id}.json"
    if not hasattr(writer, "_pending_dir"):
        # 旧测试桩：只有 save_full，没有目录属性。
        path = Path(writer.save_full(record))
        if path == source or not source.exists():
            return path
        source.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
        path.unlink()
        return source

    original_dir = writer._pending_dir  # noqa: SLF001 - PendingWriter 没有公开目录入口
    tmpdir = tempfile.TemporaryDirectory(prefix=".resume-", dir=str(records_dir))
    try:
        writer._pending_dir = Path(tmpdir.name)  # noqa: SLF001
        path = Path(writer.save_full(record))
        source.write_text(path.read_text(encoding="utf-8"), encoding="utf-8")
        logger.info(
            "resume %s: wrote %s into temp dir and folded back to original filename",
            record_id,
            path.name,
        )
        return source
    finally:
        writer._pending_dir = original_dir  # noqa: SLF001
        tmpdir.cleanup()


def _note_resume(
    records_dir: Any,
    record_id: str,
    *,
    before: dict[str, Any],
    usage_before: dict[str, Any],
    usage_after: dict[str, Any],
    skipped_stage1: bool,
    calls: int = 0,
) -> None:
    """把「续跑前是什么样」写进旁车，方便事后核对。"""
    payload = {
        "record_id": record_id,
        "resumed_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "from_stage": "stage2",
        "skipped_stage1": skipped_stage1,
        "exception_before": before.get("exception") or {},
        "partial_reason_before": before.get("_partial_reason") or "",
        "usage_before": usage_before,
        "usage_after": usage_after,
        "usage_delta": _delta(usage_after, usage_before),
        "calls": int(calls),
    }
    try:
        _sidecar_path(records_dir, record_id).write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception:  # noqa: BLE001 —— 旁车只是审计，失败不影响结果
        logger.warning("resume sidecar write failed: %s", record_id, exc_info=True)


def run_resume(
    runner: Any,
    record_id: str,
    *,
    on_event: Callable[[str, str], None] | None = None,
    on_reasoning: Callable[[str, str], None] | None = None,
    on_content: Callable[[str, str], None] | None = None,
    cancel_token: Any = None,
    on_warn: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    """只重跑阶段二，把结果补全进原记录。

    返回 ``{record, view, record_id, path, plan, resumed, error}``；失败时
    ``error`` 里有可读原因，记录仍是 partial（可以再次续跑）。
    """
    from pa_agent.ai.json_validator import Ok, ValidationError  # type: ignore[import-not-found]
    from pa_agent.orchestrator.two_stage import (  # type: ignore[import-not-found]
        _accumulate_usage_calls,
        _emit_buffered_stream,
    )
    from pa_agent.orchestrator.validation_retry import validate_with_retry  # type: ignore[import-not-found]
    from pa_agent.util.threading import CancelToken, OrchestratorEvent  # type: ignore[import-not-found]

    from .chat import load_analysis_record
    from .demo import frame_from_record
    from .runner import record_to_view

    records_dir = runner.records_dir
    plan = resume_plan(records_dir, record_id)
    if not plan["resumable"]:
        raise ResumeUnavailable(plan["reason"] or "这条记录不能续跑", reason="not_resumable")

    raw = raw_record(records_dir, record_id)
    record = load_analysis_record(record_id, records_dir)
    frame = frame_from_record(raw)

    orchestrator = runner._build()
    parts = runner.chat_parts()
    assembler = parts["assembler"]
    writer = parts["pending_writer"]
    settings = runner.settings
    validator = getattr(orchestrator, "_validator", None)
    if validator is None:  # 兜底：正常装配下不会走到
        from pa_agent.ai.json_validator import JsonValidator  # type: ignore[import-not-found]

        validator = JsonValidator(settings.validation)

    thinking, effort = orchestrator._thinking_params()
    enable_next_bar = bool(
        getattr(getattr(settings, "general", None), "enable_next_bar_prediction", False)
    )
    flip_cooldown = int(
        getattr(getattr(settings, "general", None), "structure_flip_cooldown_bars", 3) or 3
    )
    token = cancel_token or CancelToken()

    def _emit(event: Any) -> None:
        name = getattr(event, "name", str(event))
        if on_event is not None:
            on_event(name, name)

    # ── 提示词：优先用当初实际发过的那一份 ──────────────────────────────────
    messages_s2 = raw.get("stage2_messages") or []
    if messages_s2:
        _notify(on_warn, "复用当初阶段二失败时保存的提示词（逐字一致）", "resume")
    else:
        cont_kwargs = {
            "frame": frame,
            "stage1_messages": raw.get("stage1_messages") or [],
            "stage1_reply_content": str(
                (raw.get("stage1_response") or {}).get("content") or ""
            ),
            "stage1_json": raw.get("stage1_diagnosis") or {},
            "strategy_files": raw.get("strategy_files_used") or [],
            "experience_entries": raw.get("experience_loaded") or [],
            "decision_stance": record.meta.decision_stance,
            "previous_record": None,
            "enable_next_bar_prediction": enable_next_bar,
            "provider_settings": getattr(settings, "provider", None),
            "structure_flip_cooldown_bars": flip_cooldown,
        }
        try:
            cont_params = inspect.signature(
                assembler.build_stage2_continuation
            ).parameters
            cont_kwargs = {k: v for k, v in cont_kwargs.items() if k in cont_params}
        except (TypeError, ValueError):
            pass
        messages_s2 = assembler.build_stage2_continuation(**cont_kwargs)
        _notify(on_warn, "记录里没有阶段二提示词快照，已按当前配置重新装配", "resume")

    if token.is_set():
        _emit(OrchestratorEvent.Cancelled)
        return {
            "record": record,
            "view": record_to_view(record),
            "record_id": record_id,
            "plan": plan,
            "resumed": False,
            "error": "已取消（尚未开始调用模型）",
        }

    _emit(OrchestratorEvent.Stage2Started)
    usage_calls: list[Any] = []
    streamed = {"reasoning": False, "content": False}

    def _on_reasoning(chunk: str) -> None:
        streamed["reasoning"] = True
        if on_reasoning is not None:
            on_reasoning("stage2", chunk)

    def _on_content(chunk: str) -> None:
        streamed["content"] = True
        if on_content is not None:
            on_content("stage2", chunk)

    def _call(msgs: list[dict[str, Any]]) -> Any:
        reply = orchestrator._stream_chat_resilient(
            msgs,
            on_reasoning_token=_on_reasoning,
            on_content_token=_on_content,
            cancel_token=token,
            thinking=thinking,
            reasoning_effort=effort,
            stage_label="Stage 2 (续跑)",
        )
        if not streamed["reasoning"] and getattr(reply, "reasoning_content", ""):
            _emit_buffered_stream(reply.reasoning_content, on_reasoning)
        if not streamed["content"] and getattr(reply, "content", ""):
            _emit_buffered_stream(reply.content, on_content)
        usage_calls.append(getattr(reply, "usage", None))
        return reply

    try:
        reply_s2 = _call(messages_s2)
    except Exception as exc:  # noqa: BLE001 —— 网络错误照上游的处理写成 partial
        usage_before = _usage_dict(record.usage_total)
        failed = record.model_copy(
            update={
                "stage2_messages": messages_s2,
                "usage_total": _accumulate_usage_calls(record.usage_total, usage_calls),
                "exception": {
                    "type": "network_error",
                    "stage": "stage2",
                    "message": str(exc),
                },
            }
        )
        writer.save_partial(failed, "network_error")
        _note_resume(
            records_dir,
            record_id,
            before=raw,
            usage_before=usage_before,
            usage_after=_usage_dict(failed.usage_total),
            skipped_stage1=True,
            calls=len(usage_calls),
        )
        _emit(OrchestratorEvent.Stage2Failed)
        return {
            "record": failed,
            "view": record_to_view(failed),
            "record_id": record_id,
            "plan": plan,
            "resumed": False,
            "error": f"阶段二仍然失败：{exc}",
            "calls": len(usage_calls),
            "usage_before": usage_before,
            "usage_delta": _delta(_usage_dict(failed.usage_total), usage_before),
            "usage_total": _usage_dict(failed.usage_total),
        }

    validate_kwargs: dict[str, Any] = {
        "kline_frame": frame,
        "decision_stance": record.meta.decision_stance,
        "stage1_json": raw.get("stage1_diagnosis") or {},
        "skip_next_bar": not enable_next_bar,
        "previous_record": None,
        "structure_flip_cooldown_bars": flip_cooldown,
    }
    try:
        validate_params = inspect.signature(validator.validate).parameters
        validate_kwargs = {
            k: v for k, v in validate_kwargs.items() if k in validate_params
        }
    except (TypeError, ValueError):
        pass

    vr_s2 = validate_with_retry(
        stage="stage2",
        messages=messages_s2,
        reply=reply_s2,
        validator=validator,
        validation_settings=orchestrator._validation_settings(),
        validate_kwargs=validate_kwargs,
        call_api=_call,
        provider_settings=getattr(settings, "provider", None),
    )
    messages_s2 = vr_s2.messages
    reply_s2 = vr_s2.reply
    result_s2 = vr_s2.result
    usage_before = _usage_dict(record.usage_total)

    if isinstance(result_s2, ValidationError):
        err = result_s2
        message = str(getattr(err, "message", "") or "阶段二校验未通过")
        failed = record.model_copy(
            update={
                "stage2_messages": messages_s2,
                "stage2_response": getattr(reply_s2, "raw", {}) or {},
                "usage_total": _accumulate_usage_calls(record.usage_total, usage_calls),
                "exception": {
                    "type": "provider_error" if err.category == "e" else "validation_error",
                    "stage": "stage2",
                    "category": err.category,
                    "message": message,
                    "missing_fields": getattr(err, "missing_fields", []),
                    "invalid_fields": getattr(err, "invalid_fields", []),
                    "raw_text": getattr(err, "raw_text", ""),
                    "parse_position": getattr(err, "parse_position", None),
                },
            }
        )
        writer.save_partial(failed, f"stage2_{err.category}")
        _note_resume(
            records_dir,
            record_id,
            before=raw,
            usage_before=usage_before,
            usage_after=_usage_dict(failed.usage_total),
            skipped_stage1=True,
            calls=len(usage_calls),
        )
        _emit(OrchestratorEvent.Stage2Failed)
        return {
            "record": failed,
            "view": record_to_view(failed),
            "record_id": record_id,
            "plan": plan,
            "resumed": False,
            "error": f"阶段二校验未通过（{err.category}）：{message}",
            "calls": len(usage_calls),
            "usage_before": usage_before,
            "usage_delta": _delta(_usage_dict(failed.usage_total), usage_before),
            "usage_total": _usage_dict(failed.usage_total),
        }

    assert isinstance(result_s2, Ok)
    stage2_json: dict = result_s2.obj
    if not enable_next_bar and isinstance(stage2_json, dict):
        stage2_json = dict(stage2_json)
        stage2_json.pop("next_bar_prediction", None)

    _emit(OrchestratorEvent.Stage2Done)
    done = record.model_copy(
        update={
            "stage2_messages": messages_s2,
            "stage2_response": getattr(reply_s2, "raw", {}) or {},
            "stage2_decision": stage2_json,
            "usage_total": _accumulate_usage_calls(record.usage_total, usage_calls),
            "exception": None,
        }
    )
    path = _save_in_place(writer, done, records_dir, record_id)
    # 原地补全：save_full 的文件名由 meta.timestamp_local_ms 推得，老记录（文件名
    # 还带 %m 月份 bug 的那批）会推成另一个名字，于是「补全」变成新增一条。
    _note_resume(
        records_dir,
        record_id,
        before=raw,
        usage_before=usage_before,
        usage_after=_usage_dict(done.usage_total),
        skipped_stage1=True,
        calls=len(usage_calls),
    )
    _emit(OrchestratorEvent.RecordSaved)
    usage_after = _usage_dict(done.usage_total)
    logger.info(
        "resume %s: stage2 re-run ok in %d call(s), usage %s -> %s",
        record_id,
        len(usage_calls),
        usage_before,
        usage_after,
    )
    return {
        "record": done,
        "view": record_to_view(done),
        "record_id": record_id,
        "path": str(path),
        "plan": plan,
        "resumed": True,
        "error": "",
        "calls": len(usage_calls),
        "usage_before": usage_before,
        "usage_delta": _delta(usage_after, usage_before),
        "usage_total": usage_after,
    }


def _usage_dict(usage: Any) -> dict[str, int]:
    """把 Usage 对象或 dict 归一成三个整数字段。"""
    def _get(key: str) -> int:
        if isinstance(usage, dict):
            try:
                return int(usage.get(key) or 0)
            except Exception:  # noqa: BLE001
                return 0
        try:
            return int(getattr(usage, key, 0) or 0)
        except Exception:  # noqa: BLE001
            return 0

    return {
        "prompt_tokens": _get("prompt_tokens"),
        "cached_prompt_tokens": _get("cached_prompt_tokens"),
        "completion_tokens": _get("completion_tokens"),
    }


def _delta(after: dict[str, int], before: dict[str, int]) -> dict[str, int]:
    """本次续跑真正花掉的 token（含校验重试的每一次调用）。"""
    keys = ("prompt_tokens", "cached_prompt_tokens", "completion_tokens")
    return {k: int(after.get(k, 0)) - int(before.get(k, 0)) for k in keys}


# ── 列表摘要用（避免调用方重复读文件） ──────────────────────────────────────


def is_resumable_summary(raw: dict[str, Any]) -> bool:
    """给 ``_record_summary`` 用的轻量判断（不抛异常）。"""
    try:
        exc = raw.get("exception") or {}
        s1 = raw.get("stage1_diagnosis") or {}
        s2 = raw.get("stage2_decision") or {}
        if s2 and not exc:
            return False
        if str(exc.get("type") or "") in _NOT_RESUMABLE_EXCEPTIONS:
            return False
        if str(exc.get("stage") or "") == "preflight":
            return False
        return bool(s1)
    except Exception:  # noqa: BLE001
        return False


_LOCK = threading.Lock()
