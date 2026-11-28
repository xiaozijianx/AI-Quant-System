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
from services.rotation_state.model import STAGE_LABELS
from services.rotation_state.state_roles import (
    HMM_LADDER, ebb_prob, in_role, prob_sum, project_to_six, start_prob,
)
from services.rotation_state.state_roles import opp_gate_sources as _opp_gate_sources
from services.rotation_state.state_roles import opp_watch_sources as _opp_watch_sources
from services.rotation_state.stage_hmm import STAGE_KEYS as HMM_KEYS
from services.rotation_state.stage_hmm import STAGE_LABELS as _HMM_LABELS_BY_IDX
from services.rotation_state.versions import HMM_VERSION, MAIN as STATE_VERSION
from services.rotation_state.versions import b1_main_enabled as _b1_main_enabled
# Q1 的事件佐证在 11 档下要用"事件靶子表"把事件翻译成档位(6 档时是写死的发酵/退潮)
from services.rotation_eval.eval_scope import event_target  # noqa: E402

from .day_strength import compute as compute_day_strength
from .day_strength import compute_panel as compute_day_panel
from .day_strength import covered as day_strength_covered
from .structure import load_day as load_structure_day
from .structure import load_panel as load_structure_panel

OUT_TABLE = "rotation_state_card_daily"
SIGNAL_TABLE = "rotation_signal_daily"
# `stage_hmm.STAGE_LABELS` 是按 int 编号(0..10)索引的, 页面要用英文键查, 先翻译一次。
# 早期版本直接 import 过来当 {英文键: 中文} 用, 导致 11 档标签全部回落成英文键。
HMM_LABELS = {HMM_KEYS[k]: _HMM_LABELS_BY_IDX[k] for k in HMM_KEYS}
# 长表信号的写入目标:
# - **主口径进程**(不带 ROTATION_SHADOW)一律写主表, 这样页面/评估的既有读取端
#   不需要知道当前是哪个口径(全仓有 30+ 处读 `rotation_signal_daily`);
# - **影子进程**(带 ROTATION_SHADOW=1, 例如 hmm 影子回填、切换后保留的 v2 对照)
#   写同名后缀表, 避免与主口径同键互相覆盖。
# 切换口径时**不需要**改读取端, 只需要把主进程的 ROTATION_STATE 换过去;
# 早期实现按 state_version 决定写哪张表, 那是影子期的临时做法, 切换后会
# 出现"写影子表、读主表"的错配(P6 审计发现)。
SHADOW_RUN = os.getenv("ROTATION_SHADOW", "").strip().lower() in ("1", "true", "yes", "on")
SIGNAL_WRITE_TABLE = ((f"{SIGNAL_TABLE}_{STATE_VERSION}" if SHADOW_RUN
                       else SIGNAL_TABLE))
# 6 个定宽历史列（p_next1_*/p_next3_*）的档名。
# 11 档口径下这两个字段组由 state_roles.project_to_six 投影填充，只作向后兼容；
# 决策与页面一律读 p_next1_hmm / p_next3_hmm 的 jsonb。
STAGES = ("advance", "climax", "diverge", "ebb", "ferment", "ice")
P5_VERSIONS = ("ebb_v20261105_v3_10", "ebb_v20261105_v3_20")

# Q4c 大幅回撤(2026-11-13 定口径): 未来 5 日最大回撤 <= -8%,
# 主口径用 Q4a 风险分做历史分箱校准; 标签 5 个交易日才到期, 逐日只用到期样本。
Q4C_HORIZON = 5
Q4C_THRESHOLD = -0.08
# 尾部再切一刀: 0.9-1.0 挤在一档时, 最高档只有约 17.5%,
# 拆成 0.9-0.93 / 0.93-1.0 后实测约 19.4% / 21.8%, 避免尾部信息被平均掉。
Q4C_BINS = ((0.0, 0.2), (0.2, 0.4), (0.4, 0.6), (0.6, 0.8),
            (0.8, 0.9), (0.9, 0.93), (0.93, 1.0001))
# 校准需要至少 40 个交易日的成熟标签: 前 40 天样本太少, 分箱率会被单一行情段主导
Q4C_WARMUP_DAYS = 40
Q4C_MIN_SAMPLE = 100
# Q4c 主口径 V2(2026-11-17): 波动 + 拥挤的复合风险分。
# 体检: 20 日波动率单因子日截面 AUC 0.826, 加拥挤分位 0.841, 三个行情段都强于 Q4a;
# 全历史 AUC 0.6868 对 V1 0.6181, 五档单调、月度全正。
# 按日截面分位 20 桶累计到期命中率, 避免等渗外推; V1 保留为证据与回滚。
Q4C_VOL_W = 0.65
Q4C_CROWD_W = 0.35
Q4C_VOL_BUCKETS = 20
Q4C_VOL_BUFFER_DAYS = 45
# 概率并列时的排序权重: 1e-6 在 numeric(10,7) 下仍会碰撞(相邻名次差约 1e-9),
# 取 1e-4 后相邻名次差约 1e-7 可区分; 对概率本身的影响 <= 0.01pp, 显示精度不变。
Q4C_TIE_W = 1e-4

# Q4c 佐证基线(11 档, 2026-11-26 重估): 阶段 x 天数桶 的 5 日累计 -8% 回撤率。
# 窗口 2025-01-13~2026-11-24, filter 口径 147,322 行, 每格样本 >= 2,000。
# 与 6 档表**不可比**:"高位=高回撤"的直觉在 11 档不成立——风险集中在低位与分歧
# (冰点 8.6% / 低位启动 7.3% / 中位分歧 5.5%), 高位横盘与高潮反而最低(1.4% / 1.7%)。
# 重新生成: .tmp\probe_q4c_stage.py 与 .tmp\q4c_overall.py。
Q4C_STAGE_RATE_HMM = {
    "ice": (0.094, 0.107, 0.047),
    "low_shift": (0.048, 0.045, 0.048),
    "low_start": (0.066, 0.099, 0.051),
    "mid_shrink": (0.025, 0.029, 0.009),
    "mid_diverge": (0.056, 0.045, 0.039),
    "mid_limit": (0.029, 0.022, 0.011),
    "high_stall": (0.028, 0.024, 0.020),
    "high_flat": (0.016, 0.014, 0.005),
    "advance": (0.025, 0.018, 0.030),
    "high_spike": (0.031, 0.028, 0.025),
    "climax": (0.011, 0.021, 0.030),
}
Q4C_STAGE_RATE_HMM_FALLBACK = 0.038

# Q5c 未来爆发(2026-11-14 定口径): 未来 3 个交易日内任一日达到 burst 档。
# 主口径用"当日档位 x 阶段桶"16 格的历史发生率, 扩张窗口, 标签 3 日到期才可用;
# 每格至少 100 个成熟样本, 不做逐级回退, 样本不足直接 unavailable。
Q5C_HORIZON = 3
Q5C_MIN_SAMPLE = 100
# P2 结构证据的五档实测爆发率 (2026-08-03 ~ 11-16, advance/diverge 10,174 行):
# 4.2/9.5/13.4/19.3/36.8%; 作为 V2 的固定校准表, 实验状态, M3 再按时间切分重估。
Q5C_STRUCT_RATES = (0.0423, 0.0953, 0.1337, 0.1926, 0.3681)
# 概率并列时的排序权重, 与 Q4c 同量级; 非结构阶段用 Q5b 分数做次级键。
Q5C_TIE_W = 1e-4
Q5C_STAGE_BUCKETS = {
    "advance": "up", "climax": "up", "ebb": "ebb", "diverge": "diverge",
    "ferment": "low", "ice": "low", "unknown": "low",
}
# 11 档 -> 同一个 4 桶(上行/退潮/分歧/低位)。不映射的话 11 档键全部落到 "low",
# 同一格混进不同档的样本, Q5c 的 V1/V2 校准概率会失真(2026-11-27 修)。
Q5C_STAGE_BUCKETS_HMM = {
    "advance": "up", "climax": "up", "high_spike": "up",
    "ice": "ebb", "mid_shrink": "ebb",
    "mid_diverge": "diverge", "high_stall": "diverge",
    "high_flat": "diverge",
    "low_shift": "low", "low_start": "low",
}
# 16 格 = 4 档 x 4 阶段桶; 断板与休眠样本少且语义接近, 合并成弱档
Q5C_TIER_GROUPS = {
    "burst": "burst", "rising": "rising", "steady": "steady",
    "fading": "weak", "dormant": "weak",
}
# 佐证只对今日未爆发且未走强的概念给"偏热提示", 避免和主口径重复
Q5C_IGNITE_TIERS = ("fading", "steady", "dormant")

# Q7 机会(2026-11-15 定口径): 事件门控, 稀疏输出, 不再铺满全市场。
# 复核依据(六档期): 事件口径全量覆盖 11.8%, 事件内头部超额 +1.58pp; 按来源拆开,
# E1 AUC 0.701 / T1T2 0.660 有效, E4 0.416 与 B2 0.515 无增量(10 月 E4 单月 -2.88pp)。
# 只用 E1/T1T2 做门控后: 覆盖 3.94%, 事件内 AUC 0.670, 头部超额 +2.49pp, 胜率 71.9%。
# E4/B2 只作观察证据写入 q7_event_watch, 不计入机会分, 也不进 p_opportunity_5d。
# 11 档(2026-11-27): E1 的状态迁移 AUC 0.495、对 3 日 burst 的两切分增量不同号, 退出门控;
# 门控源改由 state_roles.opp_gate_sources() 给出 —— B0/E5/T1T2(两切分同号且非负);
# E2 两切分同号但窗口内为负, 放观察源; B3/B1b 有 +4~+12pp 增量, 也放观察源。
Q7_GATE_SOURCES = _opp_gate_sources()
Q7_WATCH_SOURCES = _opp_watch_sources()
# Q7 证据文案随口径: 六档是"事件内 AUC/超额"(收益口径), 11 档是"结构上行迁移概率"。
Q7_AUDIT_TEXT = (
    "结构机会: 该档位未来 10 日走高到更强档的转移概率(全历史估计); "
    "对上行迁移 AUC 0.698(2025 0.747 / 2026 0.715), 对 10 日超额无 edge, 非收益预测"
    if STATE_VERSION == HMM_VERSION
    else "事件内 AUC 0.670, 头部超额 +2.49pp, 胜率 71.9%, 覆盖 3.94%"
)
# 旧规则合成的权重保留, 作为全市场强度候选(q7_rule_opportunity)的佐证口径
Q7_WEIGHTS = {"strength_pct": 0.50, "burst_3d": 0.30, "risk_inv": 0.20}

# B1 复合状态(2026-11-18 主口径): 结构确认阶段 x 趋势档 x 趋势方向。
# 模型版本与 services/rotation_ml/b1_shadow.py 保持一致; 此处只读影子表,
# 不在模块顶层 import b1_shadow, 避免 state_model -> state_card 的循环导入。
B1_Q2_VERSION = "state_b1_20261118_n3"
B1_Q5C_VERSION = "q5c_b1_20261118"


def b1_main_enabled() -> bool:
    """页面与接口是否以 B1 为主口径 (统一由 versions.STATE_MAIN 决定).

    保留这个函数名是因为 7 个调用点都在 hub 层; 真正读环境变量的只剩
    services/rotation_state/versions.py 一处。
    """
    return _b1_main_enabled()


HMM_MAIN = STATE_VERSION == HMM_VERSION
# 全档位集合: 6 档定宽列用 STAGES, 11 档分布用 ALPHABET。
# _dist 的兜底如果仍按 STAGES 建键, 11 档下的先验会整片归零(静默错)。
ALPHABET = (tuple(HMM_KEYS[k] for k in sorted(HMM_KEYS)) if HMM_MAIN else STAGES)
# ---- 11 档佐证实测基率 (2025-01-13~2026-11-24, 147,970 行, evt_v7 事件) ----
# 口径: "3 日走高" = 未来 3 日内进入比当前更强的档(起点须在 HMM_START_SRC);
#       "3 日走低" = 未来 3 日内进入更弱的档(起点须在 HMM_EBB_SRC)。
# 只在"该档本身可算"时给值, 不可算的档写 unavailable 而不是 0。
_STAGE_UP3_HMM = {
    "ice": 0.400, "mid_shrink": 0.257, "mid_diverge": 0.477, "high_flat": 0.299,
}
_STAGE_DOWN3_HMM = {
    "mid_limit": 0.317, "high_flat": 0.266, "high_stall": 0.242,
    "advance": 0.158, "high_spike": 0.117, "climax": 0.069,
}
# 事件后的条件发生率(当日有该事件时取最高的一个作为佐证值)
_EVENT_UP3_HMM = {
    "B0": 0.525, "E5": 0.482, "B1a": 0.411, "B3": 0.357, "B1b": 0.353,
    "B2": 0.331, "E2": 0.327, "E3": 0.324, "E1": 0.312, "E4": 0.311,
}
_EVENT_DOWN3_HMM = {
    "E1": 0.368, "E4": 0.305, "B3": 0.287, "B1a": 0.275, "B2": 0.254,
    "B1b": 0.224, "E3": 0.212, "E2": 0.179, "B0": 0.144,
}
_UP3_BASE_HMM = 0.342  # 静档(可算起点)整体的 3 日走高基率

# Q3b/Q4b 的目标名：11 档下不再是固定集合，而是"相对当前档的走高/走低"，
# 证据里用参数名标注，避免把 6 档的"发酵+推进"文案带到 11 档。
Q3B_TARGET = "rise_rank" if HMM_MAIN else "enter_ferment_or_advance"
Q4B_TARGET = "lower_weak" if HMM_MAIN else "enter_ebb"

# evt_v7 的事件靶子表(事件 -> 目标档), 供 Q2 事件路径 / Q1 事件佐证用。
# 延迟导入 + 缓存: eval_scope 依赖 rotation_state, 避免模块加载期互相牵连。
_EVENT_TARGET_CACHE: Dict[str, Tuple[str, ...]] = {}


def _event_target_map() -> Dict[str, Tuple[str, ...]]:
    if not _EVENT_TARGET_CACHE:
        try:
            from services.rotation_eval.eval_scope import (
                event_target as _et)
            _EVENT_TARGET_CACHE.update(
                {k: tuple(v) for k, v in _et().items()})
        except Exception:  # noqa: BLE001 — 评估模块不可用时退回空表
            pass
    return _EVENT_TARGET_CACHE

# Q3a 主口径 = 当日启动事件。6 档下只有 E1(低位异动);
# 11 档下"启动"按走高定义, E1 与 E5(破位反转) 都指向 low_shift, 二者合并即当期启动。
CARD_EVENT_VERSION = "evt_v7" if HMM_MAIN else "evt_v6"
CARD_START_EVENTS = ("E1", "E5") if HMM_MAIN else ("E1",)


def _label(stage: Any) -> Any:
    """档名 -> 中文标签; 主口径为 11 档时查 11 档表, 否则查 6 档表."""
    if not stage:
        return stage
    table = HMM_LABELS if HMM_MAIN else STAGE_LABELS
    return table.get(str(stage), stage)


def ensure_table() -> None:
    base = Path(__file__).resolve().parent.parent.parent / "scripts" / "sql"
    sql = (base / "rotation_state_card_schema.sql").read_text(encoding="utf-8")
    sig_sql = (base / "rotation_signal_schema.sql").read_text(encoding="utf-8")
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(sql)
            cur.execute(sig_sql)
            # 建表语句是 CREATE TABLE IF NOT EXISTS, 存量库要靠显式补列。
            # 全部用 IF NOT EXISTS, 重复执行无副作用。
            for ddl in CARD_ADD_COLUMNS:
                cur.execute(ddl)
        conn.commit()
    finally:
        conn.close()


#: 状态卡增量列（11 档 / 主口径切换用）。ADD COLUMN IF NOT EXISTS 是幂等的。
CARD_ADD_COLUMNS = (
    "ALTER TABLE rotation_state_card_daily "
    "ADD COLUMN IF NOT EXISTS current_stage_six varchar(16)",
    "ALTER TABLE rotation_state_card_daily "
    "ADD COLUMN IF NOT EXISTS current_state_hmm varchar(16)",
    "ALTER TABLE rotation_state_card_daily "
    "ADD COLUMN IF NOT EXISTS state_prob_hmm numeric(6,4)",
    "ALTER TABLE rotation_state_card_daily "
    "ADD COLUMN IF NOT EXISTS state_days_hmm integer",
    "ALTER TABLE rotation_state_card_daily "
    "ADD COLUMN IF NOT EXISTS p_next1_hmm jsonb",
    "ALTER TABLE rotation_state_card_daily "
    "ADD COLUMN IF NOT EXISTS p_next3_hmm jsonb",
    "ALTER TABLE rotation_state_card_daily "
    "ADD COLUMN IF NOT EXISTS p_next1_hmm_prior jsonb",
    "ALTER TABLE rotation_state_card_daily "
    "ADD COLUMN IF NOT EXISTS p_next3_hmm_prior jsonb",
    "ALTER TABLE rotation_state_card_daily "
    "ADD COLUMN IF NOT EXISTS hmm_status varchar(16)",
)


def _bucket(stage_days: Optional[float]) -> str:
    d = 0 if stage_days is None else int(stage_days)
    if d <= 2:
        return "0-2"
    if d <= 5:
        return "3-5"
    if d <= 10:
        return "6-10"
    return "11+"


def build_prior(start: str, end: str) -> Dict[str, Any]:
    """从 state_v2 历史构建次日/3 日阶段转移先验; 带 stage_days 桶."""
    rows = execute_query(
        f"""
        SELECT trade_date, entity_key AS concept_code, stage, stage_days
        FROM trade_rotation_state_stage_v2
        WHERE state_version = '{STATE_VERSION}' AND entity_type = 'concept'
          AND trade_date BETWEEN %s AND %s
        ORDER BY entity_key, trade_date
        """, (start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return {"ok": False, "message": "状态表为空"}
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["stage"] = df["stage"].astype(str)
    df["bucket"] = df["stage_days"].apply(_bucket)
    g = df.groupby("concept_code", sort=False)
    df["next1"] = g["stage"].shift(-1)
    df["next3"] = g["stage"].shift(-3)
    # Q4b 退潮 10 日先验: 未来 1-10 日内是否出现过 ebb。
    # 用阶段序列口径, 与 S3 的"20 日回撤"先验不是同一 target, 不能互相替代。
    df["next_ebb"] = (g["stage"].shift(-1).map(
        lambda s: 1.0 if in_role(s, "ebb") else 0.0)).astype(float)
    df["ebb_next10"] = (df.groupby("concept_code", sort=False)["next_ebb"]
                        .transform(lambda s: s.rolling(10, min_periods=1).sum()) > 0)

    def _counts(col: str):
        sub = df.dropna(subset=[col])
        c_bucket = sub.groupby(["stage", "bucket", col]).size().to_dict()
        c_stage = sub.groupby(["stage", col]).size().to_dict()
        c_global = sub.groupby(col).size().to_dict()
        return c_bucket, c_stage, c_global

    h1 = _counts("next1")
    h3 = _counts("next3")
    sub10 = df.dropna(subset=["ebb_next10"])
    return {
        "ok": True, "start": start, "end": end,
        "h1": h1[0], "h1_stage": h1[1], "h1_global": h1[2],
        "h3": h3[0], "h3_stage": h3[1], "h3_global": h3[2],
        "h10_ebb": sub10.groupby(["stage", "bucket"])["ebb_next10"].mean().to_dict(),
        "h10_ebb_stage": sub10.groupby("stage")["ebb_next10"].mean().to_dict(),
        "h10_ebb_global": (float(sub10["ebb_next10"].mean())
                           if not sub10.empty else 0.0),
    }


def _dist(counts: Dict[Tuple[str, str, str], int],
          counts_stage: Dict[Tuple[str, str], int],
          counts_global: Dict[str, int],
          stage: str, bucket: str) -> Dict[str, float]:
    base = {s: counts.get((stage, bucket, s), 0) for s in ALPHABET}
    if sum(base.values()) < 20:
        base = {s: counts_stage.get((stage, s), 0) for s in ALPHABET}
    if sum(base.values()) < 50:
        base = {s: counts_global.get(s, 0) for s in ALPHABET}
    vals = {s: base[s] + 0.5 for s in ALPHABET}
    total = sum(vals.values())
    return {s: round(v / total, 4) for s, v in vals.items()}


def _accumulate(cb: Counter, cs: Counter, cg: Counter,
                source: Counter) -> None:
    for (stage, bucket, nxt), v in source.items():
        cb[(stage, bucket, nxt)] += v
        cs[(stage, nxt)] += v
        cg[nxt] += v


def build_prior_series(start: str, end: str) -> Dict[str, Dict[str, Any]]:
    """逐日构建扩展窗口先验: 次日只用 <=t-1 的转移, 3 日只用 <=t-3."""
    rows = execute_query(
        f"""
        SELECT trade_date, entity_key AS concept_code, stage, stage_days
        FROM trade_rotation_state_stage_v2
        WHERE state_version = '{STATE_VERSION}' AND entity_type = 'concept'
          AND trade_date BETWEEN %s AND %s
        ORDER BY entity_key, trade_date
        """, (start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return {}
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["stage"] = df["stage"].astype(str)
    df["bucket"] = df["stage_days"].apply(_bucket)
    g = df.groupby("concept_code", sort=False)
    df["next1"] = g["stage"].shift(-1)
    df["next3"] = g["stage"].shift(-3)
    # 退潮 10 日先验: 未来 1-10 日内是否出现 ebb, 供逐日回填的 q4b 先验格
    df["next_ebb"] = (g["stage"].shift(-1).map(
        lambda s: 1.0 if in_role(s, "ebb") else 0.0)).astype(float)
    df["ebb_next10"] = (df.groupby("concept_code", sort=False)["next_ebb"]
                        .transform(lambda s: s.rolling(10, min_periods=1).sum()) > 0)
    dates = sorted(df["trade_date"].unique())

    def _tr(col: str):
        out: Dict[str, Counter] = {}
        for r in df.dropna(subset=[col]).itertuples():
            out.setdefault(str(r.trade_date), Counter())[
                (str(r.stage), str(r.bucket), str(getattr(r, col)))] += 1
        return out

    def _tr10():
        """日期 -> (阶段, 天数桶) -> (命中数, 样本数), 用于退潮 10 日先验."""
        out: Dict[str, Dict[tuple, tuple]] = {}
        sub = df.dropna(subset=["ebb_next10"])
        for r in sub.itertuples():
            key = (str(r.stage), str(r.bucket))
            rec = out.setdefault(str(r.trade_date), {})
            s, n = rec.get(key, (0.0, 0))
            rec[key] = (s + float(r.ebb_next10), n + 1)
        return out

    tr1, tr3 = _tr("next1"), _tr("next3")
    tr10 = _tr10()
    c1b, c1s, c1g = Counter(), Counter(), Counter()
    c3b, c3s, c3g = Counter(), Counter(), Counter()
    s10b, n10b = Counter(), Counter()
    s10s, n10s = Counter(), Counter()
    s10g, n10g = Counter(), Counter()
    ptr1 = ptr3 = ptr10 = 0
    out: Dict[str, Dict[str, Any]] = {}
    for ti, t in enumerate(dates):
        while ptr1 <= ti - 1 and ptr1 < len(dates):
            _accumulate(c1b, c1s, c1g, tr1.get(dates[ptr1], Counter()))
            ptr1 += 1
        while ptr3 <= ti - 3 and ptr3 < len(dates):
            _accumulate(c3b, c3s, c3g, tr3.get(dates[ptr3], Counter()))
            ptr3 += 1
        # 10 日标签需要 t-10 才到期, 与 h3 的 t-3 同理, 避免未来函数
        while ptr10 <= ti - 10 and ptr10 < len(dates):
            for (stage, bucket), (s, n) in tr10.get(dates[ptr10], {}).items():
                s10b[(stage, bucket)] += s
                n10b[(stage, bucket)] += n
                s10s[stage] += s
                n10s[stage] += n
                s10g["all"] += s
                n10g["all"] += n
            ptr10 += 1
        out[t] = {
            "h1": dict(c1b), "h1_stage": dict(c1s),
            "h1_global": dict(c1g),
            "h3": dict(c3b), "h3_stage": dict(c3s),
            "h3_global": dict(c3g),
            "h10_ebb": {k: round(s10b[k] / n10b[k], 4)
                        for k in s10b if n10b[k]},
            "h10_ebb_stage": {k: round(s10s[k] / n10s[k], 4)
                              for k in s10s if n10s[k]},
            "h10_ebb_global": (round(s10g["all"] / n10g["all"], 4)
                               if n10g["all"] else 0.0),
        }
    # Q4c: 逐日把 Q4a 风险分箱校准并进同一份日期字典, 调用方无需改签名
    q4c = build_q4c_series(start, end)
    for t, item in out.items():
        item["q4c"] = q4c.get(t)
    # Q5c: 未来 3 日爆发率, 与 Q4c 共用逐日字典, compute_day 只做查表
    q5c = build_q5c_series(start, end)
    for t, item in out.items():
        item["q5c"] = q5c.get(t)
    return out


def _prior(prior: Dict[str, Any], stage: str, stage_days: Optional[float],
           horizon: int) -> Dict[str, float]:
    if not prior or "h1" not in prior:
        return {s: round(1.0 / len(ALPHABET), 4) for s in ALPHABET}
    if horizon == 1:
        return _dist(prior["h1"], prior["h1_stage"], prior["h1_global"],
                     stage, _bucket(stage_days))
    return _dist(prior["h3"], prior["h3_stage"], prior["h3_global"],
                 stage, _bucket(stage_days))


def _ebb_prior(prior: Dict[str, Any], stage: str,
               stage_days: Optional[float]) -> Optional[float]:
    """Q4b 退潮 10 日先验: 阶段+天数桶 -> 阶段 -> 全局逐级回退."""
    if not prior or "h10_ebb" not in prior:
        return None
    v = prior["h10_ebb"].get((stage, _bucket(stage_days)))
    if v is None:
        v = prior["h10_ebb_stage"].get(stage)
    if v is None:
        v = prior.get("h10_ebb_global")
    return None if v is None else round(float(v), 4)


def _q4c_bin(v: Optional[float]) -> Optional[str]:
    """Q4a 风险分 -> 固定分箱标签; 与 build_q4c_series 的分箱一致.

    标签保留两位小数, 否则 0.9-0.93 与 0.93-1.0 会格式化重合。
    """
    if v is None:
        return None
    for lo, hi in Q4C_BINS:
        if lo <= v < hi:
            return f"{lo:.2f}-{min(hi, 1.0):.2f}"
    return None


def _q4c_vol_buckets(start: str, end: str) -> pd.DataFrame:
    """Q4c V2 主口径: 20 日波动率 + 拥挤度的当日截面复合风险桶.

    波动率需要 45 个自然日缓冲, 缓冲段只用于计算, 不输出。
    分桶按当日截面复合分的分位切 20 档, 0 最低风险, 19 最高风险。
    返回列: trade_date, concept_code, vc_bucket, vc_score。
    vc_score 只用于概率并列时的 tie-breaker, 不改变分桶与校准。
    """
    vol_start = (pd.Timestamp(start) - pd.Timedelta(days=Q4C_VOL_BUFFER_DAYS)).strftime("%Y-%m-%d")
    rows = execute_query(
        f"""
        SELECT trade_date, concept_code, close_idx
        FROM {concept_index_table()}
        WHERE trade_date BETWEEN %s AND %s AND close_idx > 0
        """, (vol_start, end))
    px = pd.DataFrame.from_records(rows)
    if px.empty:
        return pd.DataFrame()
    px["trade_date"] = px["trade_date"].astype(str).str[:10]
    px["concept_code"] = px["concept_code"].astype(str)
    px["close_idx"] = pd.to_numeric(px["close_idx"], errors="coerce")
    close = px.pivot(index="trade_date", columns="concept_code",
                     values="close_idx").sort_index()
    vol = close.pct_change().rolling(20, min_periods=15).std()
    vol = vol.stack().rename("vol20").reset_index()
    vol.columns = ["trade_date", "concept_code", "vol20"]
    vol = vol[vol["trade_date"] >= start]

    crowd_rows = execute_query(
        f"""
        SELECT trade_date, entity_key AS concept_code, crowding_pct
        FROM {state_table()}
        WHERE entity_type = 'concept' AND trade_date BETWEEN %s AND %s
        """, (start, end))
    crowd = pd.DataFrame.from_records(crowd_rows)
    if crowd.empty:
        return pd.DataFrame()
    crowd["trade_date"] = crowd["trade_date"].astype(str).str[:10]
    crowd["concept_code"] = crowd["concept_code"].astype(str)
    crowd["crowding_pct"] = pd.to_numeric(crowd["crowding_pct"], errors="coerce")
    vc = vol.merge(crowd, on=["trade_date", "concept_code"], how="inner")
    if vc.empty:
        return vc
    g = vc.groupby("trade_date")
    vc["r_vol"] = g["vol20"].rank(pct=True)
    vc["r_crowd"] = g["crowding_pct"].rank(pct=True)
    vc["vc_score"] = Q4C_VOL_W * vc["r_vol"] + Q4C_CROWD_W * vc["r_crowd"]
    vc = vc.dropna(subset=["vc_score"])
    vc["vc_rank"] = vc.groupby("trade_date")["vc_score"].rank(pct=True)
    vc["vc_bucket"] = (vc["vc_rank"] * Q4C_VOL_BUCKETS).astype(int) \
        .clip(upper=Q4C_VOL_BUCKETS - 1)
    return vc[["trade_date", "concept_code", "vc_bucket", "vc_score"]]


def build_q4c_series(start: str, end: str) -> Dict[str, Dict[str, Any]]:
    """逐日 Q4c 校准: Q4a 风险分箱 -> 未来 5 日 -8% 回撤率.

    只用标签已到期的样本: t 日标签需要 t+5 个交易日, 因此 t 日只累计
    dates[i-5] 及之前的命中/样本, 不引入未来函数。
    前 Q4C_WARMUP_DAYS 个交易日不满 40 个成熟标签, 返回空概率 (unavailable),
    避免用单一行情段的短历史冒充概率。
    返回 {日期: {"bins": {分箱: 概率或 None}, "n": 累计样本, "cut": 截止日}}。
    """
    rows = execute_query(
        f"""
        SELECT trade_date, concept_code, close_idx
        FROM {concept_index_table()}
        WHERE trade_date BETWEEN %s AND %s AND close_idx > 0
        """, (start, end))
    close = pd.DataFrame.from_records(rows)
    if close.empty:
        return {}
    close["trade_date"] = close["trade_date"].astype(str).str[:10]
    close["concept_code"] = close["concept_code"].astype(str)
    close["close_idx"] = pd.to_numeric(close["close_idx"], errors="coerce")
    close = close.pivot(index="trade_date", columns="concept_code",
                        values="close_idx").sort_index()
    trough = (close.iloc[::-1].rolling(Q4C_HORIZON, min_periods=1).min()
              .iloc[::-1].shift(-1))
    dd = (trough / close - 1.0).stack().rename("dd").reset_index()
    dd.columns = ["trade_date", "concept_code", "dd"]
    dd = dd[dd["dd"].notna()].copy()
    dd["y"] = (dd["dd"] <= Q4C_THRESHOLD).astype(int)

    risk_rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, entity_code AS concept_code,
               value
        FROM rotation_signal_daily
        WHERE signal_key = 'q4a_risk_v2' AND trade_date BETWEEN %s AND %s
          AND status <> 'unavailable'
        """, (start, end))
    risk = pd.DataFrame.from_records(risk_rows)
    if risk.empty:
        return {}
    risk["trade_date"] = risk["trade_date"].str[:10]
    risk["concept_code"] = risk["concept_code"].astype(str)
    risk["risk"] = pd.to_numeric(risk["value"], errors="coerce")
    m = risk.merge(dd, on=["trade_date", "concept_code"], how="inner")
    m["bin"] = m["risk"].apply(_q4c_bin)
    m = m.dropna(subset=["bin"])
    if m.empty:
        return {}
    g = (m.groupby(["trade_date", "bin"])
         .agg(n=("y", "size"), hit=("y", "sum")).reset_index())
    piv_n = (g.pivot(index="trade_date", columns="bin", values="n")
             .fillna(0).sort_index().cumsum())
    piv_h = (g.pivot(index="trade_date", columns="bin", values="hit")
             .fillna(0).sort_index().cumsum())
    bins = list(piv_n.columns)
    dates = [str(r["trade_date"])[:10] for r in execute_query(
        f"SELECT DISTINCT trade_date FROM {state_table()} "
        "WHERE entity_type = 'concept' AND trade_date BETWEEN %s AND %s "
        "ORDER BY trade_date", (start, end))]
    if not dates:
        return {}
    # 截止日 = t 往前第 5 个交易日; 不足 5 天时用首日, 累计为 0 -> 概率为空
    cuts = [dates[max(0, i - Q4C_HORIZON)] for i in range(len(dates))]
    snap_n = piv_n.reindex(cuts, method="ffill").fillna(0)
    snap_h = piv_h.reindex(cuts, method="ffill").fillna(0)
    out: Dict[str, Dict[str, Any]] = {}
    for i, t in enumerate(dates):
        vals: Dict[str, Optional[float]] = {}
        total = 0
        warm = i < Q4C_WARMUP_DAYS + Q4C_HORIZON
        for b in bins:
            n = float(snap_n.iloc[i][b])
            h = float(snap_h.iloc[i][b])
            total += n
            vals[b] = (None if warm or n < Q4C_MIN_SAMPLE
                       else round(h / n, 4))
        out[t] = {"bins": vals, "n": int(total), "cut": cuts[i]}

    # 佐证: 波动+拥挤复合分的 20 桶校准, 与主口径同一份到期样本截断
    vc = _q4c_vol_buckets(start, end)
    if not vc.empty:
        vcm = vc.merge(dd, on=["trade_date", "concept_code"], how="inner")
        if not vcm.empty:
            g2 = (vcm.groupby(["trade_date", "vc_bucket"])
                  .agg(n=("y", "size"), hit=("y", "sum")).reset_index())
            vn = (g2.pivot(index="trade_date", columns="vc_bucket", values="n")
                  .fillna(0).sort_index().cumsum())
            vh = (g2.pivot(index="trade_date", columns="vc_bucket", values="hit")
                  .fillna(0).sort_index().cumsum())
            vsnap_n = vn.reindex(cuts, method="ffill").fillna(0)
            vsnap_h = vh.reindex(cuts, method="ffill").fillna(0)
            by_date = {str(d): dict(zip(g["concept_code"], g["vc_bucket"]))
                       for d, g in vc.groupby("trade_date")}
            score_by_date = {str(d): dict(zip(g["concept_code"], g["vc_score"]))
                             for d, g in vc.groupby("trade_date")}
            for i, t in enumerate(dates):
                item = out.get(t)
                if item is None:
                    continue
                vbins: Dict[int, Optional[float]] = {}
                warm = i < Q4C_WARMUP_DAYS + Q4C_HORIZON
                for b in vn.columns:
                    n = float(vsnap_n.iloc[i][b])
                    h = float(vsnap_h.iloc[i][b])
                    vbins[int(b)] = (None if warm or n < Q4C_MIN_SAMPLE
                                     else round(h / n, 4))
                item["vol_bins"] = vbins
                item["vol_buckets"] = by_date.get(t) or {}
                item["vol_scores"] = score_by_date.get(t) or {}
    return out


def _q5c_stage_bucket(stage: str) -> str:
    """阶段 -> 4 桶: 上行(推进/高潮)、退潮、分歧、低位(发酵/冰点/未判断)."""
    table = Q5C_STAGE_BUCKETS_HMM if HMM_MAIN else Q5C_STAGE_BUCKETS
    return table.get(str(stage), "low")


def _q5c_tier_group(tier: Optional[str]) -> Optional[str]:
    """当日档位 -> 校准表的 4 档; 断板与休眠合并为弱档."""
    if tier is None:
        return None
    return Q5C_TIER_GROUPS.get(str(tier), "weak")


def _q5c_days_bucket(stage_days: Optional[float]) -> str:
    d = 0 if stage_days is None else int(stage_days)
    if d <= 3:
        return "1-3"
    if d <= 7:
        return "4-7"
    return "8+"


def build_q5c_series(start: str, end: str) -> Dict[str, Dict[str, Any]]:
    """逐日 Q5c 校准: 当日档位 x 阶段桶 -> 未来 3 日爆发率.

    历史档位严格复刻生产 compute_panel: 绝对涨停结构 + 放量确认 + 点火强化
    + 断板/休眠; 只用有严格涨停明细的交易日, 避免把缺失日算成休眠。
    标签 t+1~t+3 到期后才进入累计; 每格至少 Q5C_MIN_SAMPLE 个成熟样本,
    不做逐级回退, 样本不足输出 None。
    返回 {日期: {"burst": {格: 概率}, "n": 累计样本, "cut": 截止日,
                 "ignite": {格: 概率}, "ignite_n": 累计样本}}。
    """
    rows = execute_query(
        f"""
        SELECT s.trade_date, s.entity_key AS concept_code,
               s.limit_up_count, s.new_first_board, s.lianban_count,
               s.highest_board, s.turnover_pct,
               COALESCE(v.stage, s.stage) AS stage,
               COALESCE(v.stage_days, s.stage_days) AS stage_days
        FROM {state_table()} s
        LEFT JOIN trade_rotation_state_stage_v2 v
          ON v.trade_date = s.trade_date AND v.entity_key = s.entity_key
         AND v.state_version = '{STATE_VERSION}' AND v.entity_type = 'concept'
        WHERE s.entity_type = 'concept' AND s.trade_date BETWEEN %s AND %s
        """, (start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return {}
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    for c in ("limit_up_count", "new_first_board", "lianban_count",
              "highest_board"):
        df[c] = pd.to_numeric(df[c], errors="coerce").fillna(0).astype(int)
    df["turnover_pct"] = pd.to_numeric(df["turnover_pct"], errors="coerce")
    df["stage"] = df["stage"].fillna("unknown").astype(str)

    # 覆盖日: 严格涨停明细缺失的交易日不判档, 也不进入历史样本
    cov = {str(r["trade_date"])[:10] for r in execute_query(
        "SELECT DISTINCT trade_date FROM dragon_limit_up_daily "
        "WHERE is_strict_limit_up = TRUE AND trade_date BETWEEN %s AND %s",
        (start, end))}
    # 结构表按 E(t) 重建, 有结构的日期直接采用, 覆盖日同步扩展
    sp = load_structure_panel(start, end)
    if not sp.empty:
        cov |= set(sp["trade_date"].unique())
    ignition_keys = set()
    for r in execute_query(
            "SELECT trade_date, concept_code FROM rotation_ignition_observation "
            "WHERE trade_date BETWEEN %s AND %s", (start, end)):
        ignition_keys.add((str(r["trade_date"])[:10], str(r["concept_code"])))

    # 上一交易日涨停家数: 与生产一致, 按全局日期对齐, 缺行记 0
    dates = sorted(df["trade_date"].unique())
    prev_of = {d: dates[i - 1] for i, d in enumerate(dates) if i > 0}
    prev = df[["trade_date", "concept_code", "limit_up_count"]].rename(
        columns={"trade_date": "prev_date", "limit_up_count": "prev_lu"})
    df["prev_date"] = df["trade_date"].map(prev_of)
    df = df.merge(prev, on=["prev_date", "concept_code"], how="left")
    df["prev_lu"] = pd.to_numeric(df["prev_lu"], errors="coerce").fillna(0)

    # 结构口径: 有重建结构的 concept-day 覆盖状态表字段; 其余日期仍用状态表口径
    if not sp.empty:
        sp2 = sp.rename(columns={
            "limit_up_count": "st_lu", "new_first_board": "st_nf",
            "lianban_count": "st_lb", "highest_board": "st_hb",
            "prev_limit_up_count": "st_plu"})
        df = df.merge(sp2, on=["trade_date", "concept_code"], how="left")
        df["limit_up_count"] = (df["st_lu"].fillna(df["limit_up_count"])
                                .astype(int))
        df["new_first_board"] = (df["st_nf"].fillna(df["new_first_board"])
                                 .astype(int))
        df["lianban_count"] = (df["st_lb"].fillna(df["lianban_count"])
                               .astype(int))
        df["highest_board"] = (df["st_hb"].fillna(df["highest_board"])
                               .astype(int))
        df["prev_lu"] = df["st_plu"].fillna(df["prev_lu"]).astype(int)

    # 放量确认按当日全市场截面排名, 必须在过滤覆盖日之前计算
    df["vol_confirm"] = (df.groupby("trade_date")["turnover_pct"]
                         .rank(pct=True).fillna(0.0) >= 0.7)
    df["ignite"] = [(t, c) in ignition_keys
                    for t, c in zip(df["trade_date"], df["concept_code"])]
    lu, nf, hb = (df["limit_up_count"], df["new_first_board"],
                  df["highest_board"])
    strong = (lu >= 5) | ((lu >= 3) & (nf >= 2)) | (df["ignite"] & (lu >= 3))
    mid = ((lu >= 2) & ((nf >= 1) | (hb >= 2))) | (df["ignite"] & (lu >= 2))
    tier = pd.Series("dormant", index=df.index)
    tier = tier.mask(df["prev_lu"] >= 1, "fading")
    tier = tier.mask(lu >= 1, "steady")
    tier = tier.mask(mid, "rising")
    tier = tier.mask(strong & ~df["vol_confirm"], "rising")
    tier = tier.mask(strong & df["vol_confirm"], "burst")
    df["tier"] = tier
    df["is_burst"] = (df["tier"] == "burst").astype(int)

    df = df[df["trade_date"].isin(cov)].copy()
    if df.empty:
        return {}
    df = df.sort_values(["concept_code", "trade_date"]).reset_index(drop=True)
    g = df.groupby("concept_code", sort=False)["is_burst"]
    # 未来 3 个观测日内任一日 burst; 末尾不足 3 日的标签不完整, 置空不累计
    df["y"] = pd.concat([g.shift(-1), g.shift(-2), g.shift(-3)],
                        axis=1).max(axis=1)

    # 佐证所用 Q2 高潮概率: 历史值读状态卡, 按当日截面三分位分档
    cli = execute_query(
        "SELECT trade_date::text AS trade_date, concept_code, p_next3_climax "
        "FROM rotation_state_card_daily WHERE trade_date BETWEEN %s AND %s",
        (start, end))
    cdf = pd.DataFrame.from_records(cli)
    if cdf.empty:
        return {}
    cdf["trade_date"] = cdf["trade_date"].str[:10]
    cdf["concept_code"] = cdf["concept_code"].astype(str)
    cdf["p_next3_climax"] = pd.to_numeric(cdf["p_next3_climax"],
                                          errors="coerce")
    df = df.merge(cdf, on=["trade_date", "concept_code"], how="left")
    df["climax_tier"] = (df.groupby("trade_date")["p_next3_climax"]
                         .rank(pct=True).mul(3).clip(upper=2.999)
                         .fillna(0).astype(int))
    df["cell"] = (df["tier"].map(_q5c_tier_group) + "|"
                  + df["stage"].map(_q5c_stage_bucket))
    df["icell"] = (df["stage_days"].map(_q5c_days_bucket) + "|"
                   + df["climax_tier"].astype(str))
    df["icell_ok"] = df["tier"].isin(Q5C_IGNITE_TIERS)

    used = df.dropna(subset=["y"]).copy()
    if used.empty:
        return {}
    g1 = (used.groupby(["trade_date", "cell"])
          .agg(n=("y", "size"), hit=("y", "sum")).reset_index())
    pn = g1.pivot(index="trade_date", columns="cell", values="n") \
        .fillna(0).cumsum()
    ph = g1.pivot(index="trade_date", columns="cell", values="hit") \
        .fillna(0).cumsum()
    iu = used[used["icell_ok"]]
    in_ = pd.DataFrame()
    ih = pd.DataFrame()
    if not iu.empty:
        g2 = (iu.groupby(["trade_date", "icell"])
              .agg(n=("y", "size"), hit=("y", "sum")).reset_index())
        in_ = g2.pivot(index="trade_date", columns="icell", values="n") \
            .fillna(0).cumsum()
        ih = g2.pivot(index="trade_date", columns="icell", values="hit") \
            .fillna(0).cumsum()

    out_dates = sorted(df["trade_date"].unique())
    # 截止日 = t 往前第 3 个交易日: 该日标签的 t+1~t+3 都已到期
    cuts = [out_dates[max(0, i - Q5C_HORIZON)] for i in range(len(out_dates))]
    snap_n = pn.reindex(cuts, method="ffill").fillna(0)
    snap_h = ph.reindex(cuts, method="ffill").fillna(0)
    isnap_n = (in_.reindex(cuts, method="ffill").fillna(0)
               if not in_.empty else pd.DataFrame())
    isnap_h = (ih.reindex(cuts, method="ffill").fillna(0)
               if not ih.empty else pd.DataFrame())
    out: Dict[str, Dict[str, Any]] = {}
    for i, t in enumerate(out_dates):
        vals: Dict[str, Optional[float]] = {}
        total = 0
        for c in pn.columns:
            n = float(snap_n.iloc[i][c])
            h = float(snap_h.iloc[i][c])
            total += n
            vals[c] = (round(h / n, 4) if n >= Q5C_MIN_SAMPLE else None)
        ivals: Dict[str, Optional[float]] = {}
        itotal = 0
        for c in in_.columns:
            n = float(isnap_n.iloc[i][c])
            h = float(isnap_h.iloc[i][c])
            itotal += n
            ivals[c] = (round(h / n, 4) if n >= Q5C_MIN_SAMPLE else None)
        out[t] = {"burst": vals, "n": int(total), "cut": cuts[i],
                  "ignite": ivals, "ignite_n": int(itotal)}
    return out


def _q4c_stage_rate(stage: str, stage_days: Optional[float]) -> float:
    """Q4c 佐证: 阶段 x 天数 的 5 日 -8% 回撤实测基线."""
    d = 0 if stage_days is None else int(stage_days)
    if HMM_MAIN:
        row = Q4C_STAGE_RATE_HMM.get(stage)
        if row is None:
            return Q4C_STAGE_RATE_HMM_FALLBACK
        return row[0] if d <= 3 else (row[1] if d <= 7 else row[2])
    if stage == "advance":
        return 0.065 if d <= 3 else (0.054 if d <= 7 else 0.036)
    if stage == "climax":
        return 0.078 if d <= 3 else (0.115 if d <= 7 else 0.155)
    if stage == "diverge":
        return 0.085
    if stage == "ebb":
        return 0.112
    if stage == "ferment":
        return 0.078
    if stage == "ice":
        return 0.052
    return 0.111 if stage == "unknown" else 0.075


def _json(v: Any) -> Dict[str, Any]:
    if isinstance(v, dict):
        return v
    return {}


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


def _climax(prior3: Dict[str, float], stage: str, heat: float,
            crowd: float, break_pct: float) -> Tuple[float, str]:
    # 11 档里"高潮"是多档集合（climax + 高位冲高），按角色求和
    p = prob_sum(prior3, "climax")
    if in_role(stage, "hot"):
        p += 0.10
    if heat >= 0.75:
        p += 0.08
    if crowd >= 0.70:
        p += 0.08
    if break_pct >= 0.70:
        p += 0.06
    p = min(0.95, max(0.0, p))
    level = "high" if p >= 0.30 else ("mid" if p >= 0.15 else "low")
    return round(p, 4), level


def _load_b1_day(date: str) -> Tuple[Dict[str, Dict[str, Any]],
                                     Dict[str, Dict[str, Any]],
                                     Dict[str, Dict[str, Any]]]:
    """读取当日 B1 状态与模型预测, 与 v2 字段并存写入状态卡.

    B1 状态表按结构轴全量重建, 覆盖所有交易日; 模型预测只覆盖影子期,
    缺失日期只写状态字段, 不伪造概率。
    """
    state_rows = execute_query(
        """
        SELECT entity_key AS concept_code, structure, trend_band, trend_dir,
               state_b1, state_b1_pending, days
        FROM trade_rotation_state_b1
        WHERE state_version = 'state_b1' AND entity_type = 'concept'
          AND trade_date = %s
        """, (date,))
    b1_map = {str(r["concept_code"]): r for r in state_rows}
    pred_rows = execute_query(
        """
        SELECT concept_code, top_state, top_prob, p_state, p_structure,
               p_start_structural, p_ebb_structural
        FROM rotation_state_b1_shadow
        WHERE model_version = %s AND trade_date = %s
        """, (B1_Q2_VERSION, date))
    pred_map = {str(r["concept_code"]): r for r in pred_rows}
    q5c_rows = execute_query(
        """
        SELECT concept_code, score, rank_pct
        FROM rotation_q5c_b1_shadow
        WHERE model_version = %s AND trade_date = %s
        """, (B1_Q5C_VERSION, date))
    q5c_map = {str(r["concept_code"]): r for r in q5c_rows}
    return b1_map, pred_map, q5c_map


def compute_day(date: str, prior: Dict[str, Any],
                model1: Optional[Dict[str, Any]] = None,
                model3: Optional[Dict[str, Any]] = None) -> List[Dict[str, Any]]:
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
    b1_map, b1_pred_map, b1_q5c_map = _load_b1_day(date)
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
    for r in state.itertuples():
        code = str(r.concept_code)
        stage = str(r.stage)
        days = None if pd.isna(r.stage_days) else int(r.stage_days)
        conf = None if pd.isna(r.confidence) else float(r.confidence)
        inp = _json(r.inputs)
        heat = float(inp.get("heat_pct") or r.sentiment_score or 0.0)
        crowd = float(inp.get("crowding_pct") or r.crowding_pct or 0.0)
        break_pct = float(inp.get("break_pct") or 0.0)
        coverage = None if pd.isna(r.breadth_coverage) else float(r.breadth_coverage)

        p1 = probs1.get(code) or _prior(prior, stage, days, 1)
        p3 = probs3.get(code) or _prior(prior, stage, days, 3)
        # 定宽历史列投影：6 档下是恒等；11 档下按划分合并，避免 KeyError / 静默 0
        p1_six = project_to_six(p1)
        p3_six = project_to_six(p3)
        next1_status = ("validated" if (model1 or {}).get("gate")
                        else "experimental") if code in probs1 else "heuristic"
        next3_status = ("validated" if (model3 or {}).get("gate")
                        else "experimental") if code in probs3 else "heuristic"
        if next1_status == "validated" and next3_status == "validated":
            state_status = "validated"
        elif "experimental" in (next1_status, next3_status):
            state_status = "experimental"
        else:
            state_status = "heuristic"
        score = score_map.get(code, {})
        # B1 行: 结构/趋势档/方向来自独立状态表, 概率来自 B1 模型影子表
        b1_row = b1_map.get(code) or {}
        b1_pred = b1_pred_map.get(code) or {}
        b1_state = b1_row.get("state_b1")
        b1_structure = b1_row.get("structure")
        b1_band = b1_row.get("trend_band")
        b1_dir = b1_row.get("trend_dir")
        b1_pending = b1_row.get("state_b1_pending")
        b1_days = b1_row.get("days")
        b1_p_state = b1_pred.get("p_state")
        b1_p_struct = b1_pred.get("p_structure")
        # Q3b/Q4b 语义与 v2 一致: 已在发酵/推进/高潮不算新启动,
        # 已在退潮不算新退潮; 模型原始概率保留在 p_next3_b1/p_structure_b1 分布里。
        q3b_b1_raw = b1_pred.get("p_start_structural")
        q4b_b1_raw = b1_pred.get("p_ebb_structural")
        q3b_b1 = (None if b1_structure in ("ferment", "advance", "climax")
                  else q3b_b1_raw)
        q4b_b1 = (None if b1_structure == "ebb" else q4b_b1_raw)
        q5c_b1_row = b1_q5c_map.get(code) or {}
        q5c_b1 = q5c_b1_row.get("score")

        # Q3a 当期启动: 只用当期证据(点火档位、事件 E1), 不与未来概率合成。
        # 旧实现把 ML 未来概率并入 p_now, 与"今天是否已经启动"不同源,
        # 现按问题域契约拆分, 旧合成值保留在 start_evidence 便于对照。
        tier = None
        if code in ig_map:
            tier = str(ig_map[code].tier)
        tier_p = {"T1": 0.85, "T2": 0.75, "T3": 0.35}.get(tier, 0.0)
        e1_hit = code in e1_codes
        # 旧合成字段 p_now 仍按 0.6 映射 E1, 保持历史对照口径不变
        e1_p = 0.60 if e1_hit else 0.0
        ml_p = float(start_map.get(code) or 0.0)
        p_now = round(max(tier_p, e1_p), 4)
        # Q3a 行体检(2026-11-12): 点火档位 5 日内 62.6% 进入高潮, 语义是加速确认;
        # E1 90.1% 从未启动状态触发、43.1% 5 日内进入启动, 语义才是"已经启动"。
        # 主口径切到 E1(evt_v6), 点火档位降为佐证, 不再冒充启动概率。
        p_now_primary = 1.0 if e1_hit else 0.0
        # Q3a 位置分级: E1 定义内按位置细分, strong 0.30-0.40 / deep <0.15
        ppos_v = ppos_map.get(code)
        grade = None
        if e1_hit and ppos_v is not None:
            if 0.30 <= ppos_v < 0.40:
                grade = "strong"
            elif ppos_v < 0.15:
                grade = "deep"
            else:
                grade = "normal"
        # 点火启动型: 点火且当日位置 <0.40, 对应试算增量 +19.9pp 的子集
        rule_start = bool(tier) and ppos_v is not None and ppos_v < 0.40
        ferment_sig = float(stage_map.get((code, "stage_ferment"), 0.0))
        ebb_sig = float(stage_map.get((code, "stage_ebb"), 0.0))
        # Q3b 主口径(2026-11-13): 直接用 Q2 n3 的 P(发酵)+P(推进)。
        # 行体检(未启动子集 45,756 行): n3 导出均值 13.5% 对实际 13.4%, 五档单调
        # (1.6%->2.7% 至 34.0%->27.4%), 最高 20% 启动率 27.4%(基线 13.4%),
        # 前后段稳定; 单独二分类反而更差(最高 20% 20.9%, 前两档高估), 故不另训模型。
        # 已在发酵/推进/高潮的概念不算新启动, 避免把状态粘性误判为启动。
        # 11 档(2026-11-26 定稿): 启动 = 走高。目标档随起点档变化, 不是固定集合:
        # 静档(冰点/中位缩量/中位分歧/高位横盘) -> 比自己强且属"向上动"的档。
        # 已在向上动档的概念不算新启动, 避免把状态粘性误判为启动。
        if HMM_MAIN:
            _sp, start_targets_now = start_prob(p3, stage)
            start_eligible = _sp is not None
        else:
            start_targets_now = ()
            start_eligible = not in_role(stage, "started")
        if not start_eligible:
            # 已经在向上动的档里 → "启动概率"没有定义域。
            # 这里必须写 NULL 而不是 0: 0 会被下游当成"启动概率为零"参与排序与均值,
            # 和"不适用"完全不是一回事(2026-11-26 修正)。
            n3_start = None
            n3_start_status = "unavailable"
        else:
            n3_start = round(_sp if HMM_MAIN else prob_sum(p3, "start"), 4)
            n3_start_status = "validated" if code in probs3 else "heuristic"
        # 纯历史先验(不含 n3 实时预测), 作佐证对照
        prior_pure = _prior(prior, stage, days, 3)
        if not start_eligible:
            prior_start = None
        elif HMM_MAIN:
            prior_start = round(start_prob(prior_pure, stage)[0] or 0.0, 4)
        else:
            prior_start = round(prob_sum(prior_pure, "start"), 4)
        # 内部打分需要数值: 不适用时按 0 参与 max/阈值判断, 但落库值仍是 None
        n3_num = 0.0 if n3_start is None else n3_start
        # 旧实现 max 合成值, 仅供对照, 不参与页面排序
        p_next3 = round(max(ml_p, ferment_sig, n3_num), 4)
        # 主口径 = n3 导出; 旧 ML 5 日(收益标签)降为佐证
        p_next3_primary = n3_start
        start_next3_status = n3_start_status
        # 主口径 E1 命中即确认启动; 点火档位降为佐证, 只进入疑似
        if e1_hit:
            start_state = "confirmed"
        elif tier in ("T1", "T2") \
                or (n3_num >= 0.20 and start_eligible) \
                or p_now >= 0.30:
            start_state = "suspected"
        else:
            start_state = "none"
        # E1 主口径跟随 Q6 的 evt_v6 可信度 (shadow); 点火佐证为 experimental
        if e1_hit:
            start_status = "shadow"
        elif tier or ml_p > 0:
            start_status = "experimental"
        else:
            start_status = "heuristic"
        start_evidence = {
            "tier": tier, "e1": e1_hit,
            "e1_grade": grade,
            "ppos": None if ppos_v is None else round(ppos_v, 4),
            "start_model": round(ml_p, 4),
            "stage_ferment_3d": round(ferment_sig, 4),
            "stage_ebb_3d": round(ebb_sig, 4),
            "prior_3d_ferment_advance": None if prior_start is None else round(prior_start, 4),
            "n3_ferment_advance": None if n3_start is None else round(n3_start, 4),
            "start_applicable": start_eligible,
            # 视野标注: Q3a 为当期确认(0 日), Q3b 为未来 3 日阶段口径, 不得互相比较
            "now_target": "start_now", "now_horizon": 0,
            "next3_target": Q3B_TARGET, "next3_horizon": 3,
            # 主口径: Q3a 取 E1 事件(evt_v6), Q3b 取 Q2 n3 的阶段概率导出
            "now_primary_algorithm": "event",
            "now_primary_signal": "E1" if e1_hit else None,
            "next3_primary_algorithm": "stage_n3",
            "next3_status": start_next3_status,
            # 旧实现 max 合成值, 仅供对照, 不参与页面排序
            "legacy_start_now": round(max(tier_p, e1_p, ml_p), 4),
            "legacy_start_next3": round(
                max(max(tier_p, e1_p, ml_p), ferment_sig,
                    0.0 if prior_start is None else prior_start), 4),
            "core_ret5": (None if code not in ig_map else
                          (None if pd.isna(ig_map[code].core_ret5)
                           else float(ig_map[code].core_ret5))),
            "first_n": (None if code not in ig_map else
                        (None if pd.isna(ig_map[code].first_n)
                         else int(ig_map[code].first_n))),
        }

        p_climax, climax_level = _climax(p3, stage, heat, crowd, break_pct)

        p_ebb10 = p5_map.get((code, 10))
        p_ebb20 = p5_map.get((code, 20))
        # Q4b 主口径(2026-11-13): 3 日退潮概率, 与短周期页面一致。
        # 行体检(未退潮子集 58,183 行, 3 日基线 4.8%): n3 P(ebb) 最高 20% 实际
        # 退潮 13.0%, 最低 20% 0.8%, 区分 12.2pp(2.7 倍); 阶段x风险条件先验 9.1pp;
        # 10 日先验在 advance 上方向相反(高先验组退潮率反而低 11.7pp)。
        # 事件实测: B1a 之后 3 日退潮 25.7%, B3 仅 5.0%(确认类, 不作预警)。
        # 11 档(2026-11-26 定稿): 退潮 = 走低。起点限语义向上、相对高位的档
        # (中位涨停/主升/高潮/高位滞涨/高位横盘/高位冲高); 中位缩量、中位分歧
        # 本身已在退潮过程中, 不作起点。落点限更低且无涨停梯队的弱势档。
        if HMM_MAIN:
            _ep, ebb_targets_now = ebb_prob(p3, stage)
            ebb_eligible = _ep is not None
        else:
            ebb_targets_now = ()
            ebb_eligible = not in_role(stage, "ebb")
        if not ebb_eligible:
            # 同 Q3b: 已经在弱档里, "退潮概率"没有定义域, 写 NULL 不写 0
            n3_ebb = None
            n3_ebb_status = "unavailable"
        else:
            n3_ebb = round(_ep if HMM_MAIN else prob_sum(p3, "ebb"), 4)
            n3_ebb_status = "validated" if code in probs3 else "heuristic"
        # 水平校准(仅 11 档): 模型在下跌段系统性偏低, 用近 20 个已实现日的
        # 实际/预测比整体缩放。只动水平不动排序, 详见 q4b_calib 模块注释。
        q4b_mult = q4b_calib.latest_mult(date) if HMM_MAIN else 1.0
        n3_ebb_raw = n3_ebb
        if n3_ebb is not None and abs(q4b_mult - 1.0) > 1e-9:
            n3_ebb = q4b_calib.calibrate(n3_ebb, q4b_mult)
        _prior_ebb = _prior(prior, stage, days, 3)
        if not ebb_eligible:
            prior_ebb3 = None
        elif HMM_MAIN:
            prior_ebb3 = round(ebb_prob(_prior_ebb, stage)[0] or 0.0, 4)
        else:
            prior_ebb3 = round(prob_sum(_prior_ebb, "ebb"), 4)
        # 历史 10 日先验保留为对照(仅登记, 不进主口径)
        p_ebb10_prior = _ebb_prior(prior, stage, days)
        if not ebb_eligible:
            p_ebb10_primary = None
            ebb10_status = "unavailable"
        else:
            p_ebb10_primary = n3_ebb
            ebb10_status = n3_ebb_status
        ebb_source: Dict[str, Any] = {}
        # P5 有输出用 P5; 缺失时用历史回撤先验 (heuristic), 不使用风险分位
        if p_ebb10 is None:
            p_ebb10, src10, n10 = dd_lookup(dd_prior.get(10) or {}, stage, crowd)
            ebb_source["10"] = {"source": src10, "samples": n10}
        else:
            ebb_source["10"] = {"source": "p5", "samples": None}
        if p_ebb20 is None:
            p_ebb20, src20, n20 = dd_lookup(dd_prior.get(20) or {}, stage, crowd)
            ebb_source["20"] = {"source": src20, "samples": n20}
        else:
            ebb_source["20"] = {"source": "p5", "samples": None}

        # Q4a 当期风险 v2 主口径: 换手为主, 拥挤为辅, 越大风险越高
        q4a_v = q4a_map.get(code)
        q4a_level = (None if q4a_v is None else
                     ("高" if q4a_v >= 0.80 else
                      ("中" if q4a_v >= 0.50 else "低")))
        # Q4c 大幅回撤主口径(2026-11-13): 未来 5 日 -8%, Q4a 风险分箱校准。
        # 标签 5 日才到期, build_q4c_series 已按 t-5 截断, 这里只做查表。
        q4c_cal = prior.get("q4c") if isinstance(prior, dict) else None
        q4c_bin = _q4c_bin(q4a_v)
        q4c_rate = ((q4c_cal or {}).get("bins") or {}).get(q4c_bin) \
            if q4c_bin else None
        q4c_status = "validated" if q4c_rate is not None else "unavailable"
        q4c_stage = _q4c_stage_rate(stage, days)
        # Q4c 佐证(2026-11-14): 波动+拥挤复合分桶的历史命中率
        q4c_vc_bucket = ((q4c_cal or {}).get("vol_buckets") or {}).get(code)
        q4c_vc_rate = ((q4c_cal or {}).get("vol_bins") or {}).get(q4c_vc_bucket) \
            if q4c_vc_bucket is not None else None
        # P2.5 切换(2026-11-17): vol_crowd 升为 Q4c V2 主口径;
        # 概率仍用 20 桶校准, 加 1e-4 * 原始分做 tie-breaker (显示精度不变),
        # 避免 Top20 多个概念同概率无法排序。V1 保留为证据与回滚。
        q4c_vc_raw = ((q4c_cal or {}).get("vol_scores") or {}).get(code)
        q4c_v2_rate = None
        if q4c_vc_rate is not None:
            q4c_v2_rate = q4c_vc_rate + (
                Q4C_TIE_W * float(q4c_vc_raw) if q4c_vc_raw is not None else 0.0)
        q4c_primary_rate = q4c_v2_rate
        q4c_primary_status = ("experimental" if q4c_v2_rate is not None
                              else "unavailable")
        # S9 信号长表: 只写宽表无法归因的分量与佐证, 主口径仍落状态卡。
        # 新增算法时在这里加一条 signal_key 即可, 不再给状态卡加列。
        signals = [
            {"signal_key": "q3a_rule_now", "value": round(tier_p, 4),
             "value_text": tier,
             "status": "experimental" if tier else "unavailable",
             "evidence": {"tier": tier, "in_sample": True,
                          "role": "佐证: 加速确认, 非启动"}},
            {"signal_key": "q3a_event_now",
             "value": 1.0 if e1_hit else 0.0,
             "value_text": ("+".join(sorted(e1_names.get(code) or ()))
                            if e1_hit else None),
             "status": "shadow" if e1_hit else "unavailable",
             "evidence": {"event": ("+".join(CARD_START_EVENTS) if HMM_MAIN
                                    else "E1"),
                          "version": CARD_EVENT_VERSION,
                          "role": "主口径: 当期启动"}},
            {"signal_key": "q3a_e1_grade",
             "value": None,
             "value_text": grade,
             "status": "shadow" if grade else "unavailable",
             "evidence": {"ppos": None if ppos_v is None else round(ppos_v, 4),
                          "rule": "strong: 0.30-0.40; deep: <0.15"}},
            {"signal_key": "q3a_event_e4",
             "value": 1.0 if code in e4_codes else 0.0,
             "value_text": "E4" if code in e4_codes else None,
             "status": "shadow" if code in e4_codes else "unavailable",
             "evidence": {"event": "E4", "version": CARD_EVENT_VERSION,
                          "role": "佐证: 指向中位分歧的预警事件"}},
            {"signal_key": "q3a_rule_start",
             "value": 1.0 if rule_start else 0.0,
             "value_text": tier if rule_start else None,
             "status": "experimental" if rule_start else "unavailable",
             "evidence": {"tier": tier,
                          "ppos": None if ppos_v is None else round(ppos_v, 4),
                          "role": "佐证: 低位点火"}},
            # Q3b: n3 分布上的启动概率。6 档 = P(发酵)+P(推进) 固定集合;
            # 11 档 = P(进入比自己强且属向上动的档), 目标随当前档变化, 故 target
            # 标成 rise_rank, 并把本次的 from/to 一起留下——跨档的数值不可比。
            {"signal_key": "q3b_n3_start", "value": n3_start,
             "status": n3_start_status,
             "evidence": {"horizon": 3, "target": Q3B_TARGET,
                          "from": ("state_model_n3" if not HMM_MAIN else stage),
                          "to": (None if not HMM_MAIN else list(start_targets_now)),
                          "applicable": start_eligible,
                          "role": ("主口径: 未来启动概率" if not HMM_MAIN
                                   else "未来 3 日走高(11 档相对口径)")}},
            {"signal_key": "q3b_prior_3d", "value": prior_start,
             "status": "unavailable" if prior_start is None else "heuristic",
             "evidence": {"horizon": 3, "stage": ("up_move" if HMM_MAIN else "ferment+advance"),
                          "role": "佐证: 纯历史先验, 覆盖全但弱(最高 20% 16.9%)"}},
            # Q3b 主口径(2026-11-18): B1 12 类折回结构后的发酵+推进概率
            {"signal_key": "q3b_b1_start", "value": q3b_b1,
             "status": "validated" if q3b_b1 is not None else "unavailable",
             "evidence": {"horizon": 3, "target": Q3B_TARGET,
                          "from": B1_Q2_VERSION,
                          "role": "主口径: B1 12 类折回结构的发酵+推进"}},
            # Q2 规则兜底: 按当前阶段+天数桶取历史 3 日众数阶段
            {"signal_key": "q2_rule_mode_stage", "value": None,
             "value_text": (max(p3, key=p3.get) if p3 else None),
             "status": "heuristic" if p3 else "unavailable",
             "evidence": {"horizon": 3, "distribution": p3,
                          "method": "历史阶段转移众数"}},
            # Q4b: n3 分布上的退潮概率。6 档 = P(ebb); 11 档 = P(进入更弱的档),
            # 目标随当前档变化, 跨档不可比。
            {"signal_key": "q4b_n3_ebb", "value": n3_ebb,
             "status": n3_ebb_status,
             "evidence": {"horizon": 3, "target": Q4B_TARGET,
                          "from": ("state_model_n3" if not HMM_MAIN else stage),
                          "to": (None if not HMM_MAIN else list(ebb_targets_now)),
                          "applicable": ebb_eligible,
                          "raw": n3_ebb_raw,
                          "calib_mult": round(q4b_mult, 4),
                          "role": ("主口径: 3 日退潮概率" if not HMM_MAIN
                                   else "未来 3 日走低(11 档相对口径)")}},
            # 校准前的原始模型概率: 校准模块只读它, 避免用"已校准值"再算校准
            # 形成自我反馈(那样 mult 会被自己压低, 说不清是模型还是校准在起作用)。
            {"signal_key": "q4b_n3_ebb_raw", "value": n3_ebb_raw,
             "status": n3_ebb_status,
             "evidence": {"horizon": 3, "target": Q4B_TARGET,
                          "from": ("state_model_n3" if not HMM_MAIN else stage),
                          "applicable": ebb_eligible,
                          "role": "校准前原始概率(仅供校准与复算)"}},
            {"signal_key": "q4b_prior_ebb_3d", "value": prior_ebb3,
             "status": ("heuristic" if ebb_eligible else "unavailable"),
             "evidence": {"horizon": 3, "target": Q4B_TARGET,
                          "method": "阶段+天数桶历史频率",
                          "role": "佐证: 纯历史基率, 区分 9.1pp"}},
            # Q4b 主口径(2026-11-18): B1 结构头 3 日退潮概率
            {"signal_key": "q4b_b1_ebb", "value": q4b_b1,
             "status": "validated" if q4b_b1 is not None else "unavailable",
             "evidence": {"horizon": 3, "target": Q4B_TARGET,
                          "from": B1_Q2_VERSION,
                          "role": "主口径: B1 结构头 3 日退潮概率"}},
            # 位置佐证: 第二层定性时对退潮 AUC 0.671; 主口径 n3 三分位内仍单调
            # (n3 高档内: 位置低 0.5% / 中 8.5% / 高 16.6%), 方向是位置越高越危险
            {"signal_key": "q4b_pos_ebb",
             "value": None if ppos_v is None else round(ppos_v, 4),
             "status": "validated" if ppos_v is not None else "unavailable",
             "evidence": {"horizon": 3, "target": Q4B_TARGET,
                          "field": "ppos20",
                          "role": "佐证: 位置越高, 3 日内进入退潮概率越大",
                          "direction": "同向"}},
            # 10 日先验降为历史对照: advance 阶段高先验组退潮率反而低 11.7pp
            {"signal_key": "q4b_prior_ebb_10d", "value": p_ebb10_prior,
             "status": ("heuristic" if p_ebb10_prior is not None
                        else "unavailable"),
             "evidence": {"horizon": 10, "target": "stage_ebb",
                          "method": "阶段+天数桶历史进入退潮频率",
                          "role": "历史: 10 日视野, 已降为对照"}},
            {"signal_key": "q4c_ebb_20d", "value": p_ebb20,
             "status": ("experimental" if (code, 20) in p5_map
                        else ("heuristic" if p_ebb20 is not None else "unavailable")),
             "evidence": ebb_source.get("20")},
            # Q4c V1 证据(2026-11-13): Q4a 风险分箱校准, P2 起降为证据
            {"signal_key": "q4c_risk_cal_5d", "value": q4c_rate,
             "status": q4c_status,
             "evidence": {"horizon": 5, "target": "fwd_drawdown_le_-8pct",
                          "bin": q4c_bin,
                          "samples": (q4c_cal or {}).get("n"),
                          "from": "q4a_risk_v2",
                          "method": "逐日扩张窗口分箱, 只用到期样本",
                          "role": "V1 证据: Q4a 风险分箱校准"}},
            {"signal_key": "q4c_stage_5d", "value": round(q4c_stage, 4),
             "status": "heuristic",
             "evidence": {"horizon": 5, "stage": stage, "stage_days": days,
                          "role": "佐证: 阶段x天数实测基线"}},
            # Q4c V2 主口径(2026-11-17): 波动+拥挤复合分, 20 桶校准 + raw tie-breaker。
            {"signal_key": "q4c_vol_crowd_5d", "value": q4c_v2_rate,
             "status": q4c_primary_status,
             "evidence": {"horizon": 5, "target": "fwd_drawdown_le_-8pct",
                          "bucket": q4c_vc_bucket, "buckets": Q4C_VOL_BUCKETS,
                          "raw_score": q4c_vc_raw,
                          "from": "vol20+crowding_pct",
                          "formula": "0.65*20日波动率分位 + 0.35*拥挤分位",
                          "direction": "同向",
                          "read": "分位越高, 5 日内出现 8% 回撤的概率越大",
                          "role": "主口径 V2: 波动+拥挤复合风险; 1e-6 raw tie-breaker"}},
            {"signal_key": "q4a_risk_v2",
             "value": None if q4a_v is None else round(q4a_v, 4),
             "value_text": q4a_level,
             "status": "validated" if q4a_v is not None else "unavailable",
             "evidence": {
                 "formula": "0.65*换手分位 + 0.35*拥挤分位",
                 "turnover_pct": (None if pd.isna(r.turnover_pct)
                                  else round(float(r.turnover_pct), 4)),
                 "crowding_pct": (None if pd.isna(r.crowding_pct)
                                  else round(float(r.crowding_pct), 4)),
                 "level_rule": ">=0.80 高, >=0.50 中, 其余低",
                 "role": "主口径: 当期风险",
             }},
            # Q4a 佐证: 位置分叉。同样高的风险分, 位置决定风险类型。
            # 行体检(2026-11-13): 高风险 x 低位 未来 5 日回撤 -4.97%、收益 -0.92%,
            # 退潮率仅 5.6%; 高风险 x 高位 回撤 -3.23%、退潮率 31.5%。
            # 主口径只回答回撤幅度, 分不清"高位过热"与"下跌放量", 由本格补足。
            {"signal_key": "q4a_pos_branch",
             "value": None if ppos_v is None else round(ppos_v, 4),
             "value_text": (None if (ppos_v is None or q4a_v is None or q4a_v < 0.8)
                            else ("高位过热" if ppos_v >= 0.7
                                  else ("低位放量" if ppos_v <= 0.3 else "中位偏高"))),
             "status": ("validated" if (ppos_v is not None and q4a_v is not None
                                        and q4a_v >= 0.8) else "unavailable"),
             "evidence": {
                 "risk_v2": None if q4a_v is None else round(q4a_v, 4),
                 "ppos20": None if ppos_v is None else round(ppos_v, 4),
                 "branch_rule": "风险>=0.80 时: 位置>=0.70 高位过热 / <=0.30 低位放量",
                 "high_pos": "退潮率 31.5%, 回撤 -3.23%",
                 "low_pos": "退潮率 5.6%, 回撤 -4.97%",
                 "role": "佐证: 区分过热退潮与下跌放量",
             }},
            # Q4a 佐证: 风险标记明细。控制主口径后只在高风险组保留 0.42pp 回撤差,
            # 退潮率无增量, 因此只作弱同向佐证, 不参与打分。
            {"signal_key": "q4a_rule_flags",
             "value": (0.0 if not isinstance(r.risk_flags, list)
                       else float(len(r.risk_flags))),
             "value_text": (",".join(str(x) for x in r.risk_flags)
                            if isinstance(r.risk_flags, list) and r.risk_flags
                            else None),
             "status": ("validated"
                        if isinstance(r.risk_flags, list) and r.risk_flags
                        else "unavailable"),
             "evidence": {"flags": (r.risk_flags
                                    if isinstance(r.risk_flags, list) else []),
                          "role": "佐证(弱): 高位板/拥挤/背离/断板标记"}},
        ]

        opp = score.get("opportunity_pct")
        if opp is None:
            p_opp, opp_status, opp_src = 0.5, "no_evidence", "none"
        else:
            p_opp = float(opp)
            opp_status = str(score.get("opportunity_status") or "validated")
            opp_src = str(score.get("opportunity_source") or "event")

        # Q7 事件门控: 六档只认 E1/T1T2(2026-11-15); 11 档改认 B0/E5/E2/T1T2(2026-11-27,
        # 依据是 evt_v7 事件对未来 3 日 burst 的两切分稳健增量, 见 state_roles.opp_gate_sources)。
        opp_gate = (opp_status == "validated" and opp_src in Q7_GATE_SOURCES)
        if HMM_MAIN:
            # 11 档三次定稿(2026-11-27): 机会轴 = 结构上行迁移概率(该档位未来 10 日
            # 走高到更强档的转移先验), 不再要求事件触发, 324 行每天都有值。
            # 理由: 事件门控版只有 7/324 行有值; 事件对未来 10 日超额无增量;
            # 用历史超额拟合档位会随窗口翻转; 线性"位置+迹象-过热"对上行迁移 AUC 只有 0.669。
            signals.append({
                "signal_key": "q7_event_opportunity",
                "value": round(p_opp, 4),
                "status": "validated",
                "evidence": {
                    "source": opp_src,
                    "role": "主口径: 结构机会 = P(未来 10 日走高|档位), 非收益预测",
                    "audit": Q7_AUDIT_TEXT,
                },
            })
            opp_status = "validated"
        elif opp_gate:
            opp_status = "shadow"
            signals.append({
                "signal_key": "q7_event_opportunity",
                "value": round(p_opp, 4),
                "status": "shadow",
                "evidence": {
                    "source": opp_src,
                    "gate": list(Q7_GATE_SOURCES),
                    "role": "主口径: 事件门控机会分位",
                    "audit": Q7_AUDIT_TEXT,
                },
            })
        elif opp is not None and opp_status == "validated":
            # 观察类事件(E4/B2 六档; B3/B1b/E2 十一档): 只留证据, 不进机会主口径。
            # 十一档下这些源对未来 3 日 burst 仍有 +4~+12pp 的增量, 所以保留数值并
            # 标 experimental, 否则页面会把"有事件"错显示成"无事件机会"。
            watch = opp_src in Q7_WATCH_SOURCES
            signals.append({
                "signal_key": "q7_event_watch",
                "value": round(float(opp), 4),
                "status": "experimental",
                "value_text": opp_src,
                "evidence": {"source": opp_src,
                             "gate": list(Q7_GATE_SOURCES),
                             "note": "观察类事件, 不计入机会主口径",
                             "audit": Q7_AUDIT_TEXT},
            })
            if watch:
                p_opp, opp_status = float(opp), "experimental"
            else:
                p_opp, opp_status, opp_src = None, "unavailable", "none"
        else:
            p_opp, opp_status, opp_src = None, "unavailable", "none"

        strength = score.get("strength_pct")
        strength = None if strength is None else float(strength)
        risk_pct_v = score.get("risk_pct")
        risk_pct_v = 0.0 if risk_pct_v is None else float(risk_pct_v)
        # Q7 规则合成: 启动(当期/未来) + 强度 + 风险, 作为事件口径的佐证
        opp_rule = (0.35 * float(p_now_primary or 0)
                    + 0.30 * float(p_next3_primary or 0)
                    + 0.20 * float(strength or 0)
                    + 0.15 * (1.0 - risk_pct_v))
        signals.append({
            "signal_key": "q7_rule_composite",
            "value": round(min(1.0, max(0.0, opp_rule)), 4),
            "status": "experimental",
            "evidence": {
                "formula": "0.35*start_now + 0.30*start_next3 + 0.20*strength + 0.15*(1-risk)",
                "note": "规则合成, 事件口径缺失时的佐证, 不替代 Q7 主口径",
            },
        })
        # B1.3 影子: Q5b 当日结构作为 Q7/Q8 的确认佐证, 不改排序与标签
        q5b_tier = (str(ds_map[code].get("tier") or "")
                    if ds_ok and code in ds_map else None)
        q5b_gate = q5b_tier in ("burst", "rising")
        decision = score.get("decision_tag")
        signals.append({
            "signal_key": "q7_q5b_gate",
            "value": 1.0 if q5b_gate else 0.0,
            "value_text": q5b_tier,
            "status": "experimental" if ds_ok else "unavailable",
            "evidence": {
                "q5b_tier": q5b_tier,
                "gate_tiers": ["burst", "rising"],
                "role": "佐证: 当日结构确认, 不改 Q7 排序",
                "audit": "Q7 top20 ∩ gate: burst3 8.4% vs 3.6%, advance5 56.7% vs 39.1%",
            },
        })
        signals.append({
            "signal_key": "q8_q5b_flag",
            "value": 1.0 if q5b_gate else 0.0,
            "value_text": decision,
            "status": "experimental" if decision else "unavailable",
            "evidence": {
                "decision_tag": decision,
                "q5b_tier": q5b_tier,
                "role": "佐证: 组合判断的当日结构确认, 不改 Q8 标签",
            },
        })
        # ---- P1/P2 补格: 事件与截面口径, 只写长表, 不改宽表主口径 ----
        ev_types = event_map.get(code, set())
        ev_text = ",".join(sorted(ev_types)) if ev_types else None
        # Q4a 佐证: B3 涨停腰斩 = 退潮已启动。10 日口径: 事件后 5 日反弹 +0.94%,
        # 10 日 -2.31%(非事件 -1.01%); 控制主口径后高风险组 10 日 -5.24%。
        # 与主口径的 5 日回撤视野不同, 已在 evidence 标注, 不直接比较。
        b3_hit = "B3" in ev_types
        signals.append({
            "signal_key": "q4a_event_b3",
            "value": 1.0 if b3_hit else 0.0,
            "value_text": "B3" if b3_hit else None,
            "status": "shadow" if b3_hit else "unavailable",
            "evidence": {"event": "B3", "version": CARD_EVENT_VERSION, "horizon": 10,
                         "post_5d": 0.94, "post_10d": -2.31,
                         "role": "佐证(反向): 退潮已启动, 10 日视野"},
        })
        # Q1 × EVENT: 事件暗示的档位 (11 档下用事件靶子表, 6 档下沿用发酵/退潮)
        # 只在有事件的日子给值; 它回答的是"事件指向哪个档", 不是"现在真的是哪个档"。
        event_stage = None
        implied_stages = []
        if HMM_MAIN:
            _targets = event_target()
            implied_stages = sorted({s for et in ev_types
                                     for s in (_targets.get(et) or ())})
            if implied_stages:
                event_stage = ",".join(HMM_LABELS.get(s, s) for s in implied_stages)
        else:
            for et in ("E1", "E4", "B3", "B1a"):
                if et in ev_types:
                    event_stage = "ebb" if et in ("B3", "B1a") else "ferment"
                    break
        signals.append({
            "signal_key": "q1_event_stage", "value": None,
            "value_text": event_stage,
            "status": "shadow" if event_stage else "unavailable",
            "evidence": {"events": ev_text,
                         "implied_stages": implied_stages or None,
                         "role": ("佐证: 今日事件指向的档位(事件靶子表), "
                                  "与主口径状态对照看事件是否走在状态前面"
                                  if HMM_MAIN else
                                  "E1/E4 -> 发酵, B3/B1a -> 退潮, 只作阶段佐证")},
        })
        # Q2 × EVENT: 事件路径 -> 次日分布
        # 6 档时代这条是"粗映射"(E1/E4 -> ferment 0.55, B3/B1a -> ebb 0.60), 未校准。
        # 11 档下改成有定义的口径: 取当日事件在 evt_v7 契约里指向的目标档
        # (event_target), value = 模型次日分布落在这些档的合计概率。
        # 读法: 事件说"该去 A 档", 模型给 A 档的概率合计是多少; 两者背离时以主口径
        # 为准, 这条只提示"事件与分布是否同向"。这条是契约(规则)给出, 不是模型。
        if HMM_MAIN:
            tgt: List[str] = []
            for et in sorted(ev_types):
                for st in _event_target_map().get(et, ()):
                    if st not in tgt:
                        tgt.append(st)
            if tgt:
                p2_event = round(sum(float(p1.get(st) or 0.0)
                                     for st in tgt), 4)
                t2_event = "+".join(HMM_LABELS.get(st, st) for st in tgt)
                _p2_note = ("事件靶子表(v7)指向的档位; value=模型次日分布在这些档"
                            "的合计概率")
            else:
                p2_event, t2_event = None, None
                _p2_note = "当日事件在 v7 契约里没有目标档"
        else:
            if "E1" in ev_types or "E4" in ev_types:
                p2_event, t2_event = 0.55, "ferment"
            elif "B3" in ev_types or "B1a" in ev_types:
                p2_event, t2_event = 0.60, "ebb"
            else:
                p2_event, t2_event = None, None
            _p2_note = "事件后路径粗映射, 未校准"
        signals.append({
            "signal_key": "q2_event_path", "value": p2_event,
            "value_text": t2_event,
            "status": "heuristic" if p2_event is not None else "unavailable",
            "evidence": {"horizon": 1, "method": _p2_note,
                         "events": sorted(ev_types) or None},
        })
        # Q3b × EVENT: 事件窗口内的启动概率
        # 6 档: E1 25.7% / E4 34.5%(2026-11-13 实测); 11 档: 每个事件未来 3 日
        # "走高到更强档"的实测发生率(2025-01-13~2026-11-24, evt_v7)。
        if HMM_MAIN:
            p3_event = None
            hit = [(_EVENT_UP3_HMM.get(et), et) for et in ev_types
                   if _EVENT_UP3_HMM.get(et) is not None]
            if hit:
                p3_event, ev_best = max(hit)
            else:
                ev_best = None
            _ev_note = ("事件窗口: 11 档走高基率 "
                        + " / ".join(f"{k} {v:.0%}" for k, v in
                                     sorted(_EVENT_UP3_HMM.items(),
                                            key=lambda x: -x[1])))
        elif "E1" in ev_types:
            p3_event, ev_best, _ev_note = 0.26, "E1", "实测校准(2026-11-13)"
        elif "E4" in ev_types:
            p3_event, ev_best, _ev_note = 0.35, "E4", "实测校准(2026-11-13)"
        else:
            p3_event, ev_best, _ev_note = None, None, None
        signals.append({
            "signal_key": "q3b_event_launch", "value": p3_event,
            "status": "heuristic" if p3_event is not None else "unavailable",
            "evidence": {"horizon": 3, "event": ev_best,
                         "method": "事件窗口, 实测基率",
                         "baseline": _UP3_BASE_HMM if HMM_MAIN else 0.134,
                         "role": "佐证: 今日事件对应的 3 日走高实测发生率"},
        })
        # Q3b × RULE: 阶段基线(11 档走用实测表, 6 档沿用原校准)
        if HMM_MAIN:
            p3_rule = _STAGE_UP3_HMM.get(stage)
            if p3_rule is None:
                p3_rule = None
            p3_rule_status = "heuristic" if p3_rule is not None else "unavailable"
            p3_rule_ev = {"horizon": 3, "stage": stage,
                          "eligible": stage in _STAGE_UP3_HMM,
                          "role": "佐证: 当前档的 3 日走高实测基率"
                                  "(不可算的档不写值, 避免拿 0 冒充低概率)"}
        elif tier in ("T1", "T2"):
            p3_rule, p3_rule_status = 0.34, "heuristic"
            p3_rule_ev = {"horizon": 3, "stage": stage, "tier": tier,
                          "role": "佐证: 阶段基线+点火覆盖"}
        elif stage == "diverge":
            p3_rule, p3_rule_status = 0.19, "heuristic"
            p3_rule_ev = {"horizon": 3, "stage": stage, "role": "佐证: 阶段基线"}
        elif stage == "ebb":
            p3_rule, p3_rule_status = 0.11, "heuristic"
            p3_rule_ev = {"horizon": 3, "stage": stage, "role": "佐证: 阶段基线"}
        elif stage == "ice":
            p3_rule, p3_rule_status = 0.08, "heuristic"
            p3_rule_ev = {"horizon": 3, "stage": stage, "role": "佐证: 阶段基线"}
        else:
            p3_rule, p3_rule_status = 0.13, "heuristic"
            p3_rule_ev = {"horizon": 3, "stage": stage, "role": "佐证: 阶段基线"}
        signals.append({
            "signal_key": "q3b_rule_tier", "value": p3_rule,
            "status": p3_rule_status,
            "evidence": p3_rule_ev,
        })
        # Q4b × RULE: 退潮实测基线
        # 6 档按阶段×停留天数(2026-11-13); 11 档按档位(2025-01-13~2026-11-24):
        # 中位涨停 31.7% / 高位横盘 26.6% / 高位滞涨 24.2% / 主升 15.8% /
        # 高位冲高 11.7% / 高潮 6.9%; 低位与中位静档无"退潮"定义, 不写值。
        if HMM_MAIN:
            p4b_rule = _STAGE_DOWN3_HMM.get(stage)
            p4b_rule_status = "heuristic" if p4b_rule is not None else "unavailable"
            p4b_rule_ev = {"horizon": 3, "stage": stage,
                           "role": "佐证: 当前档的 3 日走低实测基率"}
        elif stage == "advance":
            p4b_rule = 0.07 if days <= 3 else (0.13 if days <= 7 else 0.21)
            p4b_rule_status, p4b_rule_ev = "heuristic", {
                "horizon": 3, "stage": stage, "stage_days": days,
                "role": "佐证: 阶段x停留天数历史基线"}
        elif stage == "climax":
            p4b_rule = 0.11 if days <= 3 else (0.25 if days <= 7 else 0.27)
            p4b_rule_status, p4b_rule_ev = "heuristic", {
                "horizon": 3, "stage": stage, "stage_days": days,
                "role": "佐证: 阶段x停留天数历史基线"}
        elif stage == "diverge":
            p4b_rule = 0.05 if days <= 3 else 0.03
            p4b_rule_status, p4b_rule_ev = "heuristic", {
                "horizon": 3, "stage": stage, "stage_days": days,
                "role": "佐证: 阶段x停留天数历史基线"}
        elif stage == "ferment":
            p4b_rule, p4b_rule_status = 0.005, "heuristic"
            p4b_rule_ev = {"horizon": 3, "stage": stage, "role": "佐证: 阶段基线"}
        elif stage == "ice":
            p4b_rule, p4b_rule_status = 0.003, "heuristic"
            p4b_rule_ev = {"horizon": 3, "stage": stage, "role": "佐证: 阶段基线"}
        else:
            p4b_rule, p4b_rule_status = 0.01, "heuristic"
            p4b_rule_ev = {"horizon": 3, "stage": stage, "role": "佐证: 阶段基线"}
        signals.append({
            "signal_key": "q4b_rule_ebb", "value": p4b_rule,
            "status": p4b_rule_status,
            "evidence": p4b_rule_ev,
        })
        # Q4b × EVENT / Q4c × EVENT: 退潮事件后的条件概率
        # 6 档: B1a 之后 3 日退潮 25.7%, B3 仅 5.0%(确认不属预警);
        # 11 档: 各事件后 3 日走低实测率(E1 36.8% / E4 30.5% / B3 28.7% /
        # B1a 27.5% / B2 25.4% / B1b 22.4% / E3 21.2% / E2 17.9% / B0 14.4%)。
        if HMM_MAIN:
            p4b_event = None
            ev_down = [(_EVENT_DOWN3_HMM.get(et), et) for et in ev_types
                       if _EVENT_DOWN3_HMM.get(et) is not None]
            if ev_down:
                p4b_event = max(ev_down)[0]
            p4c_event = None
        elif "B1a" in ev_types:
            p4b_event, p4c_event = 0.26, 0.50
        elif "B3" in ev_types:
            p4b_event, p4c_event = 0.05, 0.65
        else:
            p4b_event, p4c_event = None, None
        signals.append({
            "signal_key": "q4b_event_ebb", "value": p4b_event,
            "status": "heuristic" if p4b_event is not None else "unavailable",
            "evidence": {"horizon": 3, "events": ev_text,
                         "role": "佐证: B1a 0.26 / B3 0.05 (实测)"},
        })
        # Q4c 事件佐证已停写: 5 日 -8% 口径下 B1a 之后 3.4%、B3 之后 6.8%,
        # 都低于基线 7.5%, 事件是回撤后的确认, 不是提前预警。旧值留在历史长表。
        # Q5b 当日爆发: 主口径档位 + 截面分位 + 点火佐证
        ds_hit = ds_map.get(code) if ds_ok else None
        signals.append({
            "signal_key": "q5b_rule_day_strength",
            "value": None if ds_hit is None else float(ds_hit["score"]),
            "value_text": None if ds_hit is None else ds_hit["tier"],
            "status": "experimental" if ds_hit else "unavailable",
            "evidence": ({"covered": ds_ok} if ds_hit is None else
                         {"covered": ds_ok, **ds_hit["evidence"]}),
        })
        signals.append({
            "signal_key": "q5b_event_ignition",
            "value": 1.0 if code in ignition_codes else 0.0,
            "value_text": "ignition" if code in ignition_codes else None,
            "status": "shadow" if code in ignition_codes else "unavailable",
            "evidence": {"role": "佐证: 点火强化档位"},
        })
        # Q5b 当日爆发: 涨停明细缺失日不判档, 信号标 unavailable
        signals.append({
            "signal_key": "q5b_xsec_day",
            "value": (None if not ds_ok else round(float(ds_rank.get(code, 0.0)), 4)),
            "status": "unavailable" if not ds_ok else "experimental",
            "evidence": {"day_strength": (None if not ds_ok else
                                          round(float(ds_scores.get(code, 0.0)), 4)),
                         "covered": ds_ok},
        })
        if "E1" in ev_types or "E4" in ev_types:
            p5b_event = 1.0
        elif "E2" in ev_types or "E3" in ev_types:
            p5b_event = 0.5
        else:
            p5b_event = 0.0
        signals.append({
            "signal_key": "q5b_event_burst", "value": p5b_event,
            "status": "shadow" if p5b_event > 0 else "experimental",
            "evidence": {"events": ev_text},
        })
        # Q5c 未来爆发(2026-11-14): 当日档位 x 阶段桶 16 格历史发生率。
        # 只回答"未来 3 日是否出现 burst 档", 与 Q5b 的当期事实分开;
        # 涨停明细缺失日不判档, 样本不足的格直接 unavailable, 不回退。
        q5c_cal = prior.get("q5c") if isinstance(prior, dict) else None
        ds_tier = None if ds_hit is None else str(ds_hit["tier"])
        q5c_cell = None
        if ds_ok and ds_tier:
            q5c_cell = (f"{_q5c_tier_group(ds_tier)}|"
                        f"{_q5c_stage_bucket(stage)}")
        burst_rate = (((q5c_cal or {}).get("burst") or {}).get(q5c_cell)
                      if q5c_cell else None)
        burst_status = "validated" if burst_rate is not None else "unavailable"
        # Q5c V2(2026-11-17): advance/diverge 用结构证据五档校准;
        # 其他阶段沿用 V1 校准, 保持同一问题域只有一个 KPI。
        q5c_struct = q5c_struct_map.get(code)
        q5c_struct_bin = None
        # 结构校准只对"有涨停梯队/分歧"的档位做: 六档是 advance/diverge,
        # 11 档下这两个名字几乎不出现, 会把整条 V2 校准静默跳过——所以按口径取集合。
        struct_stages = (("advance", "mid_diverge", "high_stall") if HMM_MAIN
                         else ("advance", "diverge"))
        if stage in struct_stages and q5c_struct is not None:
            q5c_struct_bin = min(len(Q5C_STRUCT_RATES) - 1,
                                 int(float(q5c_struct) * len(Q5C_STRUCT_RATES)))
        # P2.5: 概率取五档校准; 结构阶段用结构分做 tie-breaker,
        # 其他阶段沿用 V1 校准并用 Q5b 分数排序, 避免同一档内顺序随机。
        if q5c_struct_bin is not None:
            q5c_base = Q5C_STRUCT_RATES[q5c_struct_bin]
            q5c_tie = float(q5c_struct)
        else:
            q5c_base = burst_rate
            q5c_tie = (float(ds_hit["score"]) / 100.0
                       if ds_hit is not None else 0.0)
        q5c_v2_rate = (q5c_base + Q5C_TIE_W * q5c_tie
                       if q5c_base is not None else None)
        q5c_v2_status = ("experimental" if q5c_v2_rate is not None
                         else "unavailable")
        # 佐证: 仅今日未爆发且未走强时给"冷门偏热提示", 不覆盖主口径
        ignite_rate = None
        q5c_icell = None
        if ds_ok and ds_tier in Q5C_IGNITE_TIERS:
            q5c_icell = (f"{_q5c_days_bucket(days)}|"
                         f"{min(2, int(q5c_climax_rank.get(code, 0.0) * 3))}")
            ignite_rate = ((q5c_cal or {}).get("ignite") or {}).get(q5c_icell)
        ignite_status = "heuristic" if ignite_rate is not None else "unavailable"
        signals.append({
            "signal_key": "q5c_burst_3d", "value": burst_rate,
            "value_text": ds_tier, "status": burst_status,
            "evidence": {
                "horizon": 3, "target": "next3_any_burst",
                "cell": q5c_cell, "samples": (q5c_cal or {}).get("n"),
                "from": "q5b_day_strength",
                "method": "档位x阶段桶 16 格扩张窗口, 只用到期样本",
                "role": "V1 证据: 档位x阶段桶",
                "direction": "同向",
                "read": ("已爆发: 未来 3 日再次爆发的历史频率"
                         if ds_tier == "burst" else
                         "未爆发: 未来 3 日首次爆发的历史频率"),
                # 同格内当日涨停家数的再爆发差异, 只做文字证据, 不改概率
                "burst_continue": ({"5-6": 0.7070, "7+": 0.8165, "lt5": 0.5734}
                                   if ds_tier == "burst" else None),
            },
        })
        signals.append({
            "signal_key": "q5c_burst_3d_v2", "value": q5c_v2_rate,
            "value_text": ds_tier, "status": q5c_v2_status,
            "evidence": {
                "horizon": 3, "target": "next3_any_burst",
                "from": ("q5c_struct_3d" if q5c_struct_bin is not None
                         else "q5c_burst_3d"),
                "raw_score": q5c_struct,
                "struct_score": q5c_struct,
                "struct_bin": q5c_struct_bin,
                "struct_rates": Q5C_STRUCT_RATES,
                "tie_score": q5c_tie,
                "role": ("主口径 V2: advance/diverge 结构校准, 其他阶段沿用 V1; "
                         "tie-breaker = 结构分 / Q5b 分数"),
                "direction": "同向",
            },
        })
        signals.append({
            "signal_key": "q5c_ignite_3d", "value": ignite_rate,
            "value_text": q5c_icell, "status": ignite_status,
            "evidence": {
                "horizon": 3, "target": "next3_any_burst",
                "cell": q5c_icell,
                "from": "q2_ml_stage_n3.p_next3_climax",
                "role": "佐证: 冷门偏热提示, 仅非爆发档给值",
                "direction": "同向",
            },
        })
        signals.append({
            "signal_key": "q5c_b1_burst_3d", "value": q5c_b1,
            "status": "experimental" if q5c_b1 is not None else "unavailable",
            "evidence": {
                "horizon": 3, "target": "next3_any_burst",
                "from": B1_Q5C_VERSION,
                "role": "主口径: B1 结构 + 当日档位 + 微结构模型",
                "direction": "同向",
            },
        })
        # 变化语义并入 Q1: 不再单独写 q9_event_change / q9_xsec_jump
        risk_status = str(score.get("risk_status") or "heuristic")
        start_cn = {"confirmed": "已确认", "suspected": "疑似", "none": "无"}[start_state]
        level_cn = {"high": "高", "mid": "中", "low": "低"}[climax_level]
        # B1 主口径摘要: 状态用复合标签, 转移与退潮/爆发用 B1 模型概率;
        # 模型未覆盖的日期保留 "-", 不用 v2 概率冒充。
        main_label = (STAGE_LABELS.get(str(b1_state), str(b1_state))
                      if b1_state else STAGE_LABELS.get(stage, stage))
        main_days = b1_days if b1_days is not None else (days or 0)
        b1_ebb_p = (b1_p_struct.get("ebb")
                    if isinstance(b1_p_struct, dict) else None)
        b1_ferm_p = (b1_p_struct.get("ferment")
                     if isinstance(b1_p_struct, dict) else None)
        if b1_ebb_p is not None and b1_ferm_p is not None:
            trans_text = (f"3日转ebb {float(b1_ebb_p):.0%}、"
                          f"转ferment {float(b1_ferm_p):.0%}")
        else:
            trans_text = "3日转ebb -、转ferment -"
        if b1_structure == "ebb":
            ebb_text = "退潮中"
        elif q4b_b1 is not None:
            ebb_text = f"3日退潮{float(q4b_b1):.0%}"
        else:
            ebb_text = "3日退潮-"
        q4c_text = (f"5日回撤{q4c_primary_rate:.0%}"
                    if q4c_primary_rate is not None else "5日回撤-")
        burst_text = (f"3日爆发{float(q5c_b1):.0%}" if q5c_b1 is not None
                      else "3日爆发-")
        summary = (
            f"当前{main_label}第{main_days}天；"
            f"{trans_text}；"
            f"启动{start_cn}；高潮风险{level_cn}；"
            f"{ebb_text}；{q4c_text}；{burst_text}；"
            f"强度{(strength if strength is not None else 0):.0%}；"
            f"覆盖{(coverage if coverage is not None else 0):.0%}"
        )

        rows.append({
            "trade_date": date, "concept_code": code,
            "concept_name": str(r.entity_name or code),
            "current_stage": stage, "stage_days": days,
            "current_stage_six": (getattr(r, "stage_six", None)
                                  if HMM_MAIN else stage),
            "stage_confidence": conf, "data_quality": Json(_json(r.data_quality)),
            **{f"p_next1_{s}": p1_six[s] for s in STAGES},
            **{f"p_next3_{s}": p3_six[s] for s in STAGES},
            "state_status": state_status,
            "next1_status": next1_status, "next3_status": next3_status,
            "p_start_now": p_now, "p_start_next3": p_next3,
            "p_start_now_primary": p_now_primary,
            "p_start_next3_primary": p_next3_primary,
            "start_next3_status": start_next3_status,
            "start_state": start_state, "start_evidence": Json(start_evidence),
            "start_status": start_status,
            "p_climax_next3": p_climax, "climax_level": climax_level,
            "p_ebb_10d": p_ebb10, "p_ebb_20d": p_ebb20,
            # Q4b 主口径(2026-11-13): n3 的 3 日退潮概率; 旧 P5 值留在 p_ebb_10d 供对照
            "p_ebb_10d_primary": p_ebb10_primary,
            "ebb10_status": ebb10_status,
            # Q4c 主口径(2026-11-17): 波动+拥挤复合 20 桶校准概率
            "p_drawdown_5d": q4c_primary_rate,
            "drawdown_5d_status": q4c_primary_status,
            # Q5c 主口径(2026-11-17): V2 结构校准概率; V1 保留为证据
            "p_burst_3d": q5c_v2_rate,
            "burst_3d_status": q5c_v2_status,
            "p_ignite_3d": ignite_rate,
            "ignite_3d_status": ignite_status,
            # B1 复合状态主口径字段: 与 v2 并存, 页面按开关切换
            "current_state_b1": b1_state,
            "structure": b1_structure,
            "trend_band": b1_band,
            "trend_dir": b1_dir,
            "state_b1_pending": b1_pending,
            "state_b1_days": b1_days,
            "p_next3_b1": (Json(b1_p_state)
                           if isinstance(b1_p_state, dict) else None),
            "p_structure_b1": (Json(b1_p_struct)
                               if isinstance(b1_p_struct, dict) else None),
            "q3b_b1": q3b_b1,
            "q4b_b1": q4b_b1,
            "q5c_b1": q5c_b1,
            "b1_status": "active",
            "break_risk": round(break_pct, 4), "risk_status": risk_status,
            "p_opportunity_5d": p_opp, "opportunity_status": opp_status,
            "opportunity_source": opp_src,
            "strength_pct": strength,
            "strength_status": str(score.get("strength_status") or "validated"),
            "summary_text": summary,
            "detail": Json({"heat": round(heat, 4), "crowd": round(crowd, 4),
                            "break_pct": round(break_pct, 4),
                            "decision_tag": score.get("decision_tag"),
                            # 退潮概率来源: p5 为模型, heuristic 为历史回撤先验
                            "ebb_prob_status": (
                                "experimental" if p5_map
                                else ("heuristic" if p_ebb10 is not None or p_ebb20 is not None
                                      else "no_evidence")),
                            "ebb_source": ebb_source}),
            # 长表信号: 不写状态卡, 由 save_day 统一落 rotation_signal_daily
            "_signals": signals,
        })

    # Q3a × XSEC: 当日启动候选分的截面分位 (连续量, 非二值)
    # 11 档下主口径证据只有 HMM 字段, v5_s/accel_s 仍在 state_v2 证据里
    # (v2_evidence_aux), 用它补, 否则整列会变成 None(2026-11-27 修)。
    def _xsec_ev(r: Dict[str, Any]) -> Dict[str, Any]:
        ev = r.get("v2_evidence")
        if not isinstance(ev, dict) or ev.get("v5_s") is None:
            ev = r.get("v2_evidence_aux")
        return ev if isinstance(ev, dict) else {}

    xdf = pd.DataFrame.from_records([
        {"code": str(r["concept_code"]),
         "v5_s": _xsec_ev(r).get("v5_s"),
         "accel_s": _xsec_ev(r).get("accel_s"),
         "breadth": _xsec_ev(r).get("breadth_up_ratio"),
         "ppos": _xsec_ev(r).get("ppos")}
        for r in parts["state"]
        if _xsec_ev(r)
    ])
    xs_map: Dict[str, float] = {}
    if not xdf.empty:
        for c in ("v5_s", "accel_s", "breadth", "ppos"):
            xdf[c] = pd.to_numeric(xdf[c], errors="coerce")
        xdf = xdf.dropna(subset=["v5_s", "accel_s", "breadth", "ppos"])
        if not xdf.empty:
            for c in ("v5_s", "accel_s", "breadth", "ppos"):
                xdf[c + "_rk"] = xdf[c].rank(pct=True)
            xdf["raw"] = (0.30 * (1.0 - xdf["ppos_rk"]) + 0.25 * xdf["v5_s_rk"]
                          + 0.20 * xdf["accel_s_rk"] + 0.25 * xdf["breadth_rk"])
            xdf["score"] = xdf["raw"].rank(pct=True)
            xs_map = dict(zip(xdf["code"], xdf["score"]))
    for r in rows:
        v = xs_map.get(str(r["concept_code"]))
        r["_signals"].append({
            "signal_key": "q3a_xsec_start",
            "value": None if v is None else round(float(v), 4),
            "status": "experimental" if v is not None else "unavailable",
            "evidence": {"formula": "0.30*(1-位置)+0.25*平滑速度+0.20*加速度+0.25*广度"},
        })

    # Q3a × XSEC / Q7 × XSEC: 当日截面分位, 需全市场算完再统一排名
    for base, out_key in (("q3a_rule_now", "q3a_xsec_ignition"),
                          ("q7_rule_composite", "q7_xsec_composite")):
        # 只对当日有效信号排名: 无事件概念不参与, 避免 0 值把分位稀释到 0.5
        vals: Dict[str, float] = {}
        for r in rows:
            for s in r.get("_signals") or []:
                if s.get("signal_key") == base and s.get("status") != "unavailable":
                    vals[str(r["concept_code"])] = s.get("value")
        vals = {k: v for k, v in vals.items() if v is not None}
        if not vals:
            continue
        rank = pd.Series(vals).rank(pct=True).to_dict()
        for r in rows:
            v = rank.get(str(r["concept_code"]))
            r["_signals"].append({
                "signal_key": out_key,
                "value": None if v is None else round(float(v), 4),
                "status": "experimental" if v is not None else "unavailable",
                "evidence": {"of": base},
            })

    # Q7 佐证(2026-11-15): 全市场强度候选分, 不写 p_opportunity_5d。
    # 组合相对单用强度无实质增量(AUC 0.577 vs 0.5745), 只作为非事件日的候选参考。
    q7_raw: Dict[str, float] = {}
    q7_parts: Dict[str, Dict[str, Optional[float]]] = {}
    for r in rows:
        code_q = str(r["concept_code"])
        sc_q = score_map.get(code_q, {})
        s_q = r.get("strength_pct")
        b_q = r.get("p_burst_3d")
        r_q = sc_q.get("risk_pct")
        parts_q: Dict[str, Optional[float]] = {
            "strength_pct": None if s_q is None else float(s_q),
            "burst_3d": None if b_q is None else float(b_q),
            "risk_inv": None if r_q is None else 1.0 - float(r_q),
        }
        q7_parts[code_q] = parts_q
        if parts_q["strength_pct"] is None:
            continue
        w_sum = sum(Q7_WEIGHTS[k] for k, v in parts_q.items() if v is not None)
        raw = sum(Q7_WEIGHTS[k] * v for k, v in parts_q.items()
                  if v is not None) / w_sum
        q7_raw[code_q] = raw
    q7_rank = (pd.Series(q7_raw).rank(pct=True).to_dict() if q7_raw else {})
    for r in rows:
        code_q = str(r["concept_code"])
        v = q7_rank.get(code_q)
        p_q = q7_parts.get(code_q) or {}
        r["_signals"].append({
            "signal_key": "q7_rule_opportunity",
            "value": None if v is None else round(float(v), 4),
            "status": "experimental" if v is not None else "unavailable",
            "evidence": {
                "formula": "0.50*强度 + 0.30*未来3日爆发 + 0.20*(1-风险), 缺失项按剩余权重归一",
                "inputs": p_q,
                "rank": "当日截面分位",
                "role": "佐证: 全市场强度候选, 不计入机会主口径",
                "audit": "193 日覆盖 100%, 截面 AUC 0.574, 顶底20%日价差 +0.43pp; 增量不足, 只作参考",
            },
        })
    return rows


def save_day(rows: List[Dict[str, Any]], date: str) -> int:
    if not rows:
        return 0
    ensure_table()
    fields = ["trade_date", "concept_code", "concept_name", "current_stage",
              "current_stage_six", "stage_days", "stage_confidence",
              "data_quality"]
    fields += [f"p_next1_{s}" for s in STAGES] + [f"p_next3_{s}" for s in STAGES]
    fields += ["state_status", "next1_status", "next3_status",
               "p_start_now", "p_start_next3",
               "p_start_now_primary", "p_start_next3_primary",
               "start_next3_status", "start_state",
               "start_evidence", "start_status", "p_climax_next3",
               "climax_level", "p_ebb_10d", "p_ebb_20d",
               "p_ebb_10d_primary", "ebb10_status",
               "p_drawdown_5d", "drawdown_5d_status",
               "p_burst_3d", "burst_3d_status",
               "p_ignite_3d", "ignite_3d_status",
               # B1 复合状态主口径, 与 v2 字段并存
               "current_state_b1", "structure", "trend_band", "trend_dir",
               "state_b1_pending", "state_b1_days",
               "p_next3_b1", "p_structure_b1",
               "q3b_b1", "q4b_b1", "q5c_b1", "b1_status",
               "break_risk",
               "risk_status", "p_opportunity_5d", "opportunity_status",
               "opportunity_source", "strength_pct", "strength_status",
               "summary_text", "detail"]
    values = []
    for r in rows:
        vals = []
        for f in fields:
            v = r.get(f)
            if f in ("p_next3_b1", "p_structure_b1"):
                vals.append(v if isinstance(v, Json) or v is None else Json(v))
            elif f in ("data_quality", "start_evidence", "detail"):
                vals.append(Json(v) if not isinstance(v, Json) else v)
            else:
                vals.append(v)
        values.append(tuple(vals))
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            # 不再整日 DELETE+INSERT: 那样会把同表里 *_hmm 影子列一起抹掉,
            # 而影子列由 sync_hmm_card/sync_q2_hmm 在另一个步骤写入。
            # 改为按主键 upsert + 清掉当日已不在批内的旧代码。
            codes = [r["concept_code"] for r in rows]
            cur.execute(
                f"DELETE FROM {OUT_TABLE} WHERE trade_date = %s "
                "AND NOT (concept_code = ANY(%s))", (date, codes))
            updatable = [f for f in fields
                         if f not in ("trade_date", "concept_code")]
            set_clause = ", ".join(f"{f} = EXCLUDED.{f}" for f in updatable)
            execute_values(cur, f"""
                INSERT INTO {OUT_TABLE} ({', '.join(fields)}) VALUES %s
                ON CONFLICT (trade_date, concept_code) DO UPDATE SET {set_clause}
            """, values, page_size=500,
                template="(" + ", ".join(["%s"] * len(fields)) + ")")
        conn.commit()
    finally:
        conn.close()
    _save_signals(rows, date)
    return len(rows)


# ---------------------------------------------------------------------------
# P3: HMM 11 档通道(影子口径). 只读 trade_rotation_state_hmm, 只写 *_hmm 列,
# 不参与 v2 / B1 的任何主口径计算, 保留作对照与回滚。
# ---------------------------------------------------------------------------
HMM_TABLE = "trade_rotation_state_hmm"
HMM_PRIOR_START = "2025-01-13"   # 与 hmm_state.SAMPLE_START 一致
HMM_PRIOR_MIN_N = 20             # 桶内样本不足时退化到"档位", 再退化到全局


def _hmm_cum(start: str = HMM_PRIOR_START, end: str = "") -> Dict[str, Any]:
    """按交易日累计的转移计数, 只统计结果已经实现的样本.

    d 日的 n1 是 d+1 的状态, 预测 t 时只能用 d+1 <= t 的样本, 所以
    次日先验取 cum[t-1]、3 日先验取 cum[t-3]。
    key 编码: bucket * 121 + from_state * 11 + to_state。
    """
    sql = ("SELECT trade_date::text AS d, entity_key, state_id_stable AS s, "
           "state_days FROM " + HMM_TABLE + " WHERE entity_type = 'concept'")
    if end:
        sql += " AND trade_date BETWEEN %s AND %s"
        args: Tuple[Any, ...] = (start, end)
    else:
        sql += " AND trade_date >= %s"
        args = (start,)
    rows = execute_query(sql + " ORDER BY entity_key, trade_date", args)
    if not rows:
        return {}
    df = pd.DataFrame.from_records(rows)
    df["s"] = df["s"].astype(int)
    df["n1"] = df.groupby("entity_key")["s"].shift(-1)
    df["n3"] = df.groupby("entity_key")["s"].shift(-3)
    df["bk"] = df["state_days"].map(_bucket)
    buckets = sorted(df["bk"].unique().tolist())
    bmap = {b: i for i, b in enumerate(buckets)}
    dates = sorted(df["d"].unique().tolist())
    dmap = {d: i for i, d in enumerate(dates)}
    nb, ns = len(buckets), 11
    acc1 = np.zeros((len(dates), nb * ns * ns))
    acc3 = np.zeros((len(dates), nb * ns * ns))
    di = df["d"].map(dmap).values
    bi = df["bk"].map(bmap).values
    sv = df["s"].values
    for col, acc in (("n1", acc1), ("n3", acc3)):
        ok = df[col].notna().values
        tgt = df[col][ok].astype(int).values
        key = bi[ok] * ns * ns + sv[ok] * ns + tgt
        np.add.at(acc, (di[ok], key), 1.0)
    return {"dates": dates, "dmap": dmap, "bmap": bmap, "nb": nb,
            "cum1": acc1.cumsum(axis=0), "cum3": acc3.cumsum(axis=0)}


def _hmm_row_vec(row: np.ndarray, nb: int, bi: int, s: int) -> np.ndarray:
    ns = 11
    base = bi * ns * ns + s * ns
    return row[base:base + ns]


def _hmm_probs(cum: Dict[str, Any], date: str, bucket: str,
               s: int) -> Tuple[Optional[Dict[str, float]],
                                Optional[Dict[str, float]]]:
    """(次日分布, 3 日分布), 键是 11 档英文键; 无可信样本时返回 None."""
    idx = cum["dmap"].get(date)
    if idx is None:
        return None, None
    nb, ns = cum["nb"], 11
    bi = cum["bmap"].get(bucket, 0)
    out: List[Optional[Dict[str, float]]] = []
    for cumm, lag in ((cum["cum1"], 1), (cum["cum3"], 3)):
        i = idx - lag
        if i < 0:
            out.append(None)
            continue
        row = cumm[i]
        vec = _hmm_row_vec(row, nb, bi, s)
        if vec.sum() < HMM_PRIOR_MIN_N:
            vec = np.zeros(ns)
            for b in range(nb):
                vec += _hmm_row_vec(row, nb, b, s)
        if vec.sum() < HMM_PRIOR_MIN_N:
            vec = row.reshape(-1, ns).sum(axis=0)
        total = float(vec.sum())
        if total <= 0:
            out.append(None)
            continue
        out.append({HMM_KEYS[j]: round(float(vec[j]) / total, 6)
                    for j in range(ns) if vec[j] > 0})
    return out[0], out[1]


def sync_hmm_card(date: str,
                  cum: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """把 HMM 11 档的当前档/后验/天数/转移先验写到状态卡 *_hmm 列.

    幂等: 只覆盖 *_hmm 六列, 不读不改 v2 与 B1 的任何字段。
    `cum` 可由调用方传入以复用累计计数(历史回填时避免重复扫全表)。
    注意: p_next1_hmm/p_next3_hmm 留给 Q2 的 ML 主口径(predict_range 结果),
    这里只写 p_next1_hmm_prior/p_next3_hmm_prior —— 转移先验是佐证口径,
    与模型预测分开存, 否则"模型说会去哪"和"历史同类怎么走"分不开。
    """
    ensure_table()
    cum = cum if cum is not None else _hmm_cum(end=date)
    if not cum:
        return {"ok": False, "reason": "no hmm history", "rows": 0, "date": date}
    rows = execute_query(
        """
        SELECT entity_key, state_id_stable AS s, state_prob, state_days
        FROM """ + HMM_TABLE + """
        WHERE entity_type = 'concept' AND trade_date = %s
        """, (date,))
    values = []
    for r in rows:
        if r.get("s") is None:
            continue
        s = int(r["s"])
        days = int(r["state_days"] or 0)
        p1, p3 = _hmm_probs(cum, date, _bucket(days), s)
        values.append((date, r["entity_key"], HMM_KEYS[s],
                       float(r["state_prob"]) if r.get("state_prob") is not None
                       else None,
                       days, json.dumps(p1, ensure_ascii=False) if p1 else None,
                       json.dumps(p3, ensure_ascii=False) if p3 else None))
    if not values:
        return {"ok": False, "reason": "no hmm rows", "rows": 0, "date": date}
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            execute_values(cur, """
                UPDATE rotation_state_card_daily c
                SET current_state_hmm = v.state_key,
                    state_prob_hmm = v.prob,
                    state_days_hmm = v.days,
                    p_next1_hmm_prior = v.p1::jsonb,
                    p_next3_hmm_prior = v.p3::jsonb,
                    hmm_status = COALESCE(NULLIF(c.hmm_status, ''), 'active')
                FROM (VALUES %s) AS v(trade_date, concept_code, state_key,
                                      prob, days, p1, p3)
                WHERE c.trade_date = v.trade_date::date
                  AND c.concept_code = v.concept_code
            """, values, page_size=500,
                template="(%s::date, %s, %s, %s, %s, %s, %s)")
            n = cur.rowcount
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "date": date, "rows": len(values), "updated": n}


def sync_q2_hmm(date: str, m1: Optional[Dict[str, Any]] = None,
                m3: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """把 Q2 的 11 档 ML 预测写进 p_next1_hmm / p_next3_hmm(主口径).

    m1/m3 是 state_model.predict_range 的返回体, 传进来可一次算多日复用;
    缺省时现场对 [date-10, date] 预测(路径特征需要前几日, 单日窗口会缺特征)。
    与 sync_hmm_card 的分工: 这里写模型预测, 那里写转移先验, 两者不互相覆盖。
    """
    ensure_table()
    if m1 is None or m3 is None:
        from services.rotation_ml.state_model import predict_range
        from datetime import date as _date, timedelta as _td

        ymd = [_date.fromisoformat(date) - _td(days=10), _date.fromisoformat(date)]
        span = (ymd[0].isoformat(), ymd[1].isoformat())
        m1 = m1 if m1 is not None else predict_range(span[0], span[1], 1)
        m3 = m3 if m3 is not None else predict_range(span[0], span[1], 3)
    d1 = (m1 or {}).get("probs", {}).get(date) or {}
    d3 = (m3 or {}).get("probs", {}).get(date) or {}
    if not d1 and not d3:
        return {"ok": False, "reason": "no model probs", "date": date, "rows": 0}
    values = [
        (date, code,
         json.dumps(d1[code], ensure_ascii=False) if code in d1 else None,
         json.dumps(d3[code], ensure_ascii=False) if code in d3 else None)
        for code in sorted(set(d1) | set(d3))
    ]
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            execute_values(cur, """
                UPDATE rotation_state_card_daily c
                SET p_next1_hmm = COALESCE(v.p1::jsonb, c.p_next1_hmm),
                    p_next3_hmm = COALESCE(v.p3::jsonb, c.p_next3_hmm),
                    hmm_status = COALESCE(NULLIF(c.hmm_status, ''), 'active')
                FROM (VALUES %s) AS v(trade_date, concept_code, p1, p3)
                WHERE c.trade_date = v.trade_date::date
                  AND c.concept_code = v.concept_code
            """, values, page_size=500,
                template="(%s::date, %s, %s, %s)")
            n = cur.rowcount
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "date": date, "rows": len(values), "updated": n}


def backfill_hmm_card(start: str = "", end: str = "") -> Dict[str, Any]:
    """历史回填 *_hmm 列: 一次建累计转移计数, 再逐日写(幂等, 只碰 *_hmm 列).

    累计计数是 cumsum, cum[t-1] 只依赖 <= t-1 的样本, 所以一份建到 end 的
    cum 可以安全地给所有历史日复用。
    """
    ensure_table()
    if not end:
        row = execute_query(
            "SELECT MAX(trade_date)::text AS d FROM rotation_state_card_daily")[0]
        end = row["d"]
    if not end:
        return {"ok": False, "reason": "empty card table"}
    cum = _hmm_cum(end=end)
    if not cum:
        return {"ok": False, "reason": "no hmm history"}
    sql = ("SELECT DISTINCT trade_date::text AS d FROM rotation_state_card_daily "
           "WHERE trade_date <= %s")
    args: List[Any] = [end]
    if start:
        sql += " AND trade_date >= %s"
        args.append(start)
    days = [r["d"] for r in execute_query(sql + " ORDER BY 1", tuple(args))]
    total = 0
    for d in days:
        total += sync_hmm_card(d, cum=cum).get("updated") or 0
    return {"ok": True, "days": len(days), "rows": total,
            "start": days[0] if days else None, "end": end}


def sync_b1_card(date: str) -> Dict[str, Any]:
    """把 B1 状态与预测同步到状态卡的 B1 字段, 幂等.

    B1 日更依赖 Q5b 档位, 只能排在状态卡之后; 首次重算时状态卡里的
    B1 预测列还是空的, 用本函数回填, 不需要重算整行。
    """
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute("""
                UPDATE rotation_state_card_daily c
                SET current_state_b1 = b.state_b1,
                    structure = b.structure,
                    trend_band = b.trend_band,
                    trend_dir = b.trend_dir,
                    state_b1_pending = b.state_b1_pending,
                    state_b1_days = b.days,
                    b1_status = 'active'
                FROM trade_rotation_state_b1 b
                WHERE c.trade_date = %s AND b.trade_date = c.trade_date
                  AND b.entity_key = c.concept_code
                  AND b.state_version = 'state_b1' AND b.entity_type = 'concept'
            """, (date,))
            state_n = cur.rowcount
            cur.execute("""
                UPDATE rotation_state_card_daily c
                SET p_next3_b1 = s.p_state,
                    p_structure_b1 = s.p_structure,
                    q3b_b1 = CASE WHEN c.structure IN
                                  ('ferment','advance','climax')
                                  THEN NULL ELSE s.p_start_structural END,
                    q4b_b1 = CASE WHEN c.structure = 'ebb'
                                  THEN NULL ELSE s.p_ebb_structural END
                FROM rotation_state_b1_shadow s
                WHERE c.trade_date = %s AND s.trade_date = c.trade_date
                  AND s.concept_code = c.concept_code
                  AND s.model_version = %s
            """, (date, B1_Q2_VERSION))
            pred_n = cur.rowcount
            cur.execute("""
                UPDATE rotation_state_card_daily c
                SET q5c_b1 = q.score
                FROM rotation_q5c_b1_shadow q
                WHERE c.trade_date = %s AND q.trade_date = c.trade_date
                  AND q.concept_code = c.concept_code
                  AND q.model_version = %s
            """, (date, B1_Q5C_VERSION))
            q5c_n = cur.rowcount
            # 长表主口径同步: 状态卡先跑时 B1 预测还不存在, 信号会写成 unavailable;
            # 这里按卡内 B1 列重建三条主信号, 保证详情与注册表一致。
            keys = ("q3b_b1_start", "q4b_b1_ebb", "q5c_b1_burst_3d")
            cur.execute(
                f"DELETE FROM {SIGNAL_TABLE} WHERE trade_date = %s "
                "AND signal_key = ANY(%s)", (date, list(keys)))
            cur.execute(f"""
                INSERT INTO {SIGNAL_TABLE}
                (trade_date, entity_type, entity_code, signal_key, value,
                 value_text, status, as_of, evidence)
                SELECT trade_date, 'concept', concept_code, 'q3b_b1_start',
                       q3b_b1, NULL, 'validated', %s, %s
                FROM {OUT_TABLE}
                WHERE trade_date = %s AND q3b_b1 IS NOT NULL
            """, (date, Json({"horizon": 3,
                              "target": "enter_ferment_or_advance",
                              "from": B1_Q2_VERSION,
                              "role": "主口径: B1 12 类折回结构的发酵+推进"}),
                  date))
            cur.execute(f"""
                INSERT INTO {SIGNAL_TABLE}
                (trade_date, entity_type, entity_code, signal_key, value,
                 value_text, status, as_of, evidence)
                SELECT trade_date, 'concept', concept_code, 'q4b_b1_ebb',
                       q4b_b1, NULL, 'validated', %s, %s
                FROM {OUT_TABLE}
                WHERE trade_date = %s AND q4b_b1 IS NOT NULL
            """, (date, Json({"horizon": 3, "target": "enter_ebb",
                              "from": B1_Q2_VERSION,
                              "role": "主口径: B1 结构头 3 日退潮概率"}),
                  date))
            cur.execute(f"""
                INSERT INTO {SIGNAL_TABLE}
                (trade_date, entity_type, entity_code, signal_key, value,
                 value_text, status, as_of, evidence)
                SELECT trade_date, 'concept', concept_code, 'q5c_b1_burst_3d',
                       q5c_b1, NULL, 'experimental', %s, %s
                FROM {OUT_TABLE}
                WHERE trade_date = %s AND q5c_b1 IS NOT NULL
            """, (date, Json({"horizon": 3, "target": "next3_any_burst",
                              "from": B1_Q5C_VERSION,
                              "role": "主口径: B1 结构 + 档位 + 微结构模型"}),
                  date))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "date": date, "state_rows": state_n,
            "pred_rows": pred_n, "q5c_rows": q5c_n}


# 11 档口径下不再产出六档时代的信号。
# 这些键的取值来自卡片里冻结的 *_b1 列、六档模型或旧 R2 表, 在 11 档下
# 已不再被更新——继续写等于每天把旧口径数值重新贴一遍, 下游读到会误以为
# 它们仍在参与判断(注册表里这些行已标 stale, 这里再从"供给侧"掐断)。
HMM_DROP_SIGNALS = frozenset({
    "q1_rule_stage",
    "q2_rule_mode_stage", "q2_b1_structure_n3", "q2_ml_stage_n1",
    "q2_ml_stage_n3", "q2_prior_stage_3d",
    "q3b_b1_start", "q3b_ml_5d", "q3b_stage_model_3d",
    "q4b_b1_ebb", "q4b_ebb_10d", "q4c_ebb_20d", "q4c_event_drawdown",
    "q4c_ml_5d", "q4c_prior_drawdown_20d",
    "q5c_b1_burst_3d", "q5c_ml_burst_3d",
    "q6_event_evt_v5", "q7_event_watch", "q8_rule_decision",
})


def _save_signals(rows: List[Dict[str, Any]], date: str) -> int:
    """把长表信号写入 SIGNAL_WRITE_TABLE, 按日覆盖."""
    if SIGNAL_WRITE_TABLE != SIGNAL_TABLE:
        # 影子口径独立落表: 同键不与主口径互相覆盖, 主表读取方零改动
        conn0 = get_connection()
        try:
            with conn0.cursor() as cur0:
                cur0.execute(
                    f"CREATE TABLE IF NOT EXISTS {SIGNAL_WRITE_TABLE} "
                    f"(LIKE {SIGNAL_TABLE} INCLUDING ALL)")
            conn0.commit()
        finally:
            conn0.close()
    items = []
    for r in rows:
        for s in (r.get("_signals") or []):
            if HMM_MAIN and s.get("signal_key") in HMM_DROP_SIGNALS:
                continue
            items.append((
                date, "concept", r["concept_code"], s["signal_key"],
                s.get("value"), s.get("value_text"),
                s.get("status") or "unavailable", date,
                Json(s.get("evidence") or {}),
            ))
    if not items:
        return 0
    # 只清理本模块写入的信号键, 不清空当日其他生产者的信号
    # (例如 q5b_burst_quality 由 burst_quality 独立写入, 不能被状态卡重算抹掉)
    keys = sorted({str(s.get("signal_key")) for r in rows
                   for s in (r.get("_signals") or []) if s.get("signal_key")})
    if not keys:
        return 0
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            if HMM_MAIN:
                # 清掉当日可能由更早运行或其他生产者写下的旧口径行,
                # 否则"今天不写"只保证以后没有, 当天仍留着上一版数值。
                cur.execute(
                    f"DELETE FROM {SIGNAL_WRITE_TABLE} WHERE trade_date = %s "
                    "AND signal_key = ANY(%s)",
                    (date, sorted(HMM_DROP_SIGNALS)))
            cur.execute(
                f"DELETE FROM {SIGNAL_WRITE_TABLE} WHERE trade_date = %s "
                "AND signal_key = ANY(%s)", (date, keys))
            execute_values(cur, f"""
                INSERT INTO {SIGNAL_WRITE_TABLE}
                (trade_date, entity_type, entity_code, signal_key, value,
                 value_text, status, as_of, evidence) VALUES %s
            """, items, page_size=1000)
        conn.commit()
    finally:
        conn.close()
    return len(items)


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


def load_overview_lists(date: str, limit: int = 8) -> Dict[str, Any]:
    """概览页: 疑似启动 + 高潮风险; 只读状态卡."""
    b1_main = b1_main_enabled()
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
                   p_next3_ferment, p_next3_advance,
                   current_state_b1, structure, trend_band, trend_dir,
                   state_b1_pending, state_b1_days, p_structure_b1,
                   q3b_b1, q4b_b1, q5c_b1,
                   next3_status, summary_text
            FROM {OUT_TABLE}
            WHERE trade_date = %s AND {where}
            ORDER BY {order} DESC NULLS LAST LIMIT %s
            """, (date, limit))
        out = []
        for r in rows:
            b1_struct = r.get("structure") if b1_main else r.get("current_stage")
            b1_label = (_label(r.get("current_state_b1")) if b1_main
                        else _label(r.get("current_stage")))
            b1_days = (r.get("state_b1_days") if b1_main
                       else r.get("stage_days"))
            b1_pending = (r.get("state_b1_pending") if b1_main
                          else None)
            p_struct = (r.get("p_structure_b1")
                        if isinstance(r.get("p_structure_b1"), dict) else {})
            start_next3 = (r.get("q3b_b1") if b1_main
                           else r.get("p_start_next3_primary"))
            ebb_10d = (r.get("q4b_b1") if b1_main
                       else r.get("p_ebb_10d_primary"))
            burst_3d = (r.get("q5c_b1") if b1_main
                        else r.get("p_burst_3d"))
            ferment_p = (p_struct.get("ferment") if b1_main
                         else r.get("p_next3_ferment"))
            advance_p = (p_struct.get("advance") if b1_main
                         else r.get("p_next3_advance"))
            out.append({
                "concept_code": str(r["concept_code"]),
                "concept_name": r.get("concept_name"),
                "current_stage": b1_struct,
                "stage_label": b1_label,
                "stage_days": b1_days,
                "stage_pending": b1_pending,
                "state_b1": r.get("current_state_b1") if b1_main else None,
                "state_b1_label": (STAGE_LABELS.get(
                    str(r.get("current_state_b1")), r.get("current_state_b1"))
                    if b1_main and r.get("current_state_b1") else None),
                "state_b1_pending": (r.get("state_b1_pending")
                                     if b1_main else None),
                "state_b1_days": (r.get("state_b1_days")
                                  if b1_main else None),
                "structure": r.get("structure") if b1_main else None,
                "trend_band": r.get("trend_band") if b1_main else None,
                "trend_dir": r.get("trend_dir") if b1_main else None,
                "p_start_now": None if r.get("p_start_now") is None else float(r["p_start_now"]),
                "p_start_next3": None if r.get("p_start_next3") is None else float(r["p_start_next3"]),
                "p_start_now_primary": (None if r.get("p_start_now_primary") is None
                                        else float(r["p_start_now_primary"])),
                "p_start_next3_primary": (None if start_next3 is None
                                          else float(start_next3)),
                "start_next3_status": (("validated" if b1_main else None)
                                       or r.get("start_next3_status")),
                "start_state": r.get("start_state"),
                "start_status": r.get("start_status"),
                "p_climax_next3": None if r.get("p_climax_next3") is None else float(r["p_climax_next3"]),
                "climax_level": r.get("climax_level"),
                "p_ebb_10d": None if r.get("p_ebb_10d") is None else float(r["p_ebb_10d"]),
                "p_ebb_10d_primary": (None if ebb_10d is None
                                      else float(ebb_10d)),
                "ebb_10d_status": (("validated" if b1_main else None)
                                   or r.get("ebb10_status")),
                "p_ebb_20d": None if r.get("p_ebb_20d") is None else float(r["p_ebb_20d"]),
                "p_drawdown_5d": (None if r.get("p_drawdown_5d") is None
                                  else float(r["p_drawdown_5d"])),
                "drawdown_5d_status": r.get("drawdown_5d_status"),
                # Q5c 未来爆发: 主口径 3 日爆发概率, 佐证为冷门偏热
                "p_burst_3d": (None if burst_3d is None
                               else float(burst_3d)),
                "burst_3d_status": (("experimental" if b1_main else None)
                                    or r.get("burst_3d_status")),
                "p_ignite_3d": (None if r.get("p_ignite_3d") is None
                                else float(r["p_ignite_3d"])),
                "ignite_3d_status": r.get("ignite_3d_status"),
                # 未来阶段分布的两类上行概率, 供第三段"可能发酵/推进"列表
                "p_next3_ferment": (None if ferment_p is None
                                    else float(ferment_p)),
                "p_next3_advance": (None if advance_p is None
                                    else float(advance_p)),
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
    LIFECYCLE = (tuple(HMM_LADDER) if HMM_MAIN
                 else ("ice", "ferment", "advance", "climax", "diverge",
                       "ebb"))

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
    if b1_main:
        # B1 主口径: 启动/发酵/退潮列表都取 B1 结构头概率
        suspected_start = _items(
            "q3b_b1 IS NOT NULL "
            "AND structure NOT IN ('ferment','advance','climax')",
            "q3b_b1")
        next3_forward = _items(
            "p_next3_b1 IS NOT NULL",
            "GREATEST((p_structure_b1->>'ferment')::numeric, "
            "(p_structure_b1->>'advance')::numeric)")
        ebb_risk_10d = _items("q4b_b1 IS NOT NULL", "q4b_b1")
    else:
        # P5: Q3b 成员 = 未处于发酵/推进/高潮的 n3 Top; 结构证据作为徽标
        suspected_start = _items(
            "p_start_next3_primary IS NOT NULL "
            "AND current_stage NOT IN ('ferment','advance','climax')",
            "p_start_next3_primary")
        next3_forward = _items("p_next3_ferment IS NOT NULL",
                               "GREATEST(p_next3_ferment, p_next3_advance)")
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
            "p_next3_ebb": (None if r.get("p_next3_ebb") is None else float(r["p_next3_ebb"])),
            "p_next3_ferment": (None if r.get("p_next3_ferment") is None
                                else float(r["p_next3_ferment"])),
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
            # B1 复合状态主口径字段
            "state_b1": r.get("current_state_b1"),
            "state_b1_label": (STAGE_LABELS.get(
                str(r.get("current_state_b1")), r.get("current_state_b1"))
                if r.get("current_state_b1") else None),
            "structure": r.get("structure"),
            "trend_band": r.get("trend_band"),
            "trend_dir": r.get("trend_dir"),
            "state_b1_pending": r.get("state_b1_pending"),
            "state_b1_days": r.get("state_b1_days"),
            "p_next3_b1": r.get("p_next3_b1"),
            "p_structure_b1": r.get("p_structure_b1"),
            "q3b_b1": (None if r.get("q3b_b1") is None
                       else float(r["q3b_b1"])),
            "q4b_b1": (None if r.get("q4b_b1") is None
                       else float(r["q4b_b1"])),
            "q5c_b1": (None if r.get("q5c_b1") is None
                       else float(r["q5c_b1"])),
            "b1_status": r.get("b1_status"),
        })
    if HMM_MAIN:
        note = ("11 档状态为主口径(状态/天数); B1 的结构/结构→ebb/ferment 列在 11 档下"
                "不再展示, 需要对照时切回 state_b1 口径; 模型列为状态与 n1/n3 状态")
    else:
        note = "B1 复合状态为主口径; p_next3_* 与 next1/next3 为 v2 对照"
    return {"ok": True, "date": date, "rows": len(items), "items": items,
            "note": note}
