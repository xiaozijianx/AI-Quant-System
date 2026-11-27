# -*- coding: utf-8 -*-
"""PA 双版本并排对比（P1 后端 MVP）。

职责边界
--------
* 父进程只取一次 K 线帧，序列化成同一份 ``frame``；
* 6.16 / 6.24 各起一个 ``profile_worker.py`` 子进程，避免同名 ``pa_agent``
  包在同一进程里互相覆盖；
* 子进程逐行输出事件，本模块合并成一条 SSE，并把两侧结果落盘到
  ``records/compare/<compare_id>/``；
* 单版本模式也走这里（profiles 只传一个），这样 6.16 不必进主进程。

为什么不用线程
--------------
``sys.path`` / ``sys.modules`` 是进程级全局状态；同一进程先 import 6.24 后，
6.16 的 ``pa_agent.*`` 会命中缓存。子进程是唯一可靠的隔离边界。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import subprocess
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AsyncIterator

from . import alignment as alignment_policy
from . import data_paths, profiles, worker_proxy
from .datafeed import DataFeedError, build_frame

logger = logging.getLogger(__name__)

#: 对比记录根目录。DSH 沙箱下项目目录不可写，测试可通过 PA_COMPARE_ROOT 指到
#: 工作区根；线上不设置时仍落项目内。
_DEFAULT_ROOT = data_paths.COMPARE_DIR


def compare_root() -> Path:
    raw = os.environ.get("PA_COMPARE_ROOT") or ""
    root = Path(raw).expanduser() if raw else _DEFAULT_ROOT
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        logger.warning("对比记录目录不可写 %s: %s", root, exc)
    return root


def _canonical(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _sha256(obj: Any) -> str:
    return hashlib.sha256(_canonical(obj).encode("utf-8")).hexdigest()


def _sse(event: str, payload: Any) -> str:
    body = json.dumps(payload, ensure_ascii=False, default=str)
    return f"event: {event}\ndata: {body}\n\n"


def _compact_view(view: Any) -> dict[str, Any]:
    """SSE/对比落盘只保留渲染需要的字段。

    ``record_to_view`` 会带 ``raw``（完整记录，含两阶段 messages / K 线表），
    单行 JSON 可达数 MB；子进程 stdout 与 SSE 都没必要扛这份重复数据。
    """
    if not isinstance(view, dict):
        return {}
    out = dict(view)
    out.pop("raw", None)
    return out


def _write_json(path: Path, payload: Any) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        return True
    except OSError as exc:
        logger.warning("对比记录写入失败 %s: %s", path, exc)
        return False


def frame_to_payload(frame: Any) -> dict[str, Any]:
    """KlineFrame → 可 JSON 化、可跨进程传递的帧。

    bars 保持上游约定：**新到旧**；worker 的 ``_build_frame`` 原样还原。
    """
    bars: list[dict[str, Any]] = []
    for bar in list(getattr(frame, "bars", []) or []):
        bars.append(
            {
                "seq": int(getattr(bar, "seq", 0) or 0),
                "ts_open": float(getattr(bar, "ts_open", 0.0) or 0.0),
                "open": float(getattr(bar, "open", 0.0) or 0.0),
                "high": float(getattr(bar, "high", 0.0) or 0.0),
                "low": float(getattr(bar, "low", 0.0) or 0.0),
                "close": float(getattr(bar, "close", 0.0) or 0.0),
                "volume": float(getattr(bar, "volume", 0.0) or 0.0),
                "amount": float(getattr(bar, "amount", 0.0) or 0.0),
                "pct_chg": (None if getattr(bar, "pct_chg", None) is None else float(bar.pct_chg)),
                "closed": bool(getattr(bar, "closed", True)),
            }
        )
    indicators = getattr(frame, "indicators", None)
    return {
        "symbol": str(getattr(frame, "symbol", "") or ""),
        "timeframe": str(getattr(frame, "timeframe", "") or ""),
        "bars": bars,
        "indicators": {
            "ema20": [float(x) for x in (getattr(indicators, "ema20", ()) or ())],
            "atr14": [float(x) for x in (getattr(indicators, "atr14", ()) or ())],
        },
        "snapshot_ts_local_ms": int(getattr(frame, "snapshot_ts_local_ms", 0) or 0),
        "gaps": list(getattr(frame, "gaps", ()) or ()),
        "quality": getattr(frame, "quality", None),
    }


def _norm(value: Any) -> Any:
    """把列表/字典归一，避免 616 与 624 的数组顺序造成假差异。"""
    if isinstance(value, list):
        return sorted(_canonical(item) for item in value)
    if isinstance(value, dict):
        return {k: _norm(v) for k, v in sorted(value.items())}
    return value


def _get(view: dict[str, Any], path: str) -> Any:
    cur: Any = view
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return None
        cur = cur[part]
    return cur


#: 只比较原生策略/编排字段；宿主增强（token、耗时、质检等）不进摘要。
_DIFF_FIELDS = [
    "stage1.cycle_position",
    "stage1.alternative_cycle_position",
    "stage1.direction",
    "stage1.gate_result",
    "stage1.spike_stage",
    "stage2.order_type",
    "stage2.order_direction",
    "stage2.entry_price",
    "stage2.stop_loss_price",
    "stage2.take_profit_price",
    "stage2.take_profit_price_2",
    "stage2.trade_confidence",
    "stage2.terminal_outcome",
    "next_bar_prediction",
    "next_cycle_prediction",
    "strategy_files_used",
]


def compare_views(results: dict[str, Any]) -> list[dict[str, Any]]:
    """生成两侧差异摘要；``results`` 为 {profile: view}。"""
    if len(results) < 2:
        return []
    left_id, right_id = sorted(results)[:2]
    left, right = results[left_id], results[right_id]
    diff: list[dict[str, Any]] = []
    for path in _DIFF_FIELDS:
        lv, rv = _norm(_get(left, path)), _norm(_get(right, path))
        if lv is None and rv is None:
            continue
        if lv is None:
            kind = "missing"
        elif rv is None:
            kind = "missing"
        elif lv == rv:
            kind = "same"
        else:
            kind = "different"
        diff.append(
            {
                "field": path,
                "left": lv,
                "right": rv,
                "kind": kind,
                "left_profile": left_id,
                "right_profile": right_id,
            }
        )
    return diff


def _num(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _pane_metrics(view: Any) -> dict[str, Any]:
    """单侧结果的可比较指标；只取展示/对比需要的标量，不带 messages。"""
    view = _dict(view)
    s1 = _dict(view.get("stage1"))
    s2 = _dict(view.get("stage2"))
    eq = _dict(view.get("equation"))
    terminal = _dict(s2.get("terminal"))
    return {
        "cycle_position": s1.get("cycle_position") or "",
        "direction": s1.get("direction") or "",
        "gate_result": s1.get("gate_result") or "",
        "order_type": s2.get("order_type") or "",
        "order_direction": s2.get("order_direction") or "",
        "trade_confidence": _num(s2.get("trade_confidence")),
        "entry_price": _num(s2.get("entry_price")),
        "stop_loss_price": _num(s2.get("stop_loss_price")),
        "take_profit_price": _num(s2.get("take_profit_price")),
        "take_profit_price_2": _num(s2.get("take_profit_price_2")),
        "rr": _num(eq.get("rr")),
        "win_rate": _num(eq.get("win_rate")),
        "equation_passed": (bool(eq.get("passed")) if eq else None),
        "terminal": terminal.get("outcome") or s2.get("terminal_outcome") or "",
    }


def _delta(left: float | None, right: float | None) -> float | None:
    if left is None or right is None:
        return None
    return round(abs(left - right), 4)


def compare_metrics(results: dict[str, Any]) -> dict[str, Any]:
    """对比摘要之外的量化指标；单版本也返回单侧 pane。"""
    panes = {pid: _pane_metrics(view) for pid, view in results.items()}
    if len(results) < 2:
        return {
            "summary": {
                "profiles": sorted(results),
                "total": 0,
                "same": 0,
                "different": 0,
                "missing": 0,
                "decision_changed": False,
                "direction_changed": False,
                "gate_changed": False,
                "terminal_changed": False,
                "confidence_delta": None,
                "rr_delta": None,
            },
            "panes": panes,
        }
    left_id, right_id = sorted(results)[:2]
    left, right = panes[left_id], panes[right_id]
    diff = compare_views(results)
    counts = {"same": 0, "different": 0, "missing": 0}
    for item in diff:
        counts[item["kind"]] = counts.get(item["kind"], 0) + 1
    return {
        "summary": {
            "profiles": [left_id, right_id],
            "total": len(diff),
            **counts,
            "decision_changed": (
                left["order_type"] != right["order_type"]
                or left["order_direction"] != right["order_direction"]
            ),
            "direction_changed": left["direction"] != right["direction"],
            "gate_changed": left["gate_result"] != right["gate_result"],
            "terminal_changed": left["terminal"] != right["terminal"],
            "confidence_delta": _delta(left["trade_confidence"], right["trade_confidence"]),
            "rr_delta": _delta(left["rr"], right["rr"]),
        },
        "panes": panes,
    }


@dataclass
class CompareSession:
    compare_id: str
    profiles: list[str]
    frame: dict[str, Any]
    frame_id: str
    dir: Path
    symbol: str
    timeframe: str
    stance: str
    provider_alias: str
    as_of: str = ""
    alignment: str = "system"
    created_at: float = field(default_factory=time.time)
    status: str = "ready"
    results: dict[str, Any] = field(default_factory=dict)
    errors: dict[str, str] = field(default_factory=dict)
    metrics: dict[str, Any] = field(default_factory=dict)


_sessions: dict[str, CompareSession] = {}


def _new_id() -> str:
    return time.strftime("cmp_%Y%m%d_%H%M%S_") + uuid.uuid4().hex[:6]


def create_session(
    symbol: str,
    timeframe: str = "1d",
    *,
    bars: int = 100,
    stance: str = "balanced",
    provider_alias: str = "",
    profile_ids: list[str] | None = None,
    as_of: str = "",
    alignment: str = "system",
) -> CompareSession:
    """取一次帧并创建对比会话；帧与 meta 立即落盘。

    ``as_of`` 非空时按历史交易日取帧，两个 worker 共用同一份历史帧；
    这与单版本页面的“历史视角”语义一致，也会让结果记录标记 historical。

    ``profile_ids`` 会规范/去重，最多两个；单版本模式传一个即可。
    ``alignment`` 为 native / system / custom，决定 worker 的默认经验条数与 effort。
    """
    selected: list[str] = []
    for raw in (profile_ids or ["616", "624"]):
        pid = str(raw).strip()
        if not pid:
            continue
        spec = profiles.get_profile(pid)  # 不存在会抛 ValueError
        pid = spec.id
        if pid not in selected:
            selected.append(pid)
    if not selected:
        selected = ["624"]
    if len(selected) > 2:
        raise ValueError("对比最多支持两个版本；请去重或拆成多次对比")
    for pid in selected:
        spec = profiles.get_profile(pid)
        if not spec.available:
            raise ValueError(f"profile {pid} 不可用：{spec.source}")
    alignment = alignment_policy.normalize_alignment(alignment)

    n = max(20, min(300, int(bars or 100)))
    frame = build_frame(symbol, timeframe, n, as_of=as_of or None)
    payload = frame_to_payload(frame)
    compare_id = _new_id()
    frame_id = _sha256(payload)
    target = compare_root() / compare_id
    session = CompareSession(
        compare_id=compare_id,
        profiles=selected,
        frame=payload,
        frame_id=frame_id,
        dir=target,
        symbol=str(payload.get("symbol") or symbol),
        timeframe=str(payload.get("timeframe") or timeframe),
        stance=stance,
        provider_alias=provider_alias,
        as_of=str(as_of or ""),
        alignment=alignment,
    )
    _sessions[compare_id] = session
    _write_json(
        target / "meta.json",
        {
            "compare_id": compare_id,
            "frame_id": frame_id,
            "profiles": selected,
            "symbol": session.symbol,
            "timeframe": session.timeframe,
            "stance": stance,
            "provider_alias": provider_alias,
            "as_of": session.as_of,
            "alignment": session.alignment,
            "created_at": session.created_at,
            "status": "ready",
            "frame_bars": len(payload.get("bars") or []),
        },
    )
    _write_json(target / "frame.json", payload)
    return session


def get_session(compare_id: str) -> CompareSession:
    session = _sessions.get(compare_id)
    if session is not None:
        return session
    target = compare_root() / compare_id
    meta_path = target / "meta.json"
    frame_path = target / "frame.json"
    if not meta_path.is_file() or not frame_path.is_file():
        raise KeyError(compare_id)
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    frame = json.loads(frame_path.read_text(encoding="utf-8"))
    session = CompareSession(
        compare_id=compare_id,
        profiles=list(meta.get("profiles") or []),
        frame=frame,
        frame_id=str(meta.get("frame_id") or ""),
        dir=target,
        symbol=str(meta.get("symbol") or ""),
        timeframe=str(meta.get("timeframe") or ""),
        stance=str(meta.get("stance") or "balanced"),
        provider_alias=str(meta.get("provider_alias") or ""),
        as_of=str(meta.get("as_of") or ""),
        alignment=str(meta.get("alignment") or "system"),
        created_at=float(meta.get("created_at") or 0),
        status=str(meta.get("status") or "ready"),
    )
    # 回看：把两侧已落盘的结果读回来，payload() 才有内容。
    for pid in session.profiles:
        result_path = target / f"{pid}.json"
        if not result_path.is_file():
            continue
        try:
            saved = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        view = saved.get("view") if isinstance(saved, dict) else None
        if isinstance(view, dict):
            session.results[pid] = view
    done_path = target / "done.json"
    if done_path.is_file():
        try:
            done = json.loads(done_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            done = {}
        if isinstance(done, dict):
            session.status = str(done.get("status") or session.status)
            if isinstance(done.get("metrics"), dict):
                session.metrics = done["metrics"]
    _sessions[compare_id] = session
    return session


def payload(session: CompareSession) -> dict[str, Any]:
    """给前端 initial payload：帧 + 已有结果（回看用）。"""
    return {
        "compare_id": session.compare_id,
        "frame_id": session.frame_id,
        "profiles": session.profiles,
        "symbol": session.symbol,
        "timeframe": session.timeframe,
        "stance": session.stance,
        "as_of": session.as_of,
        "alignment": session.alignment,
        "frame": session.frame,
        "status": session.status,
        "results": session.results,
        "errors": session.errors,
        "metrics": session.metrics,
        "dir": str(session.dir),
    }


def _worker_command(pid: str) -> tuple[list[str], dict[str, str]]:
    return worker_proxy.worker_command(pid)


async def _pump(
    session: CompareSession,
    pid: str,
    queue: "asyncio.Queue[tuple[str, str, Any]]",
) -> None:
    """起一个 worker，把它的 JSON 行转成队列事件。"""
    spec = profiles.get_profile(pid)
    request = {
        "request_id": f"{session.compare_id}:{pid}",
        "profile": pid,
        "frame": session.frame,
        "records_dir": str(session.dir / pid / "records"),
        "options": {
            "action": "analyze",
            "stance": session.stance or spec.default_stance,
            "provider_alias": session.provider_alias,
            "alignment": session.alignment,
            "as_of": session.as_of,
        },
    }
    proc: subprocess.Popen[bytes] | None = None
    stderr_tail: list[str] = []
    try:
        # 不用 asyncio.create_subprocess_exec：Windows 沙箱下会拒绝创建
        # 管道子进程（WinError 5）；Popen + to_thread 在宿主与沙箱都能跑。
        proc, stderr_tail = worker_proxy.start_worker(
            pid, request, command=_worker_command(pid)
        )
        await queue.put(("profile", pid, {"phase": "start"}))
        assert proc.stdout is not None

        result_seen = False
        while True:
            raw = await asyncio.to_thread(proc.stdout.readline)
            if not raw:
                break
            text = raw.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            try:
                item = json.loads(text)
            except json.JSONDecodeError:
                logger.warning("[compare:%s] 非 JSON 行: %s", pid, text[:200])
                continue
            kind = str(item.get("type") or "")
            if kind == "result":
                result_seen = True
                view = _compact_view(item.get("view"))
                session.results[pid] = view
                _write_json(
                    session.dir / f"{pid}.json",
                    {"profile": pid, "view": view, "saved_at": time.time()},
                )
                await queue.put(("result", pid, view))
            elif kind == "error":
                message = str(item.get("error") or item.get("traceback") or "worker error")
                session.errors[pid] = message
                await queue.put(("error", pid, {"message": message}))
            elif kind in ("event", "reasoning", "content", "warn"):
                await queue.put((kind, pid, item))
            else:
                # probe 等其他输出不往页面推
                logger.debug("[compare:%s] 忽略事件: %s", pid, item)
        await asyncio.to_thread(proc.wait)
        if proc.returncode != 0 and not result_seen:
            message = "\n".join(stderr_tail[-12:]) or f"worker 退出码 {proc.returncode}"
            session.errors[pid] = message
            await queue.put(("error", pid, {"message": message}))
        await queue.put(("profile", pid, {"phase": "done", "ok": result_seen}))
    except Exception as exc:  # noqa: BLE001 —— 单侧失败不影响另一侧
        session.errors[pid] = f"{type(exc).__name__}: {exc}"
        await queue.put(("error", pid, {"message": session.errors[pid]}))
        await queue.put(("profile", pid, {"phase": "done", "ok": False}))
    finally:
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass


async def stream(session: CompareSession) -> AsyncIterator[str]:
    """双 worker SSE：start → reasoning/content/event → result → done。"""
    queue: "asyncio.Queue[tuple[str, str, Any]]" = asyncio.Queue()
    session.status = "running"
    session.results = {}
    session.errors = {}
    yield _sse(
        "start",
        {
            "compare_id": session.compare_id,
            "frame_id": session.frame_id,
            "profiles": session.profiles,
            "symbol": session.symbol,
            "timeframe": session.timeframe,
            "as_of": session.as_of,
            "alignment": session.alignment,
        },
    )
    tasks = [asyncio.create_task(_pump(session, pid, queue)) for pid in session.profiles]
    pending = set(session.profiles)
    try:
        while pending:
            kind, pid, item = await queue.get()
            if kind == "profile":
                phase = str(item.get("phase") or "")
                if phase == "done":
                    pending.discard(pid)
                # start/done 都让前端知道单侧状态
                yield _sse("profile", {"profile": pid, **item})
                continue
            if kind == "result":
                yield _sse("result", {"profile": pid, "view": item})
                continue
            if kind == "error":
                yield _sse("error", {"profile": pid, **item})
                continue
            # worker 事件已带 type/name/label/stage/text；补 profile 后透传
            body = {"profile": pid, **{k: v for k, v in item.items() if k != "type"}}
            yield _sse(kind, body)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    diff = compare_views(session.results)
    metrics = compare_metrics(session.results)
    ok = len(session.results) == len(session.profiles) and not session.errors
    session.status = "done" if ok else "partial" if session.results else "failed"
    session.metrics = metrics
    done = {
        "compare_id": session.compare_id,
        "ok": ok,
        "status": session.status,
        "profiles": session.profiles,
        "as_of": session.as_of,
        "alignment": session.alignment,
        "results": session.results,
        "errors": session.errors,
        "diff": diff,
        "metrics": metrics,
    }
    _write_json(session.dir / "done.json", done)
    _write_json(
        session.dir / "meta.json",
        {
            "compare_id": session.compare_id,
            "frame_id": session.frame_id,
            "profiles": session.profiles,
            "symbol": session.symbol,
            "timeframe": session.timeframe,
            "stance": session.stance,
            "provider_alias": session.provider_alias,
            "as_of": session.as_of,
            "alignment": session.alignment,
            "created_at": session.created_at,
            "status": session.status,
            "frame_bars": len(session.frame.get("bars") or []),
        },
    )
    yield _sse("done", done)


_REPORT_PANE_FIELDS = [
    ("cycle_position", "周期位置"),
    ("direction", "方向"),
    ("gate_result", "闸门"),
    ("order_type", "订单"),
    ("order_direction", "方向"),
    ("trade_confidence", "信心"),
    ("entry_price", "入场"),
    ("stop_loss_price", "止损"),
    ("take_profit_price", "TP1"),
    ("take_profit_price_2", "TP2"),
    ("rr", "RR"),
    ("win_rate", "胜率"),
    ("equation_passed", "方程"),
    ("terminal", "终态"),
]


def _cell(value: Any) -> str:
    if value is None or value == "":
        return "—"
    if isinstance(value, bool):
        return "是" if value else "否"
    return str(value).replace("|", "\\|").replace("\n", " ")


def render_report(session: CompareSession) -> str:
    """把一次对比落成 Markdown，作为可下载的差异报告。"""
    metrics = session.metrics or compare_metrics(session.results)
    summary = _dict(metrics.get("summary"))
    panes = _dict(metrics.get("panes"))
    diff = [d for d in compare_views(session.results) if d.get("kind") != "same"]
    lines: list[str] = [
        "# PA 双版本对比报告",
        "",
        f"- compare_id：`{session.compare_id}`",
        f"- 标的：`{session.symbol}` / `{session.timeframe}` / `{session.stance}`",
        f"- 历史视角：`{session.as_of or '最新'}`",
        f"- 对比口径：`{session.alignment}`",
        f"- 状态：`{session.status}`",
        f"- 帧指纹：`{session.frame_id}`",
        f"- 版本：{', '.join(session.profiles)}",
        "",
        "## 指标摘要",
        "",
        f"- 参与比较字段：{summary.get('total', 0)}；相同 {summary.get('same', 0)}；"
        f"差异 {summary.get('different', 0)}；缺失 {summary.get('missing', 0)}",
        f"- 决策变化：{'是' if summary.get('decision_changed') else '否'}；"
        f"方向变化：{'是' if summary.get('direction_changed') else '否'}；"
        f"闸门变化：{'是' if summary.get('gate_changed') else '否'}；"
        f"终态变化：{'是' if summary.get('terminal_changed') else '否'}",
        f"- 信心差：{_cell(summary.get('confidence_delta'))}；"
        f"RR 差：{_cell(summary.get('rr_delta'))}",
        "",
        "## 分版指标",
        "",
        "| 字段 | " + " | ".join(session.profiles) + " |",
        "|---|" + "|".join("---" for _ in session.profiles) + "|",
    ]
    for field, label in _REPORT_PANE_FIELDS:
        cells = [_cell(_dict(panes.get(pid)).get(field)) for pid in session.profiles]
        lines.append(f"| {label} | " + " | ".join(cells) + " |")
    lines.extend(["", "## 字段差异（仅不同/缺失）", ""])
    if diff:
        lines.extend(
            [
                "| 字段 | " + " | ".join(sorted(session.results)[:2]) + " | 类型 |",
                "|---|---|---|---|",
            ]
        )
        for item in diff:
            lines.append(
                f"| {item['field']} | {_cell(item['left'])} | {_cell(item['right'])} | {item['kind']} |"
            )
    else:
        lines.append("无可比较字段（单版本或结果为空）。")
    if session.errors:
        lines.extend(["", "## 错误", ""])
        for pid, err in session.errors.items():
            lines.append(f"- `{pid}`：{err}")
    lines.extend(
        [
            "",
            "> 说明：对比只跑全量同帧，不做增量；差异字段是原生策略/编排字段，"
            "宿主增强（token、耗时、质检）不进入摘要。",
            "",
        ]
    )
    return "\n".join(lines)


def available_profiles() -> list[dict[str, Any]]:
    return profiles.describe_profiles()


__all__ = [
    "CompareSession",
    "compare_metrics",
    "compare_views",
    "create_session",
    "get_session",
    "payload",
    "render_report",
    "stream",
    "compare_root",
]
