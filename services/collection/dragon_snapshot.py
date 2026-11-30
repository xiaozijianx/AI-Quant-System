# -*- coding: utf-8 -*-
"""龙虎数据采集: akshare 快照与长历史回补.

覆盖:
    池子   涨停/炸板/跌停/强势 (仅最近 30 个交易日可回补)
    龙虎榜 明细 (可回补到 2025-01 及更早)
    两融   沪/深明细 (可回补到 2025-01 及更早)
    北向   市场日频 (2014-11 起)
    情绪   千股千评/人气榜/赚钱效应/概念资金流 (仅当日, 从接入日起逐日留存)

限流: 单线程, 最小间隔 1.5 秒, 指数退避重试 3 次; 不用逐股接口。
"""
from __future__ import annotations

import time
from datetime import date as _date, timedelta
from typing import Any, Callable, Dict, List, Optional

from psycopg2.extras import Json, execute_values

from services.rotation.rotation_core import execute_query, get_connection

POOL_TABLE = "dragon_zt_pool_daily"
LHB_TABLE = "dragon_lhb_daily"
MARGIN_TABLE = "dragon_margin_daily"
NORTH_TABLE = "dragon_northbound_daily"
CONCEPT_FLOW_TABLE = "dragon_concept_fund_flow_daily"
COMMENT_TABLE = "dragon_comment_daily"
HOT_TABLE = "dragon_hot_rank_daily"
ACTIVITY_TABLE = "dragon_market_activity_daily"
BLOCK_TABLE = "dragon_block_trade_daily"

AK_INTERVAL = 1.5
POOL_LIMIT_DAYS = 30
BLOCK_THRESHOLD = 5
BLOCK_SECONDS = 600
_last_call = 0.0
_fail_count: Dict[str, int] = {}
_blocked_until: Dict[str, float] = {}


class CollectionBlocked(RuntimeError):
    """接口连续失败进入冷却, 本次任务停止该接口, 不阻塞其他数据族."""


def _ak(fn: Callable, **kw) -> Any:
    """统一限流、重试与熔断.

    单次调用内部重试 3 次 (2/4/8 秒); 同一接口连续 5 次调用失败后
    冷却 10 分钟, 冷却期内直接抛 CollectionBlocked, 由调用方停止该族。
    """
    global _last_call
    name = getattr(fn, "__name__", str(fn))
    until = _blocked_until.get(name, 0.0)
    if time.time() < until:
        raise CollectionBlocked(
            f"{name} 冷却中, 剩余 {int(until - time.time())} 秒")
    last_err: Optional[Exception] = None
    for attempt in range(3):
        wait = AK_INTERVAL - (time.time() - _last_call)
        if wait > 0:
            time.sleep(wait)
        try:
            _last_call = time.time()
            res = fn(**kw)
            _fail_count[name] = 0
            return res
        except Exception as e:
            last_err = e
            time.sleep(2 ** (attempt + 1))
    _fail_count[name] = _fail_count.get(name, 0) + 1
    if _fail_count[name] >= BLOCK_THRESHOLD:
        _blocked_until[name] = time.time() + BLOCK_SECONDS
        _fail_count[name] = 0
    raise RuntimeError(f"{name} 失败: {last_err}")


def ensure_tables() -> None:
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(f"""
                CREATE TABLE IF NOT EXISTS {POOL_TABLE} (
                    trade_date date NOT NULL,
                    pool varchar(8) NOT NULL,
                    stock_code varchar(16) NOT NULL,
                    stock_name varchar(32),
                    change_pct numeric(10,4),
                    price numeric(12,4),
                    amount numeric(20,2),
                    float_mv numeric(20,2),
                    total_mv numeric(20,2),
                    turnover numeric(10,4),
                    seal_amount numeric(20,2),
                    first_seal_time varchar(8),
                    last_seal_time varchar(8),
                    break_times integer,
                    limit_stats varchar(32),
                    consecutive_days integer,
                    industry varchar(64),
                    extra jsonb,
                    source varchar(16) NOT NULL DEFAULT 'akshare',
                    created_at timestamptz NOT NULL DEFAULT now(),
                    PRIMARY KEY (trade_date, pool, stock_code)
                )
            """)
            cur.execute(f"CREATE INDEX IF NOT EXISTS idx_{POOL_TABLE}_date "
                        f"ON {POOL_TABLE} (trade_date)")
            cur.execute(f"""
                CREATE TABLE IF NOT EXISTS {LHB_TABLE} (
                    trade_date date NOT NULL,
                    stock_code varchar(16) NOT NULL,
                    stock_name varchar(32),
                    reason varchar(255) NOT NULL,
                    close_price numeric(12,4),
                    change_pct numeric(10,4),
                    net_buy numeric(20,2),
                    buy_amount numeric(20,2),
                    sell_amount numeric(20,2),
                    lhb_amount numeric(20,2),
                    market_amount numeric(20,2),
                    net_ratio numeric(10,4),
                    amount_ratio numeric(10,4),
                    source varchar(16) NOT NULL DEFAULT 'akshare',
                    created_at timestamptz NOT NULL DEFAULT now(),
                    PRIMARY KEY (trade_date, stock_code, reason)
                )
            """)
            cur.execute(f"""
                CREATE TABLE IF NOT EXISTS {MARGIN_TABLE} (
                    trade_date date NOT NULL,
                    market varchar(4) NOT NULL,
                    stock_code varchar(16) NOT NULL,
                    stock_name varchar(32),
                    financing_balance numeric(20,2),
                    financing_buy numeric(20,2),
                    financing_repay numeric(20,2),
                    securities_balance numeric(20,2),
                    securities_sell numeric(20,2),
                    securities_repay numeric(20,2),
                    margin_total numeric(20,2),
                    source varchar(16) NOT NULL DEFAULT 'akshare',
                    created_at timestamptz NOT NULL DEFAULT now(),
                    PRIMARY KEY (trade_date, market, stock_code)
                )
            """)
            cur.execute(f"""
                CREATE TABLE IF NOT EXISTS {NORTH_TABLE} (
                    trade_date date PRIMARY KEY,
                    net_buy numeric(20,2),
                    buy_amount numeric(20,2),
                    sell_amount numeric(20,2),
                    cumulative_net numeric(20,2),
                    inflow numeric(20,2),
                    balance numeric(20,2),
                    holding_value numeric(20,2),
                    hs300_close numeric(12,4),
                    hs300_pct numeric(10,4),
                    source varchar(16) NOT NULL DEFAULT 'akshare',
                    created_at timestamptz NOT NULL DEFAULT now()
                )
            """)
            cur.execute(f"""
                CREATE TABLE IF NOT EXISTS {CONCEPT_FLOW_TABLE} (
                    trade_date date NOT NULL,
                    concept_name varchar(64) NOT NULL,
                    index_value numeric(14,4),
                    change_pct numeric(10,4),
                    inflow numeric(20,2),
                    outflow numeric(20,2),
                    net_amount numeric(20,2),
                    company_count integer,
                    leader_stock varchar(32),
                    leader_pct numeric(10,4),
                    price numeric(12,4),
                    source varchar(16) NOT NULL DEFAULT 'akshare',
                    created_at timestamptz NOT NULL DEFAULT now(),
                    PRIMARY KEY (trade_date, concept_name)
                )
            """)
            cur.execute(f"""
                CREATE TABLE IF NOT EXISTS {COMMENT_TABLE} (
                    trade_date date NOT NULL,
                    stock_code varchar(16) NOT NULL,
                    stock_name varchar(32),
                    price numeric(12,4),
                    change_pct numeric(10,4),
                    turnover numeric(10,4),
                    pe numeric(14,4),
                    main_cost numeric(12,4),
                    institution_participation numeric(10,4),
                    score numeric(10,4),
                    rank_change numeric(10,4),
                    rank integer,
                    attention_index numeric(10,4),
                    source varchar(16) NOT NULL DEFAULT 'akshare',
                    created_at timestamptz NOT NULL DEFAULT now(),
                    PRIMARY KEY (trade_date, stock_code)
                )
            """)
            cur.execute(f"""
                CREATE TABLE IF NOT EXISTS {HOT_TABLE} (
                    trade_date date NOT NULL,
                    stock_code varchar(16) NOT NULL,
                    stock_name varchar(32),
                    rank integer,
                    price numeric(12,4),
                    change_pct numeric(10,4),
                    source varchar(16) NOT NULL DEFAULT 'akshare',
                    created_at timestamptz NOT NULL DEFAULT now(),
                    PRIMARY KEY (trade_date, stock_code)
                )
            """)
            cur.execute(f"""
                CREATE TABLE IF NOT EXISTS {ACTIVITY_TABLE} (
                    trade_date date NOT NULL,
                    item varchar(32) NOT NULL,
                    value_num numeric(20,4),
                    value_text varchar(64),
                    source varchar(16) NOT NULL DEFAULT 'akshare',
                    created_at timestamptz NOT NULL DEFAULT now(),
                    PRIMARY KEY (trade_date, item)
                )
            """)
            cur.execute(f"""
                CREATE TABLE IF NOT EXISTS {BLOCK_TABLE} (
                    trade_date date NOT NULL,
                    stock_code varchar(16) NOT NULL,
                    stock_name varchar(32),
                    change_pct numeric(10,4),
                    close_price numeric(12,4),
                    deal_price numeric(12,4),
                    premium_rate numeric(10,4),
                    deal_count integer,
                    deal_volume numeric(20,2),
                    deal_amount numeric(20,2),
                    amount_ratio numeric(10,4),
                    source varchar(16) NOT NULL DEFAULT 'akshare',
                    created_at timestamptz NOT NULL DEFAULT now(),
                    PRIMARY KEY (trade_date, stock_code)
                )
            """)
            cur.execute(f"CREATE INDEX IF NOT EXISTS idx_{BLOCK_TABLE}_date "
                        f"ON {BLOCK_TABLE} (trade_date)")
        conn.commit()
    finally:
        conn.close()


def _ak(fn: Callable, **kw) -> Any:
    """统一限流与重试: 最小间隔 1.5 秒, 指数退避 3 次."""
    global _last_call
    last_err: Optional[Exception] = None
    for attempt in range(3):
        wait = AK_INTERVAL - (time.time() - _last_call)
        if wait > 0:
            time.sleep(wait)
        try:
            _last_call = time.time()
            return fn(**kw)
        except Exception as e:
            last_err = e
            time.sleep(2 ** (attempt + 1))
    raise RuntimeError(f"{getattr(fn, '__name__', fn)} 失败: {last_err}")


def _num(v) -> Optional[float]:
    try:
        if v is None or v == "" or v == "-":
            return None
        return float(v)
    except Exception:
        return None


def _int(v) -> Optional[int]:
    x = _num(v)
    return None if x is None else int(x)


def _code(raw) -> str:
    c = str(raw).split(".")[0].strip().zfill(6)
    if c.startswith("6"):
        return f"{c}.SH"
    if c.startswith(("0", "3")):
        return f"{c}.SZ"
    return f"{c}.BJ"


def _time(raw) -> Optional[str]:
    t = str(raw).strip()
    if not t or t in ("0", "None", "nan"):
        return None
    t = t.replace(":", "")[-6:].zfill(6)
    return f"{t[:2]}:{t[2:4]}:{t[4:6]}"


def _save(table: str, columns: List[str], rows: List[tuple],
          conflict: List[str]) -> int:
    if not rows:
        return 0
    idx = [columns.index(c) for c in conflict]
    dedup: Dict[tuple, tuple] = {}
    for r in rows:
        dedup[tuple(r[i] for i in idx)] = r
    rows = list(dedup.values())
    updates = ",".join(f"{c}=EXCLUDED.{c}" for c in columns
                       if c not in conflict and c != "created_at")
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            execute_values(cur, f"""
                INSERT INTO {table} ({",".join(columns)})
                VALUES %s
                ON CONFLICT ({",".join(conflict)}) DO UPDATE SET
                    {updates}, created_at=now()
            """, rows, page_size=500,
                template="(" + ",".join(["%s"] * len(columns)) + ")")
        conn.commit()
    finally:
        conn.close()
    return len(rows)


POOL_COLUMNS = ["trade_date", "pool", "stock_code", "stock_name", "change_pct",
                "price", "amount", "float_mv", "total_mv", "turnover",
                "seal_amount", "first_seal_time", "last_seal_time",
                "break_times", "limit_stats", "consecutive_days", "industry",
                "extra", "source"]


def _py(v):
    """把 numpy 标量转成 Python 原生类型, 供 jsonb 序列化."""
    if hasattr(v, "item"):
        try:
            return v.item()
        except Exception:
            return str(v)
    return v


def _pool_rows(df, pool: str, day: str) -> List[tuple]:
    rows = []
    for r in df.itertuples(index=False):
        d = r._asdict()
        extra = {}
        for k in ("涨速", "振幅", "是否新高", "量比", "入选理由",
                  "动态市盈率", "板上成交额", "涨停价"):
            if k in d:
                extra[k] = _py(d.get(k))
        rows.append((
            day, pool, _code(d.get("代码")), d.get("名称"),
            _num(d.get("涨跌幅")), _num(d.get("最新价")), _num(d.get("成交额")),
            _num(d.get("流通市值")), _num(d.get("总市值")), _num(d.get("换手率")),
            _num(d.get("封板资金") if pool == "zt" else d.get("封单资金")),
            _time(d.get("首次封板时间")), _time(d.get("最后封板时间")),
            _int(d.get("炸板次数")),
            None if d.get("涨停统计") is None else str(d.get("涨停统计")),
            _int(d.get("连板数") if pool == "zt" else d.get("连续跌停")),
            d.get("所属行业"), Json(extra), "akshare"))
    return rows


def rebuild_pools(days: int = POOL_LIMIT_DAYS) -> Dict[str, Any]:
    """池子只保留最近 30 个交易日, 重建时按可用窗口回补."""
    import akshare as ak
    ensure_tables()
    dates = execute_query(
        "SELECT DISTINCT trade_date::text AS d FROM trade_stock_daily "
        "ORDER BY 1 DESC LIMIT %s", (days,))
    total, detail = 0, {}
    for r in sorted(str(x["d"])[:10] for x in dates):
        day = r
        got = {}
        blocked = False
        for pool, fn in (("zt", ak.stock_zt_pool_em), ("zb", ak.stock_zt_pool_zbgc_em),
                         ("dt", ak.stock_zt_pool_dtgc_em),
                         ("strong", ak.stock_zt_pool_strong_em)):
            try:
                df = _ak(fn, date=day.replace("-", ""))
                rows = _pool_rows(df, pool, day) if df is not None and not df.empty else []
                got[pool] = _save(POOL_TABLE, POOL_COLUMNS, rows,
                                  ["trade_date", "pool", "stock_code"])
                total += got[pool]
            except CollectionBlocked as e:
                got[pool] = str(e)[:80]
                blocked = True
                break
            except Exception as e:
                got[pool] = f"ERR {str(e)[:80]}"
        detail[day] = got
        print(f"[POOL] {day} {got}", flush=True)
        if blocked:
            break
        time.sleep(3)
    return {"ok": not blocked, "days": len(detail), "rows": total,
            "detail": detail}


def daily_pools(day: Optional[str] = None) -> Dict[str, Any]:
    import akshare as ak
    ensure_tables()
    day = day or _latest_trade_date()
    got = {}
    for pool, fn in (("zt", ak.stock_zt_pool_em), ("zb", ak.stock_zt_pool_zbgc_em),
                     ("dt", ak.stock_zt_pool_dtgc_em),
                     ("strong", ak.stock_zt_pool_strong_em)):
        try:
            df = _ak(fn, date=day.replace("-", ""))
            got[pool] = _save(POOL_TABLE, POOL_COLUMNS,
                              _pool_rows(df, pool, day)
                              if df is not None and not df.empty else [],
                              ["trade_date", "pool", "stock_code"])
        except Exception as e:
            got[pool] = f"ERR {str(e)[:80]}"
    return {"ok": True, "trade_date": day, "pools": got}


LHB_COLUMNS = ["trade_date", "stock_code", "stock_name", "reason",
               "close_price", "change_pct", "net_buy", "buy_amount",
               "sell_amount", "lhb_amount", "market_amount", "net_ratio",
               "amount_ratio", "source"]


def _lhb_rows(df) -> List[tuple]:
    rows = []
    for r in df.itertuples(index=False):
        d = r._asdict()
        day = str(d.get("上榜日"))[:10]
        rows.append((
            day, _code(d.get("代码")), d.get("名称"),
            str(d.get("解读") or ""), _num(d.get("收盘价")), _num(d.get("涨跌幅")),
            _num(d.get("龙虎榜净买额")), _num(d.get("龙虎榜买入额")),
            _num(d.get("龙虎榜卖出额")), _num(d.get("龙虎榜成交额")),
            _num(d.get("市场总成交额")), _num(d.get("净买额占总成交比")),
            _num(d.get("成交额占总成交比")), "akshare"))
    return rows


def rebuild_lhb(start: str = "2025-01-01",
                end: Optional[str] = None) -> Dict[str, Any]:
    """龙虎榜按自然月分块回补, 每块一次请求."""
    import akshare as ak
    ensure_tables()
    end = end or _latest_trade_date()
    total = 0
    cur = _date.fromisoformat(start)
    end_d = _date.fromisoformat(end)
    while cur <= end_d:
        nxt = (_date(cur.year + (cur.month == 12), cur.month % 12 + 1, 1)
               - timedelta(days=1))
        chunk_end = min(nxt, end_d)
        try:
            df = _ak(ak.stock_lhb_detail_em,
                     start_date=cur.strftime("%Y%m%d"),
                     end_date=chunk_end.strftime("%Y%m%d"))
            rows = _lhb_rows(df) if df is not None and not df.empty else []
            saved = _save(LHB_TABLE, LHB_COLUMNS, rows,
                          ["trade_date", "stock_code", "reason"])
            total += saved
            print(f"[LHB] {cur}~{chunk_end} rows={saved}", flush=True)
        except CollectionBlocked as e:
            print(f"[LHB] {cur}~{chunk_end} {str(e)[:80]}", flush=True)
            return {"ok": False, "start": start, "end": end, "rows": total,
                    "blocked": str(e)[:120]}
        except Exception as e:
            print(f"[LHB] {cur}~{chunk_end} ERR {str(e)[:100]}", flush=True)
        cur = chunk_end + timedelta(days=1)
    return {"ok": True, "start": start, "end": end, "rows": total}


def daily_lhb(day: Optional[str] = None) -> Dict[str, Any]:
    import akshare as ak
    ensure_tables()
    day = day or _latest_trade_date()
    df = _ak(ak.stock_lhb_detail_em, start_date=day.replace("-", ""),
             end_date=day.replace("-", ""))
    rows = _lhb_rows(df) if df is not None and not df.empty else []
    return {"ok": True, "trade_date": day,
            "rows": _save(LHB_TABLE, LHB_COLUMNS, rows,
                          ["trade_date", "stock_code", "reason"])}


MARGIN_COLUMNS = ["trade_date", "market", "stock_code", "stock_name",
                  "financing_balance", "financing_buy", "financing_repay",
                  "securities_balance", "securities_sell", "securities_repay",
                  "margin_total", "source"]


def _margin_rows(df, market: str, day: str) -> List[tuple]:
    rows = []
    for r in df.itertuples(index=False):
        d = r._asdict()
        if market == "SH":
            code = d.get("标的证券代码")
            name = d.get("标的证券简称")
            fin_bal = d.get("融资余额")
            fin_buy = d.get("融资买入额")
            fin_repay = d.get("融资偿还额")
            sec_bal = d.get("融券余量")
            sec_sell = d.get("融券卖出量")
            sec_repay = d.get("融券偿还量")
            total = None
        else:
            code = d.get("证券代码")
            name = d.get("证券简称")
            fin_bal = d.get("融资余额")
            fin_buy = d.get("融资买入额")
            fin_repay = None
            sec_bal = d.get("融券余量")
            sec_sell = d.get("融券卖出量")
            sec_repay = None
            total = d.get("融资融券余额")
        rows.append((day, market, _code(code), name, _num(fin_bal),
                     _num(fin_buy), _num(fin_repay), _num(sec_bal),
                     _num(sec_sell), _num(sec_repay), _num(total), "akshare"))
    return rows


def _prev_trade_date(day: str) -> str:
    rows = execute_query(
        "SELECT MAX(trade_date)::text AS d FROM trade_stock_daily "
        "WHERE trade_date < %s", (day,))
    d = str(rows[0]["d"])[:10] if rows and rows[0]["d"] else None
    if not d:
        raise RuntimeError(f"{day} 之前没有交易日")
    return d


def rebuild_margin(start: str = "2025-01-01",
                   end: Optional[str] = None) -> Dict[str, Any]:
    """两融逐日回补, 每个交易日两次请求 (沪/深).

    两融明细次日才发布, 默认终点取最新交易日的上一日。
    """
    import akshare as ak
    ensure_tables()
    end = end or _prev_trade_date(_latest_trade_date())
    dates = execute_query(
        "SELECT DISTINCT trade_date::text AS d FROM trade_stock_daily "
        "WHERE trade_date BETWEEN %s AND %s ORDER BY 1", (start, end))
    total, errs = 0, 0
    blocked = None
    for i, r in enumerate(dates, start=1):
        day = str(r["d"])[:10]
        raw = day.replace("-", "")
        for market, fn in (("SH", ak.stock_margin_detail_sse),
                           ("SZ", ak.stock_margin_detail_szse)):
            try:
                df = _ak(fn, date=raw)
                rows = (_margin_rows(df, market, day)
                        if df is not None and not df.empty else [])
                total += _save(MARGIN_TABLE, MARGIN_COLUMNS, rows,
                               ["trade_date", "market", "stock_code"])
            except CollectionBlocked as e:
                blocked = str(e)[:120]
                break
            except Exception as e:
                errs += 1
                print(f"[MARGIN] {day} {market} ERR {str(e)[:80]}", flush=True)
        if blocked:
            break
        print(f"[MARGIN] {day} total={total} errs={errs}", flush=True)
        if i % 50 == 0:
            time.sleep(30)
    return {"ok": blocked is None, "start": start, "end": end,
            "rows": total, "errors": errs, "days": len(dates),
            "blocked": blocked}


def daily_margin(day: Optional[str] = None) -> Dict[str, Any]:
    import akshare as ak
    ensure_tables()
    day = day or _prev_trade_date(_latest_trade_date())
    raw = day.replace("-", "")
    got = {}
    for market, fn in (("SH", ak.stock_margin_detail_sse),
                       ("SZ", ak.stock_margin_detail_szse)):
        df = _ak(fn, date=raw)
        rows = _margin_rows(df, market, day) if df is not None and not df.empty else []
        got[market] = _save(MARGIN_TABLE, MARGIN_COLUMNS, rows,
                            ["trade_date", "market", "stock_code"])
    return {"ok": True, "trade_date": day, "markets": got}


NORTH_COLUMNS = ["trade_date", "net_buy", "buy_amount", "sell_amount",
                 "cumulative_net", "inflow", "balance", "holding_value",
                 "hs300_close", "hs300_pct", "source"]


def _north_rows(df) -> List[tuple]:
    rows = []
    for r in df.itertuples(index=False):
        d = r._asdict()
        day = str(d.get("日期"))[:10]
        if not day or day < "2020-01-01":
            continue
        rows.append((day, _num(d.get("当日成交净买额")), _num(d.get("买入成交额")),
                     _num(d.get("卖出成交额")), _num(d.get("历史累计净买额")),
                     _num(d.get("当日资金流入")), _num(d.get("当日余额")),
                     _num(d.get("持股市值")), _num(d.get("沪深300")),
                     _num(d.get("沪深300-涨跌幅")), "akshare"))
    return rows


def rebuild_northbound() -> Dict[str, Any]:
    import akshare as ak
    ensure_tables()
    df = _ak(ak.stock_hsgt_hist_em, symbol="北向资金")
    rows = _north_rows(df) if df is not None and not df.empty else []
    return {"ok": True, "rows": _save(NORTH_TABLE, NORTH_COLUMNS, rows,
                                      ["trade_date"])}


def daily_northbound() -> Dict[str, Any]:
    return rebuild_northbound()


BLOCK_COLUMNS = ["trade_date", "stock_code", "stock_name", "change_pct",
                 "close_price", "deal_price", "premium_rate", "deal_count",
                 "deal_volume", "deal_amount", "amount_ratio", "source"]


def _block_rows(df) -> List[tuple]:
    rows = []
    for r in df.itertuples(index=False):
        d = r._asdict()
        day = str(d.get("交易日期"))[:10]
        rows.append((day, _code(d.get("证券代码")), d.get("证券简称"),
                     _num(d.get("涨跌幅")), _num(d.get("收盘价")),
                     _num(d.get("成交价")), _num(d.get("折溢率")),
                     _int(d.get("成交笔数")), _num(d.get("成交总量")),
                     _num(d.get("成交总额")),
                     _num(d.get("成交总额/流通市值")), "akshare"))
    return [r for r in rows if r[0]]


def rebuild_block_trade(start: str = "2025-01-01",
                        end: Optional[str] = None) -> Dict[str, Any]:
    """大宗交易按 20 天分块回补, 每块一次请求."""
    import akshare as ak
    ensure_tables()
    end = end or _latest_trade_date()
    total = 0
    cur = _date.fromisoformat(start)
    end_d = _date.fromisoformat(end)
    while cur <= end_d:
        chunk_end = min(cur + timedelta(days=20), end_d)
        try:
            df = _ak(ak.stock_dzjy_mrtj,
                     start_date=cur.strftime("%Y%m%d"),
                     end_date=chunk_end.strftime("%Y%m%d"))
            rows = _block_rows(df) if df is not None and not df.empty else []
            saved = _save(BLOCK_TABLE, BLOCK_COLUMNS, rows,
                          ["trade_date", "stock_code"])
            total += saved
            print(f"[BLOCK] {cur}~{chunk_end} rows={saved}", flush=True)
        except CollectionBlocked as e:
            return {"ok": False, "start": start, "end": end, "rows": total,
                    "blocked": str(e)[:120]}
        except Exception as e:
            print(f"[BLOCK] {cur}~{chunk_end} ERR {str(e)[:100]}", flush=True)
        cur = chunk_end + timedelta(days=1)
    return {"ok": True, "start": start, "end": end, "rows": total}


def daily_block_trade(day: Optional[str] = None) -> Dict[str, Any]:
    import akshare as ak
    ensure_tables()
    day = day or _latest_trade_date()
    raw = day.replace("-", "")
    df = _ak(ak.stock_dzjy_mrtj, start_date=raw, end_date=raw)
    rows = _block_rows(df) if df is not None and not df.empty else []
    return {"ok": True, "trade_date": day,
            "rows": _save(BLOCK_TABLE, BLOCK_COLUMNS, rows,
                          ["trade_date", "stock_code"])}


CONCEPT_FLOW_COLUMNS = ["trade_date", "concept_name", "index_value",
                        "change_pct", "inflow", "outflow", "net_amount",
                        "company_count", "leader_stock", "leader_pct",
                        "price", "source"]


def daily_concept_flow(day: Optional[str] = None) -> Dict[str, Any]:
    import akshare as ak
    ensure_tables()
    day = day or _latest_trade_date()
    df = _ak(ak.stock_fund_flow_concept, symbol="即时")
    rows = []
    for r in (df.itertuples(index=False) if df is not None and not df.empty else []):
        d = r._asdict()
        rows.append((day, str(d.get("行业") or "")[:64], _num(d.get("行业指数")),
                     _num(d.get("行业-涨跌幅")), _num(d.get("流入资金")),
                     _num(d.get("流出资金")), _num(d.get("净额")),
                     _int(d.get("公司家数")), d.get("领涨股"),
                     _num(d.get("领涨股-涨跌幅")), _num(d.get("当前价")),
                     "akshare"))
    rows = [r for r in rows if r[1]]
    return {"ok": True, "trade_date": day,
            "rows": _save(CONCEPT_FLOW_TABLE, CONCEPT_FLOW_COLUMNS, rows,
                          ["trade_date", "concept_name"])}


COMMENT_COLUMNS = ["trade_date", "stock_code", "stock_name", "price",
                   "change_pct", "turnover", "pe", "main_cost",
                   "institution_participation", "score", "rank_change",
                   "rank", "attention_index", "source"]


def daily_comment(day: Optional[str] = None) -> Dict[str, Any]:
    import akshare as ak
    ensure_tables()
    df = _ak(ak.stock_comment_em)
    if df is None or df.empty:
        return {"ok": False, "message": "千股千评为空"}
    day = day or str(df["交易日"].iloc[0])[:10]
    rows = []
    for r in df.itertuples(index=False):
        d = r._asdict()
        rows.append((day, _code(d.get("代码")), d.get("名称"), _num(d.get("最新价")),
                     _num(d.get("涨跌幅")), _num(d.get("换手率")), _num(d.get("市盈率")),
                     _num(d.get("主力成本")), _num(d.get("机构参与度")),
                     _num(d.get("综合得分")), _num(d.get("上升")), _int(d.get("目前排名")),
                     _num(d.get("关注指数")), "akshare"))
    return {"ok": True, "trade_date": day,
            "rows": _save(COMMENT_TABLE, COMMENT_COLUMNS, rows,
                          ["trade_date", "stock_code"])}


HOT_COLUMNS = ["trade_date", "stock_code", "stock_name", "rank", "price",
               "change_pct", "source"]


def daily_hot(day: Optional[str] = None) -> Dict[str, Any]:
    import akshare as ak
    ensure_tables()
    day = day or _latest_trade_date()
    df = _ak(ak.stock_hot_rank_em)
    rows = []
    for r in (df.itertuples(index=False) if df is not None and not df.empty else []):
        d = r._asdict()
        rows.append((day, _code(d.get("代码")), d.get("股票名称"),
                     _int(d.get("当前排名")), _num(d.get("最新价")),
                     _num(d.get("涨跌幅")), "akshare"))
    return {"ok": True, "trade_date": day,
            "rows": _save(HOT_TABLE, HOT_COLUMNS, rows,
                          ["trade_date", "stock_code"])}


ACTIVITY_COLUMNS = ["trade_date", "item", "value_num", "value_text", "source"]


def daily_activity(day: Optional[str] = None) -> Dict[str, Any]:
    import akshare as ak
    ensure_tables()
    df = _ak(ak.stock_market_activity_legu)
    items = []
    stat_day = day
    for r in (df.itertuples(index=False) if df is not None and not df.empty else []):
        d = r._asdict()
        item = str(d.get("item") or "").strip()
        raw = d.get("value")
        if item == "统计日期":
            stat_day = str(raw)[:10]
            continue
        items.append((item, raw))
    if not stat_day:
        return {"ok": False, "message": "赚钱效应缺少统计日期"}
    rows = []
    for item, raw in items:
        text = str(raw) if raw is not None else None
        num = _num(str(raw).replace("%", "")) if raw is not None else None
        rows.append((stat_day, item[:32], num, text, "akshare"))
    return {"ok": True, "trade_date": stat_day,
            "rows": _save(ACTIVITY_TABLE, ACTIVITY_COLUMNS, rows,
                          ["trade_date", "item"])}


def daily_sentiment(day: Optional[str] = None) -> Dict[str, Any]:
    """当日快照族: 千股千评/人气榜/赚钱效应/概念资金流.

    单个子项失败不拖累其他子项; 全部失败才记 ok=False。
    """
    out: Dict[str, Any] = {"ok": True, "trade_date": day, "failed": []}
    for name, fn in (("comment", daily_comment), ("hot", daily_hot),
                     ("activity", daily_activity),
                     ("concept_flow", daily_concept_flow)):
        try:
            res = fn(day)
            out[name] = res
            if isinstance(res, dict) and res.get("trade_date"):
                out["trade_date"] = res["trade_date"]
            if isinstance(res, dict) and res.get("ok") is False:
                out["failed"].append(name)
        except Exception as e:
            out[name] = {"ok": False, "error": str(e)[:120]}
            out["failed"].append(name)
    out["ok"] = len(out["failed"]) < 4
    return out


def _missing_dates(table: str, dates: List[str]) -> List[str]:
    have = {str(r["d"])[:10] for r in execute_query(
        f"SELECT DISTINCT trade_date::text AS d FROM {table}")}
    return [d for d in dates if d not in have]


def retry_gaps(days: int = 20, max_per_family: int = 10,
               families: tuple = ("lhb", "margin", "block")) -> Dict[str, Any]:
    """按缺口回补 akshare 可回补族.

    只处理最近 N 个交易日里表中缺失的日期, 每族最多 max_per_family 天,
    日期之间间隔 5 秒; 接口被熔断时立即停止该族, 留待下次再补。
    默认只补稳定的资金面数据; 池子/千股千评等增强数据不在自动路线内。
    """
    dates = [str(r["d"])[:10] for r in execute_query(
        "SELECT DISTINCT trade_date::text AS d FROM trade_stock_daily "
        "ORDER BY 1 DESC LIMIT %s", (days,))][::-1]
    out: Dict[str, Any] = {}
    plans = (
        ("pool", POOL_TABLE, dates, daily_pools),
        ("lhb", LHB_TABLE, dates, daily_lhb),
        ("margin", MARGIN_TABLE, dates[:-1], daily_margin),
        ("block", BLOCK_TABLE, dates, daily_block_trade),
    )
    for name, table, scope, fn in plans:
        if name not in families:
            continue
        miss = _missing_dates(table, scope)[:max_per_family]
        if not miss:
            out[name] = {"missing": 0, "rows": 0}
            continue
        got, rows = [], 0
        for d in miss:
            try:
                res = fn(d)
                got.append(d)
                if isinstance(res, dict):
                    if isinstance(res.get("pools"), dict):
                        rows += sum(int(v) for v in res["pools"].values()
                                    if isinstance(v, (int, float)))
                    elif isinstance(res.get("markets"), dict):
                        rows += sum(int(v) for v in res["markets"].values()
                                    if isinstance(v, (int, float)))
                    elif isinstance(res.get("rows"), (int, float)):
                        rows += int(res["rows"])
            except CollectionBlocked as e:
                out[name] = {"missing": len(miss), "filled": got,
                             "rows": rows, "blocked": str(e)[:120]}
                break
            except Exception as e:
                out[name] = {"missing": len(miss), "filled": got,
                             "rows": rows, "error": str(e)[:120]}
                break
            time.sleep(5)
        else:
            out[name] = {"missing": len(miss), "filled": got, "rows": rows}
    return {"ok": True, "days": days, "families": out}


def _latest_trade_date() -> str:
    rows = execute_query(
        "SELECT MAX(trade_date)::text AS d FROM trade_stock_daily")
    d = str(rows[0]["d"])[:10] if rows and rows[0]["d"] else None
    if not d:
        raise RuntimeError("trade_stock_daily 无数据, 无法确定最新交易日")
    return d
