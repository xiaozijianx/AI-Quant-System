# -*- coding: utf-8 -*-
"""状态卡读取层: 概览列表与详情抽屉的数据组装(P1-7 从 state_card 抽出)。

只读, 不参与 compute_day; 依赖 execute_query / 卡片表名 / 11 档词表 / 标签代次。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from services.rotation.rotation_core import execute_query
from services.rotation_state.stage_vocab import STAGE_LADDER as HMM_LADDER
from services.rotation_state.stage_vocab import label_of as _vocab_label
from services.rotation_state.tag_era import era_of as _tag_era_of
from services.rotation_state.versions import MAIN as STATE_VERSION

from .card_store import OUT_TABLE


def _label(stage: Any) -> Any:
    """档名 -> 中文标签; 未知档原样返回。"""
    if not stage:
        return stage
    return _vocab_label(str(stage))


def load_overview_lists(date: str, limit: int = 8) -> Dict[str, Any]:
    """概览页: 疑似启动 + 高潮风险; 只读状态卡."""
    struct_rows = execute_query(
        """
        SELECT entity_code, value FROM rotation_signal_daily
        WHERE trade_date = %s AND signal_key = 'q3b_evidence_3d'
          AND status <> 'unavailable'
        """, (date,))
    struct_map = {str(r["entity_code"]): float(r["value"])
                  for r in struct_rows if r.get("value") is not None}

    def _items(where: str, order: str):
        rows = execute_query(
            f"""
            SELECT concept_code, concept_name, current_stage, stage_days,
                   p_start_now, p_start_next3, start_state, start_status,
                   p_start_now_primary, p_start_next3_primary, start_next3_status,
                   p_climax_next3, climax_level, p_ebb_10d,
                   p_ebb_10d_primary, ebb10_status, p_ebb_20d,
                   p_drawdown_5d, drawdown_5d_status,
                   p_burst_3d, burst_3d_status, p_ignite_3d, ignite_3d_status,
                   next3_status, summary_text
            FROM {OUT_TABLE}
            WHERE trade_date = %s AND {where}
            ORDER BY {order} DESC NULLS LAST LIMIT %s
            """, (date, limit))
        out = []
        for r in rows:
            stage = r.get("current_stage")
            out.append({
                "concept_code": str(r["concept_code"]),
                "concept_name": r.get("concept_name"),
                "current_stage": stage,
                "stage_label": _label(stage),
                "stage_days": r.get("stage_days"),
                "tag_era": _tag_era_of(r.get("trade_date") or date),
                "p_start_now": None if r.get("p_start_now") is None else float(r["p_start_now"]),
                "p_start_next3": None if r.get("p_start_next3") is None else float(r["p_start_next3"]),
                "p_start_now_primary": (None if r.get("p_start_now_primary") is None
                                        else float(r["p_start_now_primary"])),
                "p_start_next3_primary": (None if r.get("p_start_next3_primary") is None
                                          else float(r["p_start_next3_primary"])),
                "start_next3_status": r.get("start_next3_status"),
                "start_state": r.get("start_state"),
                "start_status": r.get("start_status"),
                "p_climax_next3": None if r.get("p_climax_next3") is None else float(r["p_climax_next3"]),
                "climax_level": r.get("climax_level"),
                "p_ebb_10d": None if r.get("p_ebb_10d") is None else float(r["p_ebb_10d"]),
                "p_ebb_10d_primary": (None if r.get("p_ebb_10d_primary") is None
                                      else float(r["p_ebb_10d_primary"])),
                "ebb_10d_status": r.get("ebb10_status"),
                "p_ebb_20d": None if r.get("p_ebb_20d") is None else float(r["p_ebb_20d"]),
                "p_drawdown_5d": (None if r.get("p_drawdown_5d") is None
                                  else float(r["p_drawdown_5d"])),
                "drawdown_5d_status": r.get("drawdown_5d_status"),
                "p_burst_3d": (None if r.get("p_burst_3d") is None
                               else float(r["p_burst_3d"])),
                "burst_3d_status": r.get("burst_3d_status"),
                "p_ignite_3d": (None if r.get("p_ignite_3d") is None
                                else float(r["p_ignite_3d"])),
                "ignite_3d_status": r.get("ignite_3d_status"),
                "next3_status": r.get("next3_status"),
                "summary_text": r.get("summary_text"),
                # P5: Q3b 结构证据徽标 (ice 阶段 shadow)
                "struct_evidence": struct_map.get(str(r["concept_code"])),
            })
        return out

    start_counts = {str(r["start_state"]): int(r["n"]) for r in execute_query(
        f"SELECT start_state, COUNT(*) AS n FROM {OUT_TABLE} "
        "WHERE trade_date = %s GROUP BY 1", (date,))}
    climax_counts = {str(r["climax_level"]): int(r["n"]) for r in execute_query(
        f"SELECT climax_level, COUNT(*) AS n FROM {OUT_TABLE} "
        "WHERE trade_date = %s GROUP BY 1", (date,))}
    # 变化视图并入 Q1: 相邻交易日阶段迁移 + 形态 (正常/跳级/反复), 不单独成问题域
    # 11 档口径下用状态角色里的强弱序, 否则所有迁移都会落到 "unknown"(6 档序里查不到 11 档键)。
    LIFECYCLE = (tuple(HMM_LADDER))

    def _change_kind(prev: str, cur: str, back5: str) -> str:
        if prev not in LIFECYCLE or cur not in LIFECYCLE:
            return "unknown"
        if back5 == cur:
            return "repeat"
        n = len(LIFECYCLE)
        step = (LIFECYCLE.index(cur) - LIFECYCLE.index(prev)) % n
        # 最小环形距离: 退潮到冰点算 1 级, 退潮到分歧的回退也算 1 级
        gap = min(step, n - step)
        return "normal" if gap == 1 else "jump"

    stage_changes_all = []
    for r in execute_query(
            f"""
            WITH cur AS (
                SELECT entity_key AS concept_code, entity_name, stage, stage_days
                FROM trade_rotation_state_stage_v2
                WHERE state_version = '{STATE_VERSION}' AND entity_type = 'concept'
                  AND trade_date = %s
            ), prev AS (
                SELECT entity_key AS concept_code, stage
                FROM trade_rotation_state_stage_v2
                WHERE state_version = '{STATE_VERSION}' AND entity_type = 'concept'
                  AND trade_date = (
                    SELECT MAX(trade_date) FROM trade_rotation_state_stage_v2
                    WHERE state_version = '{STATE_VERSION}' AND entity_type = 'concept'
                      AND trade_date < %s
                )
            ), d5 AS (
                SELECT entity_key AS concept_code, stage
                FROM trade_rotation_state_stage_v2
                WHERE state_version = '{STATE_VERSION}' AND entity_type = 'concept'
                  AND trade_date = (
                    SELECT trade_date FROM (
                        SELECT DISTINCT trade_date FROM trade_rotation_state_stage_v2
                        WHERE state_version = '{STATE_VERSION}' AND entity_type = 'concept'
                          AND trade_date < %s
                        ORDER BY trade_date DESC OFFSET 4 LIMIT 1
                    ) t
                )
            )
            SELECT c.concept_code, c.entity_name AS concept_name,
                   p.stage AS prev_stage, c.stage AS stage, c.stage_days,
                   d5.stage AS stage_5d
            FROM cur c
            JOIN prev p ON p.concept_code = c.concept_code
            LEFT JOIN d5 ON d5.concept_code = c.concept_code
            WHERE c.stage IS DISTINCT FROM p.stage
            ORDER BY c.stage_days ASC
            """, (date, date, date)):
        prev_stage = r.get("prev_stage")
        stage = r.get("stage")
        stage_changes_all.append({
            "concept_code": str(r["concept_code"]),
            "concept_name": r.get("concept_name"),
            "prev_stage": prev_stage,
            "prev_stage_label": _label(prev_stage),
            "stage": stage,
            "stage_label": _label(stage),
            "stage_days": r.get("stage_days"),
            "change_kind": _change_kind(str(prev_stage), str(stage),
                                        str(r.get("stage_5d"))),
        })
    stage_changes = stage_changes_all[:limit]
    # 主表"今日变化"列需要全量变化映射, 卡片仍只展示最近 8 条
    change_map = {c["concept_code"]: c for c in stage_changes_all}
    # P5: Q3b 成员 = 未处于"已在向上动"的档位的 n3 Top; 结构证据作为徽标
    suspected_start = _items(
        "p_start_next3_primary IS NOT NULL "
        "AND current_stage NOT IN ('low_start','low_shift','mid_limit',"
        "'advance','high_stall','high_spike','climax','high_flat')",
        "p_start_next3_primary")
    next3_forward = _items("p_start_next3_primary IS NOT NULL",
                           "p_start_next3_primary")
    ebb_risk_10d = _items("p_ebb_10d_primary IS NOT NULL",
                          "p_ebb_10d_primary")
    return {
        "suspected_start": suspected_start,
        "climax_risk": _items("climax_level IN ('high','mid')", "p_climax_next3"),
        # Q2 上行分支: 按发酵与推进两类概率取高者排序, 保证列表非空
        "next3_forward": next3_forward,
        # Q4b / Q4c: 退潮 3 日(主口径) 与回撤 20 日各取 Top, 不做阈值过滤
        "ebb_risk_10d": ebb_risk_10d,
        "ebb_risk_20d": _items("p_ebb_20d IS NOT NULL", "p_ebb_20d"),
        "stage_changes": stage_changes,
        "change_map": change_map,
        "start_counts": start_counts,
        "climax_counts": climax_counts,
    }


def load_state_card(date: str, top_n: int = 20) -> Dict[str, Any]:
    rows = execute_query(
        f"SELECT * FROM {OUT_TABLE} WHERE trade_date = %s "
        "ORDER BY strength_pct DESC NULLS LAST LIMIT %s", (date, top_n))
    if not rows:
        return {"ok": False, "date": date, "message": "当日无状态卡"}
    # Q4b 佐证: 阶段 x 天数基线, 供状态卡表格与主口径并列展示
    rule_rows = execute_query(
        "SELECT entity_code, value FROM rotation_signal_daily "
        "WHERE signal_key = 'q4b_rule_ebb' AND trade_date = %s", (date,))
    rule_map = {str(x["entity_code"]): (None if x["value"] is None
                                        else float(x["value"]))
                for x in rule_rows}
    from services.rotation_state.q7x import in_sample as _q7x_in_sample
    items = []
    for r in rows:
        items.append({
            "concept_code": str(r["concept_code"]),
            "concept_name": r.get("concept_name"),
            "current_stage": r.get("current_stage"),
            "stage_label": _label(r.get("current_stage")),
            "stage_days": r.get("stage_days"),
            "stage_confidence": (None if r.get("stage_confidence") is None
                                 else float(r["stage_confidence"])),
            "p_start_now": None if r.get("p_start_now") is None else float(r["p_start_now"]),
            "p_start_next3": None if r.get("p_start_next3") is None else float(r["p_start_next3"]),
            "start_state": r.get("start_state"),
            "start_status": r.get("start_status"),
            "start_evidence": r.get("start_evidence"),
            "stage_ebb_3d": (r.get("start_evidence") or {}).get("stage_ebb_3d"),
            "stage_ferment_3d": (r.get("start_evidence") or {}).get("stage_ferment_3d"),
            "p_climax_next3": None if r.get("p_climax_next3") is None else float(r["p_climax_next3"]),
            "climax_level": r.get("climax_level"),
            "p_ebb_10d": None if r.get("p_ebb_10d") is None else float(r["p_ebb_10d"]),
            "p_ebb_10d_primary": (None if r.get("p_ebb_10d_primary") is None
                                  else float(r["p_ebb_10d_primary"])),
            "ebb_rule_3d": rule_map.get(str(r["concept_code"])),
            # Q7 截面增量影子(2026-11-29): 描述层, 不预测涨跌
            "up10_xsec": (None if r.get("p_up10_xsec") is None
                          else float(r["p_up10_xsec"])),
            "up10_xsec_in_sample": (None if r.get("p_up10_xsec") is None
                                    else _q7x_in_sample(date)),
            "p_ebb_20d": None if r.get("p_ebb_20d") is None else float(r["p_ebb_20d"]),
            "break_risk": None if r.get("break_risk") is None else float(r["break_risk"]),
            "risk_status": r.get("risk_status"),
            "p_opportunity_5d": (None if r.get("p_opportunity_5d") is None
                                 else float(r["p_opportunity_5d"])),
            "opportunity_status": r.get("opportunity_status"),
            "strength_pct": None if r.get("strength_pct") is None else float(r["strength_pct"]),
            "summary_text": r.get("summary_text"),
            "state_status": r.get("state_status"),
            "next1_status": r.get("next1_status"),
            "next3_status": r.get("next3_status"),
        })
    note = ("11 档状态(HMM)是唯一口径: 状态/天数取 stage_v2, 概率取状态卡 jsonb; "
            "模型列为 n1/n3 状态预测")
    # Q7 截面分 vs 档位结构分: 同档位的"档位迁移概率"是常数, 截面模型在档位内还能排序。
    # 差值 >= +0.15 记"截面强于档位", <= -0.15 记"截面弱于档位", 让分歧一眼可见。
    try:
        from services.rotation_state.signals import hmm_up10 as _up10_src
        _up10_map = {str(k): round(float(v), 4) for k, v in _up10_src().items()}
    except Exception:
        _up10_map = {}
    for it in items:
        base = _up10_map.get(str(it.get("current_stage") or ""))
        it["up10_stage"] = base
        x = it.get("up10_xsec")
        it["up10_gap"] = (round(float(x) - base, 4)
                          if (base is not None and x is not None) else None)
    # 档内分位按"当日全部概念"算, 不能只在这 20 行里比(接口默认只回前 20 条)
    try:
        from services.rotation_hub.gap import rank_within_stage
        day_rows = execute_query(
            "SELECT concept_code, current_state_hmm AS current_stage, p_up10_xsec AS up10_xsec "
            "FROM rotation_state_card_daily WHERE trade_date = %s "
            "AND p_up10_xsec IS NOT NULL", (date,))
        rank_within_stage(day_rows)
        _peer = {r["concept_code"]: r for r in day_rows}
        for it in items:
            peer = _peer.get(it.get("concept_code"))
            it["up10_rank_in_stage"] = peer.get("up10_rank_in_stage") if peer else None
            it["up10_flag"] = peer.get("up10_flag") if peer else None
    except Exception:
        pass
    return {"ok": True, "date": date, "rows": len(items), "items": items,
            "note": note}
