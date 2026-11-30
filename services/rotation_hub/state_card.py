# -*- coding: utf-8 -*-
"""R5.1 状态卡: 每个概念每天都必须有状态、概率与证据.

本模块只聚合已有资产, 不替代三轴、事件、P5/B4 或 v3 状态:
- 当前状态来自 v3 状态表;
- 次日/3 日分布来自历史转移先验 (R5.2 模型未上线前的 fallback);
- 启动概率来自 E1 / T1-T2 / 启动模型 / 转移先验;
- 退潮概率来自 P5 shadow, 高潮/断板来自 M8 规则分量;
- 机会/强度来自 rotation_score_daily.

输出核心字段不为空; 低置信度用 heuristic / stale / no_evidence 标记。
"""
from __future__ import annotations

import json
import os
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from psycopg2.extras import Json, execute_values

from services.rotation.rotation_core import (
    concept_index_table,
    execute_query,
    get_connection,
)
from services.rotation.table_router import state_table
from services.rotation_eval.drawdown_prior import (
    build_many as build_dd_prior,
    lookup as dd_lookup,
)
from services.rotation_state import q4b_calib
from services.rotation_state import stage_vocab as V
from services.rotation_state.state_roles import (
    HMM_LADDER, ebb_prob, in_role, prob_sum, start_prob,
)
from services.rotation_state.state_roles import opp_gate_sources as _opp_gate_sources
# 旧接口 re-export: HMM 影子通道同步函数已独立到 card_hmm.py
from .card_hmm import backfill_hmm_card, sync_hmm_card, sync_q2_hmm  # noqa: F401
from services.rotation_state.state_roles import opp_watch_sources as _opp_watch_sources
from services.rotation_state.versions import HMM_VERSION, MAIN as STATE_VERSION
from services.rotation_state.tag_era import era_of as _tag_era_of
# Q1 的事件佐证在 11 档下要用"事件靶子表"把事件翻译成档位(6 档时是写死的发酵/退潮)
from services.rotation_eval.eval_scope import event_target  # noqa: E402

from .day_strength import compute as compute_day_strength
from .day_strength import compute_panel as compute_day_panel
from .day_strength import covered as day_strength_covered
from .structure import load_day as load_structure_day
from .structure import load_panel as load_structure_panel

# 11 档词表统一取自 services.rotation_state.stage_vocab（2026-11-30 P0）。
HMM_LABELS = V.STAGE_LABELS
HMM_KEYS = V.STAGE_KEYS
# 6 个定宽历史列（p_next1_*/p_next3_*）的档名。
# 11 档分布就是唯一口径; 旧定宽列(六档)已在 P3 从表结构删除。
# 决策与页面一律读 p_next1_hmm / p_next3_hmm 的 jsonb。
STAGES = ("advance", "climax", "diverge", "ebb", "ferment", "ice")  # 仅为常量表兼容, 不参与计算
P5_VERSIONS = ("ebb_v20261105_v3_10", "ebb_v20261105_v3_20")

from .precompute import (  # noqa: F401  (旧接口 re-export: 常量+先验/回撤/爆发序列)
    Q4C_HORIZON,
    Q4C_THRESHOLD,
    Q4C_BINS,
    Q4C_WARMUP_DAYS,
    Q4C_MIN_SAMPLE,
    Q4C_VOL_W,
    Q4C_CROWD_W,
    Q4C_VOL_BUCKETS,
    Q4C_VOL_BUFFER_DAYS,
    Q4C_TIE_W,
    Q4C_STAGE_RATE_HMM,
    Q4C_STAGE_RATE_HMM_FALLBACK,
    Q5C_HORIZON,
    Q5C_MIN_SAMPLE,
    Q5C_STRUCT_RATES,
    Q5C_TIE_W,
    Q5C_STAGE_BUCKETS,
    Q5C_STAGE_BUCKETS_HMM,
    Q5C_TIER_GROUPS,
    Q5C_IGNITE_TIERS,
    build_prior,
    _accumulate,
    build_prior_series,
    _prior,
    _ebb_prior,
    _q4c_bin,
    _q4c_vol_buckets,
    build_q4c_series,
    _q5c_stage_bucket,
    _q5c_tier_group,
    _q5c_days_bucket,
    build_q5c_series,
    _q4c_stage_rate,
)
from .card_post import Q7_WEIGHTS, post_process  # noqa: F401  (Q7_WEIGHTS 旧接口 re-export)
from .row_builder import build_row
from .card_rules import (  # noqa: F401  (规则常量/纯函数已拆出, 旧路径 re-export)
    _STAGE_UP3_HMM,
    _STAGE_DOWN3_HMM,
    _EVENT_UP3_HMM,
    _EVENT_DOWN3_HMM,
    _UP3_BASE_HMM,
    Q3B_TARGET,
    Q4B_TARGET,
    Q7_GATE_SOURCES,
    Q7_WATCH_SOURCES,
    Q7_AUDIT_TEXT,
    _EVENT_TARGET_CACHE,
    _event_target_map,
    _json,
    _climax,
)
from .card_store import (  # noqa: F401  (旧接口 re-export: 表名/建表/写入)
    OUT_TABLE, SIGNAL_TABLE, SIGNAL_WRITE_TABLE, CARD_ADD_COLUMNS, ensure_table, save_day, _save_signals,
)
from .card_config import CARD_EVENT_VERSION, CARD_START_EVENTS, P5_VERSIONS  # noqa: F401  (外部导入兼容)
from .card_inputs import CardContext, build_context  # noqa: F401  (取数层已拆出: 本模块只做计算/编排)

# Q7 机会(2026-11-15 定口径): 事件门控, 稀疏输出, 不再铺满全市场。
# 复核依据(六档期): 事件口径全量覆盖 11.8%, 事件内头部超额 +1.58pp; 按来源拆开,
# E1 AUC 0.701 / T1T2 0.660 有效, E4 0.416 与 B2 0.515 无增量(10 月 E4 单月 -2.88pp)。
# 只用 E1/T1T2 做门控后: 覆盖 3.94%, 事件内 AUC 0.670, 头部超额 +2.49pp, 胜率 71.9%。
# E4/B2 只作观察证据写入 q7_event_watch, 不计入机会分, 也不进 p_opportunity_5d。
# 11 档(2026-11-27): E1 的状态迁移 AUC 0.495、对 3 日 burst 的两切分增量不同号, 退出门控;
# 门控源改由 state_roles.opp_gate_sources() 给出 —— B0/E5/T1T2(两切分同号且非负);
# E2 两切分同号但窗口内为负, 放观察源; B3/B1b 有 +4~+12pp 增量, 也放观察源。
# Q7 证据文案随口径: 六档是"事件内 AUC/超额"(收益口径), 11 档是"结构上行迁移概率"。
# 旧规则合成的权重保留, 作为全市场强度候选(q7_rule_opportunity)的佐证口径

# 档位字母表/天数分桶/分布兜底已下沉到 rotation_state.signals(2026-11-30 P1):
# hub 与 eval 都从那里取, 避免 hub<->eval 互相 import。
from services.rotation_state.signals import (  # noqa: E402
    ALPHABET,
    _bucket,
    _dist,
)
# ---- 11 档佐证实测基率 (2025-01-13~2026-11-24, 147,970 行, evt_v7 事件) ----
# 口径: "3 日走高" = 未来 3 日内进入比当前更强的档(起点须在 HMM_START_SRC);
#       "3 日走低" = 未来 3 日内进入更弱的档(起点须在 HMM_EBB_SRC)。
# 只在"该档本身可算"时给值, 不可算的档写 unavailable 而不是 0。
# 事件后的条件发生率(当日有该事件时取最高的一个作为佐证值)

# Q3b/Q4b 的目标名：11 档下不再是固定集合，而是"相对当前档的走高/走低"，
# 证据里用参数名标注，避免把 6 档的"发酵+推进"文案带到 11 档。

# evt_v7 的事件靶子表(事件 -> 目标档), 供 Q2 事件路径 / Q1 事件佐证用。
# 延迟导入 + 缓存: eval_scope 依赖 rotation_state, 避免模块加载期互相牵连。



# Q3a 主口径 = 当日启动事件。6 档下只有 E1(低位异动);
# 11 档下"启动"按走高定义, E1 与 E5(破位反转) 都指向 low_shift, 二者合并即当期启动。


def _label(stage: Any) -> Any:
    """档名 -> 中文标签; 主口径为 11 档时查 11 档表, 否则查 6 档表."""
    if not stage:
        return stage
    table = HMM_LABELS
    return table.get(str(stage), stage)










def compute_day(date: str, prior: Dict[str, Any],
                model1: Optional[Dict[str, Any]] = None,
                model3: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
    ctx = build_context(date, prior, model1, model3)
    parts = ctx.parts
    dd_prior = ctx.dd_prior
    ds_map = ctx.ds_map
    ds_ok = ctx.ds_ok
    ds_rank = ctx.ds_rank
    ds_scores = ctx.ds_scores
    e1_codes = ctx.e1_codes
    e1_names = ctx.e1_names
    e4_codes = ctx.e4_codes
    event_map = ctx.event_map
    ig_map = ctx.ig_map
    ignition_codes = ctx.ignition_codes
    p5_map = ctx.p5_map
    ppos_map = ctx.ppos_map
    probs1 = ctx.probs1
    probs3 = ctx.probs3
    q4a_map = ctx.q4a_map
    q5c_climax_rank = ctx.q5c_climax_rank
    q5c_struct_map = ctx.q5c_struct_map
    rows = ctx.rows
    score_map = ctx.score_map
    stage_map = ctx.stage_map
    start_map = ctx.start_map
    state = ctx.state
    for r in state.itertuples():
        rows.append(build_row(r, ctx, prior, date, model1, model3))

    return post_process(rows, parts, score_map)




def backfill(start: str = "2026-01-26", end: str = "2026-10-30") -> Dict[str, Any]:
    ensure_table()
    priors = build_prior_series(start, end)
    if not priors:
        return {"ok": False, "message": "无法构建逐日先验"}
    try:
        from services.rotation_ml.state_model import predict_range
        m1 = predict_range(start, end, 1)
        m3 = predict_range(start, end, 3)
    except Exception:
        m1 = m3 = None
    dates = [str(r["trade_date"])[:10] for r in execute_query(
        f"SELECT DISTINCT trade_date FROM {state_table()} "
        "WHERE entity_type = 'concept' AND trade_date BETWEEN %s AND %s "
        "ORDER BY trade_date", (start, end))]
    total = 0
    for d in dates:
        rows = compute_day(d, priors.get(d, {}), m1, m3)
        total += save_day(rows, d)
    return {"ok": bool(dates), "days": len(dates), "rows": total,
            "start": dates[0] if dates else None,
            "end": dates[-1] if dates else None}


# 读取层已独立到 card_read.py; 这里保留旧导入路径(state_card.load_* 仍可用)。
from .card_read import load_overview_lists, load_state_card  # noqa: E402,F401
