# -*- coding: utf-8 -*-
"""概念详情: 趋势 + 情绪 + 龙头 + 相关股票."""
from __future__ import annotations

import threading
import time
from functools import lru_cache
from typing import Any, Dict, Optional

import pandas as pd

from services.rotation.rotation_core import execute_query
from services.rotation.rotation_store import CONCEPT_STORE
from services.rotation.table_router import rotation_table, state_table
from services.rotation_state.model import STAGE_LABELS
from services.rotation_state.stage_hmm import STAGE_KEYS as _HMM_KEYS
from services.rotation_state.stage_hmm import STAGE_LABELS as _HMM_LABELS
from services.rotation_state.store import get_detail, load_entity_history
from services.rotation_state.state_roles import (HMM_UP, ebb_prob, in_role,
                                                 start_prob)
from services.rotation_state.versions import MAIN as STATE_VERSION
from services.rotation_state.versions import is_hmm

from .contract import (
    Q_RISK_DRAWDOWN, Q_RISK_EBB, Q_START_NEXT3, Q_START_NOW,
    Q_STRENGTH_DAY, Q_STRENGTH_XSEC, QUESTION_SPECS,
)
from .day_strength import TIER_LABELS, compute as compute_day_strength
from .signal_registry import load as load_signal_registry
from .signal_registry import primary_key
from .state_card import Q7_GATE_SOURCES, _prior, b1_main_enabled, build_prior
from .structure import load_day as load_structure_day
from .structure import load_series as load_structure_series
from .structure import TABLE as STRUCTURE_TABLE
from .strength_direction import compute as strength_direction
from .state_label import attach_single
from .utils import clean_dict, f, i, normalize_rotation, normalize_state

# P4-2(2026-11-26): 11 档口径。顺序与中文名取 stage_hmm, 不维护第二份枚举;
# HMM_MAIN 导入时定版, 主口径切回 6 档时 11 档字段整组不出现。
HMM_ORDER = tuple(_HMM_KEYS[k] for k in sorted(_HMM_KEYS))
# stage_hmm 的两张表按 state_id 编号, 页面用英文键, 这里翻一次
HMM_LABELS = {_HMM_KEYS[k]: _HMM_LABELS[k] for k in _HMM_KEYS}
HMM_MAIN = is_hmm()


def _dist11(raw: Any) -> Dict[str, Optional[float]]:
    """jsonb 概率分布转展示字典; 缺列返回空字典, 调用方回退 6 档列。"""
    if not isinstance(raw, dict):
        return {}
    return {k: f(raw.get(k)) for k in HMM_ORDER}



@lru_cache(maxsize=4)
def _prior_cached(end: str) -> Dict[str, Any]:
    """Q2 佐证: 阶段+天数桶先验按截止日缓存, 避免详情每次请求全量重算."""
    return build_prior("2026-01-26", end)


def _label_of(stage: str) -> str:
    """阶段键转展示名: 11 档优先, 回落到 6 档, 都没有就原样返回."""
    key = str(stage or "")
    return (HMM_LABELS.get(key) if HMM_MAIN else None) or STAGE_LABELS.get(key, key)


def _switch_target(dist: Dict[str, Optional[float]],
                   current: str) -> Optional[Dict[str, Any]]:
    """去掉当前阶段后归一化, 返回最可能去向的前两名."""
    if not dist or current not in dist:
        return None
    rest = {k: float(v) for k, v in dist.items() if k != current and v is not None}
    total = sum(rest.values())
    if total <= 0:
        return None
    rest = {k: v / total for k, v in rest.items()}
    order = sorted(rest.items(), key=lambda x: -x[1])[:2]
    return {"from": current,
            "top1_stage": order[0][0],
            "top1_label": _label_of(order[0][0]),
            "top1_p": round(order[0][1], 4),
            "top2_stage": order[1][0],
            "top2_label": _label_of(order[1][0]),
            "top2_p": round(order[1][1], 4)}


def _b1_text(label: Optional[str]) -> Optional[str]:
    """B1 标签转展示名: 六个纯结构键复用阶段中文名, 复合标签本身即中文."""
    if not label:
        return None
    return STAGE_LABELS.get(str(label), str(label))


def _stock_name(code: str) -> str:
    rows = execute_query(
        "SELECT stock_name FROM trade_stock_status WHERE stock_code = %s",
        (code,),
    )
    return (rows[0]["stock_name"] or "") if rows else ""


def _history_rows(df) -> list:
    if df is None or df.empty:
        return []
    out = []
    for _, r in df.iterrows():
        out.append({
            "date": str(r["trade_date"]),
            "rank": i(r.get("rank")),
            "composite_rank": i(r.get("composite_rank")),
            "score": f(r.get("score")),
            "composite_score": f(r.get("composite_score")),
            "phase": r.get("phase"),
            "member_count": i(r.get("member_count")),
        })
    return out


def _index_rows(df) -> list:
    if df is None or df.empty:
        return []
    return [
        {
            "date": str(r["trade_date"]),
            "close_idx": f(r.get("close_idx")),
            "change_pct": f(r.get("change_pct")),
            "total_amount": f(r.get("total_amount")),
        }
        for _, r in df.iterrows()
    ]


_ENTITY_TTL = 300.0
_ENTITY_MAX = 16
_ENTITY_CACHE: Dict[tuple, Any] = {}
_ENTITY_LOCK = threading.Lock()


def invalidate_entity_cache() -> None:
    """刷新/重建后清空详情缓存, 避免抽屉继续展示旧证据链."""
    with _ENTITY_LOCK:
        _ENTITY_CACHE.clear()


def build_entity(entity_type: str = "concept", entity_key: str = "",
                 date: Optional[str] = None) -> Dict[str, Any]:
    """概念详情: 按 (类型, 代码, 日期) 缓存 5 分钟, 抽屉反复打开不重复算."""
    if not entity_key:
        return {"ok": False, "message": "缺少概念编码"}
    key = (str(entity_type), str(entity_key), str(date or "latest"))
    now = time.time()
    with _ENTITY_LOCK:
        item = _ENTITY_CACHE.get(key)
        if item and now - item[0] < _ENTITY_TTL:
            return item[1]
    data = _build_entity(entity_type, entity_key, date)
    with _ENTITY_LOCK:
        _ENTITY_CACHE[key] = (time.time(), data)
        while len(_ENTITY_CACHE) > _ENTITY_MAX:
            oldest = min(_ENTITY_CACHE, key=lambda k: _ENTITY_CACHE[k][0])
            _ENTITY_CACHE.pop(oldest, None)
    return data


def _build_entity(entity_type: str = "concept", entity_key: str = "",
                  date: Optional[str] = None) -> Dict[str, Any]:
    if not entity_key:
        return {"ok": False, "message": "缺少概念编码"}

    raw_detail = CONCEPT_STORE.get_detail(entity_key, date) if date else None
    actual_date = date
    if not raw_detail:
        hist = CONCEPT_STORE.get_history(entity_key, days=1)
        if hist.empty:
            return {"ok": False, "message": "未找到该概念的历史数据"}
        actual_date = str(hist.iloc[-1]["trade_date"])
        raw_detail = CONCEPT_STORE.get_detail(entity_key, actual_date)
        if not raw_detail:
            return {"ok": False, "message": "未找到该概念的轮动详情"}

    state_detail = attach_single(get_detail(entity_key, actual_date), actual_date)
    detail = clean_dict(raw_detail)
    nr = normalize_rotation(raw_detail)
    detail.update({
        "trend_state_label": nr["trend_state_label"],
        "trend_state_class": nr["trend_state_class"],
        "phase_label": nr["phase_label"],
    })
    if state_detail:
        s = normalize_state(state_detail)
        detail.update({
            "stage": s["stage"],
            "stage_label": s["stage_label"],
            "stage_label_v2": s.get("stage_label_v2"),
            "strength_band": s.get("strength_band"),
            "trend_axis": s.get("trend_axis"),
            "stage_class": s["stage_class"],
            "stage_reason": s["stage_reason"],
            "stage_days": s["stage_days"],
            "limit_up_count": s["limit_up_count"],
            "lianban_count": s["lianban_count"],
            "new_first_board": s["new_first_board"],
            "highest_board": s["highest_board"],
            "promotion_rate": s["promotion_rate"],
            "promotion_pct": s["promotion_pct"],
            "break_count": s["break_count"],
            "amount_ratio_pct": s["amount_ratio_pct"],
            "sentiment_score": s["sentiment_score"],
            "sentiment_pct": s["sentiment_pct"],
            "leader_code": s["leader_code"],
            "leader_name": s["leader_name"],
            "leader_board": s["leader_board"],
            "leader_amount_pct": s["leader_amount_pct"],
            "leader_changed": s["leader_changed"],
            "breadth_up_pct": s["breadth_up_pct"],
            "breadth_ma20_pct": s["breadth_ma20_pct"],
            "breadth_coverage_pct": s["breadth_coverage_pct"],
            "state_score": s["state_score"],
            "confidence_pct": s["confidence_pct"],
            "confidence_label": s["confidence_label"],
            "data_gaps": s["data_gaps"],
            "risk_flags": s["risk_flags"],
            "risk_labels": s["risk_labels"],
            "crowding_pct": s["crowding_pct"],
        })

    # 结构列按 E(t) 重建口径覆盖, 与 Q5b/Q5c 同源
    s_row = load_structure_day(actual_date).get(entity_key)
    if s_row:
        detail.update({
            "limit_up_count": s_row["limit_up_count"],
            "lianban_count": s_row["lianban_count"],
            "new_first_board": s_row["new_first_board"],
            "highest_board": s_row["highest_board"],
            "promotion_rate": s_row["promotion_rate"],
            "promotion_pct": (None if s_row["promotion_rate"] is None
                              else round(s_row["promotion_rate"] * 100, 1)),
            "break_count": s_row["break_count"],
            "leader_name": s_row["leader_name"],
            "leader_board": s_row["leader_board"],
        })

    # Q5b 当日档位与质量: 以信号长表为准, 与概览/强度页同口径
    q5b_rows = execute_query(
        """
        SELECT signal_key, value, value_text
        FROM rotation_signal_daily
        WHERE trade_date = %s AND entity_type = 'concept'
          AND entity_code = %s
          AND signal_key IN ('q5b_rule_day_strength', 'q5b_burst_quality')
        """, (actual_date, entity_key))
    q5b_map = {str(r["signal_key"]): r for r in q5b_rows}
    ds_row = q5b_map.get("q5b_rule_day_strength") or {}
    bq_row = q5b_map.get("q5b_burst_quality") or {}
    ds_tier = ds_row.get("value_text")
    detail.update({
        "day_strength": f(ds_row.get("value")),
        "day_strength_tier": ds_tier,
        "day_strength_label": (TIER_LABELS.get(str(ds_tier), "-")
                               if ds_tier else "-"),
        "burst_quality": f(bq_row.get("value")),
        "burst_quality_label": bq_row.get("value_text"),
    })

    # 0 阶段接线: 详情阶段以 state_v2(v4) 为准, 结构列已按 E(t) 覆盖
    v2_rows = execute_query(
        f"""
        SELECT stage, stage_days FROM trade_rotation_state_stage_v2
        WHERE state_version = '{STATE_VERSION}' AND entity_type = 'concept'
          AND entity_key = %s AND trade_date = %s
        """, (entity_key, actual_date))
    if v2_rows:
        v2_stage = str(v2_rows[0]["stage"])
        detail["stage"] = v2_stage
        detail["stage_label"] = ("未识别" if v2_stage == "unknown"
                                 else (HMM_LABELS if HMM_MAIN else STAGE_LABELS)
                                 .get(v2_stage, v2_stage))
        detail["stage_days"] = v2_rows[0]["stage_days"]
    # B1 主口径(2026-11-18): 详情状态改用复合标签, 结构/趋势档作子字段;
    # v2 的 stage/stage_label 被覆盖前先保留一份 stage_v2 供对照。
    b1_rows = execute_query(
        """
        SELECT state_b1, state_b1_pending, days, structure, trend_band, trend_dir
        FROM trade_rotation_state_b1
        WHERE state_version = 'state_b1' AND entity_type = 'concept'
          AND entity_key = %s AND trade_date = %s
        """, (entity_key, actual_date))
    if b1_rows and b1_main_enabled():
        b1r = b1_rows[0]
        detail["stage_v2"] = detail.get("stage")
        detail["stage_label_v2"] = detail.get("stage_label")
        b1_state = str(b1r.get("state_b1") or "unknown")
        if b1_state != "unknown":
            detail["stage"] = b1r.get("structure")
            detail["stage_label"] = _b1_text(b1r.get("state_b1"))
            detail["stage_days"] = b1r.get("days")
            detail["state_b1"] = b1r.get("state_b1")
            detail["state_b1_label"] = _b1_text(b1r.get("state_b1"))
            detail["state_b1_pending"] = _b1_text(b1r.get("state_b1_pending"))
            detail["state_b1_days"] = b1r.get("days")
            detail["structure"] = b1r.get("structure")
            detail["trend_band"] = b1r.get("trend_band")
            detail["trend_dir"] = b1r.get("trend_dir")
        else:
            # B1 覆盖不足: 保留 v2 阶段, 主状态不再显示 unknown
            detail["state_b1"] = None
            detail["state_b1_label"] = None
            detail["state_b1_pending"] = None
            detail["state_b1_days"] = None
            detail["structure"] = None
            detail["trend_band"] = None
            detail["trend_dir"] = None
    # Q5a 强度方向: 统一分自身 3 日变化, 只做展示
    sd = strength_direction(actual_date).get(str(entity_key)) or {}
    detail["strength_direction"] = sd.get("direction")

    # 判断层与未来分布: 详情抽屉补齐 Q2/Q7/Q8/Q9 的内容, 不只展示强度与旧因子
    score_rows = execute_query(
        """
        SELECT strength_pct, opportunity_pct, opportunity_status,
               opportunity_source, risk_pct, decision_tag,
               decision_tag_v2, tag_version
        FROM rotation_score_daily
        WHERE trade_date = %s AND concept_code = %s
        """, (actual_date, entity_key))
    if score_rows:
        sc = score_rows[0]
        # Q7 主口径 2026-11-14 切到规则合成, 事件口径保留为 event_* 佐证
        detail.update({
            "strength_pct": f(sc.get("strength_pct")),
            "opportunity_pct": f(sc.get("opportunity_pct")),
            "opportunity_status": sc.get("opportunity_status"),
            "opportunity_source": sc.get("opportunity_source"),
            "event_opportunity_pct": f(sc.get("opportunity_pct")),
            "event_opportunity_status": sc.get("opportunity_status"),
            "event_opportunity_source": sc.get("opportunity_source"),
            "risk_pct": f(sc.get("risk_pct")),
            # P4-2: 详情结论跟 Q8 v2; 旧 decision_tag 保留在表中作对照
            "decision_tag": sc.get("decision_tag_v2") or sc.get("decision_tag"),
            "decision_tag_v2": sc.get("decision_tag_v2"),
            "tag_version": sc.get("tag_version") or "v1",
        })
    # 三分表偶发当日 risk_pct 未写入: 回落 Q4a 风险信号, 避免行答案 Q4a 变成不可用
    if detail.get("risk_pct") is None:
        risk_rows = execute_query(
            """
            SELECT value FROM rotation_signal_daily
            WHERE trade_date = %s AND entity_type = 'concept'
              AND entity_code = %s AND signal_key = 'q4a_risk_v2'
              AND status <> 'unavailable'
            """, (actual_date, entity_key))
        if risk_rows and risk_rows[0].get("value") is not None:
            detail["risk_pct"] = f(risk_rows[0]["value"])
    # P5-2 行答案 Q0: 市场背景是市场级信号, 不在概念信号列表里, 单独取一次
    # 信号可能滞后 1-2 个交易日, 取最新可用值避免整行"数据不可用"
    q0_rows = execute_query(
        """
        SELECT trade_date::text AS d, value_text, value
        FROM rotation_signal_daily
        WHERE signal_key = 'q0_xsec_market_regime'
          AND trade_date <= %s
          AND trade_date >= (%s::date - INTERVAL '10 days')
          AND status <> 'unavailable'
        ORDER BY trade_date DESC LIMIT 1
        """, (actual_date, actual_date))
    if q0_rows:
        detail["market_regime"] = (q0_rows[0].get("value_text")
                                   or q0_rows[0].get("value"))
        detail["market_regime_date"] = str(q0_rows[0]["d"])[:10]
    # 当日事件类型: 行答案 Q6 直接列事件, 不再取信号里的强弱描述
    from services.rotation_hub.events import EVENT_VERSION as _EV_VERSION
    ev_today = execute_query(
        """
        SELECT event_type FROM rotation_event_label
        WHERE concept_code = %s AND event_version = %s
          AND param_set = 'default' AND trade_date = %s
        ORDER BY event_type
        """, (entity_key, _EV_VERSION, actual_date))
    detail["event_types"] = [str(r["event_type"]) for r in ev_today]
    card_rows = execute_query(
        """
        SELECT p_next1_ice, p_next1_ebb, p_next1_diverge, p_next1_climax,
               p_next1_ferment, p_next1_advance,
               p_next3_ice, p_next3_ebb, p_next3_diverge, p_next3_climax,
               p_next3_ferment, p_next3_advance,
               current_stage, stage_days,
               p_start_now_primary, p_start_next3_primary, start_next3_status,
               start_evidence, p_climax_next3, p_ebb_10d, p_ebb_10d_primary, ebb10_status,
               p_ebb_20d, p_drawdown_5d, drawdown_5d_status,
               p_burst_3d, burst_3d_status, p_ignite_3d, ignite_3d_status,
               current_state_b1, structure, trend_band, trend_dir,
               state_b1_pending, state_b1_days, p_next3_b1, p_structure_b1,
               q3b_b1, q4b_b1, q5c_b1, b1_status,
               p_opportunity_5d, opportunity_status, opportunity_source,
               current_state_hmm, state_prob_hmm, state_days_hmm,
               p_next1_hmm, p_next3_hmm, p_next1_hmm_prior, p_next3_hmm_prior,
               current_stage_six
        FROM rotation_state_card_daily
        WHERE trade_date = %s AND concept_code = %s
        """, (actual_date, entity_key))
    if card_rows:
        c = card_rows[0]
        # Q7 事件门控(2026-11-15): 状态卡就是机会主口径, 无事件时明确置空,
        # 不能回落到 score_rows 的事件分位, 否则观察类事件会被误当机会。
        detail.update({
            "opportunity_pct": f(c.get("p_opportunity_5d")),
            "opportunity_status": c.get("opportunity_status") or "unavailable",
            "opportunity_source": c.get("opportunity_source") or "none",
        })
        # Q2 佐证: 历史先验分布, 与 ML 主口径并列展示
        prior3 = {}
        prior = _prior_cached(actual_date)
        if prior.get("ok"):
            prior3 = _prior(prior, str(c.get("current_stage") or ""),
                            c.get("stage_days"), 3)
        detail.update({
            "p_next3_dist": {
                k: f(c.get(f"p_next3_{k}"))
                for k in ("ice", "ebb", "diverge", "climax", "ferment", "advance")
            },
            "p_next1_dist": {
                k: f(c.get(f"p_next1_{k}"))
                for k in ("ice", "ebb", "diverge", "climax", "ferment", "advance")
            },
            "prior3_dist": ({k: round(float(v), 4) for k, v in prior3.items()}
                            if prior3 else None),
            # Q2 条件去向: 直接取 argmax 会被"维持当前阶段"淹没(维持率 68.6%),
            # 去掉当前阶段后归一化, 才是"若切换最可能去哪";
            # 2026-04~11 滚动: 全部切换样本 top1 55.2%, 预测会变且真变 58.6%
            "next3_switch": _switch_target(
                {k: f(c.get(f"p_next3_{k}"))
                 for k in ("ice", "ebb", "diverge", "climax", "ferment", "advance")},
                str(c.get("current_stage") or "")),
            "p_start_now": f(c.get("p_start_now_primary")),
            "p_start_next3": f(c.get("p_start_next3_primary")),
            "start_next3_status": c.get("start_next3_status"),
            "start_grade": ((c.get("start_evidence") or {}).get("e1_grade")
                            if isinstance(c.get("start_evidence"), dict) else None),
            "p_climax_next3": f(c.get("p_climax_next3")),
            # Q4b 主口径(2026-11-13): n3 的 3 日退潮概率, P5 值单独保留对照
            "p_ebb_10d": f(c.get("p_ebb_10d_primary")),
            "p_ebb_10d_p5": f(c.get("p_ebb_10d")),
            "ebb_10d_status": c.get("ebb10_status"),
            "p_ebb_20d": f(c.get("p_ebb_20d")),
            # Q4c 主口径(2026-11-13): 5 日 -8% 回撤概率; 20 日值保留对照
            "p_drawdown_5d": f(c.get("p_drawdown_5d")),
            "drawdown_5d_status": c.get("drawdown_5d_status"),
            # Q5c 主口径(2026-11-14): 未来 3 日爆发概率; 佐证为冷门偏热
            "p_burst_3d": f(c.get("p_burst_3d")),
            "burst_3d_status": c.get("burst_3d_status"),
            "p_ignite_3d": f(c.get("p_ignite_3d")),
            "ignite_3d_status": c.get("ignite_3d_status"),
        })
        # B1 主口径(2026-11-18): Q2/Q3b/Q4b/Q5c 主位切到 B1, v2 值保留在 _v2 字段
        if b1_main_enabled():
            b1_struct = (c.get("p_structure_b1")
                         if isinstance(c.get("p_structure_b1"), dict) else {})
            b1_dist = {
                k: f(b1_struct.get(k))
                for k in ("ice", "ebb", "diverge", "climax", "ferment", "advance")
            }
            detail["p_next3_dist_v2"] = detail.get("p_next3_dist")
            detail["p_next3_dist"] = b1_dist
            detail["next3_switch"] = _switch_target(
                b1_dist, str(c.get("structure") or ""))
            detail["p_start_next3_v2"] = detail.get("p_start_next3")
            detail["p_start_next3"] = f(c.get("q3b_b1"))
            detail["start_next3_status"] = (
                "validated" if c.get("q3b_b1") is not None else "unavailable")
            detail["p_ebb_10d_v2"] = detail.get("p_ebb_10d")
            detail["p_ebb_10d"] = f(c.get("q4b_b1"))
            detail["ebb_10d_status"] = (
                "validated" if c.get("q4b_b1") is not None else "unavailable")
            detail["p_burst_3d_v2"] = detail.get("p_burst_3d")
            detail["p_burst_3d"] = f(c.get("q5c_b1"))
            detail["burst_3d_status"] = (
                "experimental" if c.get("q5c_b1") is not None else "unavailable")
        # P4-2(2026-11-26): 11 档主口径。状态卡由 sync_hmm_card / sync_q2_hmm 每日写入:
        # current_state_hmm=当日档位, p_next1_hmm/p_next3_hmm=Q2 模型分布,
        # p_next*_hmm_prior=转移先验(佐证)。6 档字段整体改名保留作对照, 前端契约不变。
        if HMM_MAIN:
            hmm_state = str(c.get("current_state_hmm") or "")
            d1 = _dist11(c.get("p_next1_hmm"))
            d3 = _dist11(c.get("p_next3_hmm"))
            if hmm_state and (d1 or d3):
                detail["stage_six"] = (c.get("current_stage_six")
                                       or c.get("current_stage"))
                detail["stage_label_six"] = STAGE_LABELS.get(
                    str(c.get("current_stage_six")
                        or c.get("current_stage") or ""), None)
                detail["stage"] = hmm_state
                detail["stage_label"] = HMM_LABELS.get(hmm_state, hmm_state)
                # 11 档每档一个 CSS class(与前端色板同色相); 不覆盖会留着 6 档的投影类,
                # 页面就会把"低位启动"画成发酵的绿(2026-11-27 修)
                detail["stage_class"] = (f"stage-{hmm_state}"
                                         if hmm_state in HMM_LABELS else "stage-na")
                detail["stage_days"] = i(c.get("state_days_hmm"))
                # 状态说明也要换成 11 档那句(含当日证据), 否则标签是"低位启动"、
                # 说明还在讲六档"结构未确认"的规则, 读起来自相矛盾。
                try:
                    rr = execute_query(
                        """SELECT stage_reason FROM trade_rotation_state_stage_v2
                           WHERE trade_date = %s AND entity_type = %s
                             AND entity_key = %s AND state_version = %s""",
                        (actual_date, entity_type, entity_key, STATE_VERSION))
                except Exception:
                    rr = None
                if rr and rr[0].get("stage_reason"):
                    detail["stage_reason"] = rr[0]["stage_reason"]
                detail["state_hmm"] = hmm_state
                detail["state_hmm_label"] = HMM_LABELS.get(hmm_state, hmm_state)
                detail["state_prob_hmm"] = f(c.get("state_prob_hmm"))
                if d1:
                    detail["p_next1_dist_six"] = detail.get("p_next1_dist")
                    detail["p_next1_dist"] = d1
                    stay = d1.get(hmm_state)
                    # 换档风险 = 1 - 留档概率; 11 档切换率 32%, 0.3 以上就值得看
                    detail["flip_risk"] = (round(1 - float(stay), 4)
                                           if stay is not None else None)
                    detail["next1_switch"] = _switch_target(d1, hmm_state)
                if d3:
                    detail["p_next3_dist_six"] = detail.get("p_next3_dist")
                    detail["p_next3_dist"] = d3
                    detail["next3_switch"] = _switch_target(d3, hmm_state)
                prior3 = _dist11(c.get("p_next3_hmm_prior"))
                if prior3:
                    detail["prior3_dist"] = {k: round(float(v), 4)
                                             for k, v in prior3.items()
                                             if v is not None}
                    # 11 档下"佐证"这一栏应该是转移先验, 不是 v2 模型残值:
                    # 用与状态卡同一套 start_prob/ebb_prob, 避免两处各算一套。
                    try:
                        sp, _tg = start_prob(prior3, hmm_state)
                        ep, _tw = ebb_prob(prior3, hmm_state)
                    except Exception:
                        sp, ep = None, None
                    detail["p_start_next3_prior"] = (
                        round(float(sp), 4) if sp is not None else None)
                    detail["p_ebb_10d_prior"] = (
                        round(float(ep), 4) if ep is not None else None)
    # Q4c 佐证(2026-11-14): 波动+拥挤复合分桶的历史命中率, 只落长表
    # Q4c 主口径字段: 按注册表解析, 避免主口径切 V2 后详情仍读 V1
    vc_rows = execute_query(
        """
        SELECT value FROM rotation_signal_daily
        WHERE trade_date = %s AND entity_type = 'concept'
          AND entity_code = %s AND signal_key = %s
        """, (actual_date, entity_key, primary_key("Q4c")))
    detail["p_drawdown_vol_5d"] = f(vc_rows[0]["value"]) if vc_rows else None
    # Q4c 佐证: Q4a 风险分箱校准值(V1), 与主口径并列展示
    dd_v1_rows = execute_query(
        """
        SELECT value FROM rotation_signal_daily
        WHERE trade_date = %s AND entity_type = 'concept'
          AND entity_code = %s AND signal_key = 'q4c_risk_cal_5d'
          AND status <> 'unavailable'
        """, (actual_date, entity_key))
    detail["p_drawdown_5d_v1"] = (
        f(dd_v1_rows[0]["value"]) if dd_v1_rows else None)
    # Q9: 前一交易日的阶段, 用于详情里显示"昨日 → 今日";
    # B1 主口径下前后都读复合标签, v2 模式仍读 state_v2。
    if b1_main_enabled():
        prev_rows = execute_query(
            """
            SELECT state_b1 FROM trade_rotation_state_b1
            WHERE state_version = 'state_b1' AND entity_key = %s
              AND entity_type = 'concept' AND trade_date < %s
            ORDER BY trade_date DESC LIMIT 1
            """, (entity_key, actual_date))
        if prev_rows:
            prev_b1 = prev_rows[0].get("state_b1")
            detail["prev_stage"] = prev_b1
            detail["prev_stage_label"] = _b1_text(prev_b1)
            detail["stage_changed"] = str(prev_b1) != str(
                detail.get("state_b1"))
    else:
        prev_rows = execute_query(
            f"""
            SELECT stage FROM trade_rotation_state_stage_v2
            WHERE state_version = '{STATE_VERSION}' AND entity_key = %s
              AND entity_type = 'concept' AND trade_date < %s
            ORDER BY trade_date DESC LIMIT 1
            """, (entity_key, actual_date))
        if prev_rows:
            prev_stage = prev_rows[0].get("stage")
            detail["prev_stage"] = prev_stage
            detail["prev_stage_label"] = STAGE_LABELS.get(str(prev_stage),
                                                          prev_stage)
            detail["stage_changed"] = str(prev_stage) != str(detail.get("stage"))

    # 当日全部已登记格子: 主口径与佐证一起返回, 供详情抽屉按问题域展示证据链
    sig_rows = execute_query(
        """
        SELECT signal_key, value, value_text, status, evidence
        FROM rotation_signal_daily
        WHERE trade_date = %s AND entity_type = 'concept' AND entity_code = %s
        ORDER BY signal_key
        """, (actual_date, entity_key))
    registry = {str(r["signal_key"]): r for r in load_signal_registry()}
    signals = []
    for r in sig_rows:
        key = str(r["signal_key"])
        meta = registry.get(key) or {}
        # 已废弃口径不再展示, 避免与主口径混淆
        if str(meta.get("role") or "") == "deprecated":
            continue
        q = str(meta.get("question") or "")
        signals.append({
            "signal_key": key,
            "question": q,
            "label": (QUESTION_SPECS.get(q) or {}).get("label", q),
            "algorithm": meta.get("algorithm"),
            "target": meta.get("target"),
            "horizon": meta.get("horizon"),
            "scale": meta.get("scale"),
            "is_primary": bool(meta.get("is_primary")),
            "role": meta.get("role") or ("primary" if meta.get("is_primary")
                                          else "corroborate"),
            # 可信度以注册表定档为准; 当日无值仍显示 unavailable
            "status": ("unavailable"
                       if str(r.get("status") or "") == "unavailable"
                       else (meta.get("status") or r.get("status"))),
            "value": None if r.get("value") is None else float(r["value"]),
            "value_text": r.get("value_text"),
            "evidence": r.get("evidence"),
            "note": ((meta.get("evidence") or {}).get("note")
                     if isinstance(meta.get("evidence"), dict) else None),
        })
    # 长表只存状态卡产生的信号; 其他表承载的主口径按详情字段回填,
    # 让证据区同时看到主口径与佐证, 不出现"只有佐证没有主口径"的空行。
    present = {s["signal_key"] for s in signals}
    backfill = {
        "q1_rule_stage": (detail.get("stage_label"), None),
        "q4a_rule_risk_pct": (None, detail.get("risk_pct")),
        "q5a_xsec_unified": (None, detail.get("unified_score")),
        "q7_event_opportunity": (None, detail.get("opportunity_pct")),
        "q8_rule_decision": (detail.get("decision_tag"), None),
    }
    for key, meta in registry.items():
        if key in present or not meta.get("is_primary"):
            continue
        bf = backfill.get(key)
        if bf is None:
            continue
        q = str(meta.get("question") or "")
        vt, v = bf
        st = str(meta.get("status") or "unavailable")
        if key == "q7_event_opportunity":
            st = str(detail.get("opportunity_status") or st)
        signals.append({
            "signal_key": key,
            "question": q,
            "label": (QUESTION_SPECS.get(q) or {}).get("label", q),
            "algorithm": meta.get("algorithm"),
            "target": meta.get("target"),
            "horizon": meta.get("horizon"),
            "scale": meta.get("scale"),
            "is_primary": True,
            "role": "primary",
            "status": st,
            "value": None if v is None else float(v),
            "value_text": vt,
            "evidence": {"backfill": "entity_detail"},
        })

    # Q7 事件佐证(2026-11-15): 只在 E1/T1T2 门控命中且长表未带该信号时回填。
    # E4/B2 属于观察类, 由 q7_event_watch 呈现, 不冒充机会。
    if "q7_event_opportunity" not in present:
        ev_meta = registry.get("q7_event_opportunity") or {}
        ev_v = detail.get("event_opportunity_pct")
        ev_src = str(detail.get("event_opportunity_source") or "")
        if (ev_meta and ev_v is not None and ev_src in Q7_GATE_SOURCES
                and str(detail.get("event_opportunity_status") or "") == "validated"):
            signals.append({
                "signal_key": "q7_event_opportunity",
                "question": "Q7",
                "label": (QUESTION_SPECS.get("Q7") or {}).get("label", "Q7"),
                "algorithm": ev_meta.get("algorithm"),
                "target": ev_meta.get("target"),
                "horizon": ev_meta.get("horizon"),
                "scale": ev_meta.get("scale"),
                "is_primary": False,
                "role": "corroborate",
                "status": str(detail.get("event_opportunity_status")
                              or "unavailable"),
                "value": float(ev_v),
                "value_text": detail.get("event_opportunity_source"),
                "evidence": {"backfill": "rotation_score_daily",
                             "note": "事件/点火机会分位, 覆盖低, 只做佐证"},
                "note": "事件口径机会, 覆盖约 11.8%, 仅事件日与携带期有值",
            })

    # 主口径排在同问题域的最前, 页面按序渲染即可
    signals.sort(key=lambda x: (str(x["question"]), not x["is_primary"],
                                str(x["signal_key"])))

    # Q3a 读法: 主口径与有效佐证合成一句, 供详情抽屉直接展示强弱
    q3a_ev = {s["signal_key"]: s for s in signals
              if s.get("question") == "Q3a" and s.get("status") != "unavailable"}
    stage_v = str(detail.get("stage") or "")
    main_dir = None
    if "q3a_event_now" in q3a_ev:
        main_dir = "reverse" if stage_v in ("advance", "climax") else "support"
    grade = (q3a_ev.get("q3a_e1_grade") or {}).get("value_text")
    if grade:
        base = "启动滞后" if main_dir == "reverse" else {
            "strong": "强启动", "deep": "深低位"}.get(str(grade), "普通启动")
        corr = []
        if "q3a_event_e4" in q3a_ev:
            corr.append("E4同向")
        if "q3a_rule_start" in q3a_ev:
            corr.append("低位点火")
        detail["start_read"] = base + ("·" + "+".join(corr) if corr else "·无佐证")
        detail["start_direction"] = main_dir
    # 每条 Q3a 信号的方向: 主口径看是否滞后, 事件与点火为同向, 分位只作参考
    for s in signals:
        if s.get("question") != "Q3a":
            continue
        key = s["signal_key"]
        if key == "q3a_event_now":
            s["direction"] = main_dir
        elif key in ("q3a_event_e4", "q3a_rule_start"):
            s["direction"] = ("support" if s.get("status") != "unavailable"
                              else None)
        elif key == "q3a_xsec_start":
            s["direction"] = ("reference" if s.get("status") != "unavailable"
                              else None)
        else:
            s["direction"] = None

    concept_name = detail.get("concept_name") or entity_key
    relevant = []
    for item in CONCEPT_STORE.get_top_relevant_stocks(concept_name, actual_date, limit=5):
        relevant.append({
            "code": item["stock_code"],
            "name": _stock_name(item["stock_code"]),
            "total_score": item.get("total_score"),
            "corr_score": item.get("corr_score"),
            "leader_score": item.get("leader_score"),
        })

    state_history = [
        normalize_state(r) for r in load_entity_history(entity_key, days=60)
    ]
    # 详情图表的结构序列同样按 E(t) 重建口径覆盖
    if state_history:
        h_start = str(state_history[0].get("trade_date"))[:10]
        h_end = str(state_history[-1].get("trade_date"))[:10]
        series = load_structure_series(entity_key, h_start, h_end)
        smap = {str(r.trade_date)[:10]: r for r in series.itertuples(index=False)}
        for item in state_history:
            s_hist = smap.get(str(item.get("trade_date"))[:10])
            if not s_hist:
                continue
            item["limit_up_count"] = int(s_hist.limit_up_count)
            item["highest_board"] = int(s_hist.highest_board)
            item["break_count"] = int(s_hist.break_count)
            item["promotion_pct"] = (None if pd.isna(s_hist.promotion_rate)
                                     else round(float(s_hist.promotion_rate) * 100, 1))
            item["leader_name"] = s_hist.leader_name
            item["leader_board"] = int(s_hist.leader_board)

    return {
        "ok": True,
        "entity_type": entity_type,
        "date": actual_date,
        "entity": {
            "concept_code": entity_key,
            "concept_name": concept_name,
            "source_prefix": detail.get("source_prefix", ""),
            "member_count": detail.get("member_count", 0),
        },
        "detail": detail,
        "signals": signals,
        "row_answers": _build_row_answers(detail, signals),
        "history": _history_rows(CONCEPT_STORE.get_history(entity_key, days=60)),
        "sentiment_history": state_history,
        "index": _index_rows(CONCEPT_STORE.get_item_index(entity_key, years=1)),
        "relevant_stocks": relevant,
        "links": {
            "rotation": "/concept-rotation",
            "ladder": "/limit-ladder/concept",
        },
    }


def _pct_text(v: Any) -> str:
    try:
        return f"{float(v) * 100:.0f}%"
    except (TypeError, ValueError):
        return "-"


ROW_ANSWER_HELP = {
    "Q0": "全市场状态：强/回暖/分化/弱。用于判断大环境，不改变个股判断；括号内为信号日期。",
    "Q1": "B1 复合状态 = 结构确认阶段 × 趋势档 × 方向；趋势档按统一分 3 日平滑分弱/中/强，方向看 RRG 趋势。",
    "Q2": "未来 3 日结构分布中概率最高的阶段；「切换去」是剔除维持当前阶段后的条件去向。",
    "Q3a": "当日是否已出现启动确认；百分比为确认强度，T1 强于 T2，未确认显示 0%。",
    "Q3b": "未来 3 日进入发酵/主升的概率；已处于发酵/主升/高潮时不算新启动。",
    "Q4a": "当日风险分位（换手 0.65 + 拥挤 0.35），>=80 为高风险；后面是主要风险标签。",
    "Q4b": "未来 3 日进入退潮的概率；已处于退潮时直接显示状态。",
    "Q4c": "未来 5 日出现 -8% 回撤的概率；>=18% 偏高。",
    "Q5a": "统一分 = 0.55 趋势 + 0.45 情绪 - 0.10 拥挤；排名为当日统一分名次，方向为近 3 日变化。",
    "Q5b": "当日结构档位与爆发质量；质量强/中/弱对应 3 日再爆发率 83.4%/69.1%/55.3%。",
    "Q5c": "未来 3 日出现爆发结构的概率；>=30% 偏高。",
    "Q6": "当日事件引擎识别到的结构事件，如 E1 首板扩散、B2 拥挤背离、B1a 首次高潮、B3 退潮。",
    "Q7": "结构机会 = 该档位「未来 10 日走高到更强档」的转移概率（ice 0.77 / low_shift 0.63 / "
           "low_start 0.64 / mid_shrink 0.56 / mid_diverge 0.50 / high_stall 0.43 / mid_limit 0.41 / "
           "high_flat 0.25 / advance 0.18 / high_spike 0.11 / climax 0），每个概念每天都有值，"
           "不要求事件触发也不做门控；它问的是「这一档还有多大概率往上走」，不承诺收益。",
    "Q8": "由结构机会（绝对概率 0.60/0.40 分高低）× 风险三分位合成的行动标签：强势机会→机会→"
          "中性观察→谨慎→高风险，弱市里高档标签少是真实画像，不追求分布均匀。",
}

# 11 档口径下会变义的行答案释义: 只覆盖真正换了问题的几行, 其余沿用 ROW_ANSWER_HELP
ROW_ANSWER_HELP_HMM = {
    **ROW_ANSWER_HELP,
    "Q1": "11 档状态 = 位置（20/60/250 日相对高位）× 活跃度（有没有涨停梯队），由 HMM 逐日解出；"
          "数字是当前档位连续停留的交易日数。强弱序：冰点 < 低位异动 < 低位启动 < 中位缩量 < "
          "中位分歧 < 中位涨停 < 高位滞涨 < 高位横盘 < 主升 < 高位冲高 < 高潮。",
    "Q3b": "未来 3 日「走高」到比自己更强档的概率（走高 = 落到向上动档且强弱序严格更高）；"
           "起点限定静档（冰点/中位缩量/中位分歧/高位横盘），已在向上动档时显示「不可算」。",
    "Q4b": "未来 3 日「走低」到更弱档的概率（走低 = 落到冰点/中位缩量/中位分歧且强弱序更低）；"
           "起点限定中高位档，当日没有高位概念时整列为空并显示「当前无高位可退潮」。",
    "Q4c": "未来 5 日出现 -8% 回撤的概率；主口径走波动+拥挤分桶（与状态无关）。"
           "11 档下的截面参考：中位 8%、前 10% 约 20%。",
    "Q5c": "未来 3 日出现爆发结构的概率（11 档模型，44 特征）；"
           "当日截面参考：中位 4%、前 10% 约 19%、>30% 偏高。",
    "Q6": "当日事件引擎识别到的结构事件；11 档口径用 evt_v7，九类 + E5 破位反转"
          "（如 E1 首板扩散、E2 高位加速、E5 破位反转、B2 拥挤背离、B1a 首次高潮、B3 退潮）。",
}


def _build_row_answers(detail: Dict[str, Any],
                       signals: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """P5-2 详情页"行答案": 每行一句话, 只读已算好的字段, 不新增计算."""
    stage = str(detail.get("stage") or "")
    stage_label = detail.get("stage_label") or "-"
    stage_days = detail.get("stage_days")
    help_map = ROW_ANSWER_HELP_HMM if HMM_MAIN else ROW_ANSWER_HELP
    out: List[Dict[str, Any]] = []

    def add(q: str, label: str, answer: str, status: Any,
            horizon: int = 0) -> None:
        out.append({"question": q, "label": label, "answer": answer,
                    "status": status or "unavailable", "horizon": horizon,
                    "desc": help_map.get(q, "")})

    q0 = next((s for s in signals if s.get("question") == "Q0"
               and s.get("status") != "unavailable"), None)
    regime = detail.get("market_regime")
    q0_label = {"strong": "强", "warming": "回暖",
                "mixed": "分化", "weak": "弱"}.get(str(regime), regime)
    if q0_label:
        ans = f"市场状态：{q0_label}"
        if detail.get("market_regime_date"):
            ans += f"（{str(detail['market_regime_date'])[5:]}）"
    elif q0:
        ans = (f"{q0.get('label') or '市场状态'}："
               f"{q0.get('value_text') or _pct_text(q0.get('value'))}")
    else:
        ans = "市场状态未覆盖"
    add("Q0", "市场背景", ans,
        (q0 or {}).get("status")
        or ("validated" if q0_label else "unavailable"), 0)

    # Q1 当前状态: 主口径是 11 档时直接给 11 档语义(B1 只作佐证列);
    # B1 主口径时给复合状态 + 趋势档 + 方向, 只留一句
    b1_label = detail.get("state_b1_label")
    if b1_label and not HMM_MAIN and str(b1_label) != "unknown":
        parts = [str(b1_label)]
        band_txt = {"weak": "趋势弱", "mid": "趋势中",
                    "strong": "趋势强"}.get(str(detail.get("trend_band") or ""))
        dir_txt = {"up": "方向向上", "down": "方向向下",
                   "flat": "方向走平"}.get(str(detail.get("trend_dir") or ""))
        if band_txt:
            parts.append(band_txt)
        if dir_txt:
            parts.append(dir_txt)
        ans = "，".join(parts)
        if detail.get("state_b1_pending"):
            ans += "；确认中→" + str(detail["state_b1_pending"])
    else:
        if not stage or stage_label in ("unknown", "未识别", "-"):
            ans = "状态未识别（历史数据不足）"
        else:
            days = (f"，已持续 {int(stage_days)} 天"
                    if stage_days is not None else "")
            ans = f"当前{stage_label}{days}"
    add("Q1", "当前状态", ans,
        "validated" if (b1_label or (stage and stage != "unknown"))
        else "unavailable", 0)

    dist = detail.get("p_next3_dist") or {}
    valid = {k: v for k, v in dist.items() if v is not None}
    q2_tag = ""
    if not valid:
        # B1 未覆盖时用 v2 分布兜底, 并标注口径
        dist = detail.get("p_next3_dist_v2") or {}
        valid = {k: v for k, v in dist.items() if v is not None}
        q2_tag = "（v2）" if valid else ""
    top = max(valid, key=valid.get) if valid else None
    sw = detail.get("next3_switch") or {}
    if top:
        ans = (f"3 日后最可能{_label_of(top)}"
               f"（{_pct_text(valid[top])}）{q2_tag}")
        if sw.get("top1_label"):
            ans += f"；切换去{sw['top1_label']}（{_pct_text(sw.get('top1_p'))}）"
    else:
        ans = "未来分布未覆盖"
    add("Q2", "未来阶段", ans,
        "validated" if (top and not q2_tag) else ("shadow" if top else "unavailable"),
        3)

    q3a = next((s for s in signals if s.get("question") == "Q3a"
                and s.get("status") != "unavailable"), None)
    p_now = detail.get("p_start_now")
    ans = (f"当期启动 {_pct_text(p_now)}" if p_now is not None
           else "当期无启动确认")
    if detail.get("start_read"):
        ans += f"；{detail['start_read']}"
    add("Q3a", "当期启动", ans,
        (q3a or {}).get("status")
        or ("validated" if p_now is not None else "unavailable"), 0)

    p_next = detail.get("p_start_next3")
    q3b_tag = ""
    if p_next is None:
        p_next = detail.get("p_start_next3_v2")
        q3b_tag = "（v2）" if p_next is not None else ""
    # "已启动" 用状态角色判定: 六档是 ferment/advance/climax, 11 档是向上动档,
    # 写死档名在切换口径后会永远走 else 分支(显示"未来启动未覆盖")。
    started_now = in_role(stage, "started") if stage else False
    # 11 档的"向上动档"里还有低位异动/高位滞涨/高位冲高这类不在 started 里的档:
    # 它们已经在向上动的路上, 起点白名单(冰点/缩量/分歧/高位横盘)不包含它们,
    # 所以概率无定义, 文案要说清"已在向上动档"而不是"未覆盖"。
    up_now = bool(stage) and is_hmm() and (stage in HMM_UP)
    if started_now:
        ans = f"已在{_label_of(stage)}，不算新启动"
    elif up_now:
        ans = f"已在向上动档（{_label_of(stage)}），不再计算启动概率"
    elif p_next is not None:
        ans = f"未来 3 日启动 {_pct_text(p_next)}{q3b_tag}"
    else:
        ans = "当前档不在启动起点集合（非静档），启动概率无定义"
    add("Q3b", "未来启动", ans,
        ("not_applicable" if (started_now or up_now)
         else ("shadow" if q3b_tag else detail.get("start_next3_status"))
         or ("shadow" if p_next is not None else "unavailable")), 3)

    risk = detail.get("risk_pct")
    labels = detail.get("risk_labels") or []
    ans = (f"风险分位 {_pct_text(risk)}" if risk is not None
           else "风险数据不可用")
    if labels:
        ans += "；" + "、".join(str(x) for x in labels[:2])
    add("Q4a", "当前风险", ans,
        "validated" if risk is not None else "unavailable", 0)

    ebb = detail.get("p_ebb_10d")
    q4b_tag = ""
    if ebb is None:
        ebb = detail.get("p_ebb_10d_v2")
        q4b_tag = "（v2）" if ebb is not None else ""
    ebbing_now = in_role(stage, "ebb") if stage else False
    if ebb is not None:
        ans = f"3 日退潮 {_pct_text(ebb)}{q4b_tag}"
    elif ebbing_now:
        ans = "已处在退潮链上"
    elif stage:
        # 11 档下"退潮"只对处在高位/中止档的概念有定义: 低位概念本来就没有高位可退,
        # 这不是预测缺失, 页面必须说清楚, 否则整列 "--" 看着像坏了。
        ans = "当前无高位可退潮"
    else:
        ans = "退潮预测未覆盖"
    add("Q4b", "未来退潮", ans,
        ("not_applicable" if (ebbing_now or (stage and ebb is None))
         else ("shadow" if q4b_tag else detail.get("ebb_10d_status"))
         or ("shadow" if ebb is not None else "unavailable")), 3)

    dd = detail.get("p_drawdown_5d")
    add("Q4c", "大幅回撤",
        f"5 日 -8% 回撤 {_pct_text(dd)}" if dd is not None
        else "回撤预测未覆盖",
        detail.get("drawdown_5d_status")
        or ("shadow" if dd is not None else "unavailable"), 5)

    score = detail.get("unified_score")
    rank = detail.get("unified_rank")
    dir_txt = {"up": "走强", "down": "走弱", "flat": "持平"}.get(
        str(detail.get("strength_direction") or ""))
    if score is not None:
        ans = f"统一分 {round(float(score), 1):g}"
        if rank is not None:
            ans += f"，第 {int(rank)} 名"
        if dir_txt:
            ans += f"，{dir_txt}"
    else:
        ans = "强度分不可用"
    add("Q5a", "强度", ans,
        "validated" if score is not None else "unavailable", 0)

    tier = detail.get("day_strength_tier")
    ds = detail.get("day_strength")
    ans = str(detail.get("day_strength_label") or tier or "-")
    if detail.get("burst_quality_label"):
        ans += f"，质量{detail['burst_quality_label']}"
    elif ds is not None:
        ans += f"，{round(float(ds))} 分"
    add("Q5b", "当日爆发", ans,
        "validated" if tier else "unavailable", 0)

    burst = detail.get("p_burst_3d")
    q5c_tag = ""
    if burst is None:
        burst = detail.get("p_burst_3d_v2")
        q5c_tag = "（v2）" if burst is not None else ""
    add("Q5c", "未来爆发",
        f"3 日爆发 {_pct_text(burst)}{q5c_tag}" if burst is not None
        else "爆发预测未覆盖",
        ("shadow" if q5c_tag else detail.get("burst_3d_status"))
        or ("shadow" if burst is not None else "unavailable"), 3)

    evs = detail.get("event_types") or []
    add("Q6", "结构事件",
        "、".join(str(x) for x in evs) if evs else "当日无事件",
        "heuristic", 0)

    src = str(detail.get("opportunity_source") or "none")
    opp = detail.get("opportunity_pct")
    add("Q7", "事件机会",
        ("无事件机会" if src == "none" or opp is None
         else f"机会 {_pct_text(opp)}（{src}）"),
        detail.get("opportunity_status") or "unavailable", 0)

    add("Q8", "行动标签",
        str(detail.get("decision_tag") or "-"),
        "shadow", 0)
    return out


def _track_meta() -> Dict[str, Any]:
    """轨道元数据: 页面据此标注口径, 不再自行判断字段含义."""
    keys = (Q_START_NOW, Q_START_NEXT3, Q_RISK_EBB, Q_RISK_DRAWDOWN,
            Q_STRENGTH_XSEC, Q_STRENGTH_DAY)
    return {
        q: {"label": QUESTION_SPECS[q]["label"],
            "target": QUESTION_SPECS[q]["target"],
            "horizon": QUESTION_SPECS[q]["horizon"],
            "algorithm": QUESTION_SPECS[q]["primary"],
            "scale": QUESTION_SPECS[q]["scale"]}
        for q in keys
    }


def build_entity_timeline(entity_key: str, days: int = 60,
                          end_date: Optional[str] = None) -> Dict[str, Any]:
    """概念多轨历史: 以状态卡日期为轴, 缺日不造点.

    每轨都带问题域与视野元数据, 供详情页按契约标注, 不再逐字段猜口径。
    """
    if not entity_key:
        return {"ok": False, "message": "缺少概念编码"}

    # 状态卡为主轴: 没有状态卡的日期不进入时间线
    cards = execute_query(
        """
        SELECT trade_date, concept_name, current_stage, stage_days,
               p_start_now, p_start_next3, start_state,
               p_start_now_primary, p_start_next3_primary, start_next3_status,
               p_climax_next3, p_ebb_10d, p_ebb_10d_primary, ebb10_status,
               p_ebb_20d, p_drawdown_5d, drawdown_5d_status,
               p_burst_3d, burst_3d_status, p_ignite_3d, ignite_3d_status,
               current_state_b1, structure, trend_band, trend_dir,
               state_b1_pending, state_b1_days, q3b_b1, q4b_b1, q5c_b1,
               strength_pct, detail
        FROM rotation_state_card_daily
        WHERE concept_code = %s
          AND trade_date <= COALESCE(%s::date, CURRENT_DATE)
        ORDER BY trade_date DESC
        LIMIT %s
        """, (entity_key, end_date, days))
    if not cards:
        return {"ok": False, "message": "该概念暂无状态卡历史"}
    cards = list(reversed(cards))
    dates = [str(r["trade_date"])[:10] for r in cards]
    start, end = dates[0], dates[-1]

    # 统一分轨道
    rot_rows = execute_query(
        f"""
        SELECT trade_date, unified_score, unified_rank
        FROM {rotation_table()}
        WHERE concept_code = %s AND trade_date BETWEEN %s AND %s
        """, (entity_key, start, end))
    rot = {str(r["trade_date"])[:10]: r for r in rot_rows}

    # 事件轨道: 与 Q6 事件流同源 (evt_v6/default), 避免历史上 evt_v5 空轨道
    from services.rotation_hub.events import EVENT_VERSION, PARAM_SET
    ev_rows = execute_query(
        """
        SELECT trade_date, event_type
        FROM rotation_event_label
        WHERE concept_code = %s AND event_version = %s AND param_set = %s
          AND trade_date BETWEEN %s AND %s
        """, (entity_key, EVENT_VERSION, PARAM_SET, start, end))
    events: Dict[str, list] = {}
    for r in ev_rows:
        events.setdefault(str(r["trade_date"])[:10], []).append(str(r["event_type"]))
    # 点火事件: 与事件流同一时间轴展示, 只取 T1/T2
    ig_rows = execute_query(
        """
        SELECT trade_date, tier
        FROM rotation_ignition_observation
        WHERE concept_code = %s AND tier IN ('T1', 'T2')
          AND trade_date BETWEEN %s AND %s
        """, (entity_key, start, end))
    for r in ig_rows:
        events.setdefault(str(r["trade_date"])[:10], []).append(str(r["tier"]))

    # 当日爆发轨道: 用状态表原始计数逐日计算, 不读派生表;
    # 结构表按 E(t) 重建, 有结构行的日期覆盖状态表计数
    st_rows = execute_query(
        f"""
        SELECT trade_date, limit_up_count, new_first_board, lianban_count,
               highest_board, breadth_up_ratio, breadth_ma20_ratio,
               crowding_pct, amount_ratio
        FROM {state_table()}
        WHERE entity_key = %s AND entity_type = 'concept'
          AND trade_date BETWEEN %s AND %s
        """, (entity_key, start, end))
    st_map = {str(r["trade_date"])[:10]: r for r in st_rows}
    struct_rows = execute_query(
        f"""
        SELECT trade_date::text AS d, limit_up_count, new_first_board,
               lianban_count, highest_board, prev_limit_up_count
        FROM {STRUCTURE_TABLE}
        WHERE concept_code = %s AND trade_date BETWEEN %s AND %s
        """, (entity_key, start, end))
    struct_map = {str(r["d"])[:10]: r for r in struct_rows}
    # Q5b 档位与质量优先读信号长表; 长表未覆盖的早期日期沿用原结构计算
    dsig_rows = execute_query(
        """
        SELECT trade_date::text AS d, signal_key, value, value_text
        FROM rotation_signal_daily
        WHERE entity_type = 'concept' AND entity_code = %s
          AND trade_date BETWEEN %s AND %s
          AND signal_key IN ('q5b_rule_day_strength', 'q5b_burst_quality')
        """, (entity_key, start, end))
    dsig: Dict[str, Dict[str, Any]] = {}
    for r in dsig_rows:
        dsig.setdefault(str(r["d"])[:10], {})[str(r["signal_key"])] = r
    ds: Dict[str, Dict[str, Any]] = {}
    for r in st_rows:
        up = f(r.get("breadth_up_ratio"))
        d_key = str(r["trade_date"])[:10]
        s_row = struct_map.get(d_key)
        d = compute_day_strength({
            "limit_up_count": (i(s_row["limit_up_count"]) if s_row
                               else i(r.get("limit_up_count"))),
            "new_first_board": (i(s_row["new_first_board"]) if s_row
                                else i(r.get("new_first_board"))),
            "lianban_count": (i(s_row["lianban_count"]) if s_row
                              else i(r.get("lianban_count"))),
            "highest_board": (i(s_row["highest_board"]) if s_row
                              else i(r.get("highest_board"))),
            "prev_limit_up_count": (i(s_row["prev_limit_up_count"]) if s_row
                                    else 0),
            "breadth_up_pct": None if up is None else up * 100,
        })
        ds[d_key] = d

    points = []
    b1_main = b1_main_enabled()
    for c in cards:
        d = str(c["trade_date"])[:10]
        u = rot.get(d) or {}
        s = ds.get(d) or {}
        st_row = st_map.get(d) or {}
        b_up = f(st_row.get("breadth_up_ratio"))
        b_ma = f(st_row.get("breadth_ma20_ratio"))
        amt = f(st_row.get("amount_ratio"))
        ds_sig = dsig.get(d) or {}
        ds_main = ds_sig.get("q5b_rule_day_strength") or {}
        ds_bq = ds_sig.get("q5b_burst_quality") or {}
        tier = ds_main.get("value_text") or s.get("tier")
        if b1_main:
            stage_v = c.get("structure")
            stage_label_v = _b1_text(c.get("current_state_b1"))
            stage_days_v = i(c.get("state_b1_days"))
            start_next3_v = f(c.get("q3b_b1"))
            start_next3_status_v = "validated"
            ebb_10d_v = f(c.get("q4b_b1"))
            ebb_10d_status_v = "validated"
            burst_3d_v = f(c.get("q5c_b1"))
            burst_3d_status_v = "experimental"
        else:
            stage_v = c.get("current_stage")
            # 11 档: current_stage 存的是英文键, 中文名要从 stage_hmm 的表取;
            # 6 档仍走 STAGE_LABELS(表里有"未判断"兜底)。
            stage_label_v = (HMM_LABELS.get(str(stage_v), stage_v) if HMM_MAIN
                             else STAGE_LABELS.get(str(stage_v), stage_v))
            stage_days_v = i(c.get("stage_days"))
            start_next3_v = f(c.get("p_start_next3_primary"))
            start_next3_status_v = c.get("start_next3_status")
            ebb_10d_v = f(c.get("p_ebb_10d_primary"))
            ebb_10d_status_v = c.get("ebb10_status")
            burst_3d_v = f(c.get("p_burst_3d"))
            burst_3d_status_v = c.get("burst_3d_status")
        points.append({
            "date": d,
            "stage": stage_v,
            "stage_label": stage_label_v,
            # 状态条/热力图按这个 class 上色; 11 档每档一个, 6 档沿用 stage-xxx
            "stage_class": (f"stage-{stage_v}"
                            if HMM_MAIN and str(stage_v) in HMM_LABELS
                            else (None if HMM_MAIN else f"stage-{stage_v}")),
            "stage_days": stage_days_v,
            "state_b1": c.get("current_state_b1") if b1_main else None,
            "state_b1_label": (_b1_text(c.get("current_state_b1"))
                               if b1_main else None),
            "state_b1_pending": (_b1_text(c.get("state_b1_pending"))
                                 if b1_main else None),
            "state_b1_days": (i(c.get("state_b1_days"))
                              if b1_main else None),
            "structure": c.get("structure") if b1_main else None,
            "trend_band": c.get("trend_band") if b1_main else None,
            "trend_dir": c.get("trend_dir") if b1_main else None,
            "start_now": f(c.get("p_start_now")),
            "start_next3": f(c.get("p_start_next3")),
            # 主口径轨道: 页面画图读这两个字段, 旧字段保留供对照
            "start_now_primary": f(c.get("p_start_now_primary")),
            "start_next3_primary": start_next3_v,
            "start_next3_status": start_next3_status_v,
            "start_state": c.get("start_state"),
            "climax_next3": f(c.get("p_climax_next3")),
            "ebb_10d": ebb_10d_v,
            "ebb_10d_p5": f(c.get("p_ebb_10d")),
            "ebb_10d_status": ebb_10d_status_v,
            "ebb_20d": f(c.get("p_ebb_20d")),
            "drawdown_5d": f(c.get("p_drawdown_5d")),
            "drawdown_5d_status": c.get("drawdown_5d_status"),
            "burst_3d": burst_3d_v,
            "burst_3d_status": burst_3d_status_v,
            "ignite_3d": f(c.get("p_ignite_3d")),
            "ignite_3d_status": c.get("ignite_3d_status"),
            "strength_pct": f(c.get("strength_pct")),
            "unified_score": f(u.get("unified_score")),
            "unified_rank": i(u.get("unified_rank")),
            "day_strength": (f(ds_main.get("value"))
                             if ds_main.get("value") is not None
                             else s.get("score")),
            "day_strength_tier": tier,
            "day_strength_label": (TIER_LABELS.get(str(tier), "-")
                                   if tier else s.get("label")),
            "burst_quality": f(ds_bq.get("value")),
            "burst_quality_label": ds_bq.get("value_text"),
            # 广度/拥挤/成交占比: 走势区与风险输入展示, 缺值为空不造点
            "breadth_up_pct": None if b_up is None else round(b_up * 100, 2),
            "breadth_ma20_pct": None if b_ma is None else round(b_ma * 100, 2),
            "crowding_pct": f(st_row.get("crowding_pct")),
            "amount_ratio_pct": None if amt is None else round(amt * 100, 3),
            "events": list(dict.fromkeys(events.get(d, []))),
        })

    return {
        "ok": True,
        "code": entity_key,
        "name": str(cards[-1]["concept_name"] or entity_key),
        "days": len(points),
        "date_from": start,
        "date_to": end,
        "points": points,
        "meta": _track_meta(),
    }
