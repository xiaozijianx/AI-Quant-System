# -*- coding: utf-8 -*-
"""事件实时评估(不依赖 data/*.json 离线产物)。

评估页原有的事件指标表来自 `data/rotation_event_baseline.json` 等离线产物, 那是
六档 + evt_v5 时代跑出来的快照。本模块直接用当前口径的
  - 状态(由 eval_scope.state_version() 决定, 11 档为 hmm11)
  - 事件(由 eval_scope.event_version() 决定)
算四项:
  1. 频率: 事件条数 / 概念数 / 每日密度
  2. 领先覆盖: 进入目标档前 0~3 日内是否出现过该事件
  3. 当日命中: 触发当日是否就处在目标档
  4. 增量: 事件组 5 日内首达目标档 vs 同日同状态未触发的对照组(百分点)

与 P2-0 的验收线一致: 增量以样本外同号为判据, 覆盖与命中只作参考。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

import pandas as pd

from services.rotation.rotation_core import execute_query
from .eval_scope import (
    event_target,
    event_version,
    state_version,
    target_events,
)

LEAD_DAYS = 3
INCREMENT_DAYS = 5
MIN_CONTROL = 30


def _load_state(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, entity_key AS concept_code, stage
        FROM trade_rotation_state_stage_v2
        WHERE state_version = %s AND trade_date BETWEEN %s AND %s
        ORDER BY entity_key, trade_date
        """, (state_version(), start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    return df


def _load_events(start: str, end: str, version: str) -> pd.DataFrame:
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, concept_code, event_type
        FROM rotation_event_label
        WHERE event_version = %s AND trade_date BETWEEN %s AND %s
        """, (version, start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    return df


def _first_hit_within(states: pd.DataFrame, stage_map: Dict[str, tuple],
                      horizon: int) -> pd.DataFrame:
    """给每个 (concept, date) 标上: 未来 horizon 日内首达哪个受监视的档、用了几天。

    stage_map 是 "目标档 -> 事件 tuple", 只有落在这些档里的才被当作命中。
    """
    index = {}
    for code, g in states.groupby("concept_code", sort=False):
        seq = list(zip(g["trade_date"], g["stage"]))
        n = len(seq)
        hit_t = [None] * n
        hit_d = [None] * n
        for i, (_, stage) in enumerate(seq):
            for step in range(1, horizon + 1):
                if i + step >= n:
                    break
                nxt = seq[i + step][1]
                allowed = stage_map.get(nxt)
                if allowed:
                    hit_t[i] = nxt
                    hit_d[i] = step
                    break
            else:
                pass
        for i, (d, stage) in enumerate(seq):
            index[(code, d)] = (stage, hit_t[i], hit_d[i])
    out = states.copy()
    out["stage"] = [index[(c, d)][0] for c, d in zip(out["concept_code"], out["trade_date"])]
    out["hit_stage"] = [index[(c, d)][1] for c, d in zip(out["concept_code"], out["trade_date"])]
    out["hit_days"] = [index[(c, d)][2] for c, d in zip(out["concept_code"], out["trade_date"])]
    return out


def build_event_live(start: str = "", end: str = "", days: int = 60) -> Dict[str, Any]:
    """近 N 个交易日的事件实时评估。start/end 显式给出时优先。"""
    ver_ev = event_version()
    ver_st = state_version()
    if not end:
        row = execute_query(
            "SELECT MAX(trade_date)::text AS d FROM trade_rotation_state_stage_v2 "
            "WHERE state_version = %s", (ver_st,))
        end = row[0]["d"] if row else ""
    if not end:
        return {"ok": False, "message": "无状态数据"}
    if not start:
        rows = execute_query(
            """
            SELECT DISTINCT trade_date::text AS d
            FROM trade_rotation_state_stage_v2
            WHERE state_version = %s AND trade_date <= %s
            ORDER BY d DESC LIMIT %s
            """, (ver_st, end, days))
        if not rows:
            return {"ok": False, "message": "无状态数据"}
        start = min(r["d"] for r in rows)

    # 增量需要向后多看 INCREMENT_DAYS 天, 故状态多取一段再截断
    ext_end = execute_query(
        """
        SELECT MIN(d)::text AS need FROM (
          SELECT DISTINCT trade_date::text AS d
          FROM trade_rotation_state_stage_v2
          WHERE state_version = %s AND trade_date > %s
          ORDER BY d LIMIT %s) t
        """, (ver_st, end, INCREMENT_DAYS))
    ext_end = (ext_end[0]["need"] if ext_end else None) or end

    states = _load_state(start, ext_end)
    if states.empty:
        return {"ok": False, "message": "区间无状态数据"}
    events = _load_events(start, ext_end, ver_ev)

    by_stage = target_events()        # 目标档 -> 事件 tuple
    ev_target = event_target()        # 事件 -> 目标档 tuple
    fwd = _first_hit_within(states, by_stage, INCREMENT_DAYS)
    fwd = fwd[fwd["trade_date"] <= end]
    hit_lead = _first_hit_within(states, by_stage, LEAD_DAYS)
    hit_lead = hit_lead.set_index(["concept_code", "trade_date"])

    ev_by_type: Dict[str, set] = {}
    if not events.empty:
        for r in events.itertuples():
            ev_by_type.setdefault(r.event_type, set()).add((str(r.concept_code), r.trade_date))

    dates = sorted(fwd["trade_date"].unique())
    n_days = len(dates)
    day_pos = {d: i for i, d in enumerate(dates)}
    base = fwd.reset_index(drop=True)

    results: List[Dict[str, Any]] = []
    for etype in ("E1", "E2", "E3", "E4", "E5", "B0",
                  "B1a", "B1b", "B2", "B3"):
        st_tgt = tuple(ev_target.get(etype, ()))
        hit_pairs = ev_by_type.get(etype, set())
        if not hit_pairs:
            results.append({
                "event_type": etype, "name": etype, "targets": list(st_tgt),
                "episodes": 0, "concepts": 0, "per_day": 0.0,
                "lead_rate": None, "lead_mean": None,
                "same_day_rate": None, "increment_pp": None,
                "control_n": 0, "note": "区间内未触发",
            })
            continue
        ev_df = pd.DataFrame(sorted(hit_pairs), columns=["concept_code", "trade_date"])
        key = pd.MultiIndex.from_frame(ev_df[["concept_code", "trade_date"]])
        base_key = pd.MultiIndex.from_frame(base[["concept_code", "trade_date"]])
        ev_mask = base_key.isin(key)

        # 领先覆盖: 该事件触发后 LEAD_DAYS 内是否进入它的目标档
        lead_hit = 0
        lead_days: List[int] = []
        same_day = 0
        for code, d in hit_pairs:
            try:
                row = hit_lead.loc[(code, d)]
            except KeyError:
                continue
            nxt = row["hit_stage"]
            days_left = row["hit_days"]
            cur_stage = row["stage"]
            if cur_stage in st_tgt:
                same_day += 1
            if nxt is not None and nxt in st_tgt:
                lead_hit += 1
                lead_days.append(int(days_left) if days_left else 0)

        group = base[ev_mask]
        ctrl = base[~ev_mask]
        # 口径与 P2-0 一致: 只统计"当日还不在目标档里"的样本(否则已在档内的会白送命中),
        # 对照组按事件组的当前档位分布加权。
        ctrl_rate = None
        ctrl_n = 0
        if not group.empty and st_tgt:
            group = group[~group["stage"].isin(st_tgt)]
            ctrl = ctrl[~ctrl["stage"].isin(st_tgt)]
            grp_stage = group["stage"].value_counts(normalize=True)
            num = den = 0.0
            n_total = 0
            for st, w in grp_stage.items():
                pool = ctrl[ctrl["stage"] == st]
                n_total += int(len(pool))
                if len(pool) < MIN_CONTROL:
                    continue
                num += float(w) * float(pool["hit_stage"].isin(st_tgt).mean())
                den += float(w)
            ctrl_n = n_total
            if den > 0:
                ctrl_rate = num / den
        grp_hit = group["hit_stage"].isin(st_tgt) if not group.empty else pd.Series(dtype=bool)
        grp_rate = float(grp_hit.mean()) if len(grp_hit) else None
        inc = None
        if grp_rate is not None and ctrl_rate is not None:
            inc = round((grp_rate - ctrl_rate) * 100, 2)

        results.append({
            "event_type": etype,
            "targets": list(st_tgt),
            "episodes": int(len(hit_pairs)),
            "concepts": int(ev_df["concept_code"].nunique()),
            "per_day": round(len(hit_pairs) / max(n_days, 1), 2),
            "lead_rate": round(lead_hit / len(hit_pairs), 4) if hit_pairs else None,
            "lead_mean": round(sum(lead_days) / len(lead_days), 2) if lead_days else None,
            "same_day_rate": round(same_day / len(hit_pairs), 4) if hit_pairs else None,
            "event_hit_rate": None if grp_rate is None else round(grp_rate, 4),
            "control_rate": ctrl_rate,
            "control_n": ctrl_n,
            "increment_pp": inc,
            "hit_5d": round(grp_rate * 100, 2) if grp_rate is not None else None,
            "note": "" if inc is not None else "对照组样本不足",
        })

    return {
        "ok": True,
        "scope": {
            "state_version": ver_st,
            "event_version": ver_ev,
            "window": [start, end],
            "days": n_days,
            "horizon_days": INCREMENT_DAYS,
            "lead_days": LEAD_DAYS,
        },
        "results": results,
    }
