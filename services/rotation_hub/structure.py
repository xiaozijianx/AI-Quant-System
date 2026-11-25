# -*- coding: utf-8 -*-
"""Q5b 涨停结构重建: 按 E(t) 统一口径重算每日 lu/nf/lb/hb.

背景: 状态表 v3 的涨停结构字段沿用旧成员基, 且严格涨停明细
(dragon_limit_up_daily.is_strict_limit_up) 只有 139 个交易日有值,
另外 55 个交易日虽有限涨停列表却全部未判定, 导致 Q5b 长期不可用。

口径:
- 成员一律取 E(t) (concept_member_set_v1, weight >= 0.25, 成员数 >= 10);
- 封板集合取 dragon_limit_attempt_daily 的收盘封板 (sealed),
  并剔除 pct_band = 5 的 ST 旧口径行: 上游严格涨停把 ST 按 10% 处理,
  保留 5% 会让同一段历史出现两套涨跌停幅度;
- 连板天数用逐日累计的连续封板天数, 停牌/未触板即断开;
- 只对 attempt 表有数据的交易日产出结构行, 缺数据日不写零, 避免把缺数当休眠。

本模块只产出结构表, 不改状态表; Q5b/Q5c 通过本表取结构。
"""
from __future__ import annotations

from datetime import date as _date, timedelta
from typing import Any, Dict, Iterable, List, Optional

import pandas as pd
from psycopg2.extras import execute_values

from services.rotation.member_canon import load_member_sets
from services.rotation.rotation_core import execute_query, get_connection
from services.rotation.table_router import state_table

TABLE = "rotation_structure_daily"
ATTEMPT_START = "2025-01-02"
ST_BAND = 5


def ensure_table() -> None:
    """建结构表, 幂等."""
    sql = f"""
    CREATE TABLE IF NOT EXISTS {TABLE} (
        trade_date date NOT NULL,
        concept_code varchar(64) NOT NULL,
        limit_up_count integer NOT NULL DEFAULT 0,
        new_first_board integer NOT NULL DEFAULT 0,
        lianban_count integer NOT NULL DEFAULT 0,
        highest_board integer NOT NULL DEFAULT 0,
        prev_limit_up_count integer NOT NULL DEFAULT 0,
        member_count integer,
        source varchar(16) NOT NULL DEFAULT 'attempt_sealed',
        updated_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (trade_date, concept_code)
    )
    """
    idx = (f"CREATE INDEX IF NOT EXISTS idx_{TABLE}_date "
           f"ON {TABLE} (trade_date)")
    alters = [
        f"ALTER TABLE {TABLE} ADD COLUMN IF NOT EXISTS promotion_rate numeric(8,6)",
        f"ALTER TABLE {TABLE} ADD COLUMN IF NOT EXISTS break_count integer NOT NULL DEFAULT 0",
        f"ALTER TABLE {TABLE} ADD COLUMN IF NOT EXISTS leader_code varchar(16)",
        f"ALTER TABLE {TABLE} ADD COLUMN IF NOT EXISTS leader_name varchar(64)",
        f"ALTER TABLE {TABLE} ADD COLUMN IF NOT EXISTS leader_board integer NOT NULL DEFAULT 0",
    ]
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(sql)
            cur.execute(idx)
            for stmt in alters:
                cur.execute(stmt)
        conn.commit()
    finally:
        conn.close()


def covered(date: str) -> bool:
    """当日结构是否可用; 缺数据日不判档."""
    rows = execute_query(
        f"SELECT EXISTS(SELECT 1 FROM {TABLE} WHERE trade_date = %s) AS ok",
        (date,))
    return bool(rows and rows[0]["ok"])


def load_day(date: str) -> Dict[str, Dict[str, Any]]:
    """读取某日结构, 返回 {concept_code: {lu/nf/lb/hb/prev_lu/...}}."""
    rows = execute_query(
        f"""
        SELECT concept_code, limit_up_count, new_first_board,
               lianban_count, highest_board, prev_limit_up_count,
               promotion_rate, break_count, leader_code, leader_name,
               leader_board
        FROM {TABLE} WHERE trade_date = %s
        """, (date,))
    out: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        out[str(r["concept_code"])] = {
            "limit_up_count": int(r["limit_up_count"] or 0),
            "new_first_board": int(r["new_first_board"] or 0),
            "lianban_count": int(r["lianban_count"] or 0),
            "highest_board": int(r["highest_board"] or 0),
            "prev_limit_up_count": int(r["prev_limit_up_count"] or 0),
            "promotion_rate": (None if r["promotion_rate"] is None
                               else float(r["promotion_rate"])),
            "break_count": int(r["break_count"] or 0),
            "leader_code": r["leader_code"],
            "leader_name": r["leader_name"],
            "leader_board": int(r["leader_board"] or 0),
        }
    return out


def load_panel(start: str, end: str) -> pd.DataFrame:
    """读取区间结构面板, 供 Q5c 历史校准与页面矩阵使用."""
    rows = execute_query(
        f"""
        SELECT trade_date::text AS trade_date, concept_code,
               limit_up_count, new_first_board, lianban_count,
               highest_board, prev_limit_up_count,
               promotion_rate, break_count, leader_name, leader_board
        FROM {TABLE} WHERE trade_date BETWEEN %s AND %s
        """, (start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["concept_code"] = df["concept_code"].astype(str)
    for c in ("limit_up_count", "new_first_board", "lianban_count",
              "highest_board", "prev_limit_up_count", "break_count",
              "leader_board"):
        df[c] = pd.to_numeric(df[c], errors="coerce").fillna(0).astype(int)
    df["promotion_rate"] = pd.to_numeric(df["promotion_rate"], errors="coerce")
    return df


def load_series(concept_code: str, start: str, end: str) -> pd.DataFrame:
    """读取单概念区间结构, 供概念详情轨道与图表使用."""
    rows = execute_query(
        f"""
        SELECT trade_date::text AS trade_date, limit_up_count,
               new_first_board, lianban_count, highest_board,
               promotion_rate, break_count, leader_name, leader_board
        FROM {TABLE}
        WHERE concept_code = %s AND trade_date BETWEEN %s AND %s
        ORDER BY trade_date
        """, (concept_code, start, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    for c in ("limit_up_count", "new_first_board", "lianban_count",
              "highest_board", "break_count", "leader_board"):
        df[c] = pd.to_numeric(df[c], errors="coerce").fillna(0).astype(int)
    df["promotion_rate"] = pd.to_numeric(df["promotion_rate"], errors="coerce")
    return df


def _trade_dates(start: str, end: str) -> List[str]:
    """区间内的概念交易日."""
    rows = execute_query(
        f"""
        SELECT DISTINCT trade_date::text AS d FROM {state_table()}
        WHERE entity_type = 'concept' AND trade_date BETWEEN %s AND %s
        ORDER BY d
        """, (start, end))
    return [str(r["d"])[:10] for r in rows]


def _prev_date(date: str) -> Optional[str]:
    rows = execute_query(
        f"""
        SELECT MAX(trade_date)::text AS d FROM {state_table()}
        WHERE entity_type = 'concept' AND trade_date < %s
        """, (date,))
    return str(rows[0]["d"])[:10] if rows and rows[0]["d"] else None


def _load_sealed(end: str) -> pd.DataFrame:
    """封板长表: 只取收盘封板且非 ST 5% 口径的行, 带成交额供龙头排序."""
    rows = execute_query(
        f"""
        SELECT a.trade_date::text AS trade_date, a.stock_code,
               t.amount::float8 AS amount
        FROM dragon_limit_attempt_daily a
        LEFT JOIN trade_stock_daily t
               ON t.stock_code = a.stock_code AND t.trade_date = a.trade_date
        WHERE a.sealed IS TRUE AND a.pct_band <> %s
          AND a.trade_date BETWEEN %s AND %s
        """, (ST_BAND, ATTEMPT_START, end))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return df
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["stock_code"] = df["stock_code"].astype(str)
    df["amount"] = pd.to_numeric(df["amount"], errors="coerce").fillna(0.0)
    df["sealed"] = True
    return df


def _attempt_dates(start: str, end: str) -> set:
    """attempt 表实际有数据的交易日."""
    rows = execute_query(
        """
        SELECT DISTINCT trade_date::text AS d FROM dragon_limit_attempt_daily
        WHERE trade_date BETWEEN %s AND %s
        """, (start, end))
    return {str(r["d"])[:10] for r in rows}


def market_day(date: str) -> Dict[str, Any]:
    """市场级涨停结构 (全 A 股收盘封板口径), 供概念轮动页头部使用.

    上游严格明细缺判定的日期, 这里仍能给出涨停家数/最高板/连板/晋级率/断板。
    """
    day = _date.fromisoformat(str(date)[:10])
    start = (day - timedelta(days=45)).isoformat()
    rows = execute_query(
        """
        SELECT trade_date::text AS trade_date, stock_code
        FROM dragon_limit_attempt_daily
        WHERE sealed IS TRUE AND pct_band <> %s
          AND trade_date BETWEEN %s AND %s
        """, (ST_BAND, start, str(date)[:10]))
    df = pd.DataFrame.from_records(rows)
    if df.empty:
        return {}
    df["trade_date"] = df["trade_date"].astype(str).str[:10]
    df["stock_code"] = df["stock_code"].astype(str)
    df["sealed"] = True
    piv, prev, streak = _streak_frames(df)
    dates = list(piv.columns)
    key = str(date)[:10]
    if key not in dates:
        return {}
    idx = dates.index(key)
    today = piv[key]
    run = streak[key]
    total = int(today.sum())
    highest = int(run[today].max()) if total else 0
    lianban = int((today & (run >= 2)).sum())
    prev_key = dates[idx - 1] if idx > 0 else None
    prev_total = int(prev[key].sum()) if prev_key else 0
    promotion = round(lianban / prev_total, 4) if prev_total else None
    breaks = (int((prev[key] & (streak[prev_key] >= 3) & ~today).sum())
              if prev_key else 0)
    return {
        "trade_date": key,
        "prev_date": prev_key,
        "total_limit_up": total,
        "highest_board": highest,
        "lianban_count": lianban,
        "prev_limit_up": prev_total,
        "promotion_rate": promotion,
        "break_count": breaks,
    }


def _streak_frames(sealed: pd.DataFrame):
    """逐日连续封板天数与昨日封板状态."""
    piv = sealed.pivot_table(index="stock_code", columns="trade_date",
                             values="sealed", aggfunc="max")
    piv = piv.fillna(False).astype(bool)
    run = pd.Series(0, index=piv.index, dtype="int64")
    last = pd.Series(False, index=piv.index)
    streak: Dict[str, pd.Series] = {}
    prev: Dict[str, pd.Series] = {}
    for d in piv.columns:
        run = (run + 1).where(piv[d], 0)
        streak[d] = run.copy()
        prev[d] = last
        last = piv[d]
    return piv, prev, streak


def _day_rows(date: str, members: pd.DataFrame,
              piv: pd.DataFrame, prev: Dict[str, pd.Series],
              streak: Dict[str, pd.Series],
              prev_date: Optional[str], amounts: pd.Series,
              names: Dict[str, str]) -> pd.DataFrame:
    """单日按概念聚合涨停结构 (含晋级率/断板/龙头)."""
    m = members[["concept_code", "stock_code"]].drop_duplicates().copy()
    sealed = piv[date] if date in piv.columns else pd.Series(
        False, index=piv.index)
    m["sealed"] = m["stock_code"].map(sealed).fillna(False).astype(bool)
    m["prev"] = m["stock_code"].map(prev[date]).fillna(False).astype(bool) \
        if date in prev else False
    m["consec"] = m["stock_code"].map(streak[date]).fillna(0).astype(int) \
        if date in streak else 0
    m["prev_consec"] = (m["stock_code"]
                        .map(streak[prev_date]).fillna(0).astype(int)
                        if prev_date and prev_date in streak else 0)
    concepts = m["concept_code"].drop_duplicates()
    g = m.groupby("concept_code", sort=False)
    lu = g["sealed"].sum().reindex(concepts, fill_value=0).astype(int)
    nf = (m[m["sealed"] & ~m["prev"]].groupby("concept_code").size()
          .reindex(concepts, fill_value=0).astype(int))
    lb = (m[m["sealed"] & (m["consec"] >= 2)].groupby("concept_code").size()
          .reindex(concepts, fill_value=0).astype(int))
    hb = (m[m["sealed"]].groupby("concept_code")["consec"].max()
          .reindex(concepts, fill_value=0).fillna(0).astype(int))
    count = g["stock_code"].nunique().reindex(concepts, fill_value=0).astype(int)
    # 晋级率 = 昨日封板今日继续封板 / 昨日封板; 断板 = 昨日 3 板及以上今日未封
    prev_cnt = (m[m["prev"]].groupby("concept_code").size()
                .reindex(concepts, fill_value=0))
    keep_cnt = (m[m["sealed"] & m["prev"]].groupby("concept_code").size()
                .reindex(concepts, fill_value=0))
    promotion = (keep_cnt / prev_cnt.where(prev_cnt > 0)).astype(float)
    brk = (m[m["prev"] & (m["prev_consec"] >= 3) & ~m["sealed"]]
           .groupby("concept_code").size()
           .reindex(concepts, fill_value=0).astype(int))
    # 龙头 = 当日封板中板数最高者, 同板按成交额、代码排序
    sm = m[m["sealed"]].copy()
    sm["amount"] = sm["stock_code"].map(amounts).fillna(0.0)
    sm = sm.sort_values(["concept_code", "consec", "amount", "stock_code"])
    lead = sm.groupby("concept_code").tail(1).set_index("concept_code")
    leader_code = lead["stock_code"].reindex(concepts)
    leader_board = (lead["consec"].reindex(concepts).fillna(0).astype(int))
    leader_name = [names.get(str(c), str(c)) if isinstance(c, str) else None
                   for c in leader_code]
    return pd.DataFrame({
        "trade_date": date,
        "concept_code": concepts.values,
        "limit_up_count": lu.values,
        "new_first_board": nf.values,
        "lianban_count": lb.values,
        "highest_board": hb.values,
        "member_count": count.values,
        "promotion_rate": promotion.values,
        "break_count": brk.values,
        "leader_code": leader_code.values,
        "leader_name": leader_name,
        "leader_board": leader_board.values,
    })


def _save(df: pd.DataFrame, start: str, end: str) -> int:
    """覆盖写入区间结构行."""
    if df.empty:
        return 0
    values = [(str(r.trade_date)[:10], str(r.concept_code),
               int(r.limit_up_count), int(r.new_first_board),
               int(r.lianban_count), int(r.highest_board),
               int(r.prev_limit_up_count),
               int(r.member_count) if not pd.isna(r.member_count) else None,
               None if pd.isna(r.promotion_rate) else round(float(r.promotion_rate), 6),
               int(r.break_count),
               r.leader_code if isinstance(r.leader_code, str) else None,
               r.leader_name if isinstance(r.leader_name, str) else None,
               int(r.leader_board))
              for r in df.itertuples(index=False)]
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(f"DELETE FROM {TABLE} WHERE trade_date BETWEEN %s AND %s",
                        (start, end))
            execute_values(
                cur,
                f"""
                INSERT INTO {TABLE}
                    (trade_date, concept_code, limit_up_count, new_first_board,
                     lianban_count, highest_board, prev_limit_up_count,
                     member_count, promotion_rate, break_count, leader_code,
                     leader_name, leader_board)
                VALUES %s
                """, values, page_size=5000)
        conn.commit()
    finally:
        conn.close()
    return len(values)


def build(start: str, end: str) -> Dict[str, Any]:
    """按 E(t) 重建区间涨停结构; 返回覆盖与分布摘要."""
    ensure_table()
    dates = _trade_dates(start, end)
    if not dates:
        return {"ok": False, "message": "区间无概念交易日"}
    prev_day = _prev_date(dates[0])
    calc_dates = ([prev_day] if prev_day else []) + dates
    members = load_member_sets(calc_dates)
    sealed = _load_sealed(end)
    if sealed.empty:
        return {"ok": False, "message": "attempt 表无封板数据"}
    piv, prev, streak = _streak_frames(sealed)
    have = _attempt_dates(min(calc_dates), end)
    amounts = {d: g.set_index("stock_code")["amount"]
               for d, g in sealed.groupby("trade_date")}
    names = {str(r["stock_code"]): str(r["stock_name"])
             for r in execute_query(
                 "SELECT stock_code, stock_name FROM trade_stock_status")
             if r["stock_name"]}
    prev_of: Dict[str, Optional[str]] = {}
    for i, d in enumerate(calc_dates):
        prev_of[d] = calc_dates[i - 1] if i > 0 else None

    lu_by_date: Dict[str, pd.Series] = {}
    frames: List[pd.DataFrame] = []
    skipped: List[str] = []
    for d in calc_dates:
        mem = members.get(d)
        if mem is None or mem.empty:
            skipped.append(d)
            continue
        rows = _day_rows(d, mem, piv, prev, streak, prev_of.get(d),
                         amounts.get(d, pd.Series(dtype="float64")), names)
        lu_by_date[d] = rows.set_index("concept_code")["limit_up_count"]
        if d in dates and d in have:
            frames.append(rows)
        elif d in dates:
            skipped.append(d)
    if not frames:
        return {"ok": False, "message": "无可写入的结构行"}

    out = pd.concat(frames, ignore_index=True)
    out["prev_limit_up_count"] = 0
    # 昨日涨停家数: 取上一交易日同概念, 缺行记 0
    order = calc_dates
    for i, d in enumerate(order):
        if d not in dates:
            continue
        if i == 0:
            prev_lu = pd.Series(dtype="int64")
        else:
            prev_lu = lu_by_date.get(order[i - 1], pd.Series(dtype="int64"))
        out.loc[out["trade_date"] == d, "prev_limit_up_count"] = (
            out.loc[out["trade_date"] == d, "concept_code"]
            .map(prev_lu).fillna(0).astype(int).values)
    written = _save(out, start, end)
    return {
        "ok": True, "start": start, "end": end,
        "days": int(out["trade_date"].nunique()),
        "concepts": int(out["concept_code"].nunique()),
        "rows": written,
        "skipped": skipped,
        "missing_attempt": [d for d in dates if d not in have],
        "avg_limit_up": round(float(out["limit_up_count"].mean()), 3),
    }


def validate(start: str, end: str) -> Dict[str, Any]:
    """与上游严格涨停逐个 concept-day 对照, 只做校验不改数据."""
    rows = execute_query(
        """
        SELECT trade_date::text AS d, stock_code, is_strict_limit_up
        FROM dragon_limit_up_daily WHERE trade_date BETWEEN %s AND %s
        """, (start, end))
    up = pd.DataFrame.from_records(rows)
    if up.empty:
        return {"ok": False, "message": "上游严格涨停无数据"}
    up["d"] = up["d"].astype(str).str[:10]
    up["stock_code"] = up["stock_code"].astype(str)
    strict_map = {(r.d, r.stock_code): bool(r.is_strict_limit_up)
                  for r in up.itertuples()}
    # 只用上游真正判过的交易日: 全 false 的日期是未计算, 不能当参考
    days = sorted({r.d for r in up.itertuples() if bool(r.is_strict_limit_up)})
    members = load_member_sets(days)
    mine = load_panel(start, end)
    if mine.empty:
        return {"ok": False, "message": "结构表无数据"}
    mine_map = {(r.trade_date, str(r.concept_code)): int(r.limit_up_count)
                for r in mine.itertuples(index=False)}

    recs = []
    for d in days:
        mem = members.get(d)
        if mem is None or mem.empty:
            continue
        pairs = mem[["concept_code", "stock_code"]].drop_duplicates()
        pairs["up"] = [strict_map.get((d, c), False) for c in pairs["stock_code"]]
        for code, sub in pairs.groupby("concept_code"):
            recs.append((mine_map.get((d, str(code)), 0), int(sub["up"].sum())))
    cmp = pd.DataFrame(recs, columns=["mine", "up"])
    diff = cmp["mine"] - cmp["up"]
    return {
        "ok": True,
        "reference_days": len(days),
        "rows": int(len(cmp)),
        "exact": round(float((diff == 0).mean()), 4),
        "within1": round(float((diff.abs() <= 1).mean()), 4),
        "mean_abs": round(float(diff.abs().mean()), 3),
        "mean_delta": round(float(diff.mean()), 3),
    }
