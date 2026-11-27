# -*- coding: utf-8 -*-
"""记录检索、校验旁车、阶段二基准与短路成本估算。

从 runner.py 尾部抽出，避免 runner 同时承担编排、记录查询和成本估算。
"""
from __future__ import annotations

import json
import logging
import statistics
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)


def _validation_path(records_dir: Path, record_id: str) -> Path:
    """校验旁车文件路径：``records/validation/<record_id>.json``。

    放子目录而不是与记录同级，是因为上游 ``analysis_history`` 会 ``glob("*.json")``
    选「最近一条成功记录」做增量基线——同级旁车会被误当成一条记录。
    """
    folder = Path(records_dir) / "validation"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"{record_id}.json"


def load_validation_sidecar(records_dir: Any, record_id: str) -> dict[str, Any]:
    """读取某条记录的校验旁车（``records/validation/<record_id>.json``）。

    早期记录没有这个文件（P1-5 之前落盘的），返回空 dict，页面按「未记录」展示。
    """
    try:
        path = Path(records_dir) / "validation" / f"{record_id}.json"
        if not path.exists():
            return {}
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception as exc:  # noqa: BLE001
        logger.debug("读取校验旁车失败 %s: %s", record_id, exc)
        return {}


_HISTORICAL_CACHE: dict[str, tuple[float, bool]] = {}


def _is_historical(records_dir: Any, record_id: str) -> bool:
    """这条记录是不是「历史视角」(as_of) 分析。

    标记落在校验旁车里（``{"as_of": "2026-11-04", ...}``）；老记录没有旁车，
    但如果记录 JSON 自身带 ``_as_of`` / ``meta.as_of`` 也算。带缓存，按 mtime 失效。
    """
    if not record_id:
        return False
    path = Path(records_dir) / "validation" / f"{record_id}.json"
    try:
        stamp = path.stat().st_mtime
    except OSError:
        return False
    key = str(path)
    with _CACHE_LOCK:
        hit = _HISTORICAL_CACHE.get(key)
        if hit is not None and hit[0] == stamp:
            return hit[1]
    flag = False
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        flag = bool(str(data.get("as_of", "") or "").strip())
    except Exception:  # noqa: BLE001
        flag = False
    with _CACHE_LOCK:
        _HISTORICAL_CACHE[key] = (stamp, flag)
    return flag


def _record_ids(records_dir: Any, *, symbol: str = "", timeframe: str = "") -> list[str]:
    """按修改时间倒序列出记录 id，可只取某标的/周期（走摘要缓存，不重复解析）。"""
    root = Path(records_dir)
    try:
        files = sorted(
            root.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True
        )
    except OSError:
        return []
    out: list[str] = []
    for path in files:
        summary = _record_summary(path)
        if summary is None:
            continue
        if symbol and str(summary.get("symbol", "")) != symbol:
            continue
        if timeframe and str(summary.get("timeframe", "")) != timeframe:
            continue
        out.append(str(summary.get("record_id") or path.stem))
    return out


def _load_record_by_id(records_dir: Any, record_id: str) -> Any:
    from pa_agent.records.analysis_history import (  # type: ignore[import-not-found]
        load_record,
    )

    path = Path(records_dir) / f"{record_id}.json"
    if not path.exists():
        return None
    return load_record(path)


# ── 记录摘要缓存（P2-6 记录检索用） ───────────────────────────────────────────

#: ``路径 -> ((mtime, size), 摘要)``。记录文件一旦落盘不再改写，所以用
#: (mtime, size) 做失效判据就够了；只有新增文件会触发解析。
_SUMMARY_CACHE: dict[str, tuple[tuple[float, int], dict[str, Any]]] = {}
_CACHE_LOCK = threading.Lock()


def _record_summary(path: Path) -> dict[str, Any] | None:
    """读取一条记录的「列表摘要」（不含大字段），带进程内缓存。"""
    try:
        stat = path.stat()
        key = (stat.st_mtime, stat.st_size)
        name = str(path)
        with _CACHE_LOCK:
            hit = _SUMMARY_CACHE.get(name)
            if hit is not None and hit[0] == key:
                return hit[1]
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None

    meta = data.get("meta") or {}
    s1 = data.get("stage1_diagnosis") or {}
    s2 = data.get("stage2_decision") or {}
    dec = s2.get("decision") or {}
    exc = data.get("exception") or {}
    try:
        from .resume import is_resumable_summary

        resumable = is_resumable_summary(data)
    except Exception:  # noqa: BLE001
        resumable = False
    summary = {
        "record_id": path.stem,
        "symbol": meta.get("symbol", ""),
        "timeframe": meta.get("timeframe", ""),
        "bar_count": meta.get("bar_count", 0),
        "timestamp": meta.get("timestamp_local_iso", ""),
        "cycle_position": s1.get("cycle_position", ""),
        "direction": s1.get("direction", ""),
        "gate_result": s1.get("gate_result", ""),
        "order_type": dec.get("order_type", "") or s2.get("order_type", ""),
        "trade_confidence": dec.get("trade_confidence", s2.get("trade_confidence")),
        "terminal": ((s2.get("terminal") or {}).get("outcome") or ""),
        "incremental_new_bar_count": meta.get("incremental_new_bar_count") or 0,
        "partial_reason": data.get("_partial_reason", ""),
        "as_of": (data.get("_as_of") or meta.get("as_of") or ""),
        # 断点续跑（P3-4）：阶段一成功但阶段二失败/取消的记录可只重跑阶段二
        "resumable": resumable,
        "exception_stage": str(exc.get("stage") or ""),
        "exception_message": str(exc.get("message") or "")[:160],
    }
    with _CACHE_LOCK:
        _SUMMARY_CACHE[name] = (key, summary)
    return summary


def _facets(rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """给页面下拉框用的分面计数（不受当前过滤影响，始终是全集）。"""
    def _count(field: str, label_map: dict[str, str] | None = None) -> list[dict[str, Any]]:
        counter = Counter(str(row.get(field) or "") for row in rows)
        out = []
        for value, count in counter.most_common():
            if not value:
                continue
            out.append(
                {
                    "value": value,
                    "label": (label_map or {}).get(value, value),
                    "count": count,
                }
            )
        return out

    return {
        "timeframe": _count("timeframe"),
        "cycle_position": _count("cycle_position", _POSITION_LABELS),
        "direction": _count("direction", _DIRECTION_LABELS),
        "order_type": _count("order_type"),
    }


_POSITION_LABELS = {
    "spike": "尖峰",
    "micro_channel": "微型通道",
    "tight_channel": "窄通道",
    "normal_channel": "正常通道",
    "broad_channel": "宽通道",
    "trending_tr": "趋势型交易区间",
    "trading_range": "交易区间",
    "extreme_tr": "极端交易区间",
    "unknown": "未知",
}
_DIRECTION_LABELS = {"bullish": "看涨", "bearish": "看跌", "neutral": "中性"}


def _date_key(text: Any) -> str:
    """把 ``2026-11-06`` / ``2026-11-06T10:00:00`` 统一成前 10 位；非法返回空。"""
    raw = str(text or "").strip()
    if len(raw) >= 10 and raw[4] == "-" and raw[7] == "-":
        return raw[:10]
    return ""


# ── 记录 → 前端视图 ───────────────────────────────────────────────────────────


def _warn(callback: Callable[[str, str], None] | None, text: str, kind: str = "") -> None:
    if callback is not None:
        try:
            callback(text, kind)
        except Exception:  # noqa: BLE001 —— 提示失败不能影响分析
            logger.debug("warn callback failed", exc_info=True)


def _record_meta(record: Any, key: str) -> Any:
    try:
        return getattr(record.meta, key, None)
    except Exception:  # noqa: BLE001
        return None


def _record_s1(record: Any, key: str) -> Any:
    diagnosis = getattr(record, "stage1_diagnosis", None) or {}
    if isinstance(diagnosis, dict):
        return diagnosis.get(key)
    return None


_STAGE2_BENCH_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_STAGE2_BENCH_TTL = 600.0
_STAGE2_BENCH_SCAN = 120
_STAGE2_BENCH_KEEP = 40


def stage2_benchmark(
    records_dir: Any,
    timeframe: str = "",
    *,
    max_files: int = _STAGE2_BENCH_SCAN,
    min_samples: int = 5,
) -> dict[str, Any]:
    """同周期最近若干条**完整两阶段**分析里，阶段二用量的中位数。

    只作为「短路省了多少」的估算基准：阶段二输入取决于本次路由到几份策略
    文件，波动不小，所以返回条数 ``n``，让调用方在文案里写清依据。

    同周期样本不足 ``min_samples`` 时退化为全部周期的中位数，并在
    ``timeframe`` 里标注实际用了哪个池子（不猜、不假装精确）。

    结果按 ``(目录, 周期)`` 缓存 10 分钟——记录只增不改，缓存不会读到脏数据。
    """
    key = f"{Path(records_dir)}|{timeframe}"
    now = time.time()
    cached = _STAGE2_BENCH_CACHE.get(key)
    if cached is not None and now - cached[0] < _STAGE2_BENCH_TTL:
        return cached[1]

    samples: list[tuple[int, int]] = []
    pool_label = timeframe
    files = sorted(
        Path(records_dir).glob("*.json"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for path in files[:max_files]:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        meta = raw.get("meta") or {}
        if timeframe and str(meta.get("timeframe") or "") != timeframe:
            continue
        usage = (raw.get("stage2_response") or {}).get("usage") or {}
        prompt_tokens = int(usage.get("prompt_tokens") or 0)
        if prompt_tokens <= 0:
            continue
        samples.append((prompt_tokens, int(usage.get("completion_tokens") or 0)))
        if len(samples) >= _STAGE2_BENCH_KEEP:
            break

    if len(samples) < min_samples and timeframe:
        # 该周期没有足够样本（例如刚开市/刚换周期），退化为全部周期
        samples = []
        pool_label = "全部周期"
        for path in files[:max_files]:
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                continue
            usage = (raw.get("stage2_response") or {}).get("usage") or {}
            prompt_tokens = int(usage.get("prompt_tokens") or 0)
            if prompt_tokens <= 0:
                continue
            samples.append((prompt_tokens, int(usage.get("completion_tokens") or 0)))
            if len(samples) >= _STAGE2_BENCH_KEEP:
                break

    inputs = [s[0] for s in samples]
    outputs = [s[1] for s in samples]
    result = {
        "input": int(statistics.median(inputs)) if inputs else 0,
        "output": int(statistics.median(outputs)) if outputs else 0,
        "n": len(inputs),
        "timeframe": pool_label,
    }
    _STAGE2_BENCH_CACHE[key] = (now, result)
    return result


def compute_gate_saving(
    raw: dict[str, Any],
    records_dir: Any,
    *,
    policy_reason: str = "",
) -> dict[str, Any]:
    """判断这次是否短路了阶段二，并给出省下的 token 估算（P1-3）。

    ``{"skipped": False}`` 表示两阶段都跑了。短路时返回：
    ``kind``（policy / stage1 / other）、``label``、``reason``、
    ``actual_input`` / ``actual_output``（本次实际花的，只有阶段一）、
    ``est_stage2_input`` / ``est_stage2_output``（按同周期历史中位数估算的、
    本该花在阶段二的量）、``benchmark_n`` / ``benchmark_timeframe``。
    """
    if not isinstance(raw, dict):
        return {"skipped": False}
    if raw.get("stage2_messages") or []:
        return {"skipped": False}
    if raw.get("exception"):
        # 阶段一就失败了，不是「闸门省下成本」，别把失败说成省钱
        return {"skipped": False}

    meta = raw.get("meta") or {}
    timeframe = str(meta.get("timeframe") or "")
    stage1 = raw.get("stage1_diagnosis") or {}
    gate_result = str(stage1.get("gate_result") or "")

    inferred = False
    if not policy_reason:
        if (raw.get("stage2_decision") or {}).get("gate_shortcircuited"):
            policy_reason = "闸门短路（记录中有 gate_shortcircuited 标记）"
        else:
            # 回看历史记录时没有当时的视图，按 stage1 复算一次：闸门规则是纯函数
            try:
                from . import policy

                if policy.enabled():
                    policy_reason = policy.range_neutral_gate(stage1) or ""
                    inferred = bool(policy_reason)
            except Exception:  # noqa: BLE001
                pass

    if policy_reason:
        kind, label = "policy", "执行层闸门"
    elif gate_result in ("wait", "unknown"):
        kind, label = "stage1", "阶段一闸门"
    else:
        kind, label = "other", "未调用阶段二"

    usage = (raw.get("stage1_response") or {}).get("usage") or {}
    bench = stage2_benchmark(records_dir, timeframe)
    return {
        "skipped": True,
        "kind": kind,
        "label": label,
        "reason": policy_reason or (f"阶段一 gate_result = {gate_result}" if gate_result else ""),
        "inferred": inferred,
        "actual_input": int(usage.get("prompt_tokens") or 0),
        "actual_output": int(usage.get("completion_tokens") or 0),
        "est_stage2_input": bench["input"],
        "est_stage2_output": bench["output"],
        "benchmark_n": bench["n"],
        "benchmark_timeframe": bench["timeframe"],
        "estimated": bench["n"] > 0,
    }
