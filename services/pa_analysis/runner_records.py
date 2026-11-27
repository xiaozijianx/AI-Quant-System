# -*- coding: utf-8 -*-
"""记录检索：从 ``runner.py`` 抽出的只读查询。

记录是落盘 JSON，单条可达 1MB。这里按 ``(mtime, size)`` 做进程内摘要缓存，
只解析新增/改写的文件；过滤只碰摘要字段，不读 stage1/stage2 深层结构。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .runner_reports import _date_key, _facets, _is_historical, _record_summary


def find_record_path(records_dir: Path, record: Any) -> Path | None:
    """编排器内部已落盘，这里按 basename 规则找回文件路径。"""
    try:
        from pa_agent.records.pending_writer import _build_basename  # type: ignore[import-not-found]

        candidate = records_dir / f"{_build_basename(record)}.json"
        return candidate if candidate.exists() else None
    except Exception:  # noqa: BLE001
        return None


def list_records(records_dir: Path, limit: int = 30) -> list[dict[str, Any]]:
    """列出落盘记录（新到旧），只读 meta，避免把大 JSON 全塞给前端。"""
    return search_records(records_dir, limit=limit)["items"]


def search_records(
    records_dir: Path,
    limit: int = 30,
    *,
    offset: int = 0,
    symbol: str = "",
    timeframe: str = "",
    order_type: str = "",
    direction: str = "",
    cycle_position: str = "",
    date_from: str = "",
    date_to: str = "",
    keyword: str = "",
    include_historical: bool = True,
) -> dict[str, Any]:
    """带过滤与分页的记录检索。

    ``include_historical=False`` 时排除「历史视角」(as_of) 记录——回放与对照
    实验按某个交易日重建帧跑出来的那批，结论属于当时，不属于现在。
    """
    files = sorted(
        records_dir.glob("*.json"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    summaries: list[dict[str, Any]] = []
    for path in files:
        summary = _record_summary(path)
        if summary is not None:
            summary["historical"] = bool(summary.get("as_of")) or _is_historical(
                records_dir, str(summary.get("record_id") or "")
            )
            summaries.append(summary)

    needle = (symbol or "").strip().lower()
    tf = (timeframe or "").strip()
    order = (order_type or "").strip()
    direc = (direction or "").strip()
    cycle = (cycle_position or "").strip()
    kw = (keyword or "").strip().lower()
    d_from = _date_key(date_from)
    d_to = _date_key(date_to)

    def _keep(row: dict[str, Any]) -> bool:
        if not include_historical and row.get("historical"):
            return False
        if needle and needle not in str(row.get("symbol", "")).lower():
            return False
        if tf and str(row.get("timeframe", "")) != tf:
            return False
        if order and str(row.get("order_type", "")) != order:
            return False
        if direc and str(row.get("direction", "")) != direc:
            return False
        if cycle and str(row.get("cycle_position", "")) != cycle:
            return False
        day = str(row.get("timestamp", ""))[:10]
        if d_from and day and day < d_from:
            return False
        if d_to and day and day > d_to:
            return False
        if kw:
            hay = " ".join(
                str(row.get(k, ""))
                for k in ("record_id", "symbol", "timeframe", "order_type")
            ).lower()
            if kw not in hay:
                return False
        return True

    filtered = [row for row in summaries if _keep(row)]
    total = len(filtered)
    start = max(0, int(offset))
    size = max(1, min(200, int(limit or 30)))
    items = filtered[start : start + size]
    _mark_snapshots(records_dir, items)
    return {
        "items": items,
        "total": total,
        "offset": start,
        "limit": size,
        "facets": _facets(summaries),
    }


def _mark_snapshots(records_dir: Path, rows: list[dict[str, Any]]) -> None:
    """给列表项标出「有没有 K 线快照」。

    只有带旁车快照的记录，回看才是「分析当时那一帧」；没有的会按 ``as_of``
    用当前数据源重算，复权口径可能与当日不同。列表里先说清楚，用户才不会
    以为点的每一条都能原样复现。
    """
    try:
        from .frame_snapshot import DIR_NAME
    except Exception:  # noqa: BLE001
        DIR_NAME = "frames"
    for row in rows:
        rid = str(row.get("record_id") or "")
        row["has_snapshot"] = bool(rid) and (
            records_dir / DIR_NAME / f"{rid}.json"
        ).is_file()


def load_record(records_dir: Path, record_id: str) -> dict[str, Any] | None:
    path = records_dir / f"{record_id}.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
    data["_record_id"] = record_id
    return data
