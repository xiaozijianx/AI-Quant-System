# -*- coding: utf-8 -*-
"""行体检器: 对单个问题域的主口径做覆盖 / 稳定 / 内部一致 / 事件一致检查.

只读并行表, 不改生产数据。第一版先服务"当前阶段"这一行, 后续各行复用。
"""
from __future__ import annotations

from collections import Counter
from typing import Any, Dict, List

import numpy as np
import pandas as pd

from services.rotation.rotation_core import concept_index_table, execute_query
from services.rotation.table_router import state_table
from services.rotation_eval.eval_scope import (  # noqa: E402
    confirm_target,
    early_stages,
    event_target,
    event_version,
    observe_events,
    started_stages,
    state_version,
    target_events,
)
from services.rotation_hub.structure import TABLE as STRUCTURE_TABLE

STATE_TABLE = "trade_rotation_state_stage_v2"
EVENT_TABLE = "rotation_event_label"
# 迁移目标 -> 可接受的预警事件; 与 events_v2 同口径。
# 11 档(P2-0 样本外验证版)由 eval_scope 给出, 六档原表保留在那边。
TARGET_EVENTS = target_events()
# 确认目标: 事件出现时状态应已确立
CONFIRM_TARGET = confirm_target()
# 观察类不承诺预警, 只看触发当天的状态是否分散
OBSERVE_EVENTS = observe_events()
LEAD_DAYS = 3


def _load_state(start: str, end: str, version: str = None):
    version = version or state_version()
    rows = execute_query(
        f"""
        SELECT trade_date::text AS trade_date, entity_key AS concept_code,
               stage, stage_days, evidence
        FROM {STATE_TABLE}
        WHERE state_version = %s AND trade_date BETWEEN %s AND %s
        ORDER BY entity_key, trade_date
        """, (version, start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    return df


def _event_consistency(df: pd.DataFrame, start: str, end: str,
                       version: str = None) -> Dict[str, Any]:
    version = version or event_version()
    ev = execute_query(
        """
        SELECT trade_date::text AS trade_date, concept_code, event_type
        FROM rotation_event_label
        WHERE event_version = %s AND trade_date BETWEEN %s AND %s
        """, (version, start, end))
    if not ev:
        return {"moves": 0, "covered": 0, "rate": None}
    em = pd.DataFrame.from_records(ev)
    em["trade_date"] = em["trade_date"].astype(str).str[:10]
    by_code: Dict[str, List] = {}
    for r in em.itertuples():
        by_code.setdefault(str(r.concept_code), []).append(
            (r.trade_date, r.event_type))
    dates = sorted(df["trade_date"].unique())
    pos = {d: i for i, d in enumerate(dates)}
    moves = covered = 0
    hit_by_stage: Counter = Counter()
    move_by_stage: Counter = Counter()
    for code, g in df.groupby("concept_code", sort=False):
        prev = None
        hits = by_code.get(str(code), [])
        for r in g.itertuples():
            cur = r.stage
            if prev is not None and cur != prev:
                allowed = TARGET_EVENTS.get(cur)
                if allowed:
                    moves += 1
                    move_by_stage[cur] += 1
                    idx = pos.get(r.trade_date, 0)
                    ok = False
                    for d, t in hits:
                        if t not in allowed:
                            continue
                        gap = idx - pos.get(d, 0)
                        if 0 <= gap <= LEAD_DAYS:
                            ok = True
                            break
                    if ok:
                        covered += 1
                        hit_by_stage[cur] += 1
            prev = cur
    detail = {
        k: {"moves": v, "covered": hit_by_stage.get(k, 0),
            "rate": round(hit_by_stage.get(k, 0) / v, 4)}
        for k, v in move_by_stage.items()
    }
    return {"moves": moves, "covered": covered,
            "rate": round(covered / moves, 4) if moves else None,
            "by_stage": detail}


def audit_stage_row(start: str = "2026-01-26",
                    end: str = "2026-11-10") -> Dict[str, Any]:
    """当前阶段行体检."""
    df = _load_state(start, end)
    if df.empty:
        return {"ok": False, "message": "区间无状态数据"}
    total = len(df)
    dist = df["stage"].value_counts().to_dict()
    coverage = {k: round(v / total, 4) for k, v in dist.items()}

    # 稳定性: 每概念切换次数 (排除第一日)
    df = df.sort_values(["concept_code", "trade_date"]).reset_index(drop=True)
    switch = df.groupby("concept_code", sort=False)["stage"].apply(
        lambda s: int((s != s.shift()).sum() - 1))
    days = df["trade_date"].nunique()
    switch_stats = {
        "mean": round(float(switch.mean()), 2),
        "median": float(switch.median()),
        "p90": float(switch.quantile(0.9)),
        "max": int(switch.max()),
        "per_10d": round(float(switch.mean()) / max(days - 1, 1) * 10, 2),
    }

    # 内部一致: 各状态的证据均值
    ev = pd.json_normalize(df["evidence"]).add_prefix("ev_")
    merged = pd.concat([df[["stage"]], ev], axis=1)
    cols = [c for c in ("ev_v5", "ev_v5_s", "ev_accel_s", "ev_breadth_up_ratio",
                        "ev_heat_v2", "ev_turn_rank", "ev_crowd", "ev_ppos")
            if c in merged.columns]
    internal = {}
    for stage, g in merged.groupby("stage"):
        internal[stage] = {
            c.replace("ev_", ""): round(float(g[c].mean()), 4)
            for c in cols if g[c].notna().any()
        }

    # 事件一致
    event = _event_consistency(df, start, end)
    return {
        "ok": True, "start": start, "end": end,
        "coverage": {
            "rows": total, "dates": int(days),
            "concepts": int(df["concept_code"].nunique()),
            "dist": {k: int(v) for k, v in dist.items()},
            "ratio": coverage,
        },
        "stability": switch_stats,
        "internal": internal,
        "event": event,
    }


# 事件 -> 目标状态; 与 events_v2 的 EVENT_TARGET 同口径
EVENT_TARGET = event_target()
# 观察类不承诺预警, 领先性统计单独区分
OBSERVE_EVENTS = observe_events()


def _load_events(start: str, end: str, version: str = None,
                 param_set: str = "default") -> pd.DataFrame:
    version = version or event_version()
    rows = execute_query(
        f"""
        SELECT trade_date::text AS trade_date, concept_code, event_type
        FROM {EVENT_TABLE}
        WHERE event_version = %s AND param_set = %s
          AND trade_date BETWEEN %s AND %s
        ORDER BY concept_code, trade_date
        """, (version, param_set, start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    return df


def _load_index(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        f"""
        SELECT trade_date::text AS trade_date, concept_code, close_idx
        FROM {concept_index_table()}
        WHERE trade_date BETWEEN %s AND %s
        """, (start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["close_idx"] = pd.to_numeric(df["close_idx"], errors="coerce")
    return df


def _mig_rate(part: pd.DataFrame, etype: str, targets) -> Dict[str, Any]:
    """事件组与同日同状态对照组的 5 日目标迁移率."""
    mask = part["evset"].apply(lambda s: etype in s)
    grp = part[mask]
    if grp.empty:
        return {"n_event": 0}
    keys = grp[["trade_date", "stage"]].drop_duplicates()
    ctrl = part[~mask].merge(keys, on=["trade_date", "stage"], how="inner")
    me = float(grp["fwd_stages"].apply(
        lambda s: bool(s & set(targets))).mean())
    mc = (float(ctrl["fwd_stages"].apply(
        lambda s: bool(s & set(targets))).mean()) if len(ctrl) else None)
    f_e = grp["fwd"].dropna()
    f_c = ctrl["fwd"].dropna()
    return {
        "n_event": int(len(grp)),
        "n_ctrl": int(len(ctrl)),
        "mig_event": round(me, 4),
        "mig_ctrl": None if mc is None else round(mc, 4),
        "mig_diff": None if mc is None else round(me - mc, 4),
        "fwd_event": round(float(f_e.mean()), 4) if len(f_e) else None,
        "fwd_ctrl": round(float(f_c.mean()), 4) if len(f_c) else None,
        "fwd_diff": (round(float(f_e.mean() - f_c.mean()), 4)
                     if len(f_e) and len(f_c) else None),
    }


def audit_event_row(start: str = "2026-01-26", end: str = "2026-11-10",
                    version: str = None) -> Dict[str, Any]:
    """事件真值行体检: 稀疏 / 领先 / 增量 / 稳定; 收益只作参考."""
    version = version or event_version()
    st = _load_state(start, end)
    ev = _load_events(start, end, version)
    if st.empty:
        return {"ok": False, "message": "区间无状态数据"}
    if ev.empty:
        return {"ok": False, "message": "区间无事件数据"}
    st = st.sort_values(["concept_code", "trade_date"]).reset_index(drop=True)
    dates = sorted(st["trade_date"].unique())
    pos = {d: i for i, d in enumerate(dates)}
    days = len(dates)
    n_concept = int(st["concept_code"].nunique())

    # 1) 稀疏度: 事件是点信号, 看每日密度与单概念频次
    counts = ev["event_type"].value_counts().to_dict()
    by_type: Dict[str, Any] = {}
    for t, n in counts.items():
        sub = ev[ev["event_type"] == t]
        by_type[t] = {
            "n": int(n),
            "per_concept_20d": round(n / n_concept / days * 20, 2),
            "days": int(sub["trade_date"].nunique()),
            "concepts": int(sub["concept_code"].nunique()),
        }
    sparsity = {
        "rows": int(len(ev)),
        "per_day": round(len(ev) / days, 1),
        "by_type": by_type,
    }

    # 2) 领先性: 每个状态迁移点往前找 LEAD_DAYS 内的目标事件
    by_code: Dict[str, List] = {}
    for r in ev.itertuples():
        by_code.setdefault(r.concept_code, []).append(
            (r.trade_date, r.event_type))
    lead_by_stage: Dict[str, Any] = {}
    leads_all: List[int] = []
    warn_leads: List[int] = []
    moves = 0
    for code, g in st.groupby("concept_code", sort=False):
        g = g.sort_values("trade_date")
        stages = g["stage"].tolist()
        ds = g["trade_date"].tolist()
        hits = by_code.get(code, [])
        for i in range(1, len(stages)):
            prev, cur = stages[i - 1], stages[i]
            if prev == cur or cur not in TARGET_EVENTS:
                continue
            moves += 1
            row = lead_by_stage.setdefault(cur, {
                "moves": 0, "covered": 0, "warn_covered": 0,
                "leads": [], "warn_leads": []})
            row["moves"] += 1
            gap_hit = None
            gap_warn = None
            for d, t in hits:
                if t not in TARGET_EVENTS[cur]:
                    continue
                gap = pos.get(ds[i], 0) - pos.get(d, 0)
                if 0 <= gap <= LEAD_DAYS:
                    if gap_hit is None or gap < gap_hit:
                        gap_hit = gap
                    if t not in OBSERVE_EVENTS:
                        if gap_warn is None or gap < gap_warn:
                            gap_warn = gap
            if gap_hit is not None:
                row["covered"] += 1
                row["leads"].append(gap_hit)
                leads_all.append(gap_hit)
            if gap_warn is not None:
                row["warn_covered"] += 1
                row["warn_leads"].append(gap_warn)
                warn_leads.append(gap_warn)
    for cur, row in lead_by_stage.items():
        row["rate"] = round(row["covered"] / row["moves"], 4)
        row["warn_rate"] = round(row["warn_covered"] / row["moves"], 4)
        row["lead_mean"] = (round(float(np.mean(row["leads"])), 2)
                            if row["leads"] else None)
        row["warn_lead_mean"] = (round(float(np.mean(row["warn_leads"])), 2)
                                 if row["warn_leads"] else None)
        row.pop("leads")
        row.pop("warn_leads")
    lead = {
        "moves": moves,
        "covered": sum(r["covered"] for r in lead_by_stage.values()),
        "warn_covered": sum(r["warn_covered"] for r in lead_by_stage.values()),
        "rate": (round(sum(r["covered"] for r in lead_by_stage.values())
                       / moves, 4) if moves else None),
        "lead_mean": round(float(np.mean(leads_all)), 2) if leads_all else None,
        "warn_lead_mean": (round(float(np.mean(warn_leads)), 2)
                           if warn_leads else None),
        "by_stage": lead_by_stage,
    }

    # 3) 增量: 事件组 vs 同日同状态无事件组, 看 5 日内目标状态迁移率差
    ix = _load_index(start, end)
    df = st.merge(ix, on=["trade_date", "concept_code"], how="left")
    df = df.sort_values(["concept_code", "trade_date"]).reset_index(drop=True)
    g = df.groupby("concept_code", sort=False)
    df["fwd"] = g["close_idx"].transform(
        lambda s: s.shift(-5) / s - 1.0)
    stage_cols = []
    for h in range(1, 6):
        col = f"st{h}"
        df[col] = g["stage"].shift(-h)
        stage_cols.append(col)
    df["fwd_stages"] = df[stage_cols].apply(
        lambda row: set(x for x in row if isinstance(x, str)), axis=1)
    hit_map: Dict[Any, set] = {}
    for r in ev.itertuples():
        hit_map.setdefault((r.concept_code, r.trade_date), set()).add(
            r.event_type)
    df["evset"] = [hit_map.get((r.concept_code, r.trade_date), set())
                   for r in df.itertuples()]
    increment = {t: _mig_rate(df, t, tg) for t, tg in EVENT_TARGET.items()}

    # 4) 稳定: 事件按月分布, 增量分前后两段看符号是否一致
    df["ym"] = df["trade_date"].str[:7]
    half = dates[days // 2]
    seg1 = df[df["trade_date"] < half]
    seg2 = df[df["trade_date"] >= half]
    stability: Dict[str, Any] = {}
    for t, tg in EVENT_TARGET.items():
        sub = df[df["evset"].apply(lambda s: t in s)]
        if sub.empty:
            continue
        monthly = sub.groupby("ym").size()
        r1 = _mig_rate(seg1, t, tg)
        r2 = _mig_rate(seg2, t, tg)
        stability[t] = {
            "months": int(monthly.size),
            "month_min": int(monthly.min()),
            "month_med": float(monthly.median()),
            "month_max": int(monthly.max()),
            "seg1_diff": r1.get("mig_diff"),
            "seg2_diff": r2.get("mig_diff"),
        }
    # 5) 角色分层: 预警看提前覆盖 (lead 已按 TARGET_EVENTS 统计),
    #    确认看触发当日命中, 观察只看触发状态是否分散
    gg2 = st.groupby("concept_code", sort=False)
    st["stage_d1"] = gg2["stage"].shift(-1)
    st["stage_d2"] = gg2["stage"].shift(-2)
    m = ev.merge(st[["trade_date", "concept_code", "stage",
                     "stage_d1", "stage_d2"]],
                 on=["trade_date", "concept_code"], how="left")
    confirm: Dict[str, Any] = {}
    for t, targets in CONFIRM_TARGET.items():
        sub = m[m["event_type"] == t]
        if sub.empty:
            continue
        tgt = set(targets)
        same = float(sub["stage"].isin(tgt).mean())
        near = float(sub.apply(
            lambda r: bool(tgt & {r["stage"], r["stage_d1"], r["stage_d2"]}),
            axis=1).mean())
        confirm[t] = {"n": int(len(sub)), "same_day": round(same, 4),
                      "within_2d": round(near, 4)}
    observe: Dict[str, Any] = {}
    for t in OBSERVE_EVENTS:
        sub = m[m["event_type"] == t]
        if sub.empty:
            continue
        top = sub["stage"].value_counts(normalize=True)
        observe[t] = {"n": int(len(sub)), "top_stage": str(top.index[0]),
                      "top_share": round(float(top.iloc[0]), 4),
                      "states": int(sub["stage"].nunique())}
    return {
        "ok": True, "start": start, "end": end, "version": version,
        "sparsity": sparsity,
        "lead": lead,
        "increment": increment,
        "stability": stability,
        "role": {"confirm": confirm, "observe": observe},
    }


def audit_market_row(start: str = "2026-01-26",
                     end: str = "2026-11-10") -> Dict[str, Any]:
    """市场状态 (Q0) 行体检: 覆盖 / 分布 / 稳定 / 内部一致 / 后续收益.

    直接调用生产口径, 保证体检结论与页面展示一致。
    """
    from services.rotation_hub.overview import _market_state
    from services.rotation_state.compute import compute_market_sentiment

    dates = [str(r["d"])[:10] for r in execute_query(
        f"SELECT DISTINCT trade_date::text AS d FROM {concept_index_table()} "
        "WHERE trade_date BETWEEN %s AND %s ORDER BY d", (start, end))]
    if not dates:
        return {"ok": False, "message": "区间无交易日"}

    # 涨停明细只覆盖部分区间; 缺失日不能当作"涨停 0 家", 否则会被判成情绪弱
    lu_dates = [str(r["d"])[:10] for r in execute_query(
        "SELECT DISTINCT trade_date::text AS d FROM dragon_limit_up_daily "
        "WHERE is_strict_limit_up = TRUE AND trade_date BETWEEN %s AND %s "
        "ORDER BY d", (start, end))]
    if not lu_dates:
        return {"ok": False, "message": "区间无涨停明细"}
    covered = set(lu_dates)
    missing_dates = [d for d in dates if d not in covered]
    dates = lu_dates

    levels: Dict[str, str] = {}
    detail: Dict[str, Dict[str, Any]] = {}
    for d in dates:
        m = compute_market_sentiment(d)
        s = _market_state(m)
        levels[d] = s["level"]
        detail[d] = m

    dist = Counter(levels.values())
    ratio = {k: round(v / len(dates), 4) for k, v in dist.items()}

    # 稳定: 连续段长度与切换次数
    seq = [levels[d] for d in dates]
    switches = sum(1 for i in range(1, len(seq)) if seq[i] != seq[i - 1])
    runs: List[int] = []
    cur = 1
    for i in range(1, len(seq)):
        if seq[i] == seq[i - 1]:
            cur += 1
        else:
            runs.append(cur)
            cur = 1
    runs.append(cur)
    stability = {
        "switches": switches,
        "per_10d": round(switches / max(len(seq) - 1, 1) * 10, 2),
        "avg_run": round(float(np.mean(runs)), 2),
        "max_run": int(np.max(runs)),
    }

    # 内部一致: 各档位对应的市场指标
    internal: Dict[str, Any] = {}
    for lvl in dist:
        ds = [d for d in dates if levels[d] == lvl]
        prs = [detail[d]["promotion_rate"] for d in ds
               if detail[d]["promotion_rate"] is not None]
        internal[lvl] = {
            "n": len(ds),
            "limit_up": round(float(np.mean(
                [detail[d]["total_limit_up"] for d in ds])), 1),
            "promotion": round(float(np.mean(prs)), 4) if prs else None,
            "break": round(float(np.mean(
                [detail[d]["break_count"] for d in ds])), 1),
            "highest": round(float(np.mean(
                [detail[d]["highest_board"] for d in ds])), 1),
        }

    # 后续市场收益: 概念指数当日截面中位收益作为市场基准
    ix = _load_index(start, end).sort_values(["concept_code", "trade_date"])
    ix["r1"] = ix.groupby("concept_code", sort=False)["close_idx"].pct_change()
    mkt = ix.groupby("trade_date")["r1"].median().sort_index()
    ret: Dict[str, Any] = {}
    for lvl in dist:
        ds = [d for d in dates if levels[d] == lvl]
        row = {"n": len(ds)}
        for h in (1, 3, 5):
            vals = []
            for d in ds:
                if d in mkt.index:
                    j = mkt.index.get_loc(d) + h
                    if j < len(mkt):
                        vals.append(mkt.iloc[j])
            row[f"f{h}"] = round(float(np.mean(vals)) * 100, 3) if vals else None
        ret[lvl] = row

    return {
        "ok": True, "start": start, "end": end,
        "coverage": {
            "dates": len(dates), "missing": len(missing_dates),
            "missing_range": ([missing_dates[0], missing_dates[-1]]
                              if missing_dates else None),
            "first": dates[0], "last": dates[-1],
        },
        "dist": dict(dist), "ratio": ratio,
        "stability": stability, "internal": internal, "return": ret,
    }


def audit_market_xsec_row(start: str = "2026-01-26",
                          end: str = "2026-11-10") -> Dict[str, Any]:
    """市场状态 xsec 口径体检: 与 rule 同结构, 便于逐项对比."""
    from services.rotation_hub.market_xsec import build_xsec

    xdf = build_xsec(start, end)
    if xdf.empty:
        return {"ok": False, "message": "无市场情绪数据"}
    xdf = xdf[xdf["level"].notna()].reset_index(drop=True)
    if xdf.empty:
        return {"ok": False, "message": "区间内 warmup 不足"}
    dates = xdf["trade_date"].tolist()

    dist = Counter(xdf["level"])
    ratio = {k: round(v / len(xdf), 4) for k, v in dist.items()}

    seq = xdf["level"].tolist()
    switches = sum(1 for i in range(1, len(seq)) if seq[i] != seq[i - 1])
    runs: List[int] = []
    cur = 1
    for i in range(1, len(seq)):
        if seq[i] == seq[i - 1]:
            cur += 1
        else:
            runs.append(cur)
            cur = 1
    runs.append(cur)
    stability = {
        "switches": switches,
        "per_10d": round(switches / max(len(seq) - 1, 1) * 10, 2),
        "avg_run": round(float(np.mean(runs)), 2),
        "max_run": int(np.max(runs)),
    }

    internal: Dict[str, Any] = {}
    for lvl in dist:
        g = xdf[xdf["level"] == lvl]
        internal[lvl] = {
            "n": int(len(g)),
            "limit_up": round(float(g["limit_up_count"].mean()), 1),
            "limit_down": round(float(g["limit_down_count"].mean()), 1),
            "rise_ratio": round(float(g["rise_ratio"].mean()), 4),
            "amount_yi": round(float(g["total_amount"].mean()) / 1e8, 0),
            "index_pct": round(float(g["index_change_pct"].mean()), 2),
        }

    ix = _load_index(start, end).sort_values(["concept_code", "trade_date"])
    ix["r1"] = ix.groupby("concept_code", sort=False)["close_idx"].pct_change()
    mkt = ix.groupby("trade_date")["r1"].median().sort_index()
    lv_map = dict(zip(xdf["trade_date"], xdf["level"]))
    ret: Dict[str, Any] = {}
    for lvl in dist:
        ds = [d for d in dates if lv_map[d] == lvl]
        row = {"n": len(ds)}
        for h in (1, 3, 5):
            vals = []
            for d in ds:
                if d in mkt.index:
                    j = mkt.index.get_loc(d) + h
                    if j < len(mkt):
                        vals.append(mkt.iloc[j])
            row[f"f{h}"] = round(float(np.mean(vals)) * 100, 3) if vals else None
        ret[lvl] = row

    return {
        "ok": True, "start": start, "end": end,
        "coverage": {"dates": len(dates), "first": dates[0], "last": dates[-1]},
        "dist": dict(dist), "ratio": ratio,
        "stability": stability, "internal": internal, "return": ret,
    }


IGNITION_TABLE = "rotation_ignition_observation"
TIER_P = {"T1": 0.85, "T2": 0.75, "T3": 0.35}
# 早期/已启动集合随口径走(11 档下是 {ice,mid_shrink,mid_diverge} / {low_start,mid_limit,advance,climax}),
# 写在 eval_scope 里, 六档分支原样保留。
EARLY_STAGES = early_stages()
STARTED_STAGES = started_stages()


def _load_ignition(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        f"""
        SELECT trade_date::text AS trade_date, concept_code, tier,
               core_ret5, first_n, board_n
        FROM {IGNITION_TABLE}
        WHERE trade_date BETWEEN %s AND %s
        ORDER BY concept_code, trade_date
        """, (start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    return df


def audit_start_row(start: str = "2026-01-26",
                    end: str = "2026-11-11") -> Dict[str, Any]:
    """当期启动 (Q3a) 行体检: 覆盖 / 档位分布 / 内部一致 / E1 一致 / 稳定 / 收益参考.

    主口径 q3a_rule_now (点火档位) 只在事件日有值, 非事件日按 0.0 记;
    这里同时检查档位语义与 XSEC 分位是否可用。
    """
    st = _load_state(start, end)
    ig = _load_ignition(start, end)
    if st.empty:
        return {"ok": False, "message": "区间无状态数据"}
    if ig.empty:
        return {"ok": False, "message": "区间无点火数据"}
    days = int(st["trade_date"].nunique())
    n_concept = int(st["concept_code"].nunique())

    # 1) 覆盖: 事件日 / 概念日 / 档位构成
    tier_counts = ig["tier"].value_counts().to_dict()
    ev_days = int(ig["trade_date"].nunique())
    coverage = {
        "days_total": days,
        "days_with_event": ev_days,
        "day_rate": round(ev_days / days, 4),
        "rows": int(len(ig)),
        "concepts": int(ig["concept_code"].nunique()),
        "per_day": round(len(ig) / max(ev_days, 1), 2),
        "per_concept_20d": round(len(ig) / max(n_concept, 1) / days * 20, 2),
        "tier": {k: int(v) for k, v in tier_counts.items()},
        "tier_ratio": {k: round(v / len(ig), 4) for k, v in tier_counts.items()},
    }

    # 2) 内部一致: 各档位的核心票近 5 日收益、所处阶段、位置与热度
    ev = pd.json_normalize(st["evidence"]).add_prefix("ev_")
    stx = pd.concat([st[["trade_date", "concept_code", "stage"]], ev], axis=1)
    m = ig.merge(stx, on=["trade_date", "concept_code"], how="left")
    internal: Dict[str, Any] = {}
    for tier, g in m.groupby("tier"):
        stage_share = g["stage"].value_counts(normalize=True)
        internal[tier] = {
            "n": int(len(g)),
            "core_ret5_mean": round(float(pd.to_numeric(
                g["core_ret5"], errors="coerce").mean()), 4),
            "first_n_mean": round(float(pd.to_numeric(
                g["first_n"], errors="coerce").mean()), 2),
            "board_n_mean": round(float(pd.to_numeric(
                g["board_n"], errors="coerce").mean()), 2),
            "stage_top": str(stage_share.index[0]) if len(stage_share) else None,
            "stage_top_share": (round(float(stage_share.iloc[0]), 4)
                                if len(stage_share) else None),
            "started_share": round(float(g["stage"].isin(STARTED_STAGES).mean()), 4),
            "early_share": round(float(g["stage"].isin(EARLY_STAGES).mean()), 4),
            "pos_mean": (round(float(g["ev_ppos"].mean()), 3)
                         if "ev_ppos" in g else None),
            "heat_mean": (round(float(g["ev_heat_v2"].mean()), 3)
                          if "ev_heat_v2" in g else None),
        }
    # 档位与自身近 5 日收益的排序是否单调 (T1 > T3 > T2 由定义决定)
    order = [internal[t]["core_ret5_mean"] for t in ("T1", "T2", "T3")
             if t in internal]
    internal["monotonic"] = all(order[i] >= order[i + 1]
                                for i in range(len(order) - 1))

    # 3) E1 一致性: 同日重合、前后 3 日覆盖
    e1 = _load_events(start, end, event_version())
    e1 = e1[e1["event_type"] == "E1"] if not e1.empty else e1
    ig_keys = set(zip(ig["trade_date"], ig["concept_code"]))
    e1_keys = set(zip(e1["trade_date"], e1["concept_code"])) if not e1.empty else set()
    same = len(ig_keys & e1_keys)
    dates = sorted(st["trade_date"].unique())
    pos = {d: i for i, d in enumerate(dates)}
    near = 0
    e1_pos: Dict[str, List[int]] = {}
    for d, c in e1_keys:
        e1_pos.setdefault(c, []).append(pos.get(d, 0))
    for d, c in ig_keys:
        idx = pos.get(d, 0)
        if any(0 <= idx - j <= LEAD_DAYS for j in e1_pos.get(c, [])):
            near += 1
    # 旧口径对照: 生产状态卡仍读 evt_v5 的 E1
    e1_v5 = execute_query(
        """
        SELECT COUNT(*) AS n, COUNT(DISTINCT trade_date) AS d
        FROM rotation_event_label
        WHERE event_version = 'evt_v5' AND event_type = 'E1'
          AND trade_date BETWEEN %s AND %s
        """, (start, end))
    e1_consistency = {
        "e1_rows": int(len(e1)), "e1_days": int(e1["trade_date"].nunique())
        if not e1.empty else 0,
        "e1_v5_rows": int(e1_v5[0]["n"]) if e1_v5 else 0,
        "e1_v5_days": int(e1_v5[0]["d"]) if e1_v5 else 0,
        "ignition_rows": int(len(ig)),
        "same_day": same,
        "same_day_rate": round(same / len(ig), 4),
        "e1_with_ignition": round(same / len(e1_keys), 4) if e1_keys else None,
        "within_3d": near,
        "within_3d_rate": round(near / len(ig), 4),
    }

    # 4) 稳定: 月度分布、单概念频次与重复间隔、前后两段档位构成
    ig["ym"] = ig["trade_date"].str[:7]
    monthly = ig.groupby("ym").size()
    per_concept = ig.groupby("concept_code").size()
    gaps: List[int] = []
    for _, g in ig.groupby("concept_code"):
        ds = sorted(pos.get(d, 0) for d in g["trade_date"])
        gaps.extend([ds[i] - ds[i - 1] for i in range(1, len(ds))])
    half = dates[len(dates) // 2]
    seg = {}
    for name, part in (("seg1", ig[ig["trade_date"] < half]),
                       ("seg2", ig[ig["trade_date"] >= half])):
        share = part["tier"].value_counts(normalize=True).to_dict()
        seg[name] = {"rows": int(len(part)),
                     "tier_ratio": {k: round(v, 4) for k, v in share.items()}}
    stability = {
        "months": int(monthly.size),
        "month_min": int(monthly.min()),
        "month_med": float(monthly.median()),
        "month_max": int(monthly.max()),
        "concept_max": int(per_concept.max()) if len(per_concept) else 0,
        "repeat_gap_med": float(np.median(gaps)) if gaps else None,
        "seg": seg,
    }

    # 5) 收益参考: 事件日后续 5/10 日核心指数收益, 并扣同日全市场均值
    ix = _load_index(start, end).sort_values(["concept_code", "trade_date"])
    g = ix.groupby("concept_code", sort=False)
    ix["fwd5"] = g["close_idx"].transform(lambda s: s.shift(-5) / s - 1.0)
    ix["fwd10"] = g["close_idx"].transform(lambda s: s.shift(-10) / s - 1.0)
    ix["mkt5"] = ix.groupby("trade_date")["fwd5"].transform("mean")
    ix["mkt10"] = ix.groupby("trade_date")["fwd10"].transform("mean")
    ix["ex5"] = ix["fwd5"] - ix["mkt5"]
    ix["ex10"] = ix["fwd10"] - ix["mkt10"]
    mm = m.merge(ix[["trade_date", "concept_code", "fwd5", "fwd10",
                     "ex5", "ex10"]], on=["trade_date", "concept_code"],
                 how="left")
    ret: Dict[str, Any] = {}
    for tier, g2 in mm.groupby("tier"):
        f5 = g2["fwd5"].dropna()
        f10 = g2["fwd10"].dropna()
        ret[tier] = {
            "n5": int(len(f5)), "n10": int(len(f10)),
            "fwd5_mean": round(float(f5.mean()) * 100, 2) if len(f5) else None,
            "fwd5_med": round(float(f5.median()) * 100, 2) if len(f5) else None,
            "fwd5_pos": round(float((f5 > 0).mean()), 4) if len(f5) else None,
            "fwd5_ge8": round(float((f5 >= 0.08).mean()), 4) if len(f5) else None,
            "fwd10_mean": round(float(f10.mean()) * 100, 2) if len(f10) else None,
            "fwd10_pos": round(float((f10 > 0).mean()), 4) if len(f10) else None,
            "ex5_mean": round(float(g2["ex5"].dropna().mean()) * 100, 2)
            if g2["ex5"].notna().any() else None,
            "ex10_mean": round(float(g2["ex10"].dropna().mean()) * 100, 2)
            if g2["ex10"].notna().any() else None,
            "tier_p": TIER_P.get(tier),
        }
    base5 = ix["fwd5"].dropna()
    base10 = ix["fwd10"].dropna()
    ret["baseline"] = {
        "n5": int(len(base5)), "n10": int(len(base10)),
        "fwd5_mean": round(float(base5.mean()) * 100, 2) if len(base5) else None,
        "fwd5_pos": round(float((base5 > 0).mean()), 4) if len(base5) else None,
        "fwd5_ge8": round(float((base5 >= 0.08).mean()), 4) if len(base5) else None,
        "fwd10_mean": round(float(base10.mean()) * 100, 2) if len(base10) else None,
        "fwd10_pos": round(float((base10 > 0).mean()), 4) if len(base10) else None,
    }

    # 6) XSEC 分位: 非事件日是否被 0 值稀释
    xs = execute_query(
        """
        SELECT trade_date::text AS trade_date, entity_code AS concept_code, value
        FROM rotation_signal_daily
        WHERE signal_key = 'q3a_xsec_ignition'
          AND trade_date BETWEEN %s AND %s
        """, (start, end))
    xs_df = pd.DataFrame.from_records(xs)
    xsec: Dict[str, Any] = {}
    if not xs_df.empty:
        xs_df["trade_date"] = xs_df["trade_date"].astype(str).str[:10]
        xs_df["concept_code"] = xs_df["concept_code"].astype(str)
        xs_df["value"] = pd.to_numeric(xs_df["value"], errors="coerce")
        xs_df["is_event"] = [((r.trade_date, r.concept_code) in ig_keys)
                             for r in xs_df.itertuples()]
        for flag, g3 in xs_df.groupby("is_event"):
            v = g3["value"].dropna()
            xsec["event" if flag else "non_event"] = {
                "n": int(len(v)),
                "mean": round(float(v.mean()), 4) if len(v) else None,
                "med": round(float(v.median()), 4) if len(v) else None,
                "min": round(float(v.min()), 4) if len(v) else None,
                "max": round(float(v.max()), 4) if len(v) else None,
                "ge_0_9": round(float((v >= 0.9).mean()), 4) if len(v) else None,
            }
    return {
        "ok": True, "start": start, "end": end,
        "coverage": coverage, "internal": internal,
        "e1": e1_consistency, "stability": stability,
        "return": ret, "xsec": xsec,
    }


def audit_day_row(start: str = "2026-01-26",
                  end: str = "2026-11-11") -> Dict[str, Any]:
    """当日爆发 (Q5b) 行体检: 档位分布 / 分层收益 / 单调 / 相关 / 稳定."""
    from services.rotation_hub.day_strength import compute as compute_ds

    # 覆盖起点以生产结构表为准: Q5b 已按 E(t) 重建涨停结构, 不再依赖旧严格涨停表
    cov = execute_query(
        f"SELECT MIN(trade_date)::text AS d FROM {STRUCTURE_TABLE}")
    cov_start = str(cov[0]["d"])[:10] if cov and cov[0]["d"] else None
    if not cov_start:
        return {"ok": False, "message": "结构表为空, 无法体检 Q5b"}
    if cov_start > start:
        start = cov_start

    rows = execute_query(
        f"""
        SELECT trade_date::text AS trade_date, entity_key AS concept_code,
               limit_up_count, new_first_board, lianban_count, highest_board,
               breadth_up_ratio, turnover_pct
        FROM {state_table()}
        WHERE entity_type = 'concept' AND trade_date BETWEEN %s AND %s
        ORDER BY entity_key, trade_date
        """, (start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return {"ok": False, "message": "区间无状态数据"}
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    # 结构字段按 E(t) 重建口径覆盖, 与生产 Q5b 判档同源
    struct = pd.DataFrame.from_records(execute_query(
        f"""
        SELECT trade_date::text AS trade_date, concept_code,
               limit_up_count, new_first_board, lianban_count, highest_board,
               prev_limit_up_count
        FROM {STRUCTURE_TABLE}
        WHERE trade_date BETWEEN %s AND %s
        """, (start, end)))
    if not struct.empty:
        struct["trade_date"] = struct["trade_date"].astype(str).str[:10]
        struct["concept_code"] = struct["concept_code"].astype(str)
        struct = struct.rename(columns={"prev_limit_up_count": "prev_lu_struct"})
        df = df.merge(struct, on=["trade_date", "concept_code"], how="left",
                      suffixes=("", "_struct"))
        for c in ("limit_up_count", "new_first_board", "lianban_count",
                  "highest_board"):
            df[c] = df[f"{c}_struct"].fillna(df[c])
            df = df.drop(columns=[f"{c}_struct"])
        df["prev_lu"] = df["prev_lu_struct"].fillna(0)
        df = df.drop(columns=["prev_lu_struct"])
    else:
        df = df.sort_values(["concept_code", "trade_date"]).reset_index(drop=True)
        df["prev_lu"] = (df.groupby("concept_code", sort=False)["limit_up_count"]
                         .shift(1).fillna(0))
    # Q5b 新口径: 绝对阈值 + 断板/休眠 + 点火强化, 按日批量计算
    from services.rotation_hub.day_strength import compute_panel as compute_panel_ds
    df = df.sort_values(["concept_code", "trade_date"]).reset_index(drop=True)
    df["turnover_pct"] = pd.to_numeric(df["turnover_pct"], errors="coerce").fillna(0)
    df["turn_rank"] = df.groupby("trade_date")["turnover_pct"].rank(pct=True)
    ig_all = _load_ignition(start, end)
    ig_by_date: Dict[str, set] = {}
    if not ig_all.empty:
        for r in ig_all.itertuples():
            ig_by_date.setdefault(str(r.trade_date), set()).add(str(r.concept_code))
    scores: List[Any] = [None] * len(df)
    tiers: List[Any] = [None] * len(df)
    labels: List[Any] = [None] * len(df)
    for d, idx in df.groupby("trade_date").groups.items():
        sub = df.loc[idx]
        rows_in = [{
            "concept_code": str(r.concept_code),
            "limit_up_count": 0 if pd.isna(r.limit_up_count) else int(r.limit_up_count),
            "new_first_board": 0 if pd.isna(r.new_first_board) else int(r.new_first_board),
            "lianban_count": 0 if pd.isna(r.lianban_count) else int(r.lianban_count),
            "highest_board": 0 if pd.isna(r.highest_board) else int(r.highest_board),
            "breadth_up_pct": (None if pd.isna(r.breadth_up_ratio)
                               else float(r.breadth_up_ratio) * 100),
            "prev_limit_up_count": int(r.prev_lu),
            "volume_confirm": bool(r.turn_rank >= 0.7),
        } for r in sub.itertuples()]
        for i, p in zip(sub.index, compute_panel_ds(rows_in,
                                                     ig_by_date.get(str(d), set()))):
            scores[i] = p["score"]
            tiers[i] = p["tier"]
            labels[i] = p["label"]
    df["ds_score"] = scores
    df["ds_tier"] = tiers
    df["ds_label"] = labels

    # 阶段 (state_v2) 与未来 3 日去向
    st = _load_state(start, end).sort_values(["concept_code", "trade_date"])
    g = st.groupby("concept_code", sort=False)
    for h in (1, 3, 5):
        st[f"s{h}"] = g["stage"].shift(-h)
    df = df.merge(st[["trade_date", "concept_code", "stage", "s1", "s3", "s5"]],
                  on=["trade_date", "concept_code"], how="left")
    df = df.sort_values(["concept_code", "trade_date"]).reset_index(drop=True)

    # 收益
    ix = _load_index(start, end).sort_values(["concept_code", "trade_date"])
    gix = ix.groupby("concept_code", sort=False)
    for h in (1, 3, 5):
        ix[f"fwd{h}"] = gix["close_idx"].transform(
            lambda s: s.shift(-h) / s - 1.0)
    df = df.merge(ix[["trade_date", "concept_code", "fwd1", "fwd3", "fwd5"]],
                  on=["trade_date", "concept_code"], how="left")

    # 统一分 (Q5a): 用于相关性, 两者应低相关
    sc = execute_query(
        """
        SELECT trade_date::text AS trade_date, concept_code, strength_pct
        FROM rotation_score_daily WHERE trade_date BETWEEN %s AND %s
        """, (start, end))
    if sc:
        sdf = pd.DataFrame.from_records(sc)
        sdf["trade_date"] = sdf["trade_date"].astype(str).str[:10]
        sdf["concept_code"] = sdf["concept_code"].astype(str)
        df = df.merge(sdf, on=["trade_date", "concept_code"], how="left")
    else:
        df["strength_pct"] = np.nan

    total = len(df)
    dist = df["ds_tier"].value_counts().to_dict()
    coverage = {
        "rows": int(total),
        "days": int(df["trade_date"].nunique()),
        "concepts": int(df["concept_code"].nunique()),
        "dist": {k: int(v) for k, v in dist.items()},
        "ratio": {k: round(v / total, 4) for k, v in dist.items()},
        "per_day": {k: round(v / df["trade_date"].nunique(), 2)
                    for k, v in dist.items()},
    }

    # 分层: 收益 / 次日与 3 日去向 / 结构均值
    layer: Dict[str, Any] = {}
    for tier in ("burst", "rising", "steady", "fading", "dormant"):
        sub = df[df["ds_tier"] == tier]
        if sub.empty:
            continue
        layer[tier] = {
            "n": int(len(sub)),
            "fwd1": round(float(sub["fwd1"].dropna().mean()) * 100, 2)
            if sub["fwd1"].notna().any() else None,
            "fwd3": round(float(sub["fwd3"].dropna().mean()) * 100, 2)
            if sub["fwd3"].notna().any() else None,
            "fwd5": round(float(sub["fwd5"].dropna().mean()) * 100, 2)
            if sub["fwd5"].notna().any() else None,
            "fwd3_pos": round(float((sub["fwd3"].dropna() > 0).mean()), 4)
            if sub["fwd3"].notna().any() else None,
            "next_climax": round(float(sub["s1"].eq("climax").mean()), 4),
            "next3_climax": round(float(sub["s3"].eq("climax").mean()), 4),
            "next3_ebb": round(float(sub["s3"].eq("ebb").mean()), 4),
            "lu_mean": round(float(pd.to_numeric(
                sub["limit_up_count"], errors="coerce").mean()), 2),
            "score_mean": round(float(sub["ds_score"].mean()), 1),
            "score_min": round(float(sub["ds_score"].min()), 1),
            "score_max": round(float(sub["ds_score"].max()), 1),
        }

    # 单调: 档位从 fading -> burst, 涨停/首板/最高板/分数应递增
    order = ["dormant", "fading", "steady", "rising", "burst"]
    mono = {}
    for col in ("lu_mean", "score_mean"):
        vals = [layer[t][col] for t in order if t in layer]
        mono[col] = all(vals[i] <= vals[i + 1] for i in range(len(vals) - 1))

    # 分数与档位一致性
    consistency = {
        "score_ge50_not_burst": round(float(
            ((df["ds_score"] >= 50) & (df["ds_tier"] != "burst")).mean()), 4),
        "burst_score_lt30": round(float(
            ((df["ds_tier"] == "burst") & (df["ds_score"] < 30)).mean()), 4),
        "score_tier_corr": None,
    }
    if df["ds_score"].notna().any():
        rank = {"dormant": 0, "fading": 1, "steady": 2, "rising": 3, "burst": 4}
        consistency["score_tier_corr"] = round(float(
            df["ds_score"].corr(df["ds_tier"].map(rank), method="spearman")), 4)

    # 与统一分的日截面相关 (应低, 避免两个口径重复)
    valid = df.dropna(subset=["ds_score", "strength_pct"])
    corr = valid.groupby("trade_date").apply(
        lambda g: g["ds_score"].corr(g["strength_pct"], method="spearman")
        if len(g) >= 20 else np.nan)
    corr = corr.dropna()

    # 稳定: 每概念切换次数 / 月度档位构成
    switch = df.groupby("concept_code", sort=False)["ds_tier"].apply(
        lambda s: int((s != s.shift()).sum() - 1))
    days = df["trade_date"].nunique()
    df["ym"] = df["trade_date"].str[:7]
    monthly = df.groupby(["ym", "ds_tier"]).size().unstack(fill_value=0)
    monthly_ratio = (monthly.div(monthly.sum(axis=1), axis=0)
                     .round(4).to_dict("index"))
    stability = {
        "switch_mean": round(float(switch.mean()), 2),
        "switch_median": float(switch.median()),
        "switches_per_10d": round(float(switch.mean()) / max(days - 1, 1) * 10, 2),
        "monthly": {k: {kk: float(vv) for kk, vv in v.items()}
                    for k, v in monthly_ratio.items()},
    }

    # 事件与点火: 当日落在哪个档位
    ev = _load_events(start, end, event_version())
    ev_map = {}
    for et in ("E1", "E4", "E2", "E3"):
        sub = ev[ev["event_type"] == et] if not ev.empty else ev
        keys = set(zip(sub["trade_date"], sub["concept_code"])) if not sub.empty else set()
        ev_map[et] = keys
    ig = _load_ignition(start, end)
    ig_map = {}
    if not ig.empty:
        for t in ("T1", "T2", "T3"):
            sub = ig[ig["tier"] == t]
            ig_map[t] = set(zip(sub["trade_date"], sub["concept_code"]))
    link: Dict[str, Any] = {}
    for et, keys in ev_map.items():
        if not keys:
            continue
        sub = df[[ (r.trade_date, r.concept_code) in keys for r in df.itertuples()]]
        link[et] = {k: round(float(v), 4)
                    for k, v in sub["ds_tier"].value_counts(normalize=True).items()}
    for t, keys in ig_map.items():
        if not keys:
            continue
        sub = df[[ (r.trade_date, r.concept_code) in keys for r in df.itertuples()]]
        link[f"ig_{t}"] = {k: round(float(v), 4)
                           for k, v in sub["ds_tier"].value_counts(normalize=True).items()}

    return {
        "ok": True, "start": start, "end": end,
        "coverage_start": cov_start,
        "coverage": coverage, "layer": layer,
        "monotonic": mono, "consistency": consistency,
        "strength_corr": {
            "mean": round(float(corr.mean()), 4) if len(corr) else None,
            "p10": round(float(corr.quantile(0.1)), 4) if len(corr) else None,
            "p90": round(float(corr.quantile(0.9)), 4) if len(corr) else None,
            "days": int(len(corr)),
        },
        "stability": stability, "link": link,
    }
