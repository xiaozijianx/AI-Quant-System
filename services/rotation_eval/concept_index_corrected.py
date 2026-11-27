# -*- coding: utf-8 -*-
"""M3.5 修正概念走势: 把 M3 成员置信度接入概念指数的生产计算层.

口径 (L1, 唯一生产口径):
- 成员日收益先减全市场等权收益, 再截断在 ±15%, 只削极端日与 20cm 暴动;
- 以 M3 的 weight = confidence × reliability 加权, 权重取"最近可用周节点", 周内静态;
- 新股上市前 5 个交易日无涨跌幅限制, 不参与指数合成;
- 有效权重和或有效成员数不足时, 该概念当日不可用, 不写行, 不参与排名;
- 首日归一化到 1000, 后续按日收益连续复利.

L2 原始概念指数 concept_daily_full 只保留回滚与对照, 不参与本模块计算。
M3 置信度只用 LOO 等权基准, 不读取本表, 不存在自指循环。
"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd
from psycopg2.extras import execute_values

from services.rotation.rotation_core import execute_query, get_connection
from services.rotation.member_canon import (
    MIN_MEMBERS as CANON_MIN_MEMBERS,
    load_member_sets,
)
from .member_quality import _load_stock_first_dates, _r

INDEX_VERSION = "civ1"      # 修正指数版本, 口径变更时递增
MQ_VERSION = "m3_v1"        # 权重来源的成员质量版本
BASE_LEVEL = 1000.0         # 指数基准点位
WINSOR = 0.15               # 成员超额收益缩尾阈值
IPO_SKIP_DAYS = 5           # 新股上市前 5 个交易日不参与
MIN_MEMBERS = 5             # 概念当日有效成员下限
MIN_MEMBERS_STRICT = CANON_MIN_MEMBERS  # R4.7 civ3 严格口径: 10
MIN_WEIGHT_SUM = 2.0        # 概念当日有效权重和下限
MAX_ABS_RET = 0.5           # 单日收益绝对值上限, 超过视为脏数据
HISTORY_START = "2025-12-24"  # 回填起点: 与严格涨停数据起点对齐


# ============================================================
# 数据加载
# ============================================================

def _load_curated_concepts() -> pd.DataFrame:
    """只取启用的精选概念, 与 M2 排名池保持一致."""
    rows = execute_query(
        """
        SELECT concept_code, concept_name
        FROM concept_meta
        WHERE is_active = TRUE AND is_curated = TRUE
        """
    )
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["concept_code"] = df["concept_code"].astype(str)
    return df


def _load_tags_asof(trade_date: str, concept_codes: set) -> tuple:
    """读取成员快照, 返回 (成员表, 快照日期, 是否回溯).

    优先取不晚于当日的最近一期快照 (point-in-time); 当日之前没有任何快照时,
    用最早一期快照回溯补齐 (仅用于成员快照起点之前的历史, 成分变动很小),
    并用 is_backfilled 标记, 评估时可剔除该段。
    """
    rows = execute_query(
        """
        WITH snap AS (
            SELECT COALESCE(
                (SELECT MAX(trade_date) FROM concept_stock_tag WHERE trade_date <= %s),
                (SELECT MIN(trade_date) FROM concept_stock_tag)
            ) AS snap_date
        )
        SELECT t.concept_code, t.stock_code, snap.snap_date
        FROM concept_stock_tag t, snap
        WHERE t.trade_date = snap.snap_date
        """,
        (trade_date,),
    )
    if not rows:
        return pd.DataFrame(), None, False
    snap_date = str(rows[0]["snap_date"])[:10]
    df = pd.DataFrame.from_records(rows)
    df["concept_code"] = df["concept_code"].astype(str)
    df["stock_code"] = df["stock_code"].astype(str)
    df = df[df["concept_code"].isin(concept_codes)].reset_index(drop=True)
    return df, snap_date, snap_date > trade_date


def _load_prices(start: str, end: str) -> tuple:
    """加载收盘价/成交额/成交量面板, 宽表按股票展开."""
    rows = execute_query(
        """
        SELECT trade_date, stock_code, close_price, amount, volume
        FROM trade_stock_daily
        WHERE trade_date >= %s AND trade_date <= %s
        """,
        (start, end),
    )
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return pd.DataFrame(), pd.DataFrame(), pd.DataFrame()
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["stock_code"] = df["stock_code"].astype(str)
    for c in ["close_price", "amount", "volume"]:
        df[c] = pd.to_numeric(df[c], errors="coerce")
    close = df.pivot(index="trade_date", columns="stock_code", values="close_price").sort_index()
    amount = df.pivot(index="trade_date", columns="stock_code", values="amount").sort_index()
    volume = df.pivot(index="trade_date", columns="stock_code", values="volume").sort_index()
    return close, amount, volume


def _load_weights(start: str, end: str, version: str,
                  min_weight: float = 0.0) -> tuple:
    """加载周节点成员权重, 返回 (节点权重表, 节点概念中位数).

    min_weight > 0 时只保留 weight >= min_weight 的有效成员对;
    min_weight = 0 时沿用原口径 weight > 0。
    """
    rows = execute_query(
        """
        SELECT trade_date, concept_code, stock_code, weight
        FROM concept_member_quality
        WHERE version = %s AND trade_date >= %s AND trade_date <= %s
        """,
        (version, start, end),
    )
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return {}, pd.DataFrame()
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["stock_code"] = df["stock_code"].astype(str)
    df["weight"] = pd.to_numeric(df["weight"], errors="coerce")
    if min_weight > 0:
        df = df[df["weight"].notna() & (df["weight"] >= min_weight)]
    else:
        df = df[df["weight"].notna() & (df["weight"] > 0)]
    med = (df.groupby(["trade_date", "concept_code"])["weight"]
             .median().rename("concept_median").reset_index())
    node_map = {d: g.reset_index(drop=True) for d, g in df.groupby("trade_date")}
    return node_map, med


def _load_limit_up(start: str, end: str) -> Dict[str, set]:
    """严格涨停股票集合, 只用于概念涨停家数统计."""
    rows = execute_query(
        """
        SELECT trade_date, stock_code
        FROM dragon_limit_up_daily
        WHERE trade_date >= %s AND trade_date <= %s
          AND is_strict_limit_up = TRUE
        """,
        (start, end),
    )
    out: Dict[str, set] = {}
    for r in rows:
        d = str(r["trade_date"])[:10]
        out.setdefault(d, set()).add(str(r["stock_code"]))
    return out


def _trading_dates(start: str, end: str) -> List[str]:
    """以个股行情日历为准, 避免成员快照缺日导致整体跳日."""
    rows = execute_query(
        """
        SELECT DISTINCT trade_date
        FROM trade_stock_daily
        WHERE trade_date >= %s AND trade_date <= %s
        ORDER BY trade_date
        """,
        (start, end),
    )
    return [str(r["trade_date"])[:10] for r in rows]


# ============================================================
# 单日合成
# ============================================================

def _daily_frame(
    trade_date: str,
    tags: pd.DataFrame,
    ret: pd.Series,
    amount: pd.Series,
    volume: pd.Series,
    market_ret: float,
    weights: Optional[pd.DataFrame],
    concept_median: Optional[pd.Series],
    eligible: Dict[str, str],
    limit_up: set,
) -> pd.DataFrame:
    """把当日成员收益合成到概念层, 返回每概念一行."""
    if tags.empty:
        return pd.DataFrame()
    df = tags.copy()
    df["ret"] = ret.reindex(df["stock_code"]).to_numpy()
    df["amount"] = amount.reindex(df["stock_code"]).to_numpy()
    df["volume"] = volume.reindex(df["stock_code"]).to_numpy()

    # 权重: 优先取周节点同一成员; 节点无该成员时用该概念当日中位权重; 再退回 1.0
    if weights is not None and not weights.empty:
        w = weights[["concept_code", "stock_code", "weight"]]
        df = df.merge(w, on=["concept_code", "stock_code"], how="left")
        if concept_median is not None and not concept_median.empty:
            df["weight"] = df["weight"].fillna(
                df["concept_code"].map(concept_median))
        df["weight"] = df["weight"].fillna(1.0)
        node_used = True
    else:
        df["weight"] = 1.0
        node_used = False

    elig = df["stock_code"].map(eligible)
    ok_ipo = elig.isna() | (elig <= trade_date)
    ok_ret = df["ret"].notna() & (df["ret"].abs() <= MAX_ABS_RET)
    ok_w = df["weight"] > 0
    df["valid"] = ok_ret & ok_ipo & ok_w
    df["excess"] = np.clip(df["ret"].to_numpy(dtype=float) - market_ret,
                           -WINSOR, WINSOR)
    df["w_valid"] = np.where(df["valid"], df["weight"], np.nan)
    df["amt_valid"] = np.where(df["valid"], df["amount"], np.nan)
    df["vol_valid"] = np.where(df["valid"], df["volume"], np.nan)
    df["exw"] = np.where(df["valid"], df["weight"] * df["excess"], np.nan)
    df["is_up"] = (df["ret"] > 0) & df["valid"]
    df["is_down"] = (df["ret"] < 0) & df["valid"]
    df["is_flat"] = (df["ret"] == 0) & df["valid"]
    df["is_lu"] = df["stock_code"].isin(limit_up) & df["valid"]

    g = df.groupby("concept_code", sort=False)
    agg = pd.DataFrame({
        "stock_count": g["stock_code"].count(),
        "member_used": g["valid"].sum(),
        "weight_sum": g["w_valid"].sum(min_count=1),
        "exw_sum": g["exw"].sum(min_count=1),
        "rise_count": g["is_up"].sum(),
        "fall_count": g["is_down"].sum(),
        "flat_count": g["is_flat"].sum(),
        "limit_up": g["is_lu"].sum(),
        "total_amount": g["amt_valid"].sum(min_count=1),
        "total_volume": g["vol_valid"].sum(min_count=1),
    }).reset_index()

    # 领涨成员: 有效成员中收益最高的一只
    valid = df[df["valid"]]
    if not valid.empty:
        top = (valid.sort_values("ret", ascending=False)
                   .drop_duplicates("concept_code")[["concept_code", "stock_code", "ret"]]
                   .rename(columns={"stock_code": "top_stock", "ret": "top_stock_pct"}))
        agg = agg.merge(top, on="concept_code", how="left")
    else:
        agg["top_stock"] = None
        agg["top_stock_pct"] = None

    with np.errstate(invalid="ignore", divide="ignore"):
        agg["concept_ret"] = market_ret + agg["exw_sum"] / agg["weight_sum"]
    agg["weighted_members"] = agg["member_used"]
    agg["source_node"] = None
    return agg


# ============================================================
# 主构造
# ============================================================

_INSERT_SQL = """
INSERT INTO {table}
    (trade_date, concept_code, concept_name, change_pct, stock_count,
     rise_count, fall_count, flat_count, limit_up, limit_down,
     top_stock, top_stock_pct, open_idx, high_idx, low_idx, close_idx,
     total_volume, total_amount, kline_stock_count, base_date,
     effective_weight, weighted_members, source_node, tag_source_date,
     is_backfilled, is_weight_backfilled, version)
VALUES %s
ON CONFLICT (trade_date, concept_code) DO UPDATE SET
    concept_name = EXCLUDED.concept_name,
    change_pct = EXCLUDED.change_pct,
    stock_count = EXCLUDED.stock_count,
    rise_count = EXCLUDED.rise_count,
    fall_count = EXCLUDED.fall_count,
    flat_count = EXCLUDED.flat_count,
    limit_up = EXCLUDED.limit_up,
    limit_down = EXCLUDED.limit_down,
    top_stock = EXCLUDED.top_stock,
    top_stock_pct = EXCLUDED.top_stock_pct,
    open_idx = EXCLUDED.open_idx,
    high_idx = EXCLUDED.high_idx,
    low_idx = EXCLUDED.low_idx,
    close_idx = EXCLUDED.close_idx,
    total_volume = EXCLUDED.total_volume,
    total_amount = EXCLUDED.total_amount,
    kline_stock_count = EXCLUDED.kline_stock_count,
    base_date = EXCLUDED.base_date,
    effective_weight = EXCLUDED.effective_weight,
    weighted_members = EXCLUDED.weighted_members,
    source_node = EXCLUDED.source_node,
    tag_source_date = EXCLUDED.tag_source_date,
    is_backfilled = EXCLUDED.is_backfilled,
    is_weight_backfilled = EXCLUDED.is_weight_backfilled,
    version = EXCLUDED.version
"""


def _save_rows(rows: List[tuple], table: str) -> None:
    if not rows:
        return
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            execute_values(cur, _INSERT_SQL.format(table=table), rows, page_size=1000)
        conn.commit()
    finally:
        conn.close()


def _recent_node(node_map: Dict[str, pd.DataFrame], nodes: List[str], d: str) -> tuple:
    """取不晚于当日的最新周节点, 保证 point-in-time.

    当日早于首个周节点时, 用最早节点回溯补齐 (前视, 仅用于历史观察),
    由 is_weight_backfilled 标记, 评估时剔除。
    """
    if not nodes:
        return None, False
    latest = None
    for n in nodes:
        if n <= d:
            latest = n
        else:
            break
    if latest is None:
        return nodes[0], True
    return latest, False


def build_corrected_index(
    start: Optional[str] = None,
    end: Optional[str] = None,
    mq_version: str = MQ_VERSION,
    version: str = INDEX_VERSION,
    min_weight: float = 0.0,
    table: str = "concept_daily_corrected",
    dry_run: bool = False,
    strict_members: bool = False,
    min_members: Optional[int] = None,
    base_close: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    """按日构造修正概念指数并落表, 返回构造摘要.

    strict_members=True 时进入 R4.7 civ3 口径: 只使用 m3_v1 且 weight>=0.25
    的有效成员, 缺失权重不补 1.0, 成员数下限默认 10。默认 False 保持原 civ1/civ2 行为。

    base_close 用于增量构建: 传入区间前一交易日各概念的收盘点位, 使首日不再
    重置为 1000, 保证与既有历史连续。为空时保持原行为(首日 1000)。
    """
    t0 = time.time()
    if end is None:
        rows = execute_query("SELECT MAX(trade_date) AS d FROM concept_stock_tag")
        end = str(rows[0]["d"])[:10] if rows and rows[0]["d"] else None
    if start is None:
        # 成员快照起点之前用最早快照回溯补齐, 保证与原始指数有同等长度的历史
        start = HISTORY_START
    if start is None or end is None:
        return {"ok": False, "message": "成员快照为空"}

    dates = _trading_dates(start, end)
    if not dates:
        return {"ok": False, "message": "区间内无成员快照"}

    concepts = _load_curated_concepts()
    if concepts.empty:
        return {"ok": False, "message": "concept_meta 无启用精选概念"}
    names = dict(zip(concepts["concept_code"], concepts["concept_name"]))
    concept_codes = set(names)

    # 多取 45 个自然日, 保证首个交易日有前收盘可算收益
    price_start = str(pd.Timestamp(start) - pd.Timedelta(days=45))[:10]
    close, amount, volume = _load_prices(price_start, end)
    if close.empty:
        return {"ok": False, "message": "trade_stock_daily 无数据"}
    ret = close.pct_change()
    ret = ret.loc[[d for d in ret.index if d <= end]]
    market = ret.mean(axis=1, skipna=True)

    first_dates = _load_stock_first_dates()
    calendar = list(ret.index)
    cal_pos = {d: i for i, d in enumerate(calendar)}
    eligible: Dict[str, str] = {}
    for code, fd in first_dates.items():
        p = cal_pos.get(fd)
        if p is None:
            eligible[code] = "0000-00-00"
            continue
        k = p + IPO_SKIP_DAYS
        eligible[code] = calendar[k] if k < len(calendar) else "9999-12-31"

    node_map, med_df = _load_weights(start, end, mq_version, min_weight)
    nodes = sorted(node_map.keys())
    med_by_node = ({d: g.set_index("concept_code")["concept_median"]
                    for d, g in med_df.groupby("trade_date")}
                   if not med_df.empty else {})
    lu_by_date = _load_limit_up(start, end)
    member_sets = load_member_sets(dates) if strict_members else {}
    min_used = (min_members if min_members is not None
                else (MIN_MEMBERS_STRICT if strict_members else MIN_MEMBERS))

    frames: List[pd.DataFrame] = []
    skipped_dates: List[Dict[str, Any]] = []
    filled_tag_dates: List[Dict[str, Any]] = []
    backfilled_dates: List[str] = []
    node_usage: Dict[str, int] = {}

    for d in dates:
        if d not in ret.index:
            skipped_dates.append({"date": d, "reason": "行情缺失"})
            continue
        if strict_members:
            members = member_sets.get(d)
            if members is None or members.empty:
                skipped_dates.append({"date": d, "reason": "无有效成员"})
                continue
            members = members[members["concept_code"].isin(concept_codes)]
            if members.empty:
                skipped_dates.append({"date": d, "reason": "无精选概念成员"})
                continue
            tags = members[["concept_code", "stock_code"]].copy()
            snap_date = str(members["snapshot_date"].iloc[0])[:10]
            backfilled = bool(members["is_backfilled"].iloc[0])
            wdf = members[["concept_code", "stock_code", "weight"]].copy()
            cm = None
            node = snap_date
            weight_backfilled = backfilled
        else:
            tags, snap_date, backfilled = _load_tags_asof(d, concept_codes)
            if tags.empty:
                skipped_dates.append({"date": d, "reason": "无成员快照"})
                continue
            node, weight_backfilled = _recent_node(node_map, nodes, d)
            wdf = node_map.get(node) if node else None
            cm = med_by_node.get(node) if node else None
        if backfilled:
            backfilled_dates.append(d)
        elif snap_date and snap_date != d:
            filled_tag_dates.append({"date": d, "snapshot": snap_date})
        one = _daily_frame(
            d, tags, ret.loc[d], amount.loc[d], volume.loc[d],
            float(market.get(d, np.nan)), wdf, cm, eligible, lu_by_date.get(d, set()),
        )
        one["trade_date"] = d
        one["tag_source_date"] = snap_date
        one["is_backfilled"] = bool(backfilled)
        one["is_weight_backfilled"] = bool(weight_backfilled)
        if node:
            one["source_node"] = node
            node_usage[node] = node_usage.get(node, 0) + 1
        else:
            one["source_node"] = None
        frames.append(one)

    if not frames:
        return {"ok": False, "message": "逐日合成为空"}
    all_df = pd.concat(frames, ignore_index=True)

    # 有效性与最小阈值
    all_df = all_df[
        (all_df["member_used"] >= min_used)
        & (all_df["weight_sum"] >= MIN_WEIGHT_SUM)
        & all_df["concept_ret"].notna()
    ].copy()
    all_df["concept_name"] = all_df["concept_code"].map(names)
    all_df = all_df.sort_values(["concept_code", "trade_date"])

    # 连续复利, 首日使用 base_close (增量) 或 1000 (全量); open 取前一日收盘
    out: List[Dict[str, Any]] = []
    base_map = base_close or {}
    for code, g in all_df.groupby("concept_code", sort=False):
        g = g.sort_values("trade_date").reset_index(drop=True)
        dates_g = [str(x) for x in g["trade_date"]]
        rets = g["concept_ret"].to_numpy(dtype=float)
        base = float(base_map.get(code, BASE_LEVEL))
        levels = base * np.cumprod(1.0 + rets)
        prev = np.concatenate([[base], levels[:-1]])
        for i, d in enumerate(dates_g):
            close_i = float(levels[i])
            open_i = float(prev[i])
            out.append({
                "trade_date": d,
                "concept_code": code,
                "concept_name": g.loc[i, "concept_name"],
                "change_pct": float(rets[i] * 100.0),
                "stock_count": int(g.loc[i, "stock_count"]),
                "rise_count": int(g.loc[i, "rise_count"]),
                "fall_count": int(g.loc[i, "fall_count"]),
                "flat_count": int(g.loc[i, "flat_count"]),
                "limit_up": int(g.loc[i, "limit_up"]),
                "limit_down": None,
                "top_stock": g.loc[i, "top_stock"],
                "top_stock_pct": (float(g.loc[i, "top_stock_pct"] * 100.0)
                                  if pd.notna(g.loc[i, "top_stock_pct"]) else None),
                "open_idx": round(open_i, 4),
                "high_idx": round(max(open_i, close_i), 4),
                "low_idx": round(min(open_i, close_i), 4),
                "close_idx": round(close_i, 4),
                "total_volume": (int(g.loc[i, "total_volume"])
                                 if pd.notna(g.loc[i, "total_volume"]) else None),
                "total_amount": (float(g.loc[i, "total_amount"])
                                 if pd.notna(g.loc[i, "total_amount"]) else None),
                "kline_stock_count": int(g.loc[i, "member_used"]),
                "base_date": dates_g[0],
                "effective_weight": _r(g.loc[i, "weight_sum"]),
                "weighted_members": int(g.loc[i, "member_used"]),
                "source_node": (str(g.loc[i, "source_node"])
                                if pd.notna(g.loc[i, "source_node"]) else None),
                "tag_source_date": g.loc[i, "tag_source_date"],
                "is_backfilled": bool(g.loc[i, "is_backfilled"]),
                "is_weight_backfilled": bool(g.loc[i, "is_weight_backfilled"]),
                "version": version,
            })

    values = [(
        r["trade_date"], r["concept_code"], r["concept_name"], _r(r["change_pct"]),
        r["stock_count"], r["rise_count"], r["fall_count"], r["flat_count"],
        r["limit_up"], r["limit_down"], r["top_stock"], _r(r["top_stock_pct"], 2),
        r["open_idx"], r["high_idx"], r["low_idx"], r["close_idx"],
        r["total_volume"], r["total_amount"], r["kline_stock_count"], r["base_date"],
        r["effective_weight"], r["weighted_members"], r["source_node"],
        r["tag_source_date"], r["is_backfilled"], r["is_weight_backfilled"], r["version"],
    ) for r in out]

    if not dry_run:
        _save_rows(values, table)

    return {
        "ok": True,
        "version": version,
        "mq_version": mq_version,
        "min_weight": min_weight,
        "strict_members": bool(strict_members),
        "min_members": int(min_used),
        "member_view": ("concept_member_set_v1" if strict_members else "raw_tag"),
        "table": table,
        "start": dates[0],
        "end": dates[-1],
        "dates": len(dates),
        "rows": len(out),
        "concepts": int(all_df["concept_code"].nunique()),
        "skipped_dates": skipped_dates,
        "filled_tag_dates": filled_tag_dates,
        "backfilled_dates": len(backfilled_dates),
        "backfilled_range": ([backfilled_dates[0], backfilled_dates[-1]]
                             if backfilled_dates else None),
        "node_usage": node_usage,
        "dry_run": dry_run,
        "elapsed_sec": round(time.time() - t0, 1),
    }


# ============================================================
# raw vs corrected 对照
# ============================================================

def _load_change(start: str, end: str, table: str) -> pd.DataFrame:
    rows = execute_query(
        f"""
        SELECT trade_date, concept_code, change_pct, close_idx
        FROM {table}
        WHERE trade_date >= %s AND trade_date <= %s
        """,
        (start, end),
    )
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    df["change_pct"] = pd.to_numeric(df["change_pct"], errors="coerce")
    df["close_idx"] = pd.to_numeric(df["close_idx"], errors="coerce")
    return df


def compare_with_raw(start: Optional[str] = None,
                     end: Optional[str] = None) -> Dict[str, Any]:
    """对照 raw 与 corrected 的收益、排名与指数形态, 不写任何生产表."""
    if start is None:
        rows = execute_query("SELECT MIN(trade_date) AS d FROM concept_daily_corrected")
        start = str(rows[0]["d"])[:10] if rows and rows[0]["d"] else None
    if end is None:
        rows = execute_query("SELECT MAX(trade_date) AS d FROM concept_daily_corrected")
        end = str(rows[0]["d"])[:10] if rows and rows[0]["d"] else None
    if start is None or end is None:
        return {"ok": False, "message": "corrected 表为空"}

    cur = _load_change(start, end, "concept_daily_corrected")
    raw = _load_change(start, end, "concept_daily_full")
    if cur.empty or raw.empty:
        return {"ok": False, "message": "对照数据为空"}

    m = cur.merge(raw, on=["trade_date", "concept_code"], suffixes=("_c", "_r"))
    m = m.dropna(subset=["change_pct_c", "change_pct_r"])
    if m.empty:
        return {"ok": False, "message": "无重叠样本"}

    daily_corr = []
    top_overlap = []
    for d, g in m.groupby("trade_date"):
        if len(g) < 10:
            continue
        c = g["change_pct_c"].corr(g["change_pct_r"])
        if pd.notna(c):
            daily_corr.append(float(c))
        k = min(20, len(g))
        t_c = set(g.nlargest(k, "change_pct_c")["concept_code"])
        t_r = set(g.nlargest(k, "change_pct_r")["concept_code"])
        top_overlap.append(len(t_c & t_r) / float(k))

    per_concept = []
    for code, g in m.groupby("concept_code"):
        if len(g) < 20:
            continue
        c = g["change_pct_c"].corr(g["change_pct_r"])
        if pd.notna(c):
            per_concept.append(float(c))

    diff = (m["change_pct_c"] - m["change_pct_r"]).abs()
    level = cur.merge(raw, on=["trade_date", "concept_code"], suffixes=("_c", "_r"))

    return {
        "ok": True,
        "start": start,
        "end": end,
        "pairs": int(len(m)),
        "dates": int(m["trade_date"].nunique()),
        "concepts_corrected": int(cur["concept_code"].nunique()),
        "concepts_raw": int(raw["concept_code"].nunique()),
        "daily_cross_section_corr": {
            "mean": round(float(np.mean(daily_corr)), 4) if daily_corr else None,
            "median": round(float(np.median(daily_corr)), 4) if daily_corr else None,
            "min": round(float(np.min(daily_corr)), 4) if daily_corr else None,
        },
        "per_concept_ts_corr": {
            "mean": round(float(np.mean(per_concept)), 4) if per_concept else None,
            "median": round(float(np.median(per_concept)), 4) if per_concept else None,
            "p10": round(float(np.percentile(per_concept, 10)), 4) if per_concept else None,
            "concepts": len(per_concept),
        },
        "abs_diff_pct": {
            "mean": round(float(diff.mean()), 4),
            "median": round(float(diff.median()), 4),
            "p90": round(float(diff.quantile(0.9)), 4),
            "share_gt_0_5": round(float((diff > 0.5).mean()), 4),
        },
        "top20_overlap": {
            "mean": round(float(np.mean(top_overlap)), 4) if top_overlap else None,
        },
        "notes": [
            "corrected 与 raw 的日收益相关性用于判断替代表达是否可接受。",
            "Top20 重合度按当日涨跌幅排序, 不涉及统一分。",
        ],
    }
