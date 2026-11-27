# -*- coding: utf-8 -*-
"""R4-B/R4.5: 事件只读消费.

- B3 退潮事件: 已通过三项门槛, 进入正式展示;
- 其余事件 (E1/E2/E3/E4/B1a/B2) 未通过门槛, 只做 shadow 观察, 不参与排序。
数据源 rotation_event_label (evt_v6 / default), 只读, 不写事件表。
0 阶段接线: 事件版本已切 evt_v6; 下方标签文案来自 evt_v5 评估, 待各行复核。
回滚: ROTATION_EVENT_CONSUME=off 关闭 B3; ROTATION_EVENT_SHADOW=off 关闭 shadow 观察。
"""
from __future__ import annotations

import os
from functools import lru_cache
from typing import Any, Dict, List, Optional

from services.rotation.rotation_core import execute_query
from services.rotation_ml.event_quality import load_quality_signals

from services.rotation_state.versions import is_hmm

# 事件口径随状态口径走: hmm11 下读 evt_v7(11 档靶子), 否则 evt_v6
EVENT_VERSION = "evt_v7" if is_hmm() else "evt_v6"
PARAM_SET = "default"
RECENT_EVENTS = 5
SHADOW_PER_TYPE = 5
_ON_VALUES = ("on", "1", "true", "yes")

# shadow 事件: 未通过正式门槛, 只读展示; mode 决定展示语义
# - shadow: 方向正确但结构不足, 灰字观察
# - warning: 方向相反, 作为伪启动警示
SHADOW_TYPES: Dict[str, Dict[str, str]] = {
    "E1": {"family": "start", "mode": "shadow",
           "label": "首板扩散（59日正式层小桶缺样本；183日前推层通过）"},
    "E4": {"family": "start", "mode": "shadow",
           "label": "冷区回归（size_corr -0.152, 差 0.002）"},
    "E2": {"family": "start", "mode": "warning",
           "label": "伪启动警示（10 日超额 -2.26%）"},
    "E3": {"family": "observe", "mode": "shadow",
           "label": "趋势 lagging→improving（观察类）"},
    "B2": {"family": "ebb", "mode": "shadow",
           "label": "拥挤背离（size_corr 0.166, 差 0.016）"},
    "B1a": {"family": "ebb", "mode": "shadow",
           "label": "首次高潮（仅 80+ 成员概念）"},
    # evt_v7 新增: 深跌 15% 后炸板率由 0 转正, 指向低位异动
    "E5": {"family": "start", "mode": "warning",
           "label": "破位反转（11 档预警: 5 日内转低位异动 +18pp）"},
}
SHADOW_NOTE = "未通过三项门槛, 仅只读观察, 不参与统一分与排序"
SHADOW_ORDER = ("E1", "E4", "E2", "E3", "B2", "B1a") + (("E5",) if is_hmm() else ())
# 事件浏览抽屉: 在 shadow 类型之外补 B3 退潮(正式事件), 便于查看全部事件
B3_META = {"family": "ebb", "mode": "formal",
           "label": "退潮事件（已过门槛）"}
EVENT_BROWSE_TYPES = SHADOW_ORDER + ("B3",)


def event_consume_enabled() -> bool:
    raw = (os.environ.get("ROTATION_EVENT_CONSUME") or "on").strip().lower()
    return raw in _ON_VALUES


def event_shadow_enabled() -> bool:
    raw = (os.environ.get("ROTATION_EVENT_SHADOW") or "on").strip().lower()
    return raw in _ON_VALUES


@lru_cache(maxsize=64)
def _recent_dates(end_date: Optional[str], days: int = RECENT_EVENTS) -> List[str]:
    """最近 N 个交易日; 同一次概览里 B3 与 shadow 共用, 避免重复扫行情表."""
    sql = """
        SELECT DISTINCT trade_date FROM trade_stock_daily
        WHERE trade_date <= %s
        ORDER BY trade_date DESC LIMIT %s
    """ if end_date else """
        SELECT DISTINCT trade_date FROM trade_stock_daily
        ORDER BY trade_date DESC LIMIT %s
    """
    if end_date:
        rows = execute_query(sql, (end_date, days))
    else:
        rows = execute_query(sql, (days,))
    return sorted(str(r["trade_date"])[:10] for r in rows)


def load_recent_ebb_events(end_date: Optional[str] = None,
                           days: int = RECENT_EVENTS) -> List[Dict[str, Any]]:
    """读取最近 N 个交易日的 B3 退潮事件, 按概念聚合."""
    if not event_consume_enabled():
        return []
    dates = _recent_dates(end_date, days)
    if not dates:
        return []
    rows = execute_query(
        """
        SELECT trade_date, concept_code, concept_name, trigger_value, stage
        FROM rotation_event_label
        WHERE event_version = %s AND param_set = %s
          AND event_type = 'B3' AND trade_date BETWEEN %s AND %s
        ORDER BY trade_date DESC, concept_code
        """,
        (EVENT_VERSION, PARAM_SET, dates[0], dates[-1]),
    )
    events: List[Dict[str, Any]] = []
    seen = set()
    for r in rows:
        code = str(r["concept_code"])
        if code in seen:
            continue
        seen.add(code)
        trigger = r.get("trigger_value") or {}
        prev_limit = None
        if isinstance(trigger, dict):
            prev_limit = trigger.get("prev_limit_up")
        events.append({
            "concept_code": code,
            "concept_name": r.get("concept_name") or code,
            "trade_date": str(r["trade_date"])[:10],
            "trigger_value": trigger,
            "prev_limit_up": prev_limit,
            "stage": r.get("stage"),
        })
    return events


def load_shadow_events(end_date: Optional[str] = None,
                       days: int = RECENT_EVENTS) -> Dict[str, Any]:
    """读取最近 N 个交易日的未过门槛事件, 按 type 分组只读展示.

    不改变任何正式参数与排序; E2 方向相反, mode=warning 作为伪启动警示。
    """
    if not event_shadow_enabled() or not event_consume_enabled():
        return {"enabled": False, "date": end_date, "groups": [], "total": 0,
                "note": SHADOW_NOTE}
    dates = _recent_dates(end_date, days)
    if not dates:
        return {"enabled": True, "date": end_date, "groups": [], "total": 0,
                "note": SHADOW_NOTE}
    try:
        rows = execute_query(
            """
            SELECT trade_date, concept_code, concept_name, event_type, trigger_value, stage
            FROM rotation_event_label
            WHERE event_version = %s AND param_set = %s
              AND event_type = ANY(%s)
              AND trade_date BETWEEN %s AND %s
            ORDER BY trade_date DESC, event_type, concept_code
            """,
            (EVENT_VERSION, PARAM_SET, list(SHADOW_ORDER), dates[0], dates[-1]),
        )
    except Exception:
        return {"enabled": True, "date": end_date, "groups": [], "total": 0,
                "note": SHADOW_NOTE, "missing_table": True}

    # 事件质量分(event_quality)是按 evt_v5 + "事件后未来超额"训练的, 而实测事件对未来
    # 10 日超额 ≈0(v5/v6/v7 一致), 11 档下 Q7 已改用未来 3 日 burst 口径; 这里不再展示
    # 那个分, 免得给出"质量高低"的错觉。六档回滚路径仍读。
    quality = {} if is_hmm() else load_quality_signals(dates[0], dates[-1])
    grouped: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        etype = str(r.get("event_type"))
        if etype not in SHADOW_TYPES:
            continue
        trigger = r.get("trigger_value") or {}
        if not isinstance(trigger, dict):
            trigger = {}
        d = str(r["trade_date"])[:10]
        code = str(r["concept_code"])
        q = quality.get((d, code, etype)) or {}
        grouped.setdefault(etype, []).append({
            "concept_code": code,
            "concept_name": r.get("concept_name") or code,
            "trade_date": d,
            "stage": r.get("stage"),
            "trigger_value": trigger,
            "trigger_note": _trigger_note(etype, trigger),
            "quality_score": q.get("score"),
            "quality_pct": q.get("rank_pct"),
        })

    groups: List[Dict[str, Any]] = []
    total = 0
    for etype in SHADOW_ORDER:
        items = grouped.get(etype) or []
        if not items:
            continue
        meta = SHADOW_TYPES[etype]
        total += len(items)
        groups.append({
            "event_type": etype,
            "family": meta["family"],
            "mode": meta["mode"],
            "label": meta["label"],
            "count": len(items),
            "items": items[:SHADOW_PER_TYPE],
        })
    return {"enabled": True, "date": dates[-1], "groups": groups,
            "total": total, "note": SHADOW_NOTE,
            "quality_note": ("11 档口径下不展示事件质量分: 原模型按 evt_v5 + 未来超额训练,"
                             " 实测事件对未来 10 日超额 ≈0, 已由实时评估卡替代"
                             if is_hmm() else "")}


def _trigger_note(etype: str, trigger: Dict[str, Any]) -> str:
    """把 trigger_value 里的关键字段拼成一行可读说明."""
    def _v(key: str) -> Optional[float]:
        v = trigger.get(key)
        return float(v) if isinstance(v, (int, float)) else None

    if etype == "E1":
        return f"首板 {int(_v('new_first_board') or 0)} 只"
    if etype == "E2":
        return f"广度 {(_v('breadth_up_ratio') or 0) * 100:.1f}%"
    if etype == "E3":
        return f"趋势 {trigger.get('prev_trend')} → {trigger.get('trend_state')}"
    if etype == "E4":
        return f"5日超额 {(_v('ret5_excess') or 0) * 100:.2f}%"
    if etype == "B2":
        return f"拥挤分位 {(_v('crowding_pct') or 0) * 100:.1f}%"
    if etype == "B1a":
        return f"涨停 {int(_v('limit_up_count') or 0)} 只"
    if etype == "B3":
        return f"前日涨停 {int(_v('prev_limit_up') or 0)} 只"
    return ""


def load_event_list(end_date: Optional[str] = None, days: int = RECENT_EVENTS,
                    event_type: Optional[str] = None,
                    limit: int = 500) -> Dict[str, Any]:
    """事件浏览: 窗口内的事件明细, 供页面「全部事件」抽屉翻看.

    与 Q6 事件流同源 (rotation_event_label / evt_v6 / default);
    区别是不再按类型只取最近一条, 而是返回可筛选的完整列表。
    B3 为已过门槛的正式事件, 只在浏览里补充展示。
    """
    if not event_consume_enabled():
        return {"ok": False, "enabled": False, "items": [], "total": 0,
                "counts": {}, "note": SHADOW_NOTE}
    days = max(1, min(int(days or RECENT_EVENTS), 20))
    length = max(1, min(int(limit or 500), 2000))
    dates = _recent_dates(end_date, days)
    if not dates:
        return {"ok": True, "enabled": True, "date": end_date, "days": days,
                "items": [], "total": 0, "counts": {}, "note": SHADOW_NOTE}
    types = ([event_type] if event_type in EVENT_BROWSE_TYPES
             else list(EVENT_BROWSE_TYPES))
    try:
        count_rows = execute_query(
            """
            SELECT event_type, count(*) AS n
            FROM rotation_event_label
            WHERE event_version = %s AND param_set = %s
              AND event_type = ANY(%s)
              AND trade_date BETWEEN %s AND %s
            GROUP BY event_type
            """,
            (EVENT_VERSION, PARAM_SET, list(EVENT_BROWSE_TYPES),
             dates[0], dates[-1]),
        )
        rows = execute_query(
            """
            SELECT trade_date, concept_code, concept_name, event_type,
                   trigger_value, stage
            FROM rotation_event_label
            WHERE event_version = %s AND param_set = %s
              AND event_type = ANY(%s)
              AND trade_date BETWEEN %s AND %s
            ORDER BY trade_date DESC, event_type, concept_code
            LIMIT %s
            """,
            (EVENT_VERSION, PARAM_SET, types, dates[0], dates[-1], length),
        )
    except Exception as e:
        return {"ok": False, "enabled": True, "items": [], "total": 0,
                "counts": {}, "note": f"{type(e).__name__}: {e}"}

    counts = {str(r["event_type"]): int(r["n"]) for r in count_rows}
    items: List[Dict[str, Any]] = []
    for r in rows:
        etype = str(r.get("event_type"))
        meta = SHADOW_TYPES.get(etype) or B3_META
        trigger = r.get("trigger_value") or {}
        if not isinstance(trigger, dict):
            trigger = {}
        items.append({
            "trade_date": str(r["trade_date"])[:10],
            "event_type": etype,
            "family": meta.get("family"),
            "mode": meta.get("mode"),
            "label": meta.get("label"),
            "concept_code": str(r.get("concept_code")),
            "concept_name": r.get("concept_name") or str(r.get("concept_code")),
            "stage": r.get("stage"),
            "trigger_note": _trigger_note(etype, trigger),
        })
    total = sum(counts.values())
    return {"ok": True, "enabled": True, "date": dates[-1], "days": days,
            "window": [dates[0], dates[-1]], "items": items, "total": total,
            "counts": counts, "limited": total > len(items),
            "note": SHADOW_NOTE}
