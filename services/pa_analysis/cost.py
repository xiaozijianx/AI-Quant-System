# -*- coding: utf-8 -*-
"""成本账本（P3-3）：把**已经落盘的记录**离线聚合成可看的用量账。

设计要点：

1. **零 token**。只读 ``records/*.json`` 里 API 返回的 ``usage_total``，
   不发起任何模型调用，也不读日志。
2. **只统计 token，不折算金额**。不同模型、不同网关的单价不一样，硬编码一个
   数字只会误导；要看钱请自己按 token 乘单价。
3. **生产 / 实验分开**。「历史视角」(as_of) 记录是回放与 A/B 对照跑出来的，
   默认不计入——否则 11-05 那天的 2,041 万 token 会把日常用量淹掉。
4. **按 ``(mtime, size)`` 做进程内缓存**，翻看不同时间窗不需要重新解析全部
   记录（单条 300KB~1MB，226 条约 1 秒）。

口径说明：

- ``input`` 是 ``prompt_tokens``，含缓存命中部分；
- ``fresh`` = ``input - cached``，是真正新灌进模型的量，也是限流最相关的数；
- ``output`` 是 ``completion_tokens``（含思考过程）；
- ``gate_skipped`` 是阶段二被短路的次数（只有阶段一用量）；
- ``signals`` 是 ``terminal.outcome == "trade"`` 的条数，用来算「每笔信号成本」。
"""
from __future__ import annotations

import json
import threading
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

from . import RECORDS_DIR

__all__ = [
    "cost_payload",
    "invalidate_cache",
    "scan_records",
]

#: 摘要缓存：{路径: ((mtime, size), 摘要)}
_CACHE: dict[str, tuple[tuple[float, int], dict[str, Any]]] = {}
_CACHE_LOCK = threading.Lock()

#: 只读这些字段，别把整条记录留在内存里
_KEYS = (
    "record_id",
    "ts_ms",
    "day",
    "hour",
    "symbol",
    "timeframe",
    "model",
    "provider",
    "input",
    "cached",
    "output",
    "total",
    "stage2_skipped",
    "incremental",
    "historical",
    "terminal",
    "partial",
)


def _usage_of(raw: dict[str, Any]) -> dict[str, int]:
    """兼容两种用量键名：usage_total 与上游 stage 级 usage。"""
    u = raw.get("usage_total") or {}
    if not u:
        # 极少见的旧记录：把两阶段 usage 加起来
        s1 = (raw.get("stage1_response") or {}).get("usage") or {}
        s2 = (raw.get("stage2_response") or {}).get("usage") or {}
        u = {
            "prompt_tokens": (s1.get("prompt_tokens") or 0) + (s2.get("prompt_tokens") or 0),
            "cached_prompt_tokens": (s1.get("cached_prompt_tokens") or 0)
            + (s2.get("cached_prompt_tokens") or 0),
            "completion_tokens": (s1.get("completion_tokens") or 0)
            + (s2.get("completion_tokens") or 0),
        }
    return {
        "input": int(u.get("prompt_tokens") or 0),
        "cached": int(u.get("cached_prompt_tokens") or 0),
        "output": int(u.get("completion_tokens") or 0),
    }


def _model_of(meta: dict[str, Any]) -> tuple[str, str]:
    """``meta.ai_provider`` 可能是 dict，也可能是字符串化的 dict（老记录）。"""
    ap = meta.get("ai_provider")
    if isinstance(ap, str):
        try:
            ap = json.loads(ap.replace("'", '"'))
        except Exception:  # noqa: BLE001
            return (ap.strip() or "未知", "")
    if isinstance(ap, dict):
        model = str(ap.get("model") or ap.get("model_id") or "").strip()
        provider = str(ap.get("provider_id") or ap.get("base_url") or "").strip()
        return (model or "未知", provider)
    return ("未知", "")


def _history_flags(records_dir: Path, record_id: str, raw: dict[str, Any]) -> bool:
    """历史视角判定：记录内字段优先，其次看 validation 旁车（as_of 写在那里）。"""
    meta = raw.get("meta") or {}
    if raw.get("_as_of") or meta.get("as_of") or raw.get("historical"):
        return True
    side = records_dir / "validation" / f"{record_id}.json"
    try:
        if side.is_file():
            data = json.loads(side.read_text(encoding="utf-8"))
            return bool(data.get("as_of"))
    except Exception:  # noqa: BLE001
        pass
    return False


def _summarize(path: Path, records_dir: Path) -> dict[str, Any] | None:
    try:
        st = path.stat()
        key = (st.st_mtime, st.st_size)
        with _CACHE_LOCK:
            hit = _CACHE.get(str(path))
            if hit and hit[0] == key:
                return hit[1]
        raw = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None

    meta = raw.get("meta") or {}
    s2 = raw.get("stage2_decision") or {}
    usage = _usage_of(raw)
    model, provider = _model_of(meta)
    ts_iso = str(meta.get("timestamp_local_iso") or "")
    ts_ms = int(meta.get("timestamp_local_ms") or 0)
    day = ts_iso[:10]
    hour = ts_iso[11:13]
    if not day and ts_ms:
        # 老记录没有 iso：按「墙钟当 UTC」还原
        day = datetime.utcfromtimestamp(ts_ms / 1000).strftime("%Y-%m-%d")
        hour = datetime.utcfromtimestamp(ts_ms / 1000).strftime("%H")

    summary = {
        "record_id": path.stem,
        "ts_ms": ts_ms,
        "day": day,
        "hour": hour,
        "symbol": str(meta.get("symbol") or ""),
        "timeframe": str(meta.get("timeframe") or ""),
        "model": model,
        "provider": provider,
        "input": usage["input"],
        "cached": usage["cached"],
        "output": usage["output"],
        "total": usage["input"] + usage["output"],
        "stage2_skipped": not bool(raw.get("stage2_messages")),
        "incremental": bool(meta.get("incremental_new_bar_count")),
        "historical": _history_flags(records_dir, path.stem, raw),
        "terminal": str(((s2.get("terminal") or {}) if isinstance(s2.get("terminal"), dict) else {}).get("outcome") or s2.get("terminal") or ""),
        "partial": str(raw.get("_partial_reason") or ""),
    }
    with _CACHE_LOCK:
        _CACHE[str(path)] = (key, summary)
    return summary


def scan_records(records_dir: Path | str | None = None) -> list[dict[str, Any]]:
    """把目录下所有记录压成摘要（带缓存），按时间倒序。"""
    root = Path(records_dir) if records_dir else RECORDS_DIR
    rows: list[dict[str, Any]] = []
    for path in root.glob("*.json"):
        row = _summarize(path, root)
        if row is not None:
            rows.append(row)
    rows.sort(key=lambda r: (r["day"], r["hour"], r["record_id"]), reverse=True)
    return rows


def invalidate_cache() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()


def _empty() -> dict[str, int]:
    return {"input": 0, "cached": 0, "output": 0, "records": 0, "signals": 0, "gate_skipped": 0}


def _add(bucket: dict[str, Any], row: dict[str, Any]) -> None:
    bucket["input"] += row["input"]
    bucket["cached"] += row["cached"]
    bucket["output"] += row["output"]
    bucket["records"] += 1
    bucket["signals"] += 1 if row["terminal"] == "trade" else 0
    bucket["gate_skipped"] += 1 if row["stage2_skipped"] else 0


def _finalize(bucket: dict[str, Any]) -> dict[str, Any]:
    inp = bucket["input"]
    bucket["fresh"] = inp - bucket["cached"]
    bucket["total"] = inp + bucket["output"]
    bucket["cache_hit"] = round(bucket["cached"] / inp, 4) if inp else 0.0
    bucket["avg_input"] = round(inp / bucket["records"]) if bucket["records"] else 0
    bucket["per_signal"] = round(bucket["total"] / bucket["signals"]) if bucket["signals"] else 0
    return bucket


def cost_payload(
    *,
    days: int = 30,
    include_historical: bool = False,
    records_dir: Path | str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """聚合用量账本。

    参数
    ----
    days
        时间窗（按记录日期，天）。``0`` 表示全部历史。
    include_historical
        是否把「历史视角」(as_of) 记录算进来；默认 ``False``，只看真实使用。
    """
    rows = scan_records(records_dir)
    today = (now or datetime.utcnow() + timedelta(hours=8)).date()
    cutoff = (today - timedelta(days=max(days, 1) - 1)) if days else None

    scoped: list[dict[str, Any]] = []
    for row in rows:
        if row["historical"] and not include_historical:
            continue
        if cutoff is not None:
            try:
                day = date.fromisoformat(row["day"])
            except Exception:  # noqa: BLE001
                continue
            if day < cutoff:
                continue
        scoped.append(row)

    total = _empty()
    by_day: dict[str, dict[str, Any]] = {}
    by_model: dict[str, dict[str, Any]] = {}
    by_timeframe: dict[str, dict[str, Any]] = {}
    by_trigger = {"full": _empty(), "incremental": _empty()}
    by_kind = {"real": _empty(), "historical": _empty()}

    for row in scoped:
        _add(total, row)
        _add(by_day.setdefault(row["day"] or "未知", _empty()), row)
        _add(by_model.setdefault(row["model"] or "未知", _empty()), row)
        _add(by_timeframe.setdefault(row["timeframe"] or "未知", _empty()), row)
        _add(by_trigger["incremental" if row["incremental"] else "full"], row)
        _add(by_kind["historical" if row["historical"] else "real"], row)

    def _series(bucket_map: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
        out = []
        for name, bucket in bucket_map.items():
            item = _finalize(bucket)
            item["name"] = name
            out.append(item)
        out.sort(key=lambda r: r["total"], reverse=True)
        return out

    # 补齐时间轴上缺失的日子，柱状图不会因为没跑而错位
    daily: list[dict[str, Any]] = []
    if cutoff is not None:
        cursor = cutoff
        while cursor <= today:
            key = cursor.isoformat()
            daily.append(_finalize(dict(by_day.get(key) or _empty())) | {"date": key})
            cursor += timedelta(days=1)
    else:
        for key in sorted(by_day):
            daily.append(_finalize(dict(by_day[key])) | {"date": key})

    today_bucket = _finalize(dict(by_day.get(today.isoformat()) or _empty()) | {"date": today.isoformat()})
    week_cut = today - timedelta(days=6)
    week = _empty()
    month_cut = today - timedelta(days=29)
    month = _empty()
    for row in scoped:
        try:
            day = date.fromisoformat(row["day"])
        except Exception:  # noqa: BLE001
            continue
        if day >= week_cut:
            _add(week, row)
        if day >= month_cut:
            _add(month, row)

    # 最近 10 次，给页面做「最近的账」表
    recent = [
        {
            "record_id": r["record_id"],
            "day": r["day"],
            "hour": r["hour"],
            "symbol": r["symbol"],
            "timeframe": r["timeframe"],
            "model": r["model"],
            "input": r["input"],
            "cached": r["cached"],
            "output": r["output"],
            "stage2_skipped": r["stage2_skipped"],
            "incremental": r["incremental"],
            "terminal": r["terminal"],
            "historical": r["historical"],
        }
        for r in scoped[:10]
    ]

    return {
        "window_days": days,
        "include_historical": include_historical,
        "today": today.isoformat(),
        "generated_at": datetime.utcnow().strftime("%Y-%m-%d %H:%M:%S"),
        "total": _finalize(dict(total)),
        "today_total": today_bucket,
        "last_7": _finalize(dict(week)),
        "last_30": _finalize(dict(month)),
        "daily": daily,
        "by_model": _series(by_model),
        "by_timeframe": _series(by_timeframe),
        "by_trigger": _series(by_trigger),
        "by_kind": _series(by_kind),
        "recent": recent,
        "counts": {
            "scanned": len(rows),
            "scoped": len(scoped),
            "excluded_historical": len(rows) - len([r for r in rows if not r["historical"]]),
        },
        "note": "只统计 token，不折算金额；默认不含历史视角（as_of 回放/对照）记录。",
    }
