"""分析后自由追问（C7）：把上游 ``orchestrator/free_chat.py`` 接到 Web。

上游的 FreeChatSession 由 PyQt 主窗口持有（``gui/main_window.py:3694-3720``）：
每次分析成功后新建一个会话，面板里输入追问，会话把「上次分析结果 + 历史轮次 +
当前冻结的 K 线表」一起发给模型。

Web 侧要解决三件上游由 GUI 代劳的事：
1. **会话生命周期** —— HTTP 是无状态的，用 ``record_id`` 做键在内存里缓存会话；
   进程重启后从 ``records/<record_id>.followups.jsonl``（上游同一约定）恢复历史。
2. **K 线快照** —— 上游 ``snapshot_klines_for_followup`` 会先刷新图表再冻结再渲染表；
   这里由页面层先建帧、推 ``frame`` 事件给图表，再把渲染好的表交给本次发送
   （见 ``WebChatSession.set_snapshot_fn``）。
3. **流式输出** —— 上游用 Qt 信号把 token 推到面板，这里用回调交给 SSE。

本地补丁都标注在本文件里；上游 ``free_chat.py`` 本身未改。
"""
from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from typing import Any, Callable

from . import RECORDS_DIR

logger = logging.getLogger(__name__)

#: 内存里最多同时保留多少个会话（每条分析记录一个）
MAX_SESSIONS = 6


class ChatUnavailable(RuntimeError):
    """追问不可用（记录缺失、未配置模型、上游装配失败）。"""

    def __init__(self, message: str, *, reason: str = "") -> None:
        super().__init__(message)
        self.reason = reason


class WebChatSession:
    """包装上游 FreeChatSession，只加一个「本次 K 线快照可替换」的入口。

    上游把 ``kline_snapshot_fn`` 固定在构造时，而 Web 需要在每次追问前用刚刷新
    的那一帧做快照（否则会出现「图表已换、模型还看旧表」）。这里不改上游逻辑，
    只在调用 ``send`` 前替换掉那个函数引用。
    """

    def __init__(self, session: Any, record: Any) -> None:
        self.session = session
        self.record = record
        self.record_id = getattr(session, "record_id", "")

    def set_snapshot_fn(self, fn: Callable[[], str] | None) -> None:
        self.session._kline_snapshot_fn = fn  # noqa: SLF001 - 上游无公开入口

    def send(self, text: str, *, cancel_token: Any, on_reasoning=None, on_content=None):
        return self.session.send(
            text,
            cancel_token=cancel_token,
            on_reasoning_token=on_reasoning,
            on_content_token=on_content,
        )

    @property
    def history(self) -> list[dict]:
        return self.session.history_full

    @property
    def usage(self) -> dict:
        ledger = self.session._ledger  # noqa: SLF001 - 只读汇总
        return {
            "input": ledger.total_input,
            "cached": ledger.total_cached_input,
            "output": ledger.total_output,
        }


# ── 会话登记表 ────────────────────────────────────────────────────────────────

_SESSIONS: dict[str, WebChatSession] = {}
_ORDER: list[str] = []
_LOCK = threading.RLock()


def _record_path(record_id: str, records_dir: Path | None = None) -> Path:
    safe = str(record_id).replace("..", "_").replace("/", "_").replace("\\", "_")
    return Path(records_dir or RECORDS_DIR) / f"{safe}.json"


def load_analysis_record(record_id: str, records_dir: Path | None = None) -> Any:
    """把落盘 JSON 还原成上游 AnalysisRecord（追问需要对象，不是 dict）。"""
    path = _record_path(record_id, records_dir)
    if not path.exists():
        raise ChatUnavailable(f"找不到分析记录 {record_id}", reason="record_missing")
    try:
        from pa_agent.records.schema import AnalysisRecord  # type: ignore[import-not-found]

        data = json.loads(path.read_text(encoding="utf-8"))
        # 部分落盘会带 _partial_reason 之类的私有键，schema 是 extra="forbid"。
        data = {k: v for k, v in data.items() if not str(k).startswith("_")}
        return AnalysisRecord.model_validate(data)
    except ChatUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ChatUnavailable(
            f"记录 {record_id} 无法还原为分析对象：{exc}", reason="record_invalid"
        ) from exc


def _evict_locked() -> None:
    while len(_ORDER) > MAX_SESSIONS:
        oldest = _ORDER.pop(0)
        _SESSIONS.pop(oldest, None)


def open_session(record_id: str, runner: Any, records_dir: Path | None = None) -> WebChatSession:
    """取（或新建）某个记录上的追问会话。"""
    with _LOCK:
        cached = _SESSIONS.get(record_id)
        if cached is not None:
            return cached

    if getattr(runner, "_orchestrator", None) is None and runner._build() is None:  # noqa: SLF001
        raise ChatUnavailable("分析器未能装配", reason="runner_unavailable")

    record = load_analysis_record(record_id, records_dir)
    parts = runner.chat_parts()
    missing = [k for k in ("client", "assembler", "pending_writer") if parts.get(k) is None]
    if missing:
        raise ChatUnavailable(
            f"追问所需的装配件缺失：{', '.join(missing)}", reason="runner_unavailable"
        )

    from pa_agent.orchestrator.free_chat import FreeChatSession  # type: ignore[import-not-found]

    session = FreeChatSession(
        base_record=record,
        client=parts["client"],
        assembler=parts["assembler"],
        pending_writer=parts["pending_writer"],
        ledger=parts["ledger"],
        settings=parts["settings"],
        kline_snapshot_fn=None,
    )
    wrapper = WebChatSession(session, record)
    # 本地补丁：上游会话活在 GUI 进程里，HTTP 这边进程重启就没了。为了让
    # 「同一条分析上继续问」不因刷新页面而断掉，开新会话时把 JSONL 里的历史
    # 回灌进内存（模型看到的就是用户看到的对话），轮次编号也接着往下走。
    _seed_history(session, read_history(record_id, records_dir))

    with _LOCK:
        _SESSIONS[record_id] = wrapper
        _ORDER.append(record_id)
        _evict_locked()
    return wrapper


def _seed_history(session: Any, turns: list[dict]) -> int:
    """把已落盘的轮次回灌进会话历史（见 open_session 里的说明）。"""
    history_full = getattr(session, "_history_full", None)
    if history_full is None or not turns:
        return 0
    seeded = 0
    last_turn = 0
    for turn in turns:
        try:
            last_turn = max(last_turn, int(turn.get("turn") or 0))
        except (TypeError, ValueError):
            pass
        if turn.get("cancelled"):
            continue
        user = str(turn.get("user") or "").strip()
        ai = str(turn.get("ai_content") or "")
        if not user or not ai:
            continue
        history_full.append({"role": "user", "content": user})
        history_full.append(
            {"role": "assistant", "content": ai, "reasoning_content": turn.get("ai_reasoning") or ""}
        )
        seeded += 1
    if last_turn:
        try:
            session._turn = last_turn  # noqa: SLF001 - 轮次编号接着上次
        except Exception:  # noqa: BLE001
            pass
    return seeded


def invalidate(record_id: str) -> None:
    """记录被删/被覆盖时丢弃缓存会话。"""
    with _LOCK:
        _SESSIONS.pop(record_id, None)
        if record_id in _ORDER:
            _ORDER.remove(record_id)


# ── 历史（上游 JSONL sidecar） ────────────────────────────────────────────────


def _history_path(record_id: str, records_dir: Path | None = None) -> Path:
    return _record_path(record_id, records_dir).with_suffix(".followups.jsonl")


def read_history(record_id: str, records_dir: Path | None = None) -> list[dict]:
    """读取追问历史（上游把每轮追加进 ``<record_id>.followups.jsonl``）。"""
    path = _history_path(record_id, records_dir)
    if not path.exists():
        return []
    turns: list[dict] = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                turns.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    except OSError as exc:  # noqa: BLE001
        logger.warning("读取追问历史失败 %s: %s", path, exc)
        return []
    return turns


def history_messages(record_id: str, records_dir: Path | None = None) -> list[dict]:
    """把 JSONL 轮次摊平成前端可直接渲染的消息列表。"""
    messages: list[dict] = []
    for turn in read_history(record_id, records_dir):
        user = str(turn.get("user") or "").strip()
        if user:
            messages.append({"role": "user", "content": user})
        if turn.get("cancelled"):
            messages.append(
                {"role": "assistant", "content": "（已取消，本轮没有回答）", "cancelled": True}
            )
            continue
        ai = str(turn.get("ai_content") or "").strip()
        messages.append(
            {
                "role": "assistant",
                "content": ai,
                "reasoning": turn.get("ai_reasoning") or "",
                "turn": turn.get("turn"),
                "usage": turn.get("usage") or {},
            }
        )
    return messages


def open_payload(record_id: str, runner: Any, records_dir: Path | None = None) -> dict:
    """打开追问面板时返回的内容：记录摘要 + 已落盘的历史。"""
    data = runner.load_record(record_id) or {}
    if not data:
        raise ChatUnavailable(f"找不到分析记录 {record_id}", reason="record_missing")
    meta = data.get("meta") or {}
    s1 = data.get("stage1_diagnosis") or {}
    s2 = data.get("stage2_decision") or {}
    dec = s2.get("decision") or {}
    return {
        "record_id": record_id,
        "symbol": meta.get("symbol", ""),
        "timeframe": meta.get("timeframe", ""),
        "bar_count": meta.get("bar_count", 0),
        "timestamp": meta.get("timestamp_local_iso", ""),
        "cycle_position": s1.get("cycle_position", ""),
        "direction": s1.get("direction", ""),
        "order_type": dec.get("order_type", "") or s2.get("order_type", ""),
        "history": history_messages(record_id, records_dir),
    }
