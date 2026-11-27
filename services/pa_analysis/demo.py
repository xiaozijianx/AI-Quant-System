"""演示模式（上游 C9）：把一条已落盘的分析记录按时序回放。

对齐上游 `pa_agent/demo/replayer.py`（未随 vendor 复制，按行为复刻）：

- 回放的是**记录里已经保存下来的东西**——阶段一思考、阶段二思考/正文、策略文件、
  最终决策 JSON——不再调用任何模型，也不改记录。
- 节奏对齐：上游一字一 tick（16ms）+ 阶段间隔 450ms；Web 端一次渲染更贵，按「块」
  发送（每 tick 若干字），整体时长与上游同一量级。
- 事件名沿用页面已有的 SSE 契约（`start/frame/event/reasoning/content/result/done`），
  所以回放期间页面不需要任何特殊分支，看起来与真实分析一模一样。
- 上游「手动选择记录 / 自动随机记录」两种入口，这里对应 `record_id` 与默认随机。
"""
from __future__ import annotations

import json
import logging
import random
import time
from pathlib import Path
from typing import Any, Iterator

from . import RECORDS_DIR

logger = logging.getLogger(__name__)

# 上游 replayer.py 的常量
CHAR_MS = 16
STAGE_GAP_S = 0.45
# Web 端一块发多少字（块内仍是「逐字推进」，只是少几次网络往返）
CHUNK_CHARS = 40
CHUNK_S = 0.06


class DemoUnavailable(RuntimeError):
    """没有可用于回放的记录。"""


# ── 记录扫描 ─────────────────────────────────────────────────────────────────


def _record_files(records_dir: Path | str | None = None) -> list[Path]:
    root = Path(records_dir or RECORDS_DIR)
    if not root.is_dir():
        return []
    files = [p for p in root.glob("*.json") if p.is_file() and not p.name.startswith(".")]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return files


def _load(path: Path) -> dict[str, Any] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        logger.debug("跳过无法解析的演示记录 %s: %s", path.name, exc)
        return None
    return raw if isinstance(raw, dict) else None


def is_playable(raw: dict[str, Any]) -> bool:
    """至少有一个阶段的结果才值得回放（上游 is_demo_playable 同义）。"""
    if not raw.get("kline_data"):
        return False
    return bool(raw.get("stage1_diagnosis") or raw.get("stage2_decision"))


def has_flow_payload(raw: dict[str, Any]) -> bool:
    s2 = raw.get("stage2_decision")
    if not isinstance(s2, dict):
        return False
    return bool(s2.get("decision_trace") or s2.get("terminal"))


def _record_id(path: Path) -> str:
    return path.stem


def _meta(raw: dict[str, Any], record_id: str) -> dict[str, Any]:
    s1 = raw.get("stage1_diagnosis") or {}
    s2 = raw.get("stage2_decision") or {}
    dec = s2.get("decision") or {}
    meta = raw.get("meta") or {}
    return {
        "record_id": record_id,
        "symbol": meta.get("symbol") or s1.get("symbol") or "",
        "timeframe": meta.get("timeframe") or s1.get("timeframe") or "",
        "bar_count": meta.get("bar_count") or len(raw.get("kline_data") or []),
        "timestamp": meta.get("timestamp_local_iso") or "",
        "cycle_position": s1.get("cycle_position") or "",
        "direction": s1.get("direction") or "",
        "order_type": dec.get("order_type") or s2.get("order_type") or "",
        "terminal": (s2.get("terminal") or {}).get("outcome") or "",
        "has_flow": has_flow_payload(raw),
        "partial_reason": raw.get("_partial_reason") or (raw.get("exception") or {}).get("category") or "",
    }


def list_playable(
    limit: int = 20, records_dir: Path | str | None = None
) -> list[dict[str, Any]]:
    """可回放的记录（新→旧），供页面「演示模式」下拉。"""
    out: list[dict[str, Any]] = []
    for path in _record_files(records_dir):
        raw = _load(path)
        if raw is None or not is_playable(raw):
            continue
        out.append(_meta(raw, _record_id(path)))
        if len(out) >= max(1, limit):
            break
    return out


def pick_record(
    record_id: str | None = None, records_dir: Path | str | None = None
) -> tuple[str, dict[str, Any]]:
    """按 record_id 取记录；不给则随机挑一条可回放的（优先带决策链的）。"""
    if record_id:
        path = Path(records_dir or RECORDS_DIR) / f"{record_id}.json"
        if not path.is_file():
            raise DemoUnavailable(f"找不到记录 {record_id}")
        raw = _load(path)
        if raw is None or not is_playable(raw):
            raise DemoUnavailable(f"记录 {record_id} 没有可回放的阶段结果")
        return record_id, raw

    candidates = _record_files(records_dir)
    if not candidates:
        raise DemoUnavailable("还没有任何分析记录，先跑一次真实分析再来回放")

    loaded: list[tuple[Path, dict[str, Any]]] = []
    for path in candidates[:40]:
        raw = _load(path)
        if raw is not None and is_playable(raw):
            loaded.append((path, raw))
    if not loaded:
        raise DemoUnavailable("现有记录都不包含完整的阶段结果，无法回放")

    rich = [(p, r) for p, r in loaded if has_flow_payload(r)]
    pool = rich or loaded
    path, raw = random.choice(pool)
    return _record_id(path), raw


# ── 记录 → 图表帧 ────────────────────────────────────────────────────────────


def frame_from_record(raw: dict[str, Any]) -> Any:
    """用记录里的 `kline_data` 复原 KlineFrame（上游 record_loader 同义）。

    记录里的 `ts_open` 是毫秒时间戳（本项目「墙钟当 UTC」约定），这里原样保留，
    所以回放出来的日期与当初分析时看到的一致。
    """
    from pa_agent.data.base import KlineBar, KlineFrame
    from pa_agent.data.snapshot import compute_indicators

    bars: list[Any] = []
    for idx, item in enumerate(raw.get("kline_data") or []):
        bars.append(
            KlineBar(
                seq=int(item.get("seq") or idx + 1),
                ts_open=float(item["ts_open"]),
                open=float(item["open"]),
                high=float(item["high"]),
                low=float(item["low"]),
                close=float(item["close"]),
                volume=float(item.get("volume") or 0),
                closed=bool(item.get("closed", True)),
            )
        )
    if not bars:
        raise DemoUnavailable("记录里没有 K 线数据")

    meta = raw.get("meta") or {}
    return KlineFrame(
        symbol=str(meta.get("symbol") or ""),
        timeframe=str(meta.get("timeframe") or ""),
        bars=tuple(bars),
        indicators=compute_indicators(tuple(bars)),
        snapshot_ts_local_ms=int(time.time() * 1000),
    )


# ── 回放步骤 ─────────────────────────────────────────────────────────────────


def _reasoning(response: Any) -> str:
    """思考文本：兼容 API 原始形态与落盘形态（上游 _reasoning_from_response）。"""
    if not isinstance(response, dict):
        return ""
    top = response.get("reasoning_content")
    if isinstance(top, str) and top.strip():
        return top
    choices = response.get("choices") or []
    if not choices:
        return ""
    msg = choices[0].get("message") or {}
    return str(msg.get("reasoning_content") or "")


def _content(response: Any) -> str:
    if not isinstance(response, dict):
        return ""
    top = response.get("content")
    if isinstance(top, str) and top.strip():
        return top
    choices = response.get("choices") or []
    if not choices:
        return ""
    msg = choices[0].get("message") or {}
    return str(msg.get("content") or "")


def _chunks(text: str) -> Iterator[str]:
    for start in range(0, len(text), CHUNK_CHARS):
        yield text[start : start + CHUNK_CHARS]


def replay_steps(raw: dict[str, Any], record_id: str) -> list[tuple[float, str, dict[str, Any]]]:
    """按上游时序生成 `(等待秒, 事件名, 负载)` 列表。"""
    from .datafeed import frame_summary  # 局部导入：避免循环依赖
    from .runner import record_to_view
    from .web import candles_payload  # 复用蜡烛/EMA 组装

    meta = _meta(raw, record_id)
    try:
        frame = frame_from_record(raw)
        candles = candles_payload(frame)
        summary = frame_summary(frame)
    except Exception as exc:  # noqa: BLE001
        raise DemoUnavailable(f"记录里的 K 线无法还原：{exc}") from exc

    s1 = raw.get("stage1_diagnosis") or {}
    s2 = raw.get("stage2_decision") or {}
    strategy = list(raw.get("strategy_files_used") or [])
    s1_reason = _reasoning(raw.get("stage1_response"))
    s2_reason = _reasoning(raw.get("stage2_response"))
    s2_content = _content(raw.get("stage2_response"))

    steps: list[tuple[float, str, dict[str, Any]]] = []

    def add(delay: float, event: str, payload: dict[str, Any]) -> None:
        steps.append((delay, event, payload))

    add(
        0.2,
        "start",
        {
            "symbol": summary.get("symbol") or meta["symbol"],
            "timeframe": summary.get("timeframe") or meta["timeframe"],
            "bars": len(raw.get("kline_data") or []),
            "mode": "demo",
            "demo": True,
            "record_id": record_id,
            "incremental": None,
            "provider": {},
            "snapshot_id": f"demo:{record_id}",
            "frozen": True,
            "waited": False,
            "quality": {},
        },
    )
    add(
        0.0,
        "frame",
        {
            "summary": summary,
            "candles": candles,
            "snapshot_id": f"demo:{record_id}",
            "frozen": True,
            "quality": {},
        },
    )

    # 阶段一：上游先推「阶段一分析中」状态，再逐字流式思考
    add(STAGE_GAP_S, "event", {"name": "Stage1Started", "label": "阶段一分析中…（演示回放）"})
    for chunk in _chunks(s1_reason):
        add(CHUNK_S, "reasoning", {"stage": "stage1", "text": chunk, "demo": True})
    add(STAGE_GAP_S, "event", {"name": "Stage1Done", "label": "阶段一完成"})

    if s1:
        add(0.15, "event", {"name": "Stage1Parsed", "label": f"诊断：{s1.get('cycle_position', '')} / {s1.get('direction', '')}"})

    # 阶段二：策略文件路由 → 思考 → （无思考时用正文）
    if s2 or strategy:
        if strategy:
            add(0.2, "event", {"name": "Stage2Files", "label": f"载入策略文件 {len(strategy)} 个"})
        add(STAGE_GAP_S, "event", {"name": "Stage2Started", "label": "阶段二分析中…（演示回放）"})
        if s2_reason:
            for chunk in _chunks(s2_reason):
                add(CHUNK_S, "reasoning", {"stage": "stage2", "text": chunk, "demo": True})
        elif s2_content:
            for chunk in _chunks(s2_content):
                add(CHUNK_S, "content", {"stage": "stage2", "text": chunk, "demo": True})
        add(STAGE_GAP_S, "event", {"name": "Stage2Done", "label": "阶段二完成"})

    add(0.3, "event", {"name": "RecordSaved", "label": "记录已保存（演示：未写入新文件）"})

    view = record_to_view(raw)
    view["demo"] = True
    add(0.12, "result", {"view": view, "demo": True})
    return steps


def open_payload(
    record_id: str | None = None, records_dir: Path | str | None = None
) -> dict[str, Any]:
    """给页面一个可回放的记录（含摘要），用于按钮点击后的第一步。"""
    rid, raw = pick_record(record_id, records_dir)
    return {"record_id": rid, "meta": _meta(raw, rid)}
