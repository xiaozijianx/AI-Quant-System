# -*- coding: utf-8 -*-
"""R4.7 C5: 三分轴计算与落库.

Strength  = v3 统一分 (规则口径, 只描述强度)
Opportunity = 事件质量 (event_E1/E4/B2) + 点火延续 (ignition), 事件后携带 10 日
Risk      = Q4a 主口径 (换手 0.65 + 拥挤 0.35 的当日截面分位)

三轴不合成; 每个轴带 validated / shadow / unavailable 状态。
未过门槛的轴只展示, 不进入排序。
"""
from __future__ import annotations

from datetime import date as _date
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd
from psycopg2.extras import Json, execute_values

from services.rotation.member_canon import snapshot_dates
from services.rotation.rotation_core import execute_query, get_connection
from services.rotation.table_router import rotation_table, state_table
from services.rotation_state.state_roles import opp_gate_sources as gate_sources
from services.rotation_state.state_roles import opp_watch_sources as watch_sources
from services.rotation_state.versions import MAIN as STATE_VERSION
from services.rotation_state.versions import is_hmm

from .eval_scope import event_version

OUT_TABLE = "rotation_score_daily"
OPP_CARRY_DAYS = 10
OPP_SIGNAL_TYPES = ("event_E1", "event_E4", "event_B2", "ignition")
OPP_SOURCE = {"event_E1": "E1", "event_E4": "E4", "event_B2": "B2", "ignition": "T1T2"}
STRENGTH_STATUS = "validated"
# C5.2 预注册门槛为"锚点 AUC >= 0.60 或 Top20% 超额高于底部"; 锚点 AUC 0.504 未过,
# 但 Top +1.816% vs Bottom -1.675% (差 +3.491pp) 通过, 故状态统一为 validated。
# 有证据的行走 validated, 无事件的行走 unavailable, 不再把 shadow 当作"有证据"标记。
OPPORTUNITY_STATUS = "validated"
# Q8 组合判断(2026-11-15): 机会只看 Q7 事件门控源, E4/B2 是观察类事件,
# 只保留机会值供 Q7 写观察证据, 不参与 Q8 标签判定。
DECISION_GATE_SOURCES = ("E1", "T1T2")

# 11 档(2026-11-27 起): E1 在 evt_v7 下对未来 3 日 burst 的增量两切分不同号
# (IS -4.9pp / OOS +3.7pp), 状态迁移 AUC 仅 0.495, 已不能当门控源。
# 改用 evt_v7 事件对未来 3 日 burst 的两切分稳健增量(2026-01-26~11-26, 分界 09-01):
#   B0 +28.9/+22.3, E5 +5.2/+9.2, E2 +7.2/+1.3, B1b +2.8/+2.4, B3 +2.0/+3.0
# 权重取两段均值; E1/B1a/E4/B2/E3 两段不同号或为负, 不入机会分。
HMM_OPP_WEIGHTS: Dict[str, float] = {
    "B0": 25.6, "E5": 7.2, "E2": 4.3, "B1b": 2.6, "B3": 2.5,
}
HMM_OPP_CARRY_DAYS = 3
# 门控源里"强"的一档: 未来 3 日 burst 0.43~0.45 (基线 0.159), 两切分同号;
# E2 单测为负(窗口内 -2.5pp), 只放在权重里给分, 不单独算"强势机会"。
HMM_STRONG_SOURCES = ("B0", "T1T2")

# 11 档机会轴(2026-11-27 三次定稿): 结构机会 = 该档位"未来 10 日走高到更强档"的
# 转移先验概率, 来自 trade_rotation_state_transition(horizon=10, 全历史估计)。
# 定稿依据:
#   1) 事件门控版只有 7/324 行有值, 且事件对未来 10 日超额无增量;
#   2) 用历史超额拟合档位会随窗口翻转(climax 全历史 +0.64% vs 近 4 月 -4.65%);
#   3) 线性"位置+迹象-过热"版对 10 日超额顶底差 +0.80pp, 但对上行迁移 AUC 仅 0.669;
#      纯转移概率版对"是否真的上行迁移" AUC 0.698(2025 0.747 / 2026 0.715), 更稳。
# 它不预测收益(纯概率版 10 日相对超额顶底差 -0.25pp), 页面须标注"结构性指标, 非收益预测"。
HMM_OPP_HORIZON = 10
# 机会侧绝对阈值(见 _hmm_tag docstring): 0.60 以上算"结构机会高", 0.40 以下算低。
HMM_OPP_HI = 0.60
HMM_OPP_LO = 0.40
# Q8 风险侧阈值: 风险分位按三分位切。
HMM_TAG_HI = 2.0 / 3.0
HMM_TAG_LO = 1.0 / 3.0
# Risk 轴 2026-11-15 起与 Q4a 主口径 q4a_risk_v2 同源:
# 换手 0.65 + 拥挤 0.35 的当日截面分位, 5 日 -8% 回撤 AUC 0.610 (旧 M8 0.579)。
RISK_STATUS = "validated"


def ensure_table() -> None:
    sql = (Path(__file__).resolve().parent.parent.parent
           / "scripts" / "sql" / "rotation_score_daily_schema.sql").read_text(encoding="utf-8")
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(sql)
        conn.commit()
    finally:
        conn.close()


def _trading_dates(end: str, days: int) -> List[str]:
    rows = execute_query(
        "SELECT DISTINCT trade_date FROM trade_stock_daily "
        "WHERE trade_date <= %s ORDER BY trade_date DESC LIMIT %s",
        (end, days))
    return sorted(str(r["trade_date"])[:10] for r in rows)


def _load_strength(date: str) -> pd.DataFrame:
    rows = execute_query(
        f"""SELECT concept_code, unified_score FROM {rotation_table()}
            WHERE trade_date = %s""", (date,))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["concept_code"] = df["concept_code"].astype(str)
    df["strength_score"] = pd.to_numeric(df["unified_score"], errors="coerce")
    df["strength_pct"] = df["strength_score"].rank(pct=True)
    return df[["concept_code", "strength_score", "strength_pct"]]


def _load_opportunity(date: str) -> pd.DataFrame:
    if is_hmm():
        return _load_opportunity_hmm(date)
    dates = _trading_dates(date, OPP_CARRY_DAYS)
    if not dates:
        return pd.DataFrame(columns=["concept_code", "opportunity_score",
                                     "opportunity_pct", "opportunity_source"])
    rows = execute_query(
        """
        SELECT trade_date, entity_key, signal_type, score, rank_pct
        FROM rotation_ml_signal_daily
        WHERE signal_type = ANY(%s) AND trade_date BETWEEN %s AND %s
        ORDER BY rank_pct DESC NULLS LAST, created_at DESC
        """, (list(OPP_SIGNAL_TYPES), dates[0], date))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return pd.DataFrame(columns=["concept_code", "opportunity_score",
                                     "opportunity_pct", "opportunity_source"])
    df["entity_key"] = df["entity_key"].astype(str)
    df["score"] = pd.to_numeric(df["score"], errors="coerce")
    df["rank_pct"] = pd.to_numeric(df["rank_pct"], errors="coerce")
    df = df.drop_duplicates(subset=["entity_key"], keep="first")
    out = pd.DataFrame({
        "concept_code": df["entity_key"],
        "opportunity_score": (df["score"] * 100).round(4),
        "opportunity_pct": df["rank_pct"],
        "opportunity_source": df["signal_type"].map(OPP_SOURCE),
    })
    return out


_HMM_UP10_CACHE: Optional[Dict[str, float]] = None


def _hmm_up10() -> Dict[str, float]:
    """各 11 档"未来 10 日走高到更强档"的转移先验概率(进程内缓存).

    from/to 在 transition 表里存的是 int 编号(0..10), 必须先经 STAGE_KEYS
    折成英文档名, 否则 rank 比较会静默失配(踩过)。
    """
    global _HMM_UP10_CACHE
    if _HMM_UP10_CACHE is not None:
        return _HMM_UP10_CACHE
    from services.rotation_state.stage_hmm import STAGE_KEYS
    from services.rotation_state.state_roles import HMM_LADDER

    rank = {s: i for i, s in enumerate(HMM_LADDER)}
    rows = execute_query(
        """
        SELECT from_stage, to_stage, prob
        FROM trade_rotation_state_transition
        WHERE state_version = %s AND horizon = %s
        """, (STATE_VERSION, HMM_OPP_HORIZON))
    acc: Dict[str, float] = {}
    for r in rows:
        try:
            fs = STAGE_KEYS.get(int(r["from_stage"]))
            ts = STAGE_KEYS.get(int(r["to_stage"]))
        except (TypeError, ValueError):
            continue
        if not fs or not ts or fs not in rank or ts not in rank:
            continue
        if rank[ts] > rank[fs]:
            acc[fs] = acc.get(fs, 0.0) + float(r["prob"])
    _HMM_UP10_CACHE = acc
    return acc


def _load_opportunity_hmm(date: str) -> pd.DataFrame:
    """11 档结构机会轴: P(未来 10 日走高|档位), 截面分位。

    它是"结构上还有没有向上迁移的可能", 不是收益预测:
    对上行迁移的 AUC 0.698(2025 0.747 / 2026 0.715), 对 10 日相对超额无 edge。
    所有概念每天都有值(不依赖事件触发)。
    """
    cols = ["concept_code", "opportunity_score", "opportunity_pct", "opportunity_source"]
    rows = execute_query(
        """
        SELECT entity_key AS concept_code, stage
        FROM trade_rotation_state_stage_v2
        WHERE state_version = %s AND entity_type = 'concept' AND trade_date = %s
        """, (STATE_VERSION, date))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return pd.DataFrame(columns=cols)
    df["concept_code"] = df["concept_code"].astype(str)
    up10 = _hmm_up10()
    raw = df["stage"].map(up10).fillna(0.0).astype(float)
    out = pd.DataFrame({
        "concept_code": df["concept_code"],
        "opportunity_score": raw.round(4),
        # 不做当日 rank: 档位只有 11 个取值, 当日出现 3 个档时会有 200+ 行并列,
        # rank 会把并列块压到 0.35(冰点最高却是中位), 与"结构机会"含义相反。
        # 直接用概率本身: 0.766 = 该档历史上有 76.6% 概率 10 日内走高。
        "opportunity_pct": raw.round(6),
        "opportunity_source": "structural",
    })
    return out


def _load_risk(date: str) -> pd.DataFrame:
    """读取 Q4a 主口径 risk_v2 (换手 0.65 + 拥挤 0.35 截面分位).

    三分表的 Risk 轴必须与注册表主口径同源; M8 旧风险分只在
    risk_score_report 里保留为历史报告, 不再进入三分与组合判断。
    """
    rows = execute_query(
        """
        SELECT entity_code AS concept_code, value
        FROM rotation_signal_daily
        WHERE trade_date = %s AND signal_key = 'q4a_risk_v2'
          AND status <> 'unavailable'
        """, (date,))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return pd.DataFrame(columns=["concept_code", "risk_score", "risk_pct"])
    df["concept_code"] = df["concept_code"].astype(str)
    df["risk_pct"] = pd.to_numeric(df["value"], errors="coerce")
    df["risk_score"] = (df["risk_pct"] * 100).round(4)
    return df[["concept_code", "risk_score", "risk_pct"]]


def _load_q5b_tier(date: str) -> pd.DataFrame:
    """Q8 v2 结构确认: Q5b 档位 burst/rising."""
    rows = execute_query(
        """
        SELECT entity_code AS concept_code, value_text AS q5b_tier
        FROM rotation_signal_daily
        WHERE trade_date = %s AND signal_key = 'q5b_rule_day_strength'
          AND status <> 'unavailable'
        """, (date,))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return pd.DataFrame(columns=["concept_code", "q5b_tier"])
    df["concept_code"] = df["concept_code"].astype(str)
    return df[["concept_code", "q5b_tier"]]


def _hmm_tag(o_pct: Optional[float], r_pct: Optional[float]) -> str:
    """11 档 Q8 标签: 结构机会(绝对概率) x 风险三分位.

    机会侧用**绝对阈值**而非当日分位: speak 的是"这一档未来 10 天上行概率",
    0.60/0.40 是语义上的高低分界(ice 0.766 / low_shift 0.626 / mid_diverge 0.498 /
    high_flat 0.250 / advance 0.183)。当日若只有 3 个档, 分位会把并列块压到中位,
    标签就失真了。
    风险侧仍按当日三分位(R 轴本来就是截面指标)。
    实测(2026-08~11, 未来 10 日相对超额)九宫格: 高机会/低风险 +1.51%, 高/高 +0.49%,
    低/高 -3.08% —— 合并成五档, 不追均匀。
    """
    def o_lvl(x):
        if x is None or pd.isna(x):
            return 1  # 缺失按"中"处理, 不让缺值变成极端标签
        if x >= HMM_OPP_HI:
            return 2
        if x <= HMM_OPP_LO:
            return 0
        return 1

    def r_lvl(x):
        if x is None or pd.isna(x):
            return 1
        if x >= HMM_TAG_HI:
            return 2
        if x <= HMM_TAG_LO:
            return 0
        return 1

    o, r = o_lvl(o_pct), r_lvl(r_pct)
    if o == 2 and r == 0:
        return "强势机会"
    if (o == 2 and r == 1) or (o == 1 and r == 0):
        return "机会"
    if (o == 0 and r == 2) :
        return "高风险"
    if (o == 1 and r == 2) or (o == 0 and r == 1):
        return "谨慎"
    return "中性观察"


def _tag(s_pct: Optional[float], o_pct: Optional[float],
         r_pct: Optional[float], o_status: str, o_src: Optional[str]) -> str:
    """Q8 组合判断.

    六档(2026-11-15 口径): 机会门控(E1/T1T2) + 强度确认 + 风险提示。
    11 档(2026-11-27 定): 门控源换成 B0/E5/E2/T1T2 后, 原"机会分位 ≥0.8 才算重点"
    的分档在样本上不再单调(重点观察 0.151 < 待确认 0.249)。按 2026-10~11 实测
    未来 3 日 burst 率重新分档:
      强势机会(B0/T1T2) 0.443 | 高活跃 0.559 | 机会观察(E5/B3/B1b) 0.224
      | 强度观察 0.120 | 忽略 0.080 (基线 0.159)
    顺序按"事件强度 > 风险(高活跃) > 强度"取第一个成立者。
    """
    rh = r_pct is not None and not pd.isna(r_pct) and r_pct >= 0.80
    gate = (o_status == OPPORTUNITY_STATUS and o_src in gate_sources()
            and o_pct is not None and not pd.isna(o_pct))
    if is_hmm():
        # 11 档(2026-11-27 二次定稿): 机会轴改成结构机会后, Q8 直接按
        # 机会三分位 x 风险三分位出五档, 不再要求事件门控。
        return _hmm_tag(o_pct, r_pct)
    sh = s_pct is not None and not pd.isna(s_pct) and s_pct >= 0.80
    sl = s_pct is not None and not pd.isna(s_pct) and s_pct < 0.50
    if gate:
        oh = o_pct >= 0.80
        om = 0.50 <= o_pct < 0.80
        if oh and sh and rh:
            return "风险优先"
        if oh and sh:
            return "重点观察"
        if oh:
            return "待确认"
        if om:
            return "事件观察"
        return "忽略"
    if sh:
        return "强度观察"
    if sl:
        return "忽略"
    return "无事件"


def _tag_v2(s_pct: Optional[float], o_pct: Optional[float],
            r_pct: Optional[float], o_status: str, o_src: Optional[str],
            q5b_tier: Optional[str]) -> str:
    """P4-2 Q8 标签 v2: 结构确认 + 机会 + 强度 + 风险.

    - 事件机会只看 E1/T1T2;
    - 结构确认 = Q5b 档位 burst/rising;
    - 无事件时不再输出"忽略", 改为"弱势"/"无事件"。
    """
    sh = s_pct is not None and not pd.isna(s_pct) and s_pct >= 0.80
    sm = s_pct is not None and not pd.isna(s_pct) and 0.50 <= s_pct < 0.80
    sl = s_pct is not None and not pd.isna(s_pct) and s_pct < 0.50
    rh = r_pct is not None and not pd.isna(r_pct) and r_pct >= 0.80
    gate = (o_status == OPPORTUNITY_STATUS and o_src in gate_sources()
            and o_pct is not None and not pd.isna(o_pct))
    confirmed = str(q5b_tier or "") in ("burst", "rising")
    if is_hmm():
        # 11 档: 与 _tag 同源, 结构确认不再作为门槛(机会已是全市场连续量)。
        return _hmm_tag(o_pct, r_pct)
    if gate:
        oh = o_pct >= 0.80
        om = 0.50 <= o_pct < 0.80
        if not confirmed:
            return "事件观察(待结构确认)"
        if oh and sh and rh:
            return "风险优先"
        if oh and sh:
            return "重点观察"
        if oh:
            return "待确认"
        if om:
            return "事件观察"
        return "事件观察"
    if sh or sm:
        return "强度观察"
    if sl:
        return "弱势"
    return "无事件"


def compute_day(date: str) -> List[Dict[str, Any]]:
    """计算单日三轴行; 返回可直接落库的字典列表."""
    strength = _load_strength(date)
    if strength.empty:
        return []
    risk = _load_risk(date)
    opp = _load_opportunity(date)
    q5b = _load_q5b_tier(date)
    df = strength.merge(risk[["concept_code", "risk_score", "risk_pct"]],
                        on="concept_code", how="left")
    df = df.merge(opp, on="concept_code", how="left")
    df = df.merge(q5b, on="concept_code", how="left")
    # 未命中事件/点火的概念也要有机会输出: 补 0 分位并标 heuristic,
    # 不让 Q7 判断层在页面上大面积缺失。是否命中先记录再填充。
    df["opportunity_hit"] = df["opportunity_score"].notna()
    df["opportunity_score"] = df["opportunity_score"].fillna(0.0)
    df["opportunity_pct"] = df["opportunity_pct"].fillna(0.0)
    df["opportunity_source"] = df["opportunity_source"].fillna("none")
    first_node = (snapshot_dates() or [None])[0]

    rows: List[Dict[str, Any]] = []
    for r in df.itertuples():
        o_hit = bool(getattr(r, "opportunity_hit", False))
        o_status = OPPORTUNITY_STATUS if o_hit else "heuristic"
        o_src = str(r.opportunity_source)
        r_status = RISK_STATUS if pd.notna(r.risk_score) else "unavailable"
        s_pct = None if pd.isna(r.strength_pct) else float(r.strength_pct)
        o_pct = None if pd.isna(r.opportunity_pct) else float(r.opportunity_pct)
        r_pct = None if pd.isna(r.risk_pct) else float(r.risk_pct)
        q5b_tier = (None if pd.isna(getattr(r, "q5b_tier", None))
                    else str(r.q5b_tier))
        rows.append({
            "trade_date": date,
            "concept_code": str(r.concept_code),
            "strength_score": None if pd.isna(r.strength_score) else round(float(r.strength_score), 4),
            "strength_pct": None if s_pct is None else round(s_pct, 6),
            "strength_status": STRENGTH_STATUS,
            "opportunity_score": None if pd.isna(r.opportunity_score) else round(float(r.opportunity_score), 4),
            "opportunity_pct": None if o_pct is None else round(o_pct, 6),
            "opportunity_status": o_status,
            "opportunity_source": (None if pd.isna(getattr(r, "opportunity_source", None))
                                   else str(r.opportunity_source)),
            "risk_score": None if pd.isna(r.risk_score) else round(float(r.risk_score), 4),
            "risk_pct": None if r_pct is None else round(r_pct, 6),
            "risk_status": r_status,
            "decision_tag": _tag(s_pct, o_pct, r_pct, o_status, o_src),
            "decision_tag_v2": _tag_v2(s_pct, o_pct, r_pct,
                                       o_status, o_src, q5b_tier),
            "tag_version": "v2",
            "detail": {"is_backfilled": bool(first_node and date < first_node),
                       "opportunity_source": o_src,
                       "q5b_tier": q5b_tier},
        })
    return rows


def save_rows(rows: List[Dict[str, Any]], start: str, end: str) -> int:
    if not rows:
        return 0
    ensure_table()
    values = [(r["trade_date"], r["concept_code"],
               r["strength_score"], r["strength_pct"], r["strength_status"],
               r["opportunity_score"], r["opportunity_pct"], r["opportunity_status"],
               r["opportunity_source"], r["risk_score"], r["risk_pct"],
               r["risk_status"], r["decision_tag"],
               r["decision_tag_v2"], r["tag_version"],
               Json(r["detail"])) for r in rows]
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"DELETE FROM {OUT_TABLE} WHERE trade_date BETWEEN %s AND %s",
                (start, end))
            execute_values(cur, f"""
                INSERT INTO {OUT_TABLE}
                (trade_date, concept_code, strength_score, strength_pct, strength_status,
                 opportunity_score, opportunity_pct, opportunity_status, opportunity_source,
                 risk_score, risk_pct, risk_status, decision_tag,
                 decision_tag_v2, tag_version, detail)
                VALUES %s
            """, values, page_size=1000,
                template="(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)")
        conn.commit()
    finally:
        conn.close()
    return len(rows)


def backfill(start: str, end: str) -> Dict[str, Any]:
    dates = [str(r["trade_date"])[:10] for r in execute_query(
        f"SELECT DISTINCT trade_date FROM {state_table()} "
        "WHERE entity_type = 'concept' AND trade_date BETWEEN %s AND %s "
        "ORDER BY trade_date", (start, end))]
    all_rows: List[Dict[str, Any]] = []
    for d in dates:
        all_rows.extend(compute_day(d))
    written = save_rows(all_rows, dates[0], dates[-1]) if all_rows else 0
    return {"ok": bool(all_rows), "days": len(dates), "rows": written,
            "start": dates[0] if dates else None, "end": dates[-1] if dates else None}
