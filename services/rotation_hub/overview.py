# -*- coding: utf-8 -*-
"""轮动中心概览: 市场状态 + 强势主线 + 发酵/退潮 + 风险 + 今日结论."""
from __future__ import annotations

import os
import threading
import time
from collections import Counter
from typing import Any, Dict, List, Optional

import pandas as pd

from services.rotation.rotation_core import execute_query
from services.rotation.table_router import rotation_table, state_table
from services.rotation_eval.risk_score_report import build_risk_score_report
from services.rotation_ml.serving import attach_ml_signal
from services.rotation_state.compute import compute_market_sentiment
from services.rotation_state.model import STAGES as _STAGE_DEFS
from services.rotation_state.model import STAGE_LABELS, STAGE_PRIORITY
from services.rotation_state.stage_hmm import STAGE_KEYS as _HMM_KEYS
from services.rotation_state.stage_hmm import STAGE_LABELS as _HMM_LABELS
from services.rotation_state.store import (
    get_latest_date as state_latest_date,
    load_snapshot,
)
from services.rotation_state.versions import MAIN as STATE_VERSION
from services.rotation_state.versions import STATE_MAIN
from services.rotation_state.versions import is_hmm
from services.rotation_hub.events import EVENT_VERSION as _EVENT_VERSION

from .day_strength import attach as attach_day_strength
from .burst_quality import attach as attach_burst_quality
from .day_strength import compute as compute_day_strength
from .day_strength import compute_panel as compute_day_panel
from .day_strength import covered as day_strength_covered
from .events import load_recent_ebb_events, load_shadow_events
from .health import build_health
from .ignition import load_observations
from .market_breadth import compute_market_breadth
from .strength_direction import compute as strength_direction
from .structure import load_day as load_structure_day
from .structure import market_day as structure_market_day
from .shadow_v3 import build_v3_shadow
from .signal_registry import resolve_all as resolve_signal_registry
from .state_card import b1_main_enabled, load_overview_lists
from .state_label import attach_stage_label
from .three_axis_view import load_three_axis
from .utils import f, i, merge_state_into_rotation, normalize_state
from .utils import stage_priority
from services.rotation_state.state_roles import ebb_prob, in_role, members as role_members
from services.rotation_state.state_roles import start_prob

_RISK_RANK_ON = ("on", "1", "true", "yes")

# 概览按交易日缓存: 同一日期反复打开/切回时不再重算健康、广度与全表。
# TTL 5 分钟: 采集子进程无法清主进程缓存, 用短 TTL 保证采集后页面能自动换新。
_OVERVIEW_TTL = 300.0
_OVERVIEW_MAX = 8
_OVERVIEW_CACHE: Dict[str, Any] = {}
_OVERVIEW_LOCK = threading.Lock()


def invalidate_overview_cache() -> None:
    """重建/刷新后清空概览缓存, 避免页面继续读旧结果."""
    with _OVERVIEW_LOCK:
        _OVERVIEW_CACHE.clear()


# 分段输出字段: 只保留页面对应段落真正读取的字段, 降低首屏 JSON 解析量.
# health / market_breadth 较慢, 由前端首屏渲染后单独异步加载, 不阻塞主内容。
_SUMMARY_FIELDS = (
    "entity_type", "market", "market_state", "market_regime_xsec",
    "counts", "conclusion", "signal_meta",
    "state_available", "is_backfilled",
    # 页面靠 state_mode 决定图例走 6 档还是 11 档; stage_legend 只随 summary 下发,
    # 否则前端拿不到图例会退回内置 6 档, 11 档的筛选条就只剩"冰点"还有计数(2026-11-27 修)。
    "state_mode", "stage_legend",
)
_TABLE_FIELDS = (
    "concept_code", "concept_name", "unified_rank",
    "stage", "stage_label", "stage_class", "stage_days",
    "stage_raw", "stage_pending",
    "state_b1", "state_b1_label", "state_b1_pending", "state_b1_days",
    "structure", "trend_band", "trend_dir", "state_b1_rank",
    "stage_score_pct", "stage_score_n",
    "day_strength", "day_strength_tier", "day_strength_label",
    "burst_quality_label",
    "unified_score", "strength_direction",
    "trend_state_class", "trend_state_label",
    "breadth_up_pct", "breadth_ma20_pct",
    "leader_name", "leader_board",
    "axis_o_pct", "axis_o_source", "axis_r_pct", "risk_labels", "axis_tag",
    # 变化与预测: 实体快照统一进主表, 第三段只留聚合与事件流
    "prev_stage_label", "change_kind",
    "ignition_tier", "ignition_core_ret5", "ignition_continuation",
    "start_next3", "start_next3_status",
    "start_next3_v2",
    "ebb_10d", "ebb_10d_status", "ebb_10d_v2",
    "drawdown_5d", "drawdown_5d_status", "drawdown_5d_v1",
    "burst_3d", "burst_3d_status", "burst_3d_v2",
    "next3_top_stage", "next3_top_label", "next3_top_prob",
    "next3_top_v2_label", "next3_top_v2_prob", "next3_dist",
    "climax_next3", "watch_pct", "events", "events_n", "events_text",
)
_SECTION3_FIELDS = (
    # 实体变化/预测已并入主表, 第三段只保留当日启动计数、近 5 日事件流与版本对照
    "ignition_observations", "shadow_events", "shadow_v3",
)


def _top_rows(rows: List[Dict[str, Any]], key: str, n: int = 6,
              secondary: Optional[str] = None) -> List[Dict[str, Any]]:
    """第三段 Top 列表: 后端一次算好, 主表接口不再携带预测列."""
    valid = [r for r in rows if r.get(key) is not None]

    def _num(v: Any) -> float:
        # 次要排序键可能为 None(如 11 档下 burst_3d 不适用), 直接比较会抛 TypeError
        return -1e18 if v is None else float(v)

    valid.sort(key=lambda r: (float(r[key]),
                              _num(r.get(secondary) if secondary else 0)),
               reverse=True)
    tie = {}
    for r in valid:
        k = round(float(r[key]), 3)
        tie[k] = tie.get(k, 0) + 1
    return [{
        "concept_code": r.get("concept_code"),
        "concept_name": r.get("concept_name"),
        "stage": r.get("stage"),
        "stage_label": r.get("stage_label"),
        "state_b1": r.get("state_b1"),
        "state_b1_label": r.get("state_b1_label"),
        "state_b1_pending": r.get("state_b1_pending"),
        "state_b1_days": r.get("state_b1_days"),
        key: r.get(key),
        "tie": tie.get(round(float(r[key]), 3), 1),
    } for r in valid[:n]]


def compact_overview(data: Dict[str, Any], section: Optional[str]) -> Dict[str, Any]:
    """按段落裁剪概览响应.

    - summary: 第一段市场背景 + 页头/结论/健康;
    - table: 第二段主表, 只保留展示列;
    - section3: 第三段变化与事件;
    - 其他/空: 返回完整响应, 保持旧调用方兼容。
    """
    if not data or not section:
        return data
    base = {"ok": data.get("ok"), "date": data.get("date")}
    if section == "summary":
        for key in _SUMMARY_FIELDS:
            if key in data:
                base[key] = data[key]
        return base
    if section == "table":
        rows = data.get("market_table") or []
        base["market_table"] = [
            {key: row.get(key) for key in _TABLE_FIELDS} for row in rows
        ]
        return base
    if section == "section3":
        for key in _SECTION3_FIELDS:
            if key in data:
                base[key] = data[key]
        return base
    return data

# 状态卡 p_next3_* 的六类阶段键, 顺序与状态枚举一致
STAGES = tuple(s["key"] for s in _STAGE_DEFS)
# P4-2(2026-11-26): 11 档口径。顺序与中文名都取 stage_hmm, 这里不再维护第二份枚举;
# HMM_MAIN 在导入时定版(与 versions.MAIN 同源), 主口径切回 6 档时整组字段自动置空。
HMM_ORDER = tuple(_HMM_KEYS[k] for k in sorted(_HMM_KEYS))
# stage_hmm 的两张表是按 state_id 编号的, 页面用英文键取值, 这里翻一次
HMM_LABELS = {_HMM_KEYS[k]: _HMM_LABELS[k] for k in _HMM_KEYS}
HMM_MAIN = is_hmm()
# B1 复合状态展示顺序: 结构生命周期在前, 趋势确认分支紧跟同结构
B1_ORDER = (
    "ice", "领先未扩散", "ebb", "结构退潮·趋势未弱",
    "diverge", "弱分歧", "ferment", "结构发酵·趋势不跟",
    "advance", "结构强·趋势弱", "climax", "结构高潮·趋势背离",
)
B1_RANK = {k: i for i, k in enumerate(B1_ORDER)}


def _b1_text(label: Any) -> Optional[str]:
    """B1 标签转展示名: 六个纯结构键复用阶段中文名, 复合标签本身即中文."""
    if not label:
        return None
    return STAGE_LABELS.get(str(label), str(label))


def _dist_from(raw: Any, order: tuple) -> Dict[str, Any]:
    """jsonb 概率分布转展示字典; 缺列或空值时返回空字典, 由调用方回退到 6 档定宽列.

    值为空(None)的键直接跳过: 下游要拿它求众数/求和, 混进 None 会抛
    `'>' not supported between 'NoneType' and 'float'`(2026-11-27 修)。
    """
    if not isinstance(raw, dict):
        return {}
    out = {}
    for k in order:
        v = f(raw.get(k))
        if v is not None:
            out[k] = v
    return out


# 11 档按位置分四块: 图例分组、色阶、排序都以它为准, 与 stage_hmm 的语义一致
_HMM_BLOCK = {
    "ice": "low", "low_shift": "low", "low_start": "low",
    "mid_shrink": "mid", "mid_diverge": "mid", "mid_limit": "mid",
    "advance": "strong", "climax": "strong",
    "high_stall": "high", "high_flat": "high", "high_spike": "high",
}


def _stage_legend() -> List[Dict[str, str]]:
    """11 档图例: key/label 取 stage_hmm, block 供页面按 低/中/强/高 分块着色。"""
    return [{"key": k, "label": HMM_LABELS.get(k, k),
             "block": _HMM_BLOCK.get(k, "")} for k in HMM_ORDER]


def _signal_meta() -> Dict[str, Any]:
    """页面列头标注: 每个问题域当前主口径的算法、可信度与视野.

    取自信号注册表; 未登记时返回空, 页面不显示标记但不影响数据展示。
    """
    data = resolve_signal_registry()
    out: Dict[str, Any] = {}
    for q, item in (data.get("questions") or {}).items():
        p = item.get("primary") or {}
        out[q] = {
            "signal_key": p.get("signal_key"),
            "algorithm": p.get("algorithm"),
            # 圆点用有效可信度: 自身与直接上游取最差档
            "status": (item.get("effective_status") or p.get("status")),
            "static_status": p.get("status"),
            "depends_on": item.get("depends_on") or [],
            "horizon": p.get("horizon"),
            "scale": p.get("scale"),
            "owner_stage": p.get("owner_stage"),
            "label": item.get("label"),
            # 层级供页面按事实/预测/判断分组, 不改变现有列头渲染
            "layer": item.get("layer"),
            # 佐证格摘要: 列头 tooltip 展示"主口径 + 佐证", 不参与排序
            "secondary": [
                {
                    "signal_key": s.get("signal_key"),
                    "algorithm": s.get("algorithm"),
                    "status": s.get("status"),
                    "horizon": s.get("horizon"),
                }
                for s in (item.get("signals") or [])
                if not s.get("is_primary")
            ],
        }
    return out


def _risk_rank_enabled() -> bool:
    raw = (os.environ.get("ROTATION_RISK_RANK") or "off").strip().lower()
    return raw in _RISK_RANK_ON


def _latest_rotation_date() -> Optional[str]:
    rows = execute_query(f"SELECT MAX(trade_date) AS d FROM {rotation_table()}")
    return str(rows[0]["d"]) if rows and rows[0]["d"] else None


def _rotation_rows(trade_date: str) -> List[Dict[str, Any]]:
    return execute_query(
        f"""
        SELECT trade_date, concept_code, concept_name, source_prefix, member_count,
               rank, composite_rank, score, composite_score, phase,
               strength_score, strength_pct, rrg_ratio, rrg_momentum,
               trend_state, trend_state_pct, trend_filter, trend_score,
               unified_score, unified_rank, legacy_composite_score, snapshot_version
        FROM {rotation_table()}
        WHERE trade_date = %s
        ORDER BY COALESCE(unified_rank, composite_rank) ASC
        """,
        (trade_date,),
    )


def _risk_score(row: Dict[str, Any]) -> int:
    flags = row.get("risk_flags") or []
    weights = {"divergence": 4, "crowded": 3, "break_risk": 2, "high_board": 1}
    return sum(weights.get(x, 0) for x in flags)


def _risk_score_map(trade_date: str) -> Dict[str, Dict[str, Any]]:
    """读取当日 M8 规则风险分; 失败时返回空, 页面退回 risk_flags 排序."""
    if not _risk_rank_enabled():
        return {}
    try:
        rep = build_risk_score_report(date=trade_date, top_n=80)
    except Exception:
        return {}
    if not rep.get("ok"):
        return {}
    return {str(r["concept_code"]): r for r in rep.get("top") or []}


def build_conclusion(market: Dict[str, Any], strong: List[Dict[str, Any]],
                     ferment: List[Dict[str, Any]], risk: List[Dict[str, Any]],
                     counts: Dict[str, Any],
                     recent_ebb: Optional[List[Dict[str, Any]]] = None,
                     ignition: Optional[Dict[str, Any]] = None) -> List[str]:
    lines: List[str] = []
    pr = market.get("promotion_rate")
    pr_text = f"{pr * 100:.1f}%" if pr is not None else "-"
    lines.append(
        f"市场情绪：涨停 {market.get('total_limit_up', 0)} 家，最高 "
        f"{market.get('highest_board', 0)} 板，连板 {market.get('lianban_count', 0)} 家，"
        f"晋级率 {pr_text}，断板 {market.get('break_count', 0)}。"
    )
    if strong:
        names = "、".join(x["concept_name"] for x in strong[:3])
        lines.append(f"强势主线：{names}。")
    if ferment:
        names = "、".join(f"{x['concept_name']}({x.get('stage_label', '-')})" for x in ferment[:3])
        lines.append(f"发酵中：{names}。")
    if risk:
        names = "、".join(
            f"{x['concept_name']}({'/'.join(x.get('risk_labels') or ['风险'])})"
            for x in risk[:3]
        )
        lines.append(f"风险：{names}。")
    if recent_ebb:
        names = "、".join(x["concept_name"] for x in recent_ebb[:3])
        lines.append(f"近 5 日退潮：{len(recent_ebb)} 个概念（{names}）。")
    if ignition and (ignition.get("items") or []):
        t1 = ignition.get("t1_count") or 0
        t2 = ignition.get("t2_count") or 0
        names = "、".join(x["concept_name"] for x in ignition["items"][:3])
        lines.append(f"启动确认：T1 {t1} 个 / T2 {t2} 个（{names}），仅观察不生成指令。")
    watch = [x for x in ferment if (in_role(x.get("stage") or "", "start")
                                    if HMM_MAIN
                                    else x.get("stage") in ("start", "ferment"))]
    if watch:
        names = "、".join(x["concept_name"] for x in watch[:3])
        lines.append(f"观察：{names} 仍处于启动/发酵阶段，关注明日能否继续扩散。")
    lines.append(
        f"覆盖：可排名概念 {counts.get('universe', 0)} 个，当日有涨停的概念 "
        f"{counts.get('limit_up_concepts', 0)} 个。"
    )
    return lines


def _q3a_evidence(trade_date: str) -> Dict[str, Dict[str, Any]]:
    """Q3a 主口径的分级与有效佐证: 只取有值的行, 供概览列展示强弱读法."""
    rows = execute_query(
        """
        SELECT entity_code, signal_key, value_text
        FROM rotation_signal_daily
        WHERE trade_date = %s AND entity_type = 'concept'
          AND signal_key IN ('q3a_e1_grade', 'q3a_event_e4', 'q3a_rule_start')
          AND status <> 'unavailable'
        """, (trade_date,))
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        out.setdefault(str(r["entity_code"]), {})[str(r["signal_key"])] = r
    return out


def _start_read(ev: Dict[str, Any], stage: str = "") -> Any:
    """把 Q3a 主口径与佐证合成读法; 已在高位时标为启动滞后(反向)."""
    grade = (ev.get("q3a_e1_grade") or {}).get("value_text")
    if not grade:
        return None, None, None
    # 已在高位时启动信号是"滞后确认": 用状态角色判定, 11 档下写死 6 档名会永远不成立
    direction = ("reverse" if (in_role(stage, "hot") if HMM_MAIN
                               else stage in ("advance", "climax"))
                 else "support")
    base = "启动滞后" if direction == "reverse" else {
        "strong": "强启动", "deep": "深低位"}.get(str(grade), "普通启动")
    corr = []
    if "q3a_event_e4" in ev:
        corr.append("E4同向")
    if "q3a_rule_start" in ev:
        corr.append("低位点火")
    text = base + ("·" + "+".join(corr) if corr else "·无佐证")
    return text, ("+".join(corr) if corr else None), direction


def _market_table(rotation: List[Dict[str, Any]],
                  state_rows: List[Dict[str, Any]],
                  card_rows: List[Dict[str, Any]],
                  three_axis: Dict[str, Any],
                  q3a_map: Optional[Dict[str, Dict[str, Any]]] = None,
                  ds_covered: bool = True,
                  prev_lu_map: Optional[Dict[str, int]] = None,
                  ignition_codes: Optional[Any] = None,
                  sd_map: Optional[Dict[str, Dict[str, Any]]] = None,
                  struct_day: Optional[Dict[str, Dict[str, Any]]] = None
                  ) -> List[Dict[str, Any]]:
    """全市场统一列: 一张表内可横向对比, 每列口径固定.

    以状态行为基准, 合并轮动、状态卡与三轴; 字段只保留表格所需,
    避免概览响应携带大量明细。
    """
    rot_by = {str(r["concept_code"]): r for r in rotation}
    card_by = {str(r["concept_code"]): r for r in card_rows}
    ax_by = three_axis.get("by_code", {}) if three_axis.get("ok") else {}
    b1_main = b1_main_enabled()
    # Q5b 当日档位: 全市场批量计算 (绝对阈值 + 断板/休眠 + 点火 + 放量确认)
    turn_rank = pd.Series(
        [float(s.get("turnover_pct") or 0) for s in state_rows]).rank(pct=True).tolist()
    turn_rank_map = {str(s["entity_key"]): turn_rank[i]
                     for i, s in enumerate(state_rows)}
    ds_input = []
    for idx, s in enumerate(state_rows):
        code = str(s["entity_key"])
        s_row = (struct_day or {}).get(code)
        ds_input.append({
            "concept_code": code,
            "limit_up_count": (s_row["limit_up_count"] if s_row
                               else int(s.get("limit_up_count") or 0)),
            "new_first_board": (s_row["new_first_board"] if s_row
                                else int(s.get("new_first_board") or 0)),
            "lianban_count": (s_row["lianban_count"] if s_row
                              else int(s.get("lianban_count") or 0)),
            "highest_board": (s_row["highest_board"] if s_row
                              else int(s.get("highest_board") or 0)),
            "breadth_up_pct": (None if s.get("breadth_up_ratio") is None
                               else float(s["breadth_up_ratio"]) * 100),
            "prev_limit_up_count": (s_row["prev_limit_up_count"] if s_row
                                    else (prev_lu_map or {}).get(code, 0)),
            "volume_confirm": turn_rank[idx] >= 0.7,
        })
    ds_panel = compute_day_panel(ds_input, ignition_codes) if ds_covered else []
    ds_by_code = {row["concept_code"]: d for row, d in zip(ds_input, ds_panel)}
    out: List[Dict[str, Any]] = []
    for s in state_rows:
        code = str(s["entity_key"])
        r = rot_by.get(code)
        if not r:
            continue
        item = merge_state_into_rotation(r, s)
        s_row = (struct_day or {}).get(code)
        if s_row:
            # 结构字段按 E(t) 重建口径覆盖, 与 Q5b 判档同源
            item.update({
                "limit_up_count": s_row["limit_up_count"],
                "new_first_board": s_row["new_first_board"],
                "lianban_count": s_row["lianban_count"],
                "highest_board": s_row["highest_board"],
                "promotion_rate": s_row["promotion_rate"],
                "break_count": s_row["break_count"],
                "leader_name": s_row["leader_name"],
                "leader_board": s_row["leader_board"],
            })
        c = card_by.get(code) or {}
        a = ax_by.get(code) or {}
        q3a_read, q3a_corr, q3a_dir = _start_read(
            (q3a_map or {}).get(code) or {}, str(s.get("stage") or ""))
        # 涨停明细缺失日不能把 0 家当成转弱, 当日爆发置为未覆盖
        ds = ds_by_code.get(code) or {"score": None, "tier": "unavailable",
                                      "label": "-"}
        # 未来 3 日最可能阶段: 11 档取状态卡 jsonb, B1 取结构头 6 类, v2 取定宽列
        p_struct = (c.get("p_structure_b1")
                    if isinstance(c.get("p_structure_b1"), dict) else {})
        hmm_next1 = _dist_from(c.get("p_next1_hmm"), HMM_ORDER) if HMM_MAIN else {}
        hmm_next3 = _dist_from(c.get("p_next3_hmm"), HMM_ORDER) if HMM_MAIN else {}
        if hmm_next3:
            next3 = hmm_next3
        elif b1_main:
            next3 = {st: f(p_struct.get(st)) for st in STAGES}
        else:
            next3 = {st: f(c.get(f"p_next3_{st}")) for st in STAGES}
        valid_next3 = {k: v for k, v in next3.items() if v is not None}
        if valid_next3:
            top_stage = max(valid_next3, key=valid_next3.get)
            top_prob = valid_next3[top_stage]
        else:
            top_stage, top_prob = None, None
        top_label = ((HMM_LABELS if HMM_MAIN else STAGE_LABELS)
                     .get(str(top_stage), top_stage))
        # 11 档: 次日留档概率直接给"可能换档"的风险值, 页面不解释状态名也能用
        hmm_state = str(c.get("current_state_hmm") or "") if HMM_MAIN else ""
        hmm_stay = hmm_next1.get(hmm_state) if hmm_state else None
        hmm_flip = (round(1 - float(hmm_stay), 4)
                    if hmm_stay is not None else None)
        # 11 档佐证: 主口径是 Q2/Q3b/Q4b 模型分布, 佐证是同一时刻的转移先验
        # (p_next3_hmm_prior)。两者同口径、同问题、不同机制, 才能算"加强可靠性";
        # 拿 B1/v2 的值来当佐证是把两个问题并排展示(2026-11-27 修)。
        start_prior3 = ebb_prior3 = None
        if HMM_MAIN:
            prior3 = _dist_from(c.get("p_next3_hmm_prior"), HMM_ORDER)
            if prior3:
                try:
                    sp, _st = start_prob(prior3, hmm_state)
                    ep, _et = ebb_prob(prior3, hmm_state)
                    start_prior3 = None if sp is None else round(float(sp), 4)
                    ebb_prior3 = None if ep is None else round(float(ep), 4)
                except Exception:
                    start_prior3 = ebb_prior3 = None
        # Q2 佐证: v2 n3 的 6 类分布 top1, 只在 B1 主口径下作为对照
        v2_next3 = {st: f(c.get(f"p_next3_{st}")) for st in STAGES}
        v2_valid = {k: v for k, v in v2_next3.items() if v is not None}
        if v2_valid:
            v2_top_stage = max(v2_valid, key=v2_valid.get)
            v2_top_prob = v2_valid[v2_top_stage]
        else:
            v2_top_stage, v2_top_prob = None, None
        # B1 主口径: 启动/退潮/爆发三项主值取 B1 模型; v2 值保留在独立字段
        if b1_main:
            start_next3_v = f(c.get("q3b_b1"))
            start_next3_status_v = "validated"
            ebb_10d_v = f(c.get("q4b_b1"))
            ebb_10d_status_v = "validated"
            burst_3d_v = f(c.get("q5c_b1"))
            burst_3d_status_v = "experimental"
        else:
            start_next3_v = f(c.get("p_start_next3_primary"))
            start_next3_status_v = c.get("start_next3_status")
            ebb_10d_v = f(c.get("p_ebb_10d_primary"))
            ebb_10d_status_v = c.get("ebb10_status")
            burst_3d_v = f(c.get("p_burst_3d"))
            burst_3d_status_v = c.get("burst_3d_status")
        # 11 档下"退潮"只对处在高位/中止档的概念有定义: 低位概念没有高位可退,
        # 这一列会是空的。给出原因文案, 免得整列 "--" 被当成数据坏了。
        ebb_10d_note_v = ""
        if HMM_MAIN and ebb_10d_v is None:
            ebb_10d_note_v = "当前无高位可退潮"
        out.append({
            "concept_code": code,
            "concept_name": item.get("concept_name") or s.get("entity_name"),
            "unified_score": f(item.get("unified_score")),
            "strength_direction": ((sd_map or {}).get(code) or {}).get("direction"),
            "unified_rank": i(item.get("unified_rank")),
            "stage": s.get("stage"),
            # 11 档: stage 来自 stage_v2(hmm11 版), 但 normalize_state 的中文名表只有
            # 6 档, 这里统一用 stage_hmm 的名字重写, 避免页面显示英文键
            "stage_label": (HMM_LABELS.get(str(s.get("stage")), s.get("stage"))
                            if HMM_MAIN else item.get("stage_label")),
            # 11 档每档有自己的浅底深字样式(前端 templates/rotation_hub.html 里定义);
            # 6 档仍是原来的 stage-xxx 类, 前端两套都能吃。
            "stage_class": (f"stage-{s.get('stage')}"
                            if HMM_MAIN and str(s.get("stage")) in HMM_LABELS
                            else ("stage-na" if HMM_MAIN else None)),
            "stage_raw": s.get("stage_raw"),
            "stage_pending": (c.get("state_b1_pending") if b1_main
                              else s.get("stage_pending")),
            "stage_days": i(s.get("stage_days")),
            # B1 复合状态: 结构 x 趋势档 x 方向, 页面主状态读这一组;
            # 回滚到 v2 时整组置空, 让页面回到 stage/stage_label。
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
            "state_b1_rank": (B1_RANK.get(str(c.get("current_state_b1")), 99)
                              if b1_main else None),
            "day_strength": ds["score"],
            "day_strength_tier": ds["tier"],
            "day_strength_label": ds["label"],
            "limit_up_count": i(s.get("limit_up_count")),
            "new_first_board": i(s.get("new_first_board")),
            "highest_board": i(s.get("highest_board")),
            # 有多强: 除统一分与当日结构外, 补趋势位置、广度与龙头
            "trend_state": item.get("trend_state"),
            "trend_state_label": item.get("trend_state_label"),
            "trend_state_class": item.get("trend_state_class"),
            "breadth_up_pct": f(item.get("breadth_up_pct")),
            "breadth_ma20_pct": f(item.get("breadth_ma20_pct")),
            "leader_name": item.get("leader_name"),
            "leader_board": i(item.get("leader_board")),
            "sentiment_pct": f(item.get("sentiment_pct")),
            "start_now": f(c.get("p_start_now_primary")),
            "start_next3": start_next3_v,
            "start_next3_status": start_next3_status_v,
            # 11 档: 佐证 = 转移先验(同口径同问题, 不同机制); 6 档沿用 v2 对照
            "start_next3_prior": start_prior3,
            # 佐证口径: 11 档 = 转移先验(同口径同问题); B1 = v2 模型对照
            "start_next3_v2": (start_prior3 if HMM_MAIN
                               else f(c.get("p_start_next3_primary"))),
            "start_state": c.get("start_state"),
            "start_grade": ((c.get("start_evidence") or {}).get("e1_grade")
                            if isinstance(c.get("start_evidence"), dict) else None),
            "start_read": q3a_read,
            "start_corroborate": q3a_corr,
            "start_direction": q3a_dir,
            # Q4b 主口径: B1 结构头 3 日退潮概率; P5 值单独保留供对照
            "ebb_10d": ebb_10d_v,
            "ebb_10d_p5": f(c.get("p_ebb_10d")),
            "ebb_10d_prior": ebb_prior3,
            # 11 档佐证 = 转移先验; B1 主口径下 = v2 模型, 两个口径都能各看各的
            "ebb_10d_v2": (ebb_prior3 if HMM_MAIN
                           else f(c.get("p_ebb_10d_primary"))),
            "ebb_10d_status": ebb_10d_status_v,
            "ebb_10d_note": ebb_10d_note_v,
            "ebb_20d": f(c.get("p_ebb_20d")),
            # Q4c 主口径(2026-11-13): 未来 5 日 -8% 回撤概率
            "drawdown_5d": f(c.get("p_drawdown_5d")),
            "drawdown_5d_status": c.get("drawdown_5d_status"),
            # Q5c 主口径: B1 爆发模型 3 日概率
            "burst_3d": burst_3d_v,
            "burst_3d_status": burst_3d_status_v,
            "burst_3d_v2": f(c.get("p_burst_3d")),
            "climax_next3": f(c.get("p_climax_next3")),
            "next3_top_stage": top_stage,
            "next3_top_label": top_label,
            "next3_top_prob": top_prob,
            "next3_top_v2_label": (
                ((HMM_LABELS.get(str(max(prior3, key=prior3.get)))
                  or str(max(prior3, key=prior3.get)))
                 if prior3 else None) if HMM_MAIN
                else STAGE_LABELS.get(str(v2_top_stage), v2_top_stage)),
            "next3_top_v2_prob": (prior3.get(max(prior3, key=prior3.get))
                                  if HMM_MAIN and prior3 else v2_top_prob),
            "next3_dist": next3,
            # P4-2(2026-11-26): 11 档行内字段。未切 hmm 时整组为空, 页面无需分支;
            # flip_risk 是"次日留档概率"的补数, 比看 11 个概率更直观。
            "state_hmm": hmm_state or None,
            "state_hmm_label": (HMM_LABELS.get(hmm_state) if hmm_state else None),
            "state_hmm_days": (i(c.get("state_days_hmm")) if HMM_MAIN else None),
            "next1_dist": (hmm_next1 or None),
            "flip_risk": hmm_flip,
            "risk_flags": s.get("risk_flags") or [],
            "risk_labels": item.get("risk_labels") or [],
            # 三分: S 即统一分分位, O 为机会分位, R 为规则风险分位;
            # Q7 主口径 2026-11-15 改为事件门控(E1/T1T2), 无事件日 O 为空,
            # 不能回落到三轴事件分位, 否则观察类事件会被当成机会。
            "axis_s_pct": a.get("s"),
            "axis_o_pct": (f(c.get("p_opportunity_5d")) if c
                           else a.get("o")),
            "axis_r_pct": a.get("r"),
            "axis_tag": a.get("tag"),
            "axis_o_source": (c.get("opportunity_source") if c
                              else a.get("o_source")),
            "axis_o_status": (c.get("opportunity_status") if c
                              else a.get("o_status")),
        })
    if state_rows:
        attach_burst_quality(out, str(state_rows[0].get("trade_date"))[:10])
    out.sort(key=lambda x: (x["unified_rank"] is None, x["unified_rank"] or 9999))
    # 同阶段内强度分位: 解释"全局高分但阶段是冰点/退潮"这类跨行表面矛盾
    import bisect
    by_stage: Dict[str, List[Dict[str, Any]]] = {}
    for r in out:
        by_stage.setdefault(str(r.get("stage") or "unknown"), []).append(r)
    for rows in by_stage.values():
        vals = sorted(float(r["unified_score"]) for r in rows
                      if r.get("unified_score") is not None)
        n = len(vals)
        for r in rows:
            score = r.get("unified_score")
            if score is None or not n:
                r["stage_score_pct"] = None
            else:
                idx = bisect.bisect_right(vals, float(score))
                r["stage_score_pct"] = round(idx / n * 100, 1)
            r["stage_score_n"] = n
    return out


def _market_state(market: Dict[str, Any]) -> Dict[str, Any]:
    """市场温度结论: 只回答"今天整体强不强", 不涉及概念层.

    阈值固定, 用涨停家数、晋级率与断板数三个绝对指标, 不随日期漂移。
    阈值按 2026-04-22 ~ 2026-11-10 (135 日) 的实际分布校准:
    涨停 p10=39 / p50=63 / p90=102, 晋级率 p50=17% / p90=27%, 断板 p90=4。
    旧阈值 (strong 要晋级率 45%、weak 要涨停 <15 或断板 >=10) 在真实数据里
    永远不会触发, 导致 94% 的交易日都落在分化档。
    """
    lu = int(market.get("total_limit_up") or 0)
    prev = int(market.get("prev_limit_up") or 0)
    pr = market.get("promotion_rate")
    pr_v = None if pr is None else float(pr)
    br = int(market.get("break_count") or 0)
    hb = int(market.get("highest_board") or 0)

    # 涨停明细缺失时不能当作"涨停 0 家", 否则会被误判为情绪弱
    if lu == 0 and prev == 0:
        return {"level": "unknown", "label": "数据不足",
                "note": "当日无涨停明细, 不参与市场状态判定"}

    if lu >= 95 and (pr_v is None or pr_v >= 0.20):
        level, label = "strong", "情绪强"
    elif lu >= 75 and (pr_v is None or pr_v >= 0.16):
        level, label = "warming", "情绪回暖"
    elif (lu <= 45 and br >= 3) or lu <= 40:
        level, label = "weak", "情绪弱"
    else:
        level, label = "mixed", "情绪分化"

    note = (f"涨停 {lu} 家（昨日 {prev}），最高 {hb} 板，"
            f"晋级率 {'-' if pr_v is None else f'{pr_v * 100:.1f}%'}，断板 {br} 家")
    return {"level": level, "label": label, "note": note}


XSEC_LABELS = {
    "strong": "环境强",
    "warming": "环境偏强",
    "mixed": "环境分化",
    "weak": "环境偏弱",
}


def _market_regime_xsec(trade_date: str) -> Dict[str, Any]:
    """周频市场环境 (xsec 口径): 从长表读最近一条, 不在请求里重算.

    实时重算要扫全市场日线算涨停溢价, 页面请求承受不了。
    """
    rows = execute_query(
        """
        SELECT trade_date::text AS d, value, value_text, evidence
        FROM rotation_signal_daily
        WHERE signal_key = 'q0_xsec_market_regime'
          AND entity_type = 'market' AND entity_code = 'ALL'
          AND trade_date <= %s
        ORDER BY trade_date DESC LIMIT 1
        """, (trade_date,))
    if not rows:
        return {"ok": False, "label": "-"}
    r = rows[0]
    ev = r.get("evidence") or {}
    level = r.get("value_text") or "unknown"
    return {
        "ok": True,
        "date": str(r["d"])[:10],
        "level": level,
        "label": XSEC_LABELS.get(level, level),
        "score": float(r["value"]) if r.get("value") is not None else None,
        "vote": ev.get("vote"),
        "amount_pct": ev.get("r_amt"),
        "stale": str(r["d"])[:10] != trade_date,
    }


def _apply_v2_stage(state_rows: List[Dict[str, Any]], trade_date: str) -> None:
    """0 阶段接线: 用 state_v2(v4) 的阶段覆盖生产表 v3 的阶段与天数."""
    rows = execute_query(
        f"""
        SELECT entity_key, stage, stage_raw, stage_pending, stage_days
        FROM trade_rotation_state_stage_v2
        WHERE state_version = '{STATE_VERSION}' AND entity_type = 'concept'
          AND trade_date = %s
        """, (trade_date,))
    mapping = {str(r["entity_key"]): r for r in rows}
    for s in state_rows:
        v = mapping.get(str(s.get("entity_key")))
        if v:
            s["stage"] = v["stage"]
            s["stage_raw"] = v["stage_raw"]
            s["stage_pending"] = v["stage_pending"]
            s["stage_days"] = v["stage_days"]


def build_overview(date: Optional[str] = None,
                   section: Optional[str] = None) -> Dict[str, Any]:
    """概览入口: 按交易日缓存; 分段请求跳过健康/广度的慢计算."""
    trade_date = date or state_latest_date() or _latest_rotation_date()
    if not trade_date:
        return {"ok": False, "message": "暂无概念轮动数据",
                "health": build_health()}
    # summary/table/section3 是首屏路径: 只算核心, 健康/广度由前端异步补
    fast = section in ("summary", "table", "section3")
    key = f"{trade_date}:{'fast' if fast else 'full'}"
    now = time.time()
    with _OVERVIEW_LOCK:
        item = _OVERVIEW_CACHE.get(key)
        if item and now - item[0] < _OVERVIEW_TTL:
            return item[1]
    data = _build_overview(trade_date, fast=fast)
    with _OVERVIEW_LOCK:
        _OVERVIEW_CACHE[key] = (time.time(), data)
        while len(_OVERVIEW_CACHE) > _OVERVIEW_MAX:
            oldest = min(_OVERVIEW_CACHE,
                         key=lambda k: _OVERVIEW_CACHE[k][0])
            _OVERVIEW_CACHE.pop(oldest, None)
    return data


def warm_latest_overview() -> None:
    """启动后预热最近 3 个交易日概览, 避免首屏与历史切换承担冷启动."""
    try:
        # 首屏走的快速核心
        build_overview(section="summary")
        # 完整构建顺带预热健康与广度, 供页面异步接口使用
        build_overview()
        from services.rotation_state.store import get_available_dates
        for d in get_available_dates(days=3)[-3:]:
            build_overview(date=str(d)[:10], section="summary")
    except Exception as exc:
        print(f"[WARN] 概览预热失败: {exc}")


def _build_overview(trade_date: str, fast: bool = False) -> Dict[str, Any]:
    # 首屏分段请求跳过健康与广度: 两者各约 7-10 秒, 由前端渲染后异步加载
    health = ({"items": [], "warnings": [], "loading": True}
              if fast else build_health())
    rotation = _rotation_rows(trade_date)
    # 0 阶段接线: 页面阶段读 state_v2(v4), 结构列仍来自 v3 快照
    state_rows = load_snapshot(trade_date)
    _apply_v2_stage(state_rows, trade_date)
    state_rows = attach_stage_label(state_rows, trade_date)
    # Q5b/Q5c 与结构列统一读 E(t) 重建口径; 缺结构日才回落到状态表
    struct_day = load_structure_day(trade_date)
    state_by_code = {str(r["entity_key"]): r for r in state_rows}
    rotation_by_code = {str(r["concept_code"]): r for r in rotation}
    universe = len(rotation)

    def _lu_of(code: str, fallback: int) -> int:
        s_row = struct_day.get(code)
        return s_row["limit_up_count"] if s_row else fallback

    strong = [
        merge_state_into_rotation(r, state_by_code.get(str(r["concept_code"])))
        for r in rotation[:8]
    ]

    # 发酵榜 = 已启动但还没走强的档; 退潮榜 = 弱势链。
    # 11 档口径下写死 6 档键会让两个榜单恒为空, 改由状态角色给出成员。
    if HMM_MAIN:
        active_stages = role_members("start")
        weak_stages = role_members("weak")
    else:
        active_stages = ("start", "ferment", "advance")
        weak_stages = ("ebb", "ice")
    ferment_raw = [
        r for r in state_rows
        if (r.get("stage") in active_stages) and str(r["entity_key"]) in rotation_by_code
    ]
    ferment_raw.sort(
        key=lambda r: (stage_priority(r.get("stage") or ""),
                       f(r.get("sentiment_score")) or 0,
                       _lu_of(str(r["entity_key"]), i(r.get("limit_up_count"))),
                       r.get("entity_name") or ""),
        reverse=True,
    )
    ferment = [
        merge_state_into_rotation(rotation_by_code[str(r["entity_key"])], r)
        for r in ferment_raw[:8]
    ]

    ebb_raw = [
        r for r in state_rows
        if (r.get("stage") in weak_stages) and str(r["entity_key"]) in rotation_by_code
    ]
    ebb_raw.sort(
        key=lambda r: (stage_priority(r.get("stage") or ""),
                        -_lu_of(str(r["entity_key"]), i(r.get("limit_up_count"))),
                        -(f(r.get("sentiment_score")) or 0)),
        reverse=True,
    )
    ebb = [
        merge_state_into_rotation(rotation_by_code[str(r["entity_key"])], r)
        for r in ebb_raw[:8]
    ]

    risk_score = _risk_score_map(trade_date)
    if risk_score:
        codes = {str(r["entity_key"]) for r in state_rows
                 if (r.get("risk_flags") or [])} | set(risk_score)
        risk_raw = [r for r in state_rows
                    if str(r["entity_key"]) in codes
                    and (r.get("risk_flags") or str(r["entity_key"]) in risk_score)]
        risk_raw.sort(key=lambda r: (
            f((risk_score.get(str(r["entity_key"])) or {}).get("risk_score")) or 0,
            f(r.get("sentiment_score")) or 0), reverse=True)
    else:
        risk_raw = [r for r in state_rows if (r.get("risk_flags") or [])]
        risk_raw.sort(key=lambda r: (_risk_score(r), f(r.get("sentiment_score")) or 0), reverse=True)
    risk = []
    for r in risk_raw:
        if str(r["entity_key"]) not in rotation_by_code:
            continue
        item = merge_state_into_rotation(rotation_by_code[str(r["entity_key"])], r)
        hit = risk_score.get(str(r["entity_key"]))
        if hit:
            item["risk_score"] = hit.get("risk_score")
            item["risk_pct"] = hit.get("risk_pct")
            item["risk_rank"] = hit.get("risk_rank")
        risk.append(item)
    risk = risk[:8]

    # Q5b 当日爆发强度: 只用当日涨停结构, 与统一分并列, 不参与统一分合成
    # 结构表按 E(t) 重建, 有结构行即覆盖; 缺数据日才看严格涨停明细
    ds_covered = bool(struct_day) or day_strength_covered(trade_date)
    turn_rank_all = pd.Series(
        [float(s.get("turnover_pct") or 0) for s in state_rows]).rank(pct=True).tolist()
    turn_rank_map = {str(s["entity_key"]): turn_rank_all[i]
                     for i, s in enumerate(state_rows)}
    prev_lu_map = {}
    if not struct_day:
        prev_lu_rows = execute_query(
            f"""
            SELECT entity_key AS concept_code, limit_up_count
            FROM {state_table()}
            WHERE entity_type = 'concept' AND trade_date = (
                SELECT MAX(trade_date) FROM {state_table()}
                WHERE entity_type = 'concept' AND trade_date < %s)
            """, (trade_date,))
        prev_lu_map = {str(r["concept_code"]):
                       (0 if r["limit_up_count"] is None
                        else int(r["limit_up_count"]))
                       for r in prev_lu_rows}
    ignition_codes = {str(r["concept_code"]) for r in execute_query(
        "SELECT concept_code FROM rotation_ignition_observation "
        "WHERE trade_date = %s", (trade_date,))}
    # 今日关注四栏的结构列统一覆盖为 E(t) 重建口径
    for group in (strong, ferment, ebb, risk):
        for r in group:
            code_g = str(r.get("concept_code") or r.get("entity_key"))
            s_row = struct_day.get(code_g)
            if not s_row:
                continue
            r.update({
                "limit_up_count": s_row["limit_up_count"],
                "new_first_board": s_row["new_first_board"],
                "lianban_count": s_row["lianban_count"],
                "highest_board": s_row["highest_board"],
                "promotion_rate": s_row["promotion_rate"],
                "break_count": s_row["break_count"],
                "leader_name": s_row["leader_name"],
                "leader_board": s_row["leader_board"],
            })
    for group in (strong, ferment, ebb, risk):
        if not ds_covered:
            for r in group:
                r["day_strength"] = None
                r["day_strength_tier"] = "unavailable"
                r["day_strength_label"] = "-"
            continue
        rows_in = []
        for r in group:
            code_r = str(r.get("concept_code") or r.get("entity_key"))
            s_row = struct_day.get(code_r)
            rows_in.append({
                "concept_code": code_r,
                "limit_up_count": (s_row["limit_up_count"] if s_row
                                   else int(r.get("limit_up_count") or 0)),
                "new_first_board": (s_row["new_first_board"] if s_row
                                    else int(r.get("new_first_board") or 0)),
                "lianban_count": (s_row["lianban_count"] if s_row
                                  else int(r.get("lianban_count") or 0)),
                "highest_board": (s_row["highest_board"] if s_row
                                  else int(r.get("highest_board") or 0)),
                "breadth_up_pct": (None if r.get("breadth_up_ratio") is None
                                   else float(r["breadth_up_ratio"]) * 100),
                "prev_limit_up_count": (s_row["prev_limit_up_count"] if s_row
                                        else prev_lu_map.get(code_r, 0)),
                "volume_confirm": turn_rank_map.get(code_r, 0) >= 0.7,
            })
        for r, d in zip(group, compute_day_panel(rows_in, ignition_codes)):
            r["day_strength"] = d["score"]
            r["day_strength_tier"] = d["tier"]
            r["day_strength_label"] = d["label"]
            r["day_strength_evidence"] = d["evidence"]
    for group in (strong, ferment, ebb, risk):
        attach_burst_quality(group, trade_date)

    # 市场温度按全 A 股收盘封板统计, 缺上游严格判定的日期也能出数
    market = structure_market_day(trade_date) or compute_market_sentiment(trade_date)
    market_state = _market_state(market)
    stage_counts = Counter(r.get("stage") for r in state_rows)
    counts = {
        "universe": universe,
        # 只统计页面宇宙内的概念, 结构表多出的概念不计入
        "limit_up_concepts": sum(
            1 for r in state_rows
            if (struct_day.get(str(r["entity_key"])) or {}).get(
                "limit_up_count", i(r.get("limit_up_count"))) > 0),
        "stage_counts": {(HMM_LABELS if HMM_MAIN else STAGE_LABELS).get(k, k): v
                         for k, v in stage_counts.items()},
    }

    recent_ebb = load_recent_ebb_events(trade_date)
    shadow_events = load_shadow_events(trade_date)
    ignition = load_observations(trade_date)
    breadth = ({"ok": False, "loading": True} if fast
               else compute_market_breadth(trade_date))

    ml_rows = strong + ferment + ebb + risk
    ml_start = attach_ml_signal(ml_rows, trade_date, "start")
    ml_ebb = attach_ml_signal(ebb, trade_date, "ebb")
    ml_start.pop("items", None)
    ml_ebb.pop("items", None)
    shadow_v3 = build_v3_shadow(trade_date)
    three_axis = load_three_axis(trade_date)
    state_card_lists = load_overview_lists(trade_date)
    # 把原始/待确认阶段带到第三段列表, 解释"退潮候选为何启动概率高";
    # B1 主口径下 _items 已返回复合标签的待确认项, 不再用 v2 阶段覆盖。
    if not b1_main_enabled():
        pending_map = {str(s["entity_key"]): s.get("stage_pending")
                       for s in state_rows}
        for key in ("suspected_start", "next3_forward",
                    "ebb_risk_10d", "climax_risk"):
            for r in state_card_lists.get(key) or []:
                r["stage_pending"] = pending_map.get(str(r.get("concept_code")))
    if three_axis.get("ok"):
        for group in (strong, ferment, ebb, risk):
            for r in group:
                a = three_axis["by_code"].get(str(r.get("concept_code") or ""))
                if not a:
                    continue
                r["axis_s_pct"] = a["s"]
                r["axis_o_pct"] = a["o"]
                r["axis_r_pct"] = a["r"]
                r["axis_tag"] = a["tag"]
                r["axis_s_status"] = a["s_status"]
                r["axis_o_status"] = a["o_status"]
                r["axis_r_status"] = a["r_status"]
    three_axis_payload = {k: three_axis.get(k) for k in
                          ("ok", "date", "summary", "items", "note")}

    # 全市场统一列: 替代原先四栏各自的排序口径
    card_rows = execute_query(
        """
        SELECT concept_code, p_start_now, p_start_next3,
               p_start_now_primary, p_start_next3_primary, start_next3_status,
               p_ebb_10d, p_ebb_10d_primary, ebb10_status, p_ebb_20d,
               p_drawdown_5d, drawdown_5d_status,
               p_burst_3d, burst_3d_status,
               current_state_b1, structure, trend_band, trend_dir,
               state_b1_pending, state_b1_days, p_next3_b1, p_structure_b1,
               q3b_b1, q4b_b1, q5c_b1, b1_status,
               p_opportunity_5d, opportunity_status, opportunity_source,
               start_state, start_evidence, p_climax_next3,
               p_next3_advance, p_next3_climax, p_next3_diverge,
               p_next3_ebb, p_next3_ferment, p_next3_ice,
               current_state_hmm, state_days_hmm, state_prob_hmm,
               p_next1_hmm, p_next3_hmm, p_next3_hmm_prior
        FROM rotation_state_card_daily WHERE trade_date = %s
        """, (trade_date,))
    # Q7 主口径(2026-11-15): 分组卡片的机会同步取状态卡事件门控值;
    # 无事件日置空, 不回落到三轴事件分位。
    card_by = {str(r["concept_code"]): r for r in card_rows}
    for group in (strong, ferment, ebb, risk):
        for r in group:
            cc = card_by.get(str(r.get("concept_code") or ""))
            if not cc:
                continue
            r["axis_o_pct"] = f(cc.get("p_opportunity_5d"))
            r["axis_o_status"] = cc.get("opportunity_status")
    market_table = _market_table(rotation, state_rows, card_rows, three_axis,
                                 _q3a_evidence(trade_date), ds_covered,
                                 prev_lu_map, ignition_codes,
                                 strength_direction(trade_date), struct_day)
    # Q7 关注度: 全市场状态候选, 不预测收益; 事件机会仍由 q7_event_opportunity 单独表达
    watch_rows = execute_query(
        """
        SELECT entity_code AS concept_code, value
        FROM rotation_signal_daily
        WHERE trade_date = %s AND signal_key = 'q7_rule_opportunity'
        """, (trade_date,))
    watch_map = {str(r["concept_code"]): float(r["value"])
                 for r in watch_rows if r.get("value") is not None}
    # 当日事件: 主表"事件"列用(11 档口径下 O 列已改成结构机会, 事件需要单独一列才看得见)
    ev_rows = execute_query(
        f"""
        SELECT concept_code, event_type
        FROM rotation_event_label
        WHERE trade_date = %s AND event_version = %s
          AND event_type IS NOT NULL AND event_type <> ''
        """, (trade_date, _EVENT_VERSION))
    ev_map: Dict[str, List[str]] = {}
    for r in ev_rows:
        ev_map.setdefault(str(r["concept_code"]), []).append(str(r["event_type"]))
    # Q4c 佐证: Q4a 风险分箱校准值(V1), 只在"5日回撤"单元格第二行展示
    dd_v1_rows = execute_query(
        """
        SELECT entity_code AS concept_code, value
        FROM rotation_signal_daily
        WHERE trade_date = %s AND signal_key = 'q4c_risk_cal_5d'
          AND status <> 'unavailable'
        """, (trade_date,))
    dd_v1_map = {str(r["concept_code"]): float(r["value"])
                 for r in dd_v1_rows if r.get("value") is not None}
    # 变化/启动确认/关注度直接挂到主表, 第三段不再重复实体列表
    change_map = state_card_lists.get("change_map") or {}
    ignition_map = {str(x.get("concept_code")): x
                    for x in (ignition.get("items") or [])}
    for r in market_table:
        code = str(r.get("concept_code"))
        r["watch_pct"] = watch_map.get(code)
        evs = sorted(set(ev_map.get(code, [])))
        r["events"] = evs
        r["events_n"] = len(evs)
        r["events_text"] = "/".join(evs) if evs else ""
        r["drawdown_5d_v1"] = dd_v1_map.get(code)
        chg = change_map.get(code) or {}
        r["prev_stage_label"] = chg.get("prev_stage_label")
        r["change_kind"] = chg.get("change_kind")
        ig = ignition_map.get(code) or {}
        r["ignition_tier"] = ig.get("tier")
        r["ignition_core_ret5"] = f(ig.get("core_ret5"))
        r["ignition_continuation"] = f(ig.get("continuation"))

    return {
        "ok": True,
        "date": trade_date,
        "entity_type": "concept",
        "market": market,
        "market_state": market_state,
        "market_regime_xsec": _market_regime_xsec(trade_date),
        "counts": counts,
        # P4-2(2026-11-26): 11 档时由后端给出图例(带 block 便于分块着色);
        # 6 档模式下不出现 stage_legend 这个键, 前端继续用自己那份配色, 行为不变。
        # state_mode 两种模式都给: 前端要用它决定"状态条/详情"按哪套维度展示。
        "state_mode": STATE_MAIN,
        **({"stage_legend": _stage_legend()} if HMM_MAIN else {}),
        "strong": strong,
        "ferment": ferment,
        "ebb": ebb,
        "ebb_note": "" if ebb else ("当前无高位可退潮" if HMM_MAIN else ""),
        "risk": risk,
        "suspected_start": state_card_lists.get("suspected_start", []),
        "climax_risk": state_card_lists.get("climax_risk", []),
        "next3_forward": state_card_lists.get("next3_forward", []),
        "ebb_risk_10d": state_card_lists.get("ebb_risk_10d", []),
        "ebb_risk_20d": state_card_lists.get("ebb_risk_20d", []),
        "stage_changes": state_card_lists.get("stage_changes", []),
        "start_counts": state_card_lists.get("start_counts", {}),
        "climax_counts": state_card_lists.get("climax_counts", {}),
        "recent_ebb_events": recent_ebb,
        "shadow_events": shadow_events,
        "ignition_observations": ignition,
        "market_breadth": breadth,
        "ml_start": ml_start,
        "ml_ebb": ml_ebb,
        "shadow_v3": shadow_v3,
        "is_backfilled": bool(shadow_v3.get("is_backfilled")),
        "three_axis": three_axis_payload,
        "market_table": market_table,
        # 第三段预测 Top: 在后端排序, 主表请求不再携带 burst_3d/drawdown_5d
        "top_burst_3d": _top_rows(market_table, "burst_3d",
                                  secondary="day_strength"),
        "top_drawdown_5d": _top_rows(market_table, "drawdown_5d",
                                     secondary="axis_r_pct"),
        "top_watch": _top_rows(market_table, "watch_pct",
                               secondary="burst_3d"),
        "signal_meta": _signal_meta(),
        "conclusion": build_conclusion(market, strong, ferment, risk, counts,
                                       recent_ebb, ignition),
        "health": health,
        "state_available": bool(state_rows),
    }
