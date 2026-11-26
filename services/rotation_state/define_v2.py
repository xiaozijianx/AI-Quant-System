# -*- coding: utf-8 -*-
"""状态定义 v2 离线试算: 七类状态 + 未判断兜底 + 转移约束.

只读行情与状态特征, 不写任何生产表。用于在冻结定义前验证:
状态占比、未知占比、切换频率、事件覆盖、退潮后续表现。
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from services.rotation.rotation_core import concept_index_table, execute_query
from services.rotation_state.versions import PROD_VERSION
from services.rotation.table_router import rotation_table, state_table

STAGES = ("ice", "ebb", "climax", "advance", "ferment", "diverge", "unknown")

# 文档第 2 节: 只允许这些转移, 其余记未判断
ALLOWED = {
    "ice": {"ferment", "unknown"},
    "ferment": {"advance", "diverge", "unknown"},
    "advance": {"climax", "diverge", "unknown"},
    "climax": {"diverge", "ebb", "unknown"},
    "diverge": {"advance", "climax", "ebb", "unknown"},
    "ebb": {"ice", "ferment", "unknown"},
    "unknown": set(STAGES),
}


def _f(v: Any, default: float = 0.0) -> float:
    try:
        if v is None or (isinstance(v, float) and np.isnan(v)):
            return default
        return float(v)
    except (TypeError, ValueError):
        return default


def _load(start: str, end: str) -> pd.DataFrame:
    rows = execute_query(
        f"""
        SELECT s.trade_date, s.entity_key AS concept_code, s.stage,
               s.limit_up_count, s.new_first_board, s.lianban_count,
               s.highest_board, s.promotion_rate, s.break_count,
               s.break_ratio,
               s.breadth_up_ratio, s.breadth_ma20_ratio, s.sentiment_score,
               s.crowding_pct, s.turnover_pct, s.inputs, r.trend_state
        FROM {state_table()} s
        LEFT JOIN {rotation_table()} r
          ON r.trade_date = s.trade_date AND r.concept_code = s.entity_key
        WHERE s.entity_type = 'concept' AND s.trade_date BETWEEN %s AND %s
        ORDER BY s.entity_key, s.trade_date
        """, (start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    idx = execute_query(
        f"""
        SELECT trade_date, concept_code, close_idx, high_idx
        FROM {concept_index_table()}
        WHERE trade_date BETWEEN %s AND %s
        """, (start, end))
    ix = pd.DataFrame.from_records(idx)
    if not ix.empty:
        ix["trade_date"] = ix["trade_date"].astype(str).str[:10]
        ix["concept_code"] = ix["concept_code"].astype(str)
        df = df.merge(ix, on=["trade_date", "concept_code"], how="left")
    # 数据库 numeric 返回 Decimal, 统一转 float 后再参与计算
    for c in ("limit_up_count", "new_first_board", "lianban_count",
              "highest_board", "promotion_rate", "break_count",
              "break_ratio",
              "breadth_up_ratio", "breadth_ma20_ratio", "sentiment_score",
              "crowding_pct", "close_idx", "high_idx"):
        if c in df.columns:
            df[c] = pd.to_numeric(df[c], errors="coerce")
    return df


def _features(df: pd.DataFrame) -> pd.DataFrame:
    """按概念补 5 日均值、10 日高点回撤、热度/广度环比."""
    df = df.sort_values(["concept_code", "trade_date"]).copy()
    g = df.groupby("concept_code", sort=False)
    df["lu_avg5"] = g["limit_up_count"].transform(
        lambda s: s.shift(1).rolling(5, min_periods=1).mean())
    df["high10"] = g["high_idx"].transform(
        lambda s: s.rolling(10, min_periods=1).max())
    df["dd10"] = np.where(df["high10"] > 0,
                          1.0 - df["close_idx"] / df["high10"], np.nan)
    df["heat"] = df["inputs"].apply(
        lambda x: _f((x or {}).get("heat_pct"), _f(df["sentiment_score"].mean())))
    df["crowd"] = df["inputs"].apply(
        lambda x: _f((x or {}).get("crowding_pct")))
    df["break_pct"] = df["inputs"].apply(
        lambda x: _f((x or {}).get("break_pct")))
    df["heat_prev"] = g["heat"].shift(1)
    df["breadth_prev"] = g["breadth_up_ratio"].shift(1)
    df["heat_peak10"] = g["heat"].transform(
        lambda s: s.rolling(10, min_periods=1).max())
    # 六维证据: 价格位置、5 日速度、加速度; 热度/广度/结构另算
    df["low20"] = g["close_idx"].transform(
        lambda s: s.rolling(20, min_periods=5).min())
    df["high20"] = g["close_idx"].transform(
        lambda s: s.rolling(20, min_periods=5).max())
    span = (df["high20"] - df["low20"]).replace(0, np.nan)
    df["ppos"] = ((df["close_idx"] - df["low20"]) / span).clip(0, 1)
    df["v5"] = g["close_idx"].transform(lambda s: s / s.shift(5) - 1.0)
    df["v5_prev"] = g["v5"].shift(3)
    df["accel"] = df["v5"] - df["v5_prev"]
    # 平滑速度: 3 日均值, 用于判断趋势方向, 避免单日毛刺改变主升
    df["v5_s"] = g["v5"].transform(lambda s: s.rolling(3, min_periods=1).mean())
    df["v5_s_prev"] = g["v5_s"].shift(3)
    df["accel_s"] = df["v5_s"] - df["v5_s_prev"]
    # 热度 v2: 去掉涨停结构, 改用价格速度 + 广度 + 换手率
    df["turn"] = df["turnover_pct"]
    df["turn_rank"] = df.groupby("trade_date")["turn"].rank(pct=True)
    df["v5_rank"] = df.groupby("trade_date")["v5"].rank(pct=True)
    df["heat_v2"] = (0.40 * df["v5_rank"].fillna(0.5)
                     + 0.30 * df["breadth_up_ratio"].fillna(0.5)
                     + 0.30 * df["turn_rank"].fillna(0.5))
    df["heat_v2_prev"] = g["heat_v2"].shift(1)
    # 活跃度: 20 日内至少 5 天换手率 >= 2.5% 或 5 日波动 >= 3%
    # 注意 turnover_pct 是百分数 (2.34 表示 2.34%), 不是小数
    df["active_day"] = ((df["turn"] >= 2.5) | (df["v5"].abs() >= 0.03)).astype(int)
    df["active_20"] = (df.groupby("concept_code", sort=False)["active_day"]
                       .transform(lambda s: s.rolling(20, min_periods=5).sum()) >= 5)
    return df


def _classify(x: pd.Series) -> str:
    """单日原始判定, 不含确认与转移约束."""
    lu = _f(x.get("limit_up_count"))
    hb = _f(x.get("highest_board"))
    heat = _f(x.get("heat"))
    breadth = _f(x.get("breadth_up_ratio"))
    crowd = _f(x.get("crowd"))
    brk = _f(x.get("break_pct"))
    pr = x.get("promotion_rate")
    pr = None if pr is None or (isinstance(pr, float) and np.isnan(pr)) else float(pr)
    lu_avg5 = _f(x.get("lu_avg5"))
    dd = _f(x.get("dd10"), 0.0)
    trend = str(x.get("trend_state") or "")
    up = trend in ("leading", "improving")
    heat_drop = _f(x.get("heat_peak10")) - heat
    heat_prev = _f(x.get("heat_prev"), heat)
    breadth_prev = _f(x.get("breadth_prev"), breadth)

    # 活跃度前置: 沉寂概念不参与生命周期, 直接归冰点
    if not bool(x.get("active_20", True)):
        return "ice"

    # 热度 v2 (不含涨停结构) + 价格速度/位置/加速度 + 广度
    heat2 = _f(x.get("heat_v2"), 0.5)
    heat2_prev = _f(x.get("heat_v2_prev"), heat2)
    ppos = _f(x.get("ppos"), 0.5)
    v5 = _f(x.get("v5"), 0.0)
    v5_prev = _f(x.get("v5_prev"), 0.0)
    accel = _f(x.get("accel"), 0.0)
    turn_rank = _f(x.get("turn_rank"), 0.5)
    heat_up = heat2 > heat2_prev
    heat_down = heat2 < heat2_prev
    v5_s = _f(x.get("v5_s"), v5)
    v5_s_prev = _f(x.get("v5_s_prev"), v5_prev)
    accel_s = _f(x.get("accel_s"), accel)
    # 分歧的独立信号: 趋势走平且涨不动, 或放量下跌; 不要求前面一定是主升。
    # 趋势明显向上时的单日回调仍归主升, 由平滑速度保护。
    stall = ((v5_s <= 0.02 and abs(v5) <= 0.03)
             or (v5 < 0 and turn_rank >= 0.60))

    # 退潮: 平滑速度明确向下 + 热度回落 + 加速度转负 + 广度或回撤走弱
    ebb = sum([v5_s < -0.015, heat_down, accel_s < 0,
               breadth < 0.45 or dd > 0.10])
    # 冰点: 自身低位 + 热度低 + 广度低 + 换手低 + 不涨不跌
    ice = sum([ppos < 0.25, heat2 < 0.35, breadth < 0.35, turn_rank < 0.35,
               abs(v5) <= 0.03])
    # 高潮是加速期: 还在加速上涨 + 接近 20 日最高 + 热度极值 + 换手放大 + 拥挤
    climax = sum([v5_s > 0.02, ppos >= 0.85, heat2 >= 0.75,
                  turn_rank >= 0.75, crowd >= 0.65])
    # 主升: 平滑速度持续为正 + 广度或涨停扩散 + 热度在中位以上
    adv = sum([v5_s > 0.01, v5_s_prev >= 0, breadth >= 0.45 or lu >= 2,
               heat2 >= 0.45])
    # 发酵: 速度转正或涨停扩散 + 热度回升, 3 项中 2 项
    ferment = sum([v5 > 0, v5_prev <= 0 or lu > lu_avg5, heat_up])
    # 分歧: 中高位 + 热度回落 + 加速度转负 + 广度尚可 + 上涨停滞/放量下跌
    div = sum([heat_down, accel < 0, breadth >= 0.40, stall, ppos >= 0.40])

    # 退潮要求不在低位 + 广度或回撤明确走弱, 避免把低位阴跌算成退潮
    if ebb >= 3 and (breadth < 0.45 or dd > 0.10) and ppos >= 0.25:
        return "ebb"
    # 冰点必须是自身低位; 中位清淡不算冰点
    if ice >= 3 and ppos < 0.35:
        return "ice"
    if climax >= 4:
        return "climax"
    # 分歧优先于主升, 但趋势明确向上时留给主升
    if div >= 3 and ppos >= 0.40 and v5 > -0.04 and v5_s <= 0.01:
        return "diverge"
    if adv >= 3:
        return "advance"
    # 发酵必须当天在涨 (v5>0), 且位置在低位; 否则只是"曾经转正"
    if v5 > 0 and ferment >= 2 and ppos < 0.40:
        return "ferment"
    if div >= 3:
        return "diverge"
    return "unknown"


def _confirm_detail(raw: List[str], start_stage: str):
    """2 日确认; 同时返回原始阶段与待确认阶段, 供页面显示"确认中"."""
    out: List[str] = []
    pending_out: List[Optional[str]] = []
    cur = start_stage if start_stage in STAGES else "unknown"
    pending = None
    for stage in raw:
        if stage == cur:
            out.append(cur)
            pending_out.append(None)
            pending = None
            continue
        if pending == stage:
            cur = stage
            out.append(cur)
            pending_out.append(None)
            pending = None
            continue
        pending = stage
        out.append(cur)
        pending_out.append(pending)
    return out, pending_out


def _confirm(raw: List[str], start_stage: str) -> List[str]:
    """2 日确认 + 转移合法性; 不合法转移记未判断."""
    return _confirm_detail(raw, start_stage)[0]


EVIDENCE_COLS = ("v5", "v5_s", "accel", "accel_s", "breadth_up_ratio",
                 "breadth_prev", "heat_v2", "heat_v2_prev", "turn_rank",
                 "crowd", "ppos", "lu", "lu_avg5")


def persist_state(start: str, end: str, version: str = None,
                  table: str = "trade_rotation_state_stage_v2") -> Dict[str, Any]:
    """把 state_v2 全量结果写入并行表; 不改动生产表 v3."""
    from pathlib import Path

    from psycopg2.extras import Json, execute_values

    from services.rotation.rotation_core import get_connection

    df = _features(_load(start, end))
    if df.empty:
        return {"ok": False, "message": "区间无状态数据"}
    version = version or PROD_VERSION
    label = _stage_series(df)
    df = df.merge(
        label[["trade_date", "concept_code", "stage_raw",
               "stage_pending", "stage_v2"]],
        on=["trade_date", "concept_code"], how="left")
    df = df.sort_values(["concept_code", "trade_date"]).reset_index(drop=True)
    # 连续同状态计数: 阶段天数
    flag = df.groupby("concept_code", sort=False)["stage_v2"].transform(
        lambda s: (s != s.shift()).cumsum())
    df["stage_days"] = df.groupby(
        ["concept_code", flag], sort=False).cumcount() + 1

    names = execute_query(
        f"""
        SELECT trade_date::text AS d, entity_key, entity_name
        FROM {state_table()}
        WHERE entity_type = 'concept' AND trade_date BETWEEN %s AND %s
        """, (start, end))
    name_map = {(str(n["entity_key"]), str(n["d"])[:10]): n["entity_name"]
                for n in names}

    base = Path(__file__).resolve().parent.parent.parent / "scripts" / "sql"
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute((base / "rotation_state_stage_v2_schema.sql").read_text(
                encoding="utf-8"))
            cur.execute(
                f"DELETE FROM {table} WHERE state_version = %s "
                "AND trade_date BETWEEN %s AND %s", (version, start, end))
            params = []
            for r in df.itertuples():
                ev = {}
                for col in EVIDENCE_COLS:
                    val = getattr(r, col, None)
                    if val is None or (isinstance(val, float) and np.isnan(val)):
                        continue
                    ev[col] = round(float(val), 4)
                pending = getattr(r, "stage_pending", None)
                if pending is None or (isinstance(pending, float) and np.isnan(pending)):
                    pending = None
                params.append((
                    r.trade_date, "concept", r.concept_code,
                    name_map.get((str(r.concept_code), str(r.trade_date)[:10])),
                    version, r.stage_v2, getattr(r, "stage_raw", None),
                    pending,
                    int(r.stage_days), Json(ev),
                ))
            if params:
                execute_values(cur, f"""
                    INSERT INTO {table}
                    (trade_date, entity_type, entity_key, entity_name,
                     state_version, stage, stage_raw, stage_pending,
                     stage_days, evidence)
                    VALUES %s
                    ON CONFLICT (trade_date, entity_type, entity_key,
                                 state_version)
                    DO UPDATE SET stage = EXCLUDED.stage,
                                  stage_raw = EXCLUDED.stage_raw,
                                  stage_pending = EXCLUDED.stage_pending,
                                  stage_days = EXCLUDED.stage_days,
                                  evidence = EXCLUDED.evidence,
                                  updated_at = NOW()
                """, params, page_size=2000)
        conn.commit()
    finally:
        conn.close()
    dist = df["stage_v2"].value_counts().to_dict()
    return {"ok": True, "version": version, "start": start, "end": end,
            "rows": len(df), "dates": int(df["trade_date"].nunique()),
            "distribution": {k: int(v) for k, v in dist.items()}}


def _stage_series(df: pd.DataFrame, start_stage: str = "unknown") -> pd.DataFrame:
    rows = []
    for code, g in df.groupby("concept_code", sort=False):
        g = g.sort_values("trade_date")
        raw = [_classify(r) for _, r in g.iterrows()]
        confirmed, pending = _confirm_detail(raw, start_stage)
        part = g[["trade_date", "concept_code"]].copy()
        part["stage_raw"] = raw
        part["stage_pending"] = pending
        part["stage_v2"] = confirmed
        rows.append(part)
    return pd.concat(rows, ignore_index=True) if rows else pd.DataFrame()


def _event_coverage(dates: pd.DataFrame, start: str, end: str) -> Dict[str, Any]:
    """状态迁移日是否有对应族事件 (当天或前 3 日)."""
    ev = execute_query(
        """
        SELECT trade_date, concept_code, event_type
        FROM rotation_event_label
        WHERE event_version = 'evt_v5' AND trade_date BETWEEN %s AND %s
        """, (start, end))
    em = pd.DataFrame.from_records(ev)
    if em.empty:
        return {"moves": 0, "covered": 0, "rate": None}
    em["trade_date"] = em["trade_date"].astype(str).str[:10]
    em["concept_code"] = em["concept_code"].astype(str)
    em["family"] = np.where(em["event_type"].str.startswith("E"), "start", "ebb")
    by_code = {c: g for c, g in em.groupby("concept_code")}
    all_dates = sorted(dates["trade_date"].unique())
    pos = {d: i for i, d in enumerate(all_dates)}
    moves = covered = 0
    for code, g in dates.groupby("concept_code", sort=False):
        g = g.sort_values("trade_date")
        prev = None
        for _, r in g.iterrows():
            cur = r["stage_v2"]
            if prev is not None and cur != prev and cur != "unknown":
                moves += 1
                fam = "ebb" if cur == "ebb" else "start"
                evg = by_code.get(str(code))
                if evg is not None:
                    i = pos.get(r["trade_date"], 0)
                    lo = all_dates[max(0, i - 3)]
                    hit = evg[(evg["family"] == fam)
                              & (evg["trade_date"] >= lo)
                              & (evg["trade_date"] <= r["trade_date"])]
                    if len(hit):
                        covered += 1
            prev = cur
    return {"moves": moves, "covered": covered,
            "rate": None if not moves else round(covered / moves, 4)}


def _ebb_follow(df: pd.DataFrame, label: pd.DataFrame,
                horizon: int = 10) -> Dict[str, Any]:
    """新退潮样本未来 10 日继续弱 (仍在退潮或指数跌幅 >5%) 的比例."""
    merged = df.merge(label[["trade_date", "concept_code", "stage_v2"]],
                      on=["trade_date", "concept_code"], how="left")
    merged = merged.sort_values(["concept_code", "trade_date"])
    hit = total = 0
    for code, g in merged.groupby("concept_code", sort=False):
        g = g.reset_index(drop=True)
        for i, r in g.iterrows():
            if r["stage_v2"] != "ebb":
                continue
            prev = g.iloc[i - 1]["stage_v2"] if i > 0 else None
            if prev == "ebb":
                continue
            total += 1
            fut = g.iloc[i + 1:i + 1 + horizon]
            if fut.empty:
                continue
            still = (fut["stage_v2"] == "ebb").any()
            base = _f(r.get("close_idx"))
            drop = bool(base > 0 and (fut["close_idx"].min() / base - 1.0) <= -0.05)
            if still or drop:
                hit += 1
    return {"entries": total, "weak": hit,
            "rate": None if not total else round(hit / total, 4)}


def validate(start: str, end: str,
             horizons: tuple = (5, 10)) -> Dict[str, Any]:
    """按状态分组验收: 内部特征一致性 + 后续收益区分度.

    只做评估, 不写生产表。收益仅用于检验状态划分是否有信息量,
    不作为状态的预测目标。
    """
    df = _features(_load(start, end))
    if df.empty:
        return {"ok": False, "message": "区间无状态数据"}
    label = _stage_series(df)
    df = df.merge(
        label[["trade_date", "concept_code", "stage_raw",
               "stage_pending", "stage_v2"]],
        on=["trade_date", "concept_code"], how="left")
    df = df.sort_values(["concept_code", "trade_date"])
    g = df.groupby("concept_code", sort=False)
    for h in horizons:
        df[f"fwd{h}"] = g["close_idx"].transform(
            lambda s: s.shift(-h) / s - 1.0)
    out: Dict[str, Any] = {}
    for stage in STAGES:
        sub = df[df["stage_v2"] == stage]
        if sub.empty:
            out[stage] = {"n": 0}
            continue
        row: Dict[str, Any] = {
            "n": int(len(sub)),
            "heat": round(float(sub["heat_v2"].mean()), 3),
            "breadth": round(float(sub["breadth_up_ratio"].mean()), 3),
            "turn": round(float(sub["turn_rank"].mean()), 3),
            "speed": round(float(sub["v5_s"].mean()), 4),
            "ppos": round(float(sub["ppos"].mean()), 3),
        }
        for h in horizons:
            s = sub[f"fwd{h}"].dropna()
            row[f"fwd{h}"] = None if s.empty else round(float(s.mean()), 4)
            row[f"win{h}"] = None if s.empty else round(float((s > 0).mean()), 3)
        out[stage] = row
    return {"ok": True, "start": start, "end": end, "stages": out}


def _classify_speed(x: pd.Series) -> str:
    """简化版: 只用平滑速度 + 平滑加速度."""
    v = _f(x.get("v5_s"), 0.0)
    a = _f(x.get("accel_s"), 0.0)
    vp = _f(x.get("v5_s_prev"), 0.0)
    if v < -0.02 and a < 0:
        return "ebb"
    if v < 0 and abs(v) <= 0.01:
        return "ice"
    if v > 0.04 and a < 0:
        return "climax"
    if v > 0 and vp <= 0:
        return "ferment"
    if v > 0:
        return "advance"
    if abs(v) < 0.02 and a < 0:
        return "diverge"
    return "unknown"


def _classify_breadth(x: pd.Series) -> str:
    """简化版: 只用广度及其变化."""
    b = _f(x.get("breadth_up_ratio"), 0.5)
    bp = _f(x.get("breadth_prev"), b)
    if b < 0.30:
        return "ice"
    if b < 0.45 and b < bp:
        return "ebb"
    if b >= 0.65:
        return "climax"
    if b >= 0.50 and b > bp:
        return "advance"
    if b < 0.45 and b > bp:
        return "ferment"
    if b < 0.55 and b <= bp:
        return "diverge"
    return "unknown"


def compare_simplified(start: str, end: str,
                       horizon: int = 5) -> Dict[str, Any]:
    """对比三套规则: 综合 / 速度+加速度 / 只用广度.

    指标: 未判断比例、状态间收益标准差 (区分度)、状态内收益标准差 (纯度)、
    平均切换次数。只做评估, 不写生产表。
    """
    df = _features(_load(start, end))
    if df.empty:
        return {"ok": False, "message": "区间无状态数据"}
    df = df.sort_values(["concept_code", "trade_date"]).reset_index(drop=True)
    g = df.groupby("concept_code", sort=False)
    df["fwd"] = g["close_idx"].transform(
        lambda s: s.shift(-horizon) / s - 1.0)

    def _labels(fn) -> pd.Series:
        out = pd.Series(index=df.index, dtype=object)
        for _, gg in df.groupby("concept_code", sort=False):
            raw = [fn(df.loc[i]) for i in gg.index]
            conf = _confirm(raw, "unknown")
            out.loc[gg.index] = conf
        return out

    def _eval(name: str, labels: pd.Series) -> Dict[str, Any]:
        sub = df.assign(stage=labels).dropna(subset=["fwd"])
        unknown = float((sub["stage"] == "unknown").mean())
        means = sub.groupby("stage")["fwd"].mean().dropna()
        within = float(sub.groupby("stage")["fwd"].std().mean())
        switches = []
        for _, gg in sub.groupby("concept_code", sort=False):
            s = gg["stage"].tolist()
            switches.append(sum(1 for a, b in zip(s, s[1:]) if a != b))
        return {
            "name": name,
            "unknown": round(unknown, 4),
            "between_std": round(float(means.std()), 5),
            "within_std": round(within, 5),
            "switch_mean": round(float(np.mean(switches)), 2)
            if switches else None,
            "stages": {k: round(float(v), 4) for k, v in means.items()},
        }

    labels_full = _labels(lambda r: _classify(r))
    labels_speed = _labels(_classify_speed)
    labels_breadth = _labels(_classify_breadth)
    return {
        "ok": True, "start": start, "end": end, "horizon": horizon,
        "rows": [
            _eval("综合 (当前)", labels_full),
            _eval("速度+加速度", labels_speed),
            _eval("只用广度", labels_breadth),
        ],
    }


def preview(start: str, end: str) -> Dict[str, Any]:
    """跑一段区间的定义试算, 返回四个核心指标."""
    df = _load(start, end)
    if df.empty:
        return {"ok": False, "message": "区间无状态数据"}
    df = _features(df)
    label = _stage_series(df)
    dist = label["stage_v2"].value_counts(normalize=True).round(4).to_dict()
    # 每个概念 30 日内的切换次数, 取中位数
    switches = []
    for _, g in label.sort_values("trade_date").groupby("concept_code"):
        s = g["stage_v2"].tolist()
        switches.append(sum(1 for a, b in zip(s, s[1:]) if a != b))
    cov = _event_coverage(label, start, end)
    ebb = _ebb_follow(df, label)
    return {
        "ok": True, "start": start, "end": end,
        "days": int(label["trade_date"].nunique()),
        "concepts": int(label["concept_code"].nunique()),
        "distribution": {k: dist.get(k, 0.0) for k in STAGES},
        "switch_median": float(np.median(switches)) if switches else None,
        "event": cov,
        "ebb_follow": ebb,
    }
