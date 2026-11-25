# -*- coding: utf-8 -*-
"""S10 信号注册表读取: 问题域 -> 主口径与佐证.

注册表只存元数据与可信度, 取值逻辑仍由各服务/字段提供。
扩充算法: 注册表插一行 + 生产者写 rotation_signal_daily, 不改表结构。
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any, Dict, List

from services.rotation.rotation_core import execute_query, get_connection

from .contract import QUESTION_SPECS, worst_status

REGISTRY_TABLE = "rotation_signal_registry"
_CACHE_TTL = 30.0
_cache: Dict[str, Any] = {"ts": 0.0, "rows": []}


def ensure_table() -> None:
    sql = (Path(__file__).resolve().parent.parent.parent
           / "scripts" / "sql" / "rotation_signal_registry.sql"
           ).read_text(encoding="utf-8")
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(sql)
        conn.commit()
    finally:
        conn.close()


def load(force: bool = False) -> List[Dict[str, Any]]:
    """读取注册表; 30 秒内复用, force 用于人工改状态后立即生效."""
    now = time.time()
    if not force and now - _cache["ts"] < _CACHE_TTL:
        return _cache["rows"]
    ensure_table()
    rows = execute_query(f"""
        SELECT signal_key, question, algorithm, target, horizon, scale,
               status, is_primary, role, version, source_table, source_field,
               source_filter, owner_stage, evidence, updated_at
        FROM {REGISTRY_TABLE}
        ORDER BY question, is_primary DESC, algorithm, horizon
    """)
    out: List[Dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        item["horizon"] = int(r["horizon"] or 0)
        item["version"] = str(r.get("version") or "v1")
        item["updated_at"] = None if r["updated_at"] is None else str(r["updated_at"])
        out.append(item)
    _cache["ts"] = now
    _cache["rows"] = out
    return out


def primary(question: str, force: bool = False) -> Dict[str, Any] | None:
    """按问题域取唯一主口径; 生产链路不要直接写死 signal_key."""
    for r in load(force=force):
        if r.get("question") == question and r.get("is_primary"):
            return r
    return None


def primary_key(question: str, force: bool = False) -> str | None:
    row = primary(question, force=force)
    return None if row is None else str(row.get("signal_key"))


def primary_version(question: str, force: bool = False) -> str | None:
    row = primary(question, force=force)
    return None if row is None else str(row.get("version") or "v1")


def _primary_status(question: str, rows: List[Dict[str, Any]]) -> str:
    """取该问题域主口径的注册表状态; 无主口径记 unavailable."""
    for r in rows:
        if r["question"] == question and r.get("is_primary"):
            return str(r.get("status") or "unavailable")
    return "unavailable"


def _effective_status(question: str, rows: List[Dict[str, Any]],
                      seen: set | None = None) -> str:
    """按直接依赖取最差档; 间接上游已反映在上游状态里, 不重复传播."""
    spec = QUESTION_SPECS[question]
    own = _primary_status(question, rows)
    deps = tuple(spec.get("depends_on") or ())
    if not deps:
        return own
    seen = seen or set()
    if question in seen:
        return own
    seen.add(question)
    statuses = [own] + [_effective_status(d, rows, seen) for d in deps]
    return worst_status(statuses)


def resolve(question: str) -> Dict[str, Any]:
    """返回一个问题域的定义、主口径与全部已登记信号 (编号大小写不敏感)."""
    key = question if question in QUESTION_SPECS else next(
        (k for k in QUESTION_SPECS if k.lower() == str(question).lower()), question)
    spec = QUESTION_SPECS.get(key)
    if spec is None:
        raise KeyError(f"未登记的问题域: {question}")
    all_rows = load()
    rows = [r for r in all_rows if r["question"] == key]
    primary = next((r for r in rows if r["is_primary"]), None)
    # 视野以主口径信号为准: 问题域本身不规定天数 (horizon_mode=algorithm)
    primary_h = primary["horizon"] if primary else spec.get("horizon")
    return {
        "question": key,
        "label": spec["label"],
        "layer": spec["layer"],
        "depends_on": list(spec.get("depends_on") or ()),
        "target": spec["target"],
        "horizon": primary_h,
        "horizon_mode": spec.get("horizon_mode", "fixed"),
        "scale": spec["scale"],
        "spec_primary": spec["primary"],
        "primary": primary,
        "effective_status": _effective_status(key, all_rows),
        "signals": rows,
        "ok": primary is not None,
    }


def resolve_all() -> Dict[str, Any]:
    rows = load()
    questions = {q: resolve(q) for q in QUESTION_SPECS}
    return {
        "counts": {
            "signals": len(rows),
            "questions": len(QUESTION_SPECS),
            "questions_with_primary": sum(1 for v in questions.values() if v["ok"]),
            "status": _status_counts(rows),
            "layers": _layer_counts(questions),
        },
        "questions": questions,
    }


def _status_counts(rows: List[Dict[str, Any]]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for r in rows:
        s = str(r.get("status") or "unavailable")
        out[s] = out.get(s, 0) + 1
    return out


def _layer_counts(questions: Dict[str, Any]) -> Dict[str, int]:
    """按语义层统计问题域数量, 供审计页面确认三层覆盖."""
    out: Dict[str, int] = {}
    for v in questions.values():
        layer = str(v.get("layer") or "unknown")
        out[layer] = out.get(layer, 0) + 1
    return out
