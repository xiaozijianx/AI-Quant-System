# -*- coding: utf-8 -*-
"""数据健康检查: 页面顶部常驻, 避免用旧数据下结论."""
from __future__ import annotations

import threading
import time
from typing import Any, Dict

from services.rotation.member_canon import (
    MEMBER_VIEW,
    MIN_MEMBERS,
    NODE_VERSION,
    TAU,
)
from services.rotation.rotation_core import (
    MEMBER_SET_EFFECTIVE_DATE,
    concept_index_mode,
    concept_index_table,
    execute_query,
    get_connection,
    member_set_mode,
)
from services.rotation.table_router import rotation_table, state_table
from services.rotation_state.versions import STATE_VERSION

# 指数口径 -> 展示标签
_INDEX_LABELS = {
    "raw": "概念日线(原始)",
    "corrected": "概念日线(修正 civ1)",
    "corrected_v2": "概念日线(修正 civ2)",
    "corrected_v3": "概念日线(修正 civ3)",
}
EVENT_VERSION = "evt_v7"

# 健康检查要扫多张大表 (原始行情/涨停/成员/事件), 单次约 8-9 秒。
# 页面首屏不等待它; 这里保留 5 分钟 TTL, 采集后页面能自动换新。
_HEALTH_TTL = 300.0
_HEALTH_CACHE: Dict[str, Any] = {"ts": 0.0, "data": None}
_HEALTH_LOCK = threading.Lock()


def invalidate_health_cache() -> None:
    """刷新/重建后清空健康缓存, 让页面立即看到最新覆盖."""
    with _HEALTH_LOCK:
        _HEALTH_CACHE["ts"] = 0.0
        _HEALTH_CACHE["data"] = None


def build_health() -> Dict[str, Any]:
    """读取健康检查; 120 秒内复用, 避免每次打开页面都扫全表."""
    now = time.time()
    with _HEALTH_LOCK:
        data = _HEALTH_CACHE["data"]
        if data is not None and now - _HEALTH_CACHE["ts"] < _HEALTH_TTL:
            return data
    data = _build_health()
    with _HEALTH_LOCK:
        _HEALTH_CACHE["ts"] = time.time()
        _HEALTH_CACHE["data"] = data
    return data


def _latest(sql: str, params: tuple = ()) -> Dict[str, Any]:
    rows = execute_query(sql, params)
    return rows[0] if rows else {}


def _latest_safe(sql: str, params: tuple = ()) -> Dict[str, Any]:
    """表可能尚未建立时返回空, 不阻塞整页健康检查."""
    try:
        return _latest(sql, params)
    except Exception:
        return {}


SOURCE_QUERIES = {
    "rotation": (
        "SELECT MIN(trade_date) AS earliest, MAX(trade_date) AS latest, "
        f"COUNT(DISTINCT trade_date) AS days FROM {rotation_table()}", (), False),
    "limit_up": (
        "SELECT MIN(trade_date) AS earliest, MAX(trade_date) AS latest, "
        "COUNT(DISTINCT trade_date) AS days "
        "FROM dragon_limit_up_daily WHERE is_strict_limit_up = TRUE", (), False),
    "state": (
        "SELECT MIN(trade_date) AS earliest, MAX(trade_date) AS latest, "
        "COUNT(DISTINCT trade_date) AS days "
        f"FROM {state_table()} WHERE entity_type = 'concept' AND calc_source = 'strict'",
        (), False),
    "concept_daily": (
        "SELECT MIN(trade_date) AS earliest, MAX(trade_date) AS latest, "
        f"COUNT(DISTINCT trade_date) AS days FROM {concept_index_table()}", (), False),
    "tags": (
        "SELECT MIN(trade_date) AS earliest, MAX(trade_date) AS latest, "
        "COUNT(DISTINCT trade_date) AS days FROM concept_stock_tag", (), False),
    "members": (
        "SELECT MIN(trade_date) AS earliest, MAX(trade_date) AS latest, "
        f"COUNT(DISTINCT trade_date) AS days FROM {MEMBER_VIEW}", (), False),
    "topic": (
        "SELECT MIN(trade_date) AS earliest, MAX(trade_date) AS latest, "
        "COUNT(DISTINCT trade_date) AS days FROM dragon_daily_hotspot", (), False),
    "state_v2": (
        "SELECT MIN(trade_date) AS earliest, MAX(trade_date) AS latest, "
        "COUNT(DISTINCT trade_date) AS days FROM trade_rotation_state_stage_v2 "
        "WHERE state_version = %s", (STATE_VERSION,), True),
    "event_label": (
        "SELECT MIN(trade_date) AS earliest, MAX(trade_date) AS latest, "
        "COUNT(DISTINCT trade_date) AS days FROM rotation_event_label "
        "WHERE event_version = %s AND param_set = 'default'", (EVENT_VERSION,), True),
    "ignition_obs": (
        "SELECT MIN(trade_date) AS earliest, MAX(trade_date) AS latest, "
        "COUNT(DISTINCT trade_date) AS days FROM rotation_ignition_observation", (), True),
    "ebb_pred": (
        "SELECT MIN(trade_date) AS earliest, MAX(trade_date) AS latest, "
        "COUNT(DISTINCT trade_date) AS days FROM rotation_prediction_daily", (), True),
    "micro": (
        "SELECT MIN(trade_date) AS earliest, MAX(trade_date) AS latest, "
        "COUNT(DISTINCT trade_date) AS days FROM rotation_feature_micro_daily", (), True),
    "quality": (
        "SELECT MIN(trade_date) AS earliest, MAX(trade_date) AS latest, "
        "COUNT(DISTINCT trade_date) AS days FROM rotation_signal_daily "
        "WHERE signal_key = 'q5b_burst_quality' AND status = 'shadow'", (), True),
}


# 原始行情是 TimescaleDB 超表(2015 起、2892 个交易日), 对它做
# MIN/MAX/COUNT(DISTINCT) 全表扫描一次要约 7s(实测 MAX 2.0s + MIN 1.6s +
# COUNT(DISTINCT) 7.2s)。把它缓存到小表: 每个新交易日只算一次, 之后只查
# MAX(2.0s) 判断是否有新数据。
COVERAGE_TABLE = "rotation_coverage_cache"
_RAW_DAILY = "trade_stock_daily"
_COVERAGE_DDL = f"""
CREATE TABLE IF NOT EXISTS {COVERAGE_TABLE} (
    table_name   text PRIMARY KEY,
    earliest     date,
    latest       date,
    days         integer,
    computed_at  timestamptz NOT NULL DEFAULT now()
)
"""


def _ensure_coverage() -> None:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(_COVERAGE_DDL)
        conn.commit()
    finally:
        conn.close()


def _raw_daily_range() -> Dict[str, Any]:
    """原始行情覆盖区间(带缓存): 同一天只做一次全表统计."""
    _ensure_coverage()
    latest = _latest_safe(
        "SELECT MAX(trade_date) AS latest FROM trade_stock_daily")
    latest_date = latest.get("latest")
    if not latest_date:
        return {}
    cached = _latest_safe(
        f"SELECT earliest, latest, days FROM {COVERAGE_TABLE} WHERE table_name = %s",
        (_RAW_DAILY,))
    if cached and str(cached.get("latest")) == str(latest_date):
        return {"earliest": cached.get("earliest"), "latest": latest_date,
                "days": cached.get("days")}
    row = _latest_safe(
        "SELECT MIN(trade_date) AS earliest, COUNT(DISTINCT trade_date) AS days "
        "FROM trade_stock_daily")
    if not row:
        return {"earliest": None, "latest": latest_date, "days": None}
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"INSERT INTO {COVERAGE_TABLE} (table_name, earliest, latest, days) "
                "VALUES (%s, %s, %s, %s) ON CONFLICT (table_name) DO UPDATE SET "
                "earliest = EXCLUDED.earliest, latest = EXCLUDED.latest, "
                "days = EXCLUDED.days, computed_at = now()",
                (_RAW_DAILY, row.get("earliest"), latest_date, row.get("days")))
        conn.commit()
    finally:
        conn.close()
    return {"earliest": row.get("earliest"), "latest": latest_date,
            "days": row.get("days")}


def _fetch_ranges() -> Dict[str, Dict[str, Any]]:
    """并发取各源的覆盖区间.

    原来 14 条 MIN/MAX/COUNT(DISTINCT) 串行执行约 9s(单条 0.6~0.9s, 主要是
    COUNT(DISTINCT)); 连接池上限 8, 并发后首屏 ~2s。查询本身不变, 只改调度。
    """
    from concurrent.futures import ThreadPoolExecutor

    out: Dict[str, Dict[str, Any]] = {}

    def _run(item):
        name, (sql, params, safe) = item
        try:
            return name, (_latest_safe(sql, params) if safe else _latest(sql, params))
        except Exception:  # noqa: BLE001
            return name, {}

    def _run_one(item):
        if item[0] == "raw_daily":
            try:
                return "raw_daily", _raw_daily_range()
            except Exception:  # noqa: BLE001
                return "raw_daily", {}
        return _run(item)

    workers = max(1, min(8, len(SOURCE_QUERIES)))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="health") as ex:
        jobs = list(SOURCE_QUERIES.items()) + [("raw_daily", ("", (), True))]
        for name, val in ex.map(_run_one, jobs):
            out[name] = val
    return out


def _build_health() -> Dict[str, Any]:
    R = _fetch_ranges()
    rotation = R["rotation"]
    limit_up = R["limit_up"]
    state = R["state"]
    concept_daily = R["concept_daily"]
    tags = R["tags"]
    members = R["members"]
    topic = R["topic"]
    state_v2 = R["state_v2"]
    event_label = R["event_label"]
    ignition_obs = R["ignition_obs"]
    ebb_pred = R["ebb_pred"]
    raw_daily = R["raw_daily"]
    micro = R["micro"]
    quality = R["quality"]

    rotation_latest = str(rotation.get("latest")) if rotation.get("latest") else None
    state_latest = str(state.get("latest")) if state.get("latest") else None
    limit_latest = str(limit_up.get("latest")) if limit_up.get("latest") else None
    raw_latest = str(raw_daily.get("latest")) if raw_daily.get("latest") else None
    micro_latest = str(micro.get("latest")) if micro.get("latest") else None

    def _s(v):
        return str(v) if v else None

    items = [
        {"source": "raw_daily", "label": "原始行情（派生链起点）",
         "start_date": _s(raw_daily.get("earliest")), "latest_date": raw_latest,
         "days": int(raw_daily.get("days") or 0),
         "note": "若它比概念轮动新, 说明采了数据但没重建派生"},
        {"source": "concept_rotation", "label": "概念轮动",
         "start_date": _s(rotation.get("earliest")), "latest_date": rotation_latest,
         "days": int(rotation.get("days") or 0),
         "note": "趋势/统一分；当前轮动结果约 90 日"},
        {"source": "limit_up", "label": "严格涨停",
         "start_date": _s(limit_up.get("earliest")), "latest_date": limit_latest,
         "days": int(limit_up.get("days") or 0),
         "note": "热度与生命周期原料；严格涨停约 126 日"},
        {"source": "rotation_feature_micro_daily",
         "label": "微观结构特征（Q5b 质量原料）",
         "start_date": _s(micro.get("earliest")),
         "latest_date": _s(micro.get("latest")),
         "days": int(micro.get("days") or 0),
         "note": "触板/封板/首封/龙虎/两融；每日在龙虎采集之后构建"},
        {"source": "q5b_burst_quality", "label": "Q5b 爆发质量",
         "start_date": _s(quality.get("earliest")),
         "latest_date": _s(quality.get("latest")),
         "days": int(quality.get("days") or 0),
         "note": "只覆盖 burst 行；缺失时主表质量徽标为空"},
        {"source": "rotation_state", "label": "状态派生",
         "start_date": _s(state.get("earliest")), "latest_date": state_latest,
         "days": int(state.get("days") or 0),
         "note": "热度/生命周期约 90 日；广度取决于成员快照"},
        {"source": "concept_daily",
         "label": _INDEX_LABELS.get(concept_index_mode(), "概念日线"),
         "start_date": _s(concept_daily.get("earliest")),
         "latest_date": _s(concept_daily.get("latest")),
         "days": int(concept_daily.get("days") or 0),
         "note": "civ3 自 2025-12-24 起；2026-07-30 前为前推段，照常参与计算并打标"},
        {"source": "concept_stock_tag", "label": "原始成员快照（仅审计）",
         "start_date": _s(tags.get("earliest")), "latest_date": _s(tags.get("latest")),
         "days": int(tags.get("days") or 0),
         "note": "仅用于原始指数与审计；不进入生产评分"},
        {"source": MEMBER_VIEW,
         "label": f"统一成员集合 E(t) ({member_set_mode()})",
         "start_date": _s(members.get("earliest")), "latest_date": _s(members.get("latest")),
         "days": int(members.get("days") or 0),
         "note": f"节点 {NODE_VERSION}；weight>={TAU}；成员数>={MIN_MEMBERS}；前推段照常参与计算并打标"},
        {"source": "hotspot_topic", "label": "题材识别",
         "start_date": _s(topic.get("earliest")), "latest_date": _s(topic.get("latest")),
         "days": int(topic.get("days") or 0),
         "note": "仅约 7 日，首版只做标签，不做历史生命周期"},
        {"source": "rotation_state_v2", "label": "v2 状态标签",
         "start_date": _s(state_v2.get("earliest")), "latest_date": _s(state_v2.get("latest")),
         "days": int(state_v2.get("days") or 0),
         "note": "只读展示；缺失时页面退回 v1 标签"},
        {"source": "rotation_event_label", "label": f"事件标签 {EVENT_VERSION}",
         "start_date": _s(event_label.get("earliest")), "latest_date": _s(event_label.get("latest")),
         "days": int(event_label.get("days") or 0),
         "note": "B3 退潮消费；未刷新时退潮区为空"},
        {"source": "rotation_ignition_observation", "label": "启动确认观察",
         "start_date": _s(ignition_obs.get("earliest")), "latest_date": _s(ignition_obs.get("latest")),
         "days": int(ignition_obs.get("days") or 0),
         "note": "T1/T2 观察名单；仅收盘后写当日"},
        {"source": "market_breadth", "label": "市场广度(唯一股票)",
         "start_date": rotation_latest, "latest_date": rotation_latest,
         "days": int(rotation.get("days") or 0),
         "note": "读时计算统一 E(t) 并集, 不回写状态表"},
        {"source": "rotation_prediction_daily", "label": "退潮预测（M7 暂停 / P5 shadow）",
         "start_date": _s(ebb_pred.get("earliest")),
         "latest_date": _s(ebb_pred.get("latest")),
         "days": int(ebb_pred.get("days") or 0),
         "note": "P5 10/20 日 shadow；G5 未过，仅累积不展示"},
    ]

    warnings = []
    # 关键断层: 原始行情比派生新, 页面会静默停在旧日期
    if raw_latest and rotation_latest and raw_latest > rotation_latest:
        warnings.append(
            f"原始行情已到 {raw_latest}, 但概念轮动停在 {rotation_latest}, "
            f"请重建派生数据")
    if rotation_latest and state_latest and state_latest < rotation_latest:
        warnings.append(f"状态派生落后于概念轮动: {state_latest} < {rotation_latest}, 请重建状态")
    if rotation_latest and limit_latest and limit_latest < rotation_latest:
        warnings.append(f"严格涨停数据落后于概念轮动: {limit_latest} < {rotation_latest}")
    if rotation_latest and micro_latest and micro_latest < rotation_latest:
        warnings.append(
            f"微观结构特征落后于概念轮动: {micro_latest} < {rotation_latest}, "
            f"Q5b 质量将缺失")
    if rotation_latest:
        # 只在该日确有 burst 时检查质量缺口; 无 burst 日不应误报
        gap = _latest_safe(
            """
            SELECT COUNT(*) AS burst_rows,
                   COUNT(q.entity_code) AS quality_rows
            FROM rotation_signal_daily s
            LEFT JOIN rotation_signal_daily q
              ON q.trade_date = s.trade_date
             AND q.entity_type = s.entity_type
             AND q.entity_code = s.entity_code
             AND q.signal_key = 'q5b_burst_quality'
            WHERE s.trade_date = %s
              AND s.signal_key = 'q5b_rule_day_strength'
              AND s.value_text = 'burst'
            """, (rotation_latest,))
        burst_rows = int(gap.get("burst_rows") or 0)
        quality_rows = int(gap.get("quality_rows") or 0)
        if burst_rows and quality_rows < burst_rows:
            warnings.append(
                f"Q5b 爆发质量缺口: {quality_rows}/{burst_rows}, "
                f"请检查微观特征与 burst_quality 步骤")
    for it in items:
        it["status"] = "missing" if not it["latest_date"] else (
            "late" if rotation_latest and it["latest_date"] < rotation_latest and it["source"] in
            ("rotation_state", "limit_up", "rotation_state_v2",
             "rotation_event_label", "rotation_ignition_observation",
             "rotation_feature_micro_daily")
            else "ok"
        )

    return {
        "items": items,
        "warnings": warnings,
        "rotation_latest": rotation_latest,
        "state_latest": state_latest,
        "lineage": {
            "index": concept_index_table(),
            "index_mode": concept_index_mode(),
            "rotation": rotation_table(),
            "state": state_table(),
            "member_view": MEMBER_VIEW,
            "member_node": NODE_VERSION,
            "member_tau": TAU,
            "member_min": MIN_MEMBERS,
            "event_version": EVENT_VERSION,
            # 统一分权重是方法定义, 继续启用; 切换基座后待 D 阶段重标定
            "score_weights_status": "active_pending_recalibration",
        },
    }
