# -*- coding: utf-8 -*-
"""compute_day 的取数与上下文构建(自 state_card 拆出, 行为不变)。

职责:
  1. `_load_parts(date)`: 一次取齐当日需要的所有子表(状态/事件/证据/结构/强度);
  2. `build_context(...)`: 把这些原始表整理成主循环要用的映射(dict/DataFrame),
     以 `CardContext` 显式返回, 替代原先散落在 compute_day 前半段的局部变量。

只做搬迁, 不改任何口径与计算。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Optional

import pandas as pd

from services.rotation.rotation_core import execute_query
from services.rotation.table_router import state_table
from services.rotation_eval.drawdown_prior import build_many as build_dd_prior
from services.rotation_state.state_roles import prob_sum
from services.rotation_state.versions import HMM_VERSION, MAIN as STATE_VERSION

from .card_config import CARD_EVENT_VERSION, CARD_START_EVENTS, P5_VERSIONS
from .day_strength import compute_panel as compute_day_panel
from .day_strength import covered as day_strength_covered
from .precompute import _prior
from .structure import load_day as load_structure_day


def _load_parts(date: str) -> Dict[str, Any]:
    # 0 阶段接线: 阶段与证据读 state_v2(v4), 结构数据(涨停/广度/换手)仍取 v3;
    # 两表按日期+概念左连接, v4 缺失日回落到 v3 并在 evidence 标注
    state = execute_query(
        f"""
        SELECT s.entity_key AS concept_code, s.entity_name,
               COALESCE(v.stage, s.stage) AS stage,
               COALESCE(v.stage_days, s.stage_days) AS stage_days,
               -- 主口径切到 11 档时, 六档生命周期值单独留一列供对照/回滚
               s.stage AS stage_six, s.stage_days AS stage_days_six,
               s.confidence, s.breadth_coverage, s.sentiment_score, s.crowding_pct,
               s.limit_up_count, s.new_first_board, s.lianban_count, s.highest_board,
               s.breadth_up_ratio, s.turnover_pct, s.inputs, s.data_quality,
               s.risk_flags,
               v.evidence AS v2_evidence,
               -- 11 档下 v.evidence 是 HMM 证据(没有 v5_s/accel_s), 但 Q3a 的截面
               -- 启动分仍需要这两列, 所以额外取一份 state_v2 的证据做兜底(v2 每日
               -- 仍在算, 只是不再是主口径)。六档口径下两者相同。
               v2e.evidence AS v2_evidence_aux,
               (v.stage IS NOT NULL) AS has_v2
        FROM {state_table()} s
        LEFT JOIN trade_rotation_state_stage_v2 v
          ON v.trade_date = s.trade_date AND v.entity_key = s.entity_key
         AND v.state_version = '{STATE_VERSION}' AND v.entity_type = 'concept'
        LEFT JOIN trade_rotation_state_stage_v2 v2e
          ON v2e.trade_date = s.trade_date AND v2e.entity_key = s.entity_key
         AND v2e.state_version = 'state_v2' AND v2e.entity_type = 'concept'
        WHERE s.trade_date = %s AND s.entity_type = 'concept'
        """, (date,))
    scores = execute_query(
        """
        SELECT concept_code, strength_pct, strength_status,
               opportunity_pct, opportunity_status, opportunity_source,
               risk_pct, risk_status, decision_tag
        FROM rotation_score_daily WHERE trade_date = %s
        """, (date,))
    ignition = execute_query(
        """
        SELECT concept_code, tier, core_ret5, first_n, board_n
        FROM rotation_ignition_observation WHERE trade_date = %s
        """, (date,))
    start_sig = execute_query(
        """
        SELECT DISTINCT ON (entity_key) entity_key AS concept_code, score
        FROM rotation_ml_signal_daily
        WHERE trade_date = %s AND signal_type = 'start'
        ORDER BY entity_key, created_at DESC
        """, (date,))
    stage_sig = execute_query(
        """
        SELECT DISTINCT ON (entity_key, signal_type)
               entity_key AS concept_code, signal_type, score
        FROM rotation_ml_signal_daily
        WHERE trade_date = %s AND signal_type IN ('stage_ebb', 'stage_ferment')
        ORDER BY entity_key, signal_type, created_at DESC
        """, (date,))
    p5 = execute_query(
        """
        SELECT concept_code, horizon, p_ebb
        FROM rotation_prediction_daily
        WHERE trade_date = %s AND model_version = ANY(%s)
        """, (date, list(P5_VERSIONS)))
    e1 = execute_query(
        """
        SELECT concept_code, event_type FROM rotation_event_label
        WHERE trade_date = %s AND event_version = %s
          AND event_type = ANY(%s)
        """, (date, CARD_EVENT_VERSION, list(CARD_START_EVENTS)))
    # 当日全部事件 (当前口径), 供 Q1/Q2/Q3b/Q4b/Q4c/Q5b/Q9 的事件格使用
    events = execute_query(
        """
        SELECT concept_code, event_type
        FROM rotation_event_label
        WHERE trade_date = %s AND event_version = %s
        """, (date, CARD_EVENT_VERSION))
    # Q3a 佐证: E4, 与主口径 E1 同源, 目标中位分歧
    e4 = execute_query(
        """
        SELECT concept_code FROM rotation_event_label
        WHERE trade_date = %s AND event_version = %s AND event_type = 'E4'
        """, (date, CARD_EVENT_VERSION))
    return {"state": state, "scores": scores, "ignition": ignition,
            "start": start_sig, "stage": stage_sig, "p5": p5, "e1": e1,
            "events": events, "e4": e4}



@dataclass
class CardContext:
    """主循环所需的 24 个映射/数据框, 字段名与原局部变量一一对应。"""

    parts: Any
    dd_prior: Any
    ds_map: Any
    ds_ok: Any
    ds_rank: Any
    ds_scores: Any
    e1_codes: Any
    e1_names: Any
    e4_codes: Any
    event_map: Any
    ig_map: Any
    ignition_codes: Any
    p5_map: Any
    ppos_map: Any
    probs1: Any
    probs3: Any
    q4a_map: Any
    q5c_climax_rank: Any
    q5c_struct_map: Any
    rows: Any
    score_map: Any
    stage_map: Any
    start_map: Any
    state: Any


def build_context(date: str, prior: Dict[str, Any], model1: Any, model3: Any) -> CardContext:
    """取数并整理成映射。入参与原 compute_day 前半段一致。"""
    parts = _load_parts(date)
    # Q4c 长视野退潮先验: P5 缺失时用同口径历史回撤频率兜底, 不再用规则风险分位冒充概率
    dd_prior = build_dd_prior(date).get("prior") or {}
    state = pd.DataFrame.from_records(parts["state"])
    if state.empty:
        return []
    state["concept_code"] = state["concept_code"].astype(str)
    # 阶段列已由 _load_parts 的 COALESCE 取到主口径(11 档时是 hmm11);
    # 六档生命周期值在 stage_six 列, 默认口径下与 stage 相同。
    scores = pd.DataFrame.from_records(parts["scores"])
    if not scores.empty:
        scores["concept_code"] = scores["concept_code"].astype(str)
    ig = pd.DataFrame.from_records(parts["ignition"])
    if not ig.empty:
        ig["concept_code"] = ig["concept_code"].astype(str)
    start = pd.DataFrame.from_records(parts["start"])
    if not start.empty:
        start["concept_code"] = start["concept_code"].astype(str)
    stage_sig = pd.DataFrame.from_records(parts["stage"])
    if not stage_sig.empty:
        stage_sig["concept_code"] = stage_sig["concept_code"].astype(str)
    p5 = pd.DataFrame.from_records(parts["p5"])
    if not p5.empty:
        p5["concept_code"] = p5["concept_code"].astype(str)
    e1_codes = {str(r["concept_code"]) for r in parts["e1"]}
    # 11 档下 E1/E5 都算当期启动, 记下具体命中的是哪一个, 写进 evidence
    e1_names: Dict[str, set] = {}
    for r in parts["e1"]:
        e1_names.setdefault(str(r["concept_code"]), set()).add(str(r["event_type"]))
    e4_codes = {str(r["concept_code"]) for r in parts["e4"]}
    # Q3a 位置口径: 取 state_v2 的 ppos, 供位置分级与点火启动型使用
    ppos_map: Dict[str, float] = {}
    for r in parts["state"]:
        ev = r.get("v2_evidence") or {}
        p = ev.get("ppos") if isinstance(ev, dict) else None
        if p is not None:
            ppos_map[str(r["concept_code"])] = float(p)
    # 事件格共用: 当日全部事件类型
    event_map: Dict[str, set] = {}
    for r in parts["events"]:
        event_map.setdefault(str(r["concept_code"]), set()).add(str(r["event_type"]))
    # B1 复合状态与模型预测: 与 v2 字段并存, 页面按开关选择主口径
    # Q5b 覆盖判断: 结构表按 E(t) 重建, 覆盖全部交易日; 缺数据日不判档
    struct_day = load_structure_day(date)
    ds_ok = bool(struct_day) or day_strength_covered(date)
    # Q5b 当日档位: 绝对阈值 + 断板/休眠 + 点火强化, 全市场批量计算
    # 结构缺失的旧日期回落到状态表字段, 保持重建前的口径
    prev_lu_map: Dict[str, int] = {}
    if not struct_day:
        prev_lu_rows = execute_query(
            f"""
            SELECT entity_key AS concept_code, limit_up_count
            FROM {state_table()}
            WHERE entity_type = 'concept' AND trade_date = (
                SELECT MAX(trade_date) FROM {state_table()}
                WHERE entity_type = 'concept' AND trade_date < %s)
            """, (date,))
        prev_lu_map = {str(r["concept_code"]):
                       (0 if r["limit_up_count"] is None
                        else int(r["limit_up_count"]))
                       for r in prev_lu_rows}
    ignition_codes = {str(r["concept_code"]) for r in parts["ignition"]}
    state["turn_rank"] = pd.to_numeric(
        state.get("turnover_pct"), errors="coerce").rank(pct=True)
    ds_input = []
    for r in state.itertuples():
        code_r = str(r.concept_code)
        s_row = struct_day.get(code_r)
        ds_input.append({
            "concept_code": code_r,
            "limit_up_count": (s_row["limit_up_count"] if s_row else
                               (0 if pd.isna(r.limit_up_count)
                                else int(r.limit_up_count))),
            "new_first_board": (s_row["new_first_board"] if s_row else
                                (0 if pd.isna(r.new_first_board)
                                 else int(r.new_first_board))),
            "lianban_count": (s_row["lianban_count"] if s_row else
                              (0 if pd.isna(r.lianban_count)
                               else int(r.lianban_count))),
            "highest_board": (s_row["highest_board"] if s_row else
                              (0 if pd.isna(r.highest_board)
                               else int(r.highest_board))),
            "breadth_up_pct": (None if pd.isna(r.breadth_up_ratio)
                               else float(r.breadth_up_ratio) * 100),
            "prev_limit_up_count": (s_row["prev_limit_up_count"] if s_row
                                    else prev_lu_map.get(code_r, 0)),
            "volume_confirm": bool(pd.notna(r.turn_rank) and r.turn_rank >= 0.7),
        })
    ds_panel = compute_day_panel(ds_input, ignition_codes) if ds_ok else []
    ds_map = {row["concept_code"]: d
              for row, d in zip(ds_input, ds_panel)}
    ds_scores = {k: float(v["score"]) for k, v in ds_map.items()}
    ds_rank = (pd.Series(ds_scores).rank(pct=True).to_dict() if ds_scores else {})
    start_map = (start.set_index("concept_code")["score"].to_dict()
                 if not start.empty else {})
    stage_map = {}
    if not stage_sig.empty:
        for r in stage_sig.itertuples():
            stage_map[(str(r.concept_code), str(r.signal_type))] = float(r.score)
    # Q4a 当期风险 v2 (影子): 换手 0.65 + 拥挤 0.35 的当日截面分位。
    # 行体检(2026-11-12): 旧风险分五要素只有拥挤度有效; 换手率单因子对未来
    # 5 日最大回撤 AUC 0.607, 组合后 0.610(后半段 0.679), 优于旧口径 0.579;
    # 位置、断板率、热度均无增量, 不再进入风险分。
    q4a_turn_rank = state["turn_rank"]
    q4a_crowd_rank = pd.to_numeric(
        state.get("crowding_pct"), errors="coerce").rank(pct=True)
    q4a_v2 = 0.65 * q4a_turn_rank.fillna(0.5) + 0.35 * q4a_crowd_rank.fillna(0.5)
    q4a_map = {str(k): float(v) for k, v in
               zip(state["concept_code"].astype(str), q4a_v2)}
    ig_map = {str(r.concept_code): r for r in ig.itertuples()} if not ig.empty else {}
    p5_map = {}
    if not p5.empty:
        for r in p5.itertuples():
            p5_map[(str(r.concept_code), int(r.horizon))] = float(r.p_ebb)
    score_map = (scores.set_index("concept_code").to_dict("index")
                 if not scores.empty else {})
    probs1 = ((model1 or {}).get("probs") or {}).get(date, {}) \
        if (model1 or {}).get("ok") else {}
    probs3 = ((model3 or {}).get("probs") or {}).get(date, {}) \
        if (model3 or {}).get("ok") else {}

    # Q5c 佐证分档: 当日 Q2 高潮概率的截面三分位, 与历史校准同口径
    q5c_climax: Dict[str, float] = {}
    for r in state.itertuples():
        code_c = str(r.concept_code)
        st_c = str(r.stage)
        d_c = None if pd.isna(r.stage_days) else int(r.stage_days)
        p3_c = probs3.get(code_c) or _prior(prior, st_c, d_c, 3)
        q5c_climax[code_c] = prob_sum(p3_c, "climax")
    q5c_climax_rank = (pd.Series(q5c_climax).rank(pct=True).to_dict()
                       if q5c_climax else {})
    # P2 结构证据: V2 校准输入; 只对 advance/diverge 生效
    struct_rows = execute_query(
        """
        SELECT entity_code, value FROM rotation_signal_daily
        WHERE trade_date = %s AND signal_key = 'q5c_struct_3d'
        """, (date,))
    q5c_struct_map = {str(r["entity_code"]): float(r["value"])
                      for r in struct_rows if r.get("value") is not None}

    rows: List[Dict[str, Any]] = []
    _ctx = locals()
    return CardContext(
        parts=_ctx['parts'],
        dd_prior=_ctx['dd_prior'],
        ds_map=_ctx['ds_map'],
        ds_ok=_ctx['ds_ok'],
        ds_rank=_ctx['ds_rank'],
        ds_scores=_ctx['ds_scores'],
        e1_codes=_ctx['e1_codes'],
        e1_names=_ctx['e1_names'],
        e4_codes=_ctx['e4_codes'],
        event_map=_ctx['event_map'],
        ig_map=_ctx['ig_map'],
        ignition_codes=_ctx['ignition_codes'],
        p5_map=_ctx['p5_map'],
        ppos_map=_ctx['ppos_map'],
        probs1=_ctx['probs1'],
        probs3=_ctx['probs3'],
        q4a_map=_ctx['q4a_map'],
        q5c_climax_rank=_ctx['q5c_climax_rank'],
        q5c_struct_map=_ctx['q5c_struct_map'],
        rows=_ctx['rows'],
        score_map=_ctx['score_map'],
        stage_map=_ctx['stage_map'],
        start_map=_ctx['start_map'],
        state=_ctx['state'],
    )
