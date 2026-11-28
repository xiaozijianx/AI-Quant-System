# -*- coding: utf-8 -*-
"""事件定义 v2 离线试算: 以 state_v2 的迁移点为目标, 用连续量触发.

与 evt_v5 的区别:
- 不依赖涨停聚集阈值, 改用价格速度/加速度/广度/换手/位置;
- 事件目标是"领先或同步某类状态迁移", 而不是替代状态;
- 冷却窗口 5 个交易日, 同概念同类型只记一次。

只做离线验证, 不写 rotation_event_label。
"""
from __future__ import annotations

from typing import Any, Dict, List, Tuple

import numpy as np
import pandas as pd

from .event_features import _features, _load, _stage_series

COOLDOWN = 5
EVT_V6 = "evt_v6"
EVT_V7 = "evt_v7"
HMM_STATE_VERSION = "hmm11"
# 事件角色: 决定验收口径, 不影响触发条件
EVENT_ROLE = {
    "E1": "warn", "E2": "warn", "E4": "warn",
    "B0": "warn", "B1a": "warn", "B1b": "warn",
    "B3": "confirm",
    "E3": "observe", "B2": "observe",
}
# 迁移目标 -> 可接受的预警事件 (观察类与确认类不参与预警覆盖)
TARGET_EVENTS = {
    "ferment": ("E1", "E4"),
    "advance": ("E2",),
    "diverge": ("B1a", "B1b"),
    "ebb": ("B1a",),
    "climax": ("B0", "B1b"),
}
# 确认目标: 事件出现时状态应已确立, 验收看当日命中而非提前量
CONFIRM_TARGET = {"B3": ("ebb",)}
# 高频波动标记, 只记录不承诺预警
OBSERVE_EVENTS = ("E3", "B2")
LEAD_DAYS = 3


def _masks(df: pd.DataFrame, version: str = EVT_V6) -> Dict[str, pd.Series]:
    """按概念计算各事件的布尔序列.

    `version=evt_v7` 时额外产出 E5(破位反转): 该事件用 11 档新增的
    位置维度(dd_high20)与炸板率突变, 六档契约下不注册, 保持 v6 输出不变。
    """
    g = df.groupby("concept_code", sort=False)
    v5_s_prev = g["v5_s"].shift(1)
    v5_s_prev3 = g["v5_s"].shift(3)
    turn_prev3 = g["turn_rank"].shift(3)
    breadth_chg3 = g["breadth_up_ratio"].diff(3)
    heat_peak10 = g["heat_v2"].transform(
        lambda s: s.rolling(10, min_periods=1).max())
    ppos_prev5 = g["ppos"].shift(5)

    masks = {
        # 启动: 低位 + 速度由负转正 + 广度回升
        "E1": ((df["ppos"] < 0.40) & (df["v5_s"] > 0)
               & (v5_s_prev <= 0)
               & (df["breadth_up_ratio"] > df["breadth_prev"])),
        # 扩散: 广度快速抬升 + 热度中上
        "E2": ((df["breadth_up_ratio"] >= 0.55) & (breadth_chg3 > 0.10)
               & (df["heat_v2"] >= 0.50) & (df["v5_s"] > 0)),
        # 加速确认: 平滑速度与换手同时跃升 + 拥挤
        "B0": ((df["v5_s"] >= 0.03) & (v5_s_prev3 < 0.02)
               & (df["turn_rank"] >= 0.70) & (turn_prev3 < 0.65)
               & (df["crowd"] >= 0.55)),
        # 观察: 广度明显回升
        "E3": ((df["breadth_up_ratio"] >= 0.50) & (breadth_chg3 > 0.10)),
        # 冷门反转: 从 20 日低位回升 + 在涨 + 广度回升
        "E4": ((ppos_prev5 < 0.10) & (df["ppos"] >= 0.20)
               & (df["v5"] > 0) & (df["breadth_up_ratio"] > df["breadth_prev"])),
        # 退潮开始: 中高位 + 速度由正转负
        "B1a": ((df["ppos"] >= 0.50) & (df["v5_s"] < 0)
                & (v5_s_prev > 0)),
        # 热度见顶: 中高位 + 热度从 10 日高点明显回落
        "B1b": ((df["ppos"] >= 0.50)
                & (heat_peak10 - df["heat_v2"] >= 0.10)),
        # 广度破坏: 广度 3 日快速收缩且跌破中位
        "B2": ((breadth_chg3 < -0.20) & (df["breadth_up_ratio"] < 0.40)),
        # 退潮确认: 中高位急跌 + 广度或回撤走弱
        # 位置门槛与 state_v2 的退潮定义对齐; 否则低位继续跌也会触发,
        # 实测无门槛时触发当天 49.2% 在冰点、仅 11.7% 在退潮。
        "B3": ((df["ppos"] >= 0.25) & (df["v5_s"] < -0.03)
               & ((df["breadth_up_ratio"] < 0.40) | (df["dd10"] > 0.12))),
    }
    if version == EVT_V7:
        # E5 破位反转: 距 20 日高点跌幅 ≥15%, 且炸板率由 0 转正(开始有资金试探)
        # 口径与 hmm 的同名列一致: dd_high20 = close_idx/high20 - 1
        dd_high20 = (df["close_idx"] / df["high20"] - 1.0).clip(-1.0, 0)
        brk = pd.to_numeric(df.get("break_ratio"), errors="coerce").fillna(0.0)
        brk_prev3 = brk.groupby(df["concept_code"], sort=False).shift(3)
        masks["E5"] = ((dd_high20 <= -0.15) & (brk > 0)
                       & (brk_prev3.fillna(0.0) == 0))
    return masks


def _cooldown(hits: List[Tuple[str, str, str]],
              date_pos: Dict[str, int]) -> List[Tuple[str, str, str]]:
    """同概念同类型在冷却窗口内只保留第一条."""
    out: List[Tuple[str, str, str]] = []
    last: Dict[Tuple[str, str], int] = {}
    for code, d, etype in sorted(hits, key=lambda x: (x[1], x[0])):
        key = (code, etype)
        pos = date_pos.get(d, 0)
        if key in last and pos - last[key] <= COOLDOWN:
            continue
        last[key] = pos
        out.append((code, d, etype))
    return out


def build_events(start: str, end: str,
                 version: str = EVT_V6) -> Dict[str, Any]:
    df = _features(_load(start, end))
    if df.empty:
        return {"ok": False, "message": "区间无状态数据"}
    df = df.sort_values(["concept_code", "trade_date"]).reset_index(drop=True)
    masks = _masks(df, version)
    dates = sorted(df["trade_date"].unique())
    date_pos = {d: i for i, d in enumerate(dates)}
    hits: List[Tuple[str, str, str]] = []
    for etype, mask in masks.items():
        sub = df[mask.fillna(False)]
        hits.extend((str(r.concept_code), str(r.trade_date), etype)
                    for r in sub.itertuples())
    hits = _cooldown(hits, date_pos)
    counts: Dict[str, int] = {}
    for _, _, t in hits:
        counts[t] = counts.get(t, 0) + 1
    return {"ok": True, "start": start, "end": end,
            "counts": counts, "events": hits}


# 事件的目标状态 (用于增量对比)
EVENT_TARGET = {
    "E1": ("ferment",), "E4": ("ferment",),
    "E2": ("advance",), "B0": ("climax",),
    "B1a": ("diverge", "ebb"), "B1b": ("diverge", "climax"),
    "B3": ("ebb",), "B2": ("ebb",), "E3": ("diverge",),
}

# ---------------------------------------------------------------------------
# evt_v7: 11 档状态集下的事件契约(2026-11-26 定稿)
#
# 触发条件一个都没动 —— 9 个 mask 只用 ppos/v5_s/breadth/heat/turn/crowd/dd,
# 本来就不引用状态名。变的只有"事件承诺指向哪个状态":
#   靶子只在"两个样本外切分同号且 OOS 增量 ≥ +8pp"的迁移上保留
#   (见替换计划 P2-0), 其余降为观察或不定靶。
# ---------------------------------------------------------------------------
# 注: EVT_V6/EVT_V7/HMM_STATE_VERSION 已在模块顶部定义
#     (_masks 的默认参数要在函数定义期就能取到)

# 角色(决定验收口径, 不影响触发): 11 档下 E1/B0/B1b 降观察
EVENT_ROLE_V7 = {
    "E2": "warn", "E4": "warn", "B1a": "warn", "E5": "warn",
    "B3": "confirm",
    "E1": "observe", "B0": "observe", "B1b": "observe",
    "E3": "observe", "B2": "observe",
}
# 预警口径: 迁入该档前 0-3 日内出现这些事件
# E5 是 11 档下新增的事件(2026-11-26): 深跌 15% 以上且炸板率由 0 转正,
# 指向 low_shift —— 这是 11 档里唯一此前没有任何事件指向的上行空靶。
# 实测(2025-01-13~2026-11-25, 同日同状态对照): 样本内 +14.4pp / 样本外 +13.6pp。
TARGET_EVENTS_V7 = {
    "low_shift": ("E5",),
    "mid_diverge": ("E4", "B3"),
    "mid_limit": ("B1a", "B3"),
    "high_stall": ("E2",),
    "high_flat": ("E2",),
    "high_spike": ("E2",),
}
# 确认口径: 事件当日状态应已在该集合内
CONFIRM_TARGET_V7 = {"B3": ("mid_diverge", "mid_limit")}
# 增量口径(单事件对比目标集合)
EVENT_TARGET_V7 = {
    "E2": ("high_stall", "high_flat", "high_spike"),
    "E4": ("mid_diverge",),
    "B1a": ("mid_limit",),
    "B3": ("mid_diverge", "mid_limit"),
    "B1b": ("high_flat", "advance"),
    "E5": ("low_shift",),
    "E1": (), "B0": (), "E3": (), "B2": (),
}


def contract(version: str = EVT_V6) -> Dict[str, Any]:
    """取某个事件版本的口径(角色/预警靶子/确认靶子/增量靶子)."""
    if version == EVT_V7:
        role = EVENT_ROLE_V7
        return {
            "version": EVT_V7,
            "role": role,
            "target_events": TARGET_EVENTS_V7,
            "confirm_target": CONFIRM_TARGET_V7,
            "event_target": EVENT_TARGET_V7,
            "observe": tuple(k for k, v in role.items() if v == "observe"),
            "warn": tuple(k for k, v in role.items() if v == "warn"),
            "lead_days": LEAD_DAYS,
        }
    return {
        "version": EVT_V6,
        "role": EVENT_ROLE,
        "target_events": TARGET_EVENTS,
        "confirm_target": CONFIRM_TARGET,
        "event_target": EVENT_TARGET,
        "observe": OBSERVE_EVENTS,
        "warn": tuple(k for k, v in EVENT_ROLE.items() if v == "warn"),
        "lead_days": LEAD_DAYS,
    }


def _state_map(start: str, end: str, version: str) -> Dict[Tuple[str, str], str]:
    """取"当下状态"映射: v6 用规则六档, v7 用 11 档落表结果."""
    if version != EVT_V7:
        return {}
    from services.rotation.rotation_core import execute_query
    rows = execute_query(
        """
        SELECT trade_date::text AS d, entity_key, stage
        FROM trade_rotation_state_stage_v2
        WHERE state_version = %s AND entity_type = 'concept'
          AND trade_date BETWEEN %s AND %s
        """, (HMM_STATE_VERSION, start, end))
    return {(str(r["entity_key"]), str(r["d"])[:10]): r["stage"] for r in rows}


def evaluate_events(start: str, end: str, horizon: int = 5,
                    version: str = EVT_V6) -> Dict[str, Any]:
    """事件质量验收: 事件组 vs 同日同状态无事件组.

    对比后续收益与目标状态迁移率, 差值体现事件的增量信息。
    `version=evt_v7` 时"同日同状态"的分组状态换成 11 档, 靶子也用 v7 契约。
    """
    df = _features(_load(start, end))
    if df.empty:
        return {"ok": False, "message": "区间无状态数据"}
    if version == EVT_V7:
        smap = _state_map(start, end, version)
        # 复用 stage_v2 列名承载"当下状态", 下方分组逻辑无需分叉
        df["stage_v2"] = [smap.get((str(r.concept_code), str(r.trade_date)[:10]))
                          for r in df.itertuples()]
    else:
        label = _stage_series(df)
        df = df.merge(label[["trade_date", "concept_code", "stage_v2"]],
                      on=["trade_date", "concept_code"], how="left")
    df = df.sort_values(["concept_code", "trade_date"]).reset_index(drop=True)
    g = df.groupby("concept_code", sort=False)
    df["fwd"] = g["close_idx"].transform(
        lambda s: s.shift(-horizon) / s - 1.0)
    stage_cols = []
    for h in range(1, horizon + 1):
        col = f"st{h}"
        df[col] = g["stage_v2"].shift(-h)
        stage_cols.append(col)
    df["fwd_stages"] = df[stage_cols].apply(
        lambda row: set(x for x in row if isinstance(x, str)), axis=1)

    ev = build_events(start, end, version)
    hit_map: Dict[Tuple[str, str], set] = {}
    for code, d, t in ev["events"]:
        hit_map.setdefault((code, d), set()).add(t)
    df["evset"] = [hit_map.get((r.concept_code, r.trade_date), set())
                   for r in df.itertuples()]

    days = int(df["trade_date"].nunique())
    out: Dict[str, Any] = {}
    for etype, targets in contract(version)["event_target"].items():
        mask = df["evset"].apply(lambda s: etype in s)
        grp = df[mask]
        if grp.empty:
            out[etype] = {"n": 0}
            continue
        keys = grp[["trade_date", "stage_v2"]].drop_duplicates()
        ctrl = df[~mask].merge(keys, on=["trade_date", "stage_v2"], how="inner")
        mig_e = float(grp["fwd_stages"].apply(
            lambda s: bool(s & set(targets))).mean())
        mig_c = (float(ctrl["fwd_stages"].apply(
            lambda s: bool(s & set(targets))).mean()) if len(ctrl) else None)
        f_e = grp["fwd"].dropna()
        f_c = ctrl["fwd"].dropna()
        per_20 = round(len(grp) / max(df["concept_code"].nunique(), 1)
                       / max(days, 1) * 20, 3)
        out[etype] = {
            "n_event": int(len(grp)),
            "n_ctrl": int(len(ctrl)),
            "freq_per20": per_20,
            "fwd_event": round(float(f_e.mean()), 4) if len(f_e) else None,
            "fwd_ctrl": round(float(f_c.mean()), 4) if len(f_c) else None,
            "fwd_diff": (round(float(f_e.mean() - f_c.mean()), 4)
                         if len(f_e) and len(f_c) else None),
            "mig_event": round(mig_e, 4),
            "mig_ctrl": None if mig_c is None else round(mig_c, 4),
            "mig_diff": None if mig_c is None else round(mig_e - mig_c, 4),
        }
    return {"ok": True, "start": start, "end": end,
            "horizon": horizon, "events": out}


def persist_events(start: str, end: str, version: str = "evt_v6",
                   param_set: str = "default") -> Dict[str, Any]:
    """把 v2 事件写入 rotation_event_label; 按版本+区间先删后插."""
    from psycopg2.extras import Json, execute_values

    from services.rotation.rotation_core import execute_query, get_connection
    from services.rotation.table_router import state_table

    df = _features(_load(start, end))
    if df.empty:
        return {"ok": False, "message": "区间无状态数据"}
    if version == EVT_V7:
        # evt_v7 的"触发时状态"记 11 档, 供事后核对事件落在哪个档上
        smap = _state_map(start, end, version)
        df["stage_v2"] = [smap.get((str(r.concept_code), str(r.trade_date)[:10]))
                          for r in df.itertuples()]
    else:
        label = _stage_series(df)
        df = df.merge(label[["trade_date", "concept_code", "stage_v2"]],
                      on=["trade_date", "concept_code"], how="left")
    contract_ = contract(version)
    row_map = {(r.concept_code, r.trade_date): r for r in df.itertuples()}
    names = execute_query(
        f"""
        SELECT trade_date::text AS d, entity_key, entity_name
        FROM {state_table()}
        WHERE entity_type = 'concept' AND trade_date BETWEEN %s AND %s
        """, (start, end))
    name_map = {(str(n["entity_key"]), str(n["d"])[:10]): n["entity_name"]
                for n in names}

    ev = build_events(start, end, version)
    params = []
    for code, d, t in ev["events"]:
        r = row_map.get((code, d))
        if r is None:
            continue
        fam = ("observe" if t in contract_["observe"]
               else ("start" if t.startswith("E") else "ebb"))
        trig = {}
        for col in ("v5_s", "breadth_up_ratio", "heat_v2",
                    "turn_rank", "crowd", "ppos"):
            val = getattr(r, col, None)
            if val is None or (isinstance(val, float) and np.isnan(val)):
                continue
            trig[col] = round(float(val), 4)
        params.append((
            version, param_set, d, code, name_map.get((code, d)),
            t, fam, Json(trig), getattr(r, "stage_v2", None), True,
        ))

    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                DELETE FROM rotation_event_label
                WHERE event_version = %s AND param_set = %s
                  AND trade_date BETWEEN %s AND %s
                """, (version, param_set, start, end))
            if params:
                execute_values(cur, """
                    INSERT INTO rotation_event_label
                    (event_version, param_set, trade_date, concept_code,
                     concept_name, event_type, event_family, trigger_value,
                     stage, is_backfilled)
                    VALUES %s
                    ON CONFLICT DO NOTHING
                """, params, page_size=1000)
        conn.commit()
    finally:
        conn.close()
    return {"ok": True, "version": version, "start": start, "end": end,
            "rows": len(params), "counts": ev["counts"]}


def validate_events(start: str, end: str,
                    version: str = EVT_V6) -> Dict[str, Any]:
    """联合验收: 状态迁移的事件覆盖率与领先天数.

    `version=evt_v7` 时按 11 档迁移点与 v7 契约的靶子计算。
    """
    df = _features(_load(start, end))
    if df.empty:
        return {"ok": False, "message": "区间无状态数据"}
    df = df.sort_values(["concept_code", "trade_date"]).reset_index(drop=True)
    if version == EVT_V7:
        smap = _state_map(start, end, version)
        df["stage_v2"] = [smap.get((str(r.concept_code), str(r.trade_date)[:10]))
                          for r in df.itertuples()]
    else:
        label = _stage_series(df)
        df = df.merge(label[["trade_date", "concept_code", "stage_v2"]],
                      on=["trade_date", "concept_code"], how="left")
    contract_ = contract(version)
    targets_ev = contract_["target_events"]
    observe = contract_["observe"]
    dates = sorted(df["trade_date"].unique())
    pos = {d: i for i, d in enumerate(dates)}
    ev = build_events(start, end, version)
    by_code: Dict[str, List[Tuple[str, str]]] = {}
    for code, d, t in ev["events"]:
        by_code.setdefault(code, []).append((d, t))

    stats: Dict[str, Dict[str, Any]] = {}
    for code, gg in df.groupby("concept_code", sort=False):
        gg = gg.sort_values("trade_date")
        stages = gg["stage_v2"].tolist()
        days = gg["trade_date"].tolist()
        for i in range(1, len(stages)):
            prev, cur = stages[i - 1], stages[i]
            if prev == cur or cur not in targets_ev:
                continue
            allowed = targets_ev[cur]
            hit = warn_hit = None
            for d, t in by_code.get(str(code), []):
                if t not in allowed:
                    continue
                gap = pos.get(days[i], 0) - pos.get(d, 0)
                if 0 <= gap <= LEAD_DAYS:
                    if hit is None:
                        hit = gap
                    if t not in observe:
                        warn_hit = gap
            row = stats.setdefault(cur, {"moves": 0, "covered": 0,
                                         "warn_covered": 0,
                                         "leads": [], "warn_leads": []})
            row["moves"] += 1
            if hit is not None:
                row["covered"] += 1
                row["leads"].append(hit)
            if warn_hit is not None:
                row["warn_covered"] += 1
                row["warn_leads"].append(warn_hit)
    for cur, row in stats.items():
        row["rate"] = (None if not row["moves"]
                       else round(row["covered"] / row["moves"], 4))
        row["warn_rate"] = (None if not row["moves"]
                            else round(row["warn_covered"] / row["moves"], 4))
        row["lead_mean"] = (None if not row["leads"]
                            else round(float(np.mean(row["leads"])), 2))
        row["warn_lead_mean"] = (None if not row["warn_leads"]
                                 else round(float(np.mean(row["warn_leads"])), 2))
        row.pop("leads")
        row.pop("warn_leads")
    return {"ok": True, "start": start, "end": end,
            "counts": ev["counts"], "by_stage": stats}
