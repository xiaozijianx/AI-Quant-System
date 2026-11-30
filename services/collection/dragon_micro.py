# -*- coding: utf-8 -*-
"""龙虎微观数据采集: D1 触板/封板/炸板 (QMT 日线口径).

口径:
    板价 = round_half_up(preClose * (1 + pct/100), 2)
    触板 = high == 板价; 封板 = close == 板价; 炸板 = 触板且收盘未封。
    只落触板行, 不做全市场空行物化。
    pct 按板块: 主板 10 / 创业板与科创板 20 / 北交所 30;
    主板 ST 用 5% (按当前名称识别, 历史 ST 变更无法回溯)。
数据源: 本机 XtMiniQmt, 日线带官方 preClose, 除权日不会误判。
"""
from __future__ import annotations

import os
from datetime import date as _date, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
from psycopg2.extras import execute_values

from services.rotation.rotation_core import execute_query, get_connection

ATTEMPT_TABLE = "dragon_limit_attempt_daily"
INTRADAY_TABLE = "dragon_limit_intraday_daily"
CHUNK = 500
IPO_SKIP_DAYS = 10


def ensure_tables() -> None:
    """建 D1 触板/炸板与 D4 盘中明细物化表, 幂等."""
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(f"""
                CREATE TABLE IF NOT EXISTS {ATTEMPT_TABLE} (
                    trade_date date NOT NULL,
                    stock_code varchar(16) NOT NULL,
                    pct_band smallint NOT NULL,
                    pre_close numeric(12,4),
                    limit_price numeric(12,4),
                    high_price numeric(12,4),
                    close_price numeric(12,4),
                    touched boolean NOT NULL DEFAULT TRUE,
                    sealed boolean NOT NULL DEFAULT FALSE,
                    broken boolean NOT NULL DEFAULT FALSE,
                    source varchar(16) NOT NULL DEFAULT 'qmt',
                    created_at timestamptz NOT NULL DEFAULT now(),
                    PRIMARY KEY (trade_date, stock_code)
                )
            """)
            cur.execute(
                f"CREATE INDEX IF NOT EXISTS idx_{ATTEMPT_TABLE}_date "
                f"ON {ATTEMPT_TABLE} (trade_date)")
            cur.execute(f"""
                CREATE TABLE IF NOT EXISTS {INTRADAY_TABLE} (
                    trade_date date NOT NULL,
                    stock_code varchar(16) NOT NULL,
                    first_seal_time varchar(8),
                    last_seal_time varchar(8),
                    open_times integer,
                    board_amount numeric(20,2),
                    seal_amount_close numeric(20,2),
                    seal_amount_max numeric(20,2),
                    source varchar(16) NOT NULL DEFAULT 'qmt',
                    created_at timestamptz NOT NULL DEFAULT now(),
                    PRIMARY KEY (trade_date, stock_code)
                )
            """)
            cur.execute(
                f"CREATE INDEX IF NOT EXISTS idx_{INTRADAY_TABLE}_date "
                f"ON {INTRADAY_TABLE} (trade_date)")
        conn.commit()
    finally:
        conn.close()


def _band(code: str, is_st: bool) -> int:
    """按板块返回涨跌停幅度; 主板 ST 为 5%, 双创 ST 仍 20%."""
    c = code.split(".")[0]
    if c.startswith(("300", "301", "688", "689")):
        base = 20
    elif c.startswith(("8", "4", "92")):
        base = 30
    else:
        base = 10
    return 5 if (is_st and base == 10) else base


def _limit_price(pre: float, pct: int) -> float:
    return float((Decimal(str(pre)) * (Decimal(1) + Decimal(pct) / 100))
                 .quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _load_status() -> Tuple[set, Dict[str, str]]:
    """当前 ST 名单 + 上市日期; 历史 ST 状态没有留存, 只能按当前名称近似."""
    rows = execute_query(
        "SELECT stock_code, stock_name, list_date::text AS d "
        "FROM trade_stock_status")
    st = {str(r["stock_code"]) for r in rows
          if "ST" in str(r["stock_name"] or "").upper()}
    ld = {str(r["stock_code"]): str(r["d"])[:10] for r in rows if r["d"]}
    return st, ld


def _derive(dfmap: Dict[str, pd.DataFrame], st: set,
            ld: Dict[str, str]) -> List[tuple]:
    out: List[tuple] = []
    for code, df in dfmap.items():
        if df is None or df.empty:
            continue
        band = _band(code, code in st)
        list_day = ld.get(code)
        skip_before = None
        if list_day:
            skip_before = (_date.fromisoformat(list_day)
                           + timedelta(days=IPO_SKIP_DAYS)).isoformat()
        for idx, r in df.iterrows():
            raw = str(idx)
            day = f"{raw[:4]}-{raw[4:6]}-{raw[6:8]}"
            if skip_before and day <= skip_before:
                continue
            if int(r.get("suspendFlag") or 0) != 0:
                continue
            pre = float(r.get("preClose") or 0)
            high = float(r.get("high") or 0)
            close = float(r.get("close") or 0)
            if pre <= 0 or high <= 0:
                continue
            limit = _limit_price(pre, band)
            if abs(high - limit) >= 1e-6:
                continue
            sealed = abs(close - limit) < 1e-6
            out.append((day, code, band, round(pre, 4), round(limit, 4),
                        round(high, 4), round(close, 4), True, sealed,
                        not sealed, "qmt"))
    return out


def _load_qmt(start: str, end: str) -> Dict[str, pd.DataFrame]:
    from xtquant import xtdata
    codes = xtdata.get_stock_list_in_sector("沪深A股")
    frames: Dict[str, pd.DataFrame] = {}
    for i in range(0, len(codes), CHUNK):
        chunk = codes[i:i + CHUNK]
        frames.update(xtdata.get_market_data_ex(
            [], chunk, period="1d", start_time=start.replace("-", ""),
            end_time=end.replace("-", ""), dividend_type="none",
            fill_data=False))
    return frames


def _save(rows: List[tuple]) -> int:
    if not rows:
        return 0
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            execute_values(cur, f"""
                INSERT INTO {ATTEMPT_TABLE}
                (trade_date, stock_code, pct_band, pre_close, limit_price,
                 high_price, close_price, touched, sealed, broken, source)
                VALUES %s
                ON CONFLICT (trade_date, stock_code) DO UPDATE SET
                    pct_band=EXCLUDED.pct_band, pre_close=EXCLUDED.pre_close,
                    limit_price=EXCLUDED.limit_price,
                    high_price=EXCLUDED.high_price,
                    close_price=EXCLUDED.close_price,
                    touched=EXCLUDED.touched, sealed=EXCLUDED.sealed,
                    broken=EXCLUDED.broken, source=EXCLUDED.source,
                    created_at=now()
            """, rows, page_size=1000,
                template="(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)")
        conn.commit()
    finally:
        conn.close()
    return len(rows)


def _latest_trade_date() -> str:
    rows = execute_query(
        "SELECT MAX(trade_date)::text AS d FROM trade_stock_daily")
    d = str(rows[0]["d"])[:10] if rows and rows[0]["d"] else None
    if not d:
        raise RuntimeError("trade_stock_daily 无数据, 无法确定最新交易日")
    return d


def _collect(start: str, end: str) -> Dict[str, Any]:
    ensure_tables()
    st, ld = _load_status()
    frames = _load_qmt(start, end)
    rows = _derive(frames, st, ld)
    saved = _save(rows)
    return {"ok": True, "start": start, "end": end, "stocks": len(frames),
            "touched": saved,
            "sealed": sum(1 for r in rows if r[8]),
            "broken": sum(1 for r in rows if r[9])}


def rebuild(start: str = "2025-01-01",
            end: Optional[str] = None) -> Dict[str, Any]:
    """存量重建: 从 start 到 end 全量重算并覆盖, 幂等."""
    return _collect(start, end or _latest_trade_date())


def daily() -> Dict[str, Any]:
    """每日增量: 从表内最大日期的次日起补到最新交易日."""
    latest = _latest_trade_date()
    rows = execute_query(
        f"SELECT MAX(trade_date)::text AS d FROM {ATTEMPT_TABLE}")
    last = str(rows[0]["d"])[:10] if rows and rows[0]["d"] else None
    if last:
        start = (_date.fromisoformat(last) + timedelta(days=1)).isoformat()
    else:
        start = (_date.fromisoformat(latest)
                 - timedelta(days=10)).isoformat()
    if start > latest:
        return {"ok": True, "skipped": True, "latest": latest}
    return _collect(start, latest)


def _fmt_time(raw: Any) -> str:
    t = str(raw)[-6:]
    return f"{t[:2]}:{t[2:4]}:{t[4:6]}"


def _download(codes: List[str], period: str, start: str, end: str) -> None:
    """优先用批量下载接口, 缺失时退回逐只下载."""
    from xtquant import xtdata
    if hasattr(xtdata, "download_history_data2"):
        xtdata.download_history_data2(list(codes), period, start, end)
        return
    for code in codes:
        xtdata.download_history_data(code, period, start, end)


def _fetch_1m(codes: List[str], raw: str) -> Dict[str, pd.DataFrame]:
    """取某交易日 1 分钟线: 本地 datadir 优先, 缺失回退 pytdx.

    返回形态与 xtdata.get_market_data_ex(period='1m') 一致, 见
    services/collection/qmt_pytdx_minute.py。
    """
    try:
        from . import qmt_pytdx_minute as _qpm
    except ImportError:  # 直接以脚本方式运行时
        import qmt_pytdx_minute as _qpm
    return _qpm.fetch(codes, raw)


def _tick_available() -> bool:
    """逐笔(tick)五档是否可用; miniQMT 停用后默认不可用."""
    return os.environ.get("DRAGON_TICK_SOURCE", "none") == "qmt"


def _derive_intraday(day: str, frames: Dict[str, pd.DataFrame],
                     limits: Dict[str, float],
                     source: str = "qmt") -> List[tuple]:
    """由 1 分钟线提取首封/最后封板/开板次数/板上成交额.

    只对当日触板的股票计算; 触板未封的行也保留, 首封时间为空。
    """
    out: List[tuple] = []
    for code, df in frames.items():
        limit = limits.get(code)
        if limit is None or df is None or df.empty:
            continue
        first = last = None
        open_times = 0
        board_amount = 0.0
        prev_sealed = False
        for idx, r in df.iterrows():
            close = float(r.get("close") or 0)
            amount = float(r.get("amount") or 0)
            sealed = abs(close - limit) < 1e-6
            if sealed:
                hm = _fmt_time(idx)
                if first is None:
                    first = hm
                last = hm
                board_amount += amount
            elif prev_sealed:
                open_times += 1
            prev_sealed = sealed
        out.append((day, code, first, last, open_times,
                    round(board_amount, 2), None, None, source))
    return out


def _save_intraday(rows: List[tuple]) -> int:
    if not rows:
        return 0
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            execute_values(cur, f"""
                INSERT INTO {INTRADAY_TABLE}
                (trade_date, stock_code, first_seal_time, last_seal_time,
                 open_times, board_amount, seal_amount_close,
                 seal_amount_max, source)
                VALUES %s
                ON CONFLICT (trade_date, stock_code) DO UPDATE SET
                    first_seal_time=EXCLUDED.first_seal_time,
                    last_seal_time=EXCLUDED.last_seal_time,
                    open_times=EXCLUDED.open_times,
                    board_amount=EXCLUDED.board_amount,
                    seal_amount_close=COALESCE(
                        EXCLUDED.seal_amount_close,
                        {INTRADAY_TABLE}.seal_amount_close),
                    seal_amount_max=COALESCE(
                        EXCLUDED.seal_amount_max,
                        {INTRADAY_TABLE}.seal_amount_max),
                    source=EXCLUDED.source, created_at=now()
            """, rows, page_size=1000,
                template="(%s,%s,%s,%s,%s,%s,%s,%s,%s)")
        conn.commit()
    finally:
        conn.close()
    return len(rows)


def rebuild_intraday(start: str = "2025-11-14",
                     end: Optional[str] = None) -> Dict[str, Any]:
    """存量重建 D4: 逐日对触板股票取 1 分钟线, 计算首封/开板/板上成交额."""
    ensure_tables()
    end = end or _latest_trade_date()
    days = execute_query(
        f"SELECT DISTINCT trade_date::text AS d FROM {ATTEMPT_TABLE} "
        "WHERE trade_date BETWEEN %s AND %s ORDER BY 1", (start, end))
    total = 0
    for row in days:
        day = str(row["d"])[:10]
        info = execute_query(
            f"SELECT stock_code, limit_price FROM {ATTEMPT_TABLE} "
            "WHERE trade_date = %s", (day,))
        limits = {str(x["stock_code"]): float(x["limit_price"])
                  for x in info if x["limit_price"] is not None}
        if not limits:
            continue
        raw = day.replace("-", "")
        codes = list(limits)
        frames = _fetch_1m(codes, raw)
        rows = _derive_intraday(
            day, frames, limits,
            source=os.environ.get("DRAGON_MINUTE_SOURCE", "local"))
        _save_intraday(rows)
        total += len(rows)
        print(f"[INTRADAY] {day} codes={len(codes)} rows={len(rows)}",
              flush=True)
    return {"ok": True, "start": start, "end": end,
            "days": len(days), "rows": total}


def daily_intraday() -> Dict[str, Any]:
    """每日增量 D4: 从表内最大日期次日起补到最新交易日."""
    latest = _latest_trade_date()
    rows = execute_query(
        f"SELECT MAX(trade_date)::text AS d FROM {INTRADAY_TABLE}")
    last = str(rows[0]["d"])[:10] if rows and rows[0]["d"] else None
    if last:
        start = (_date.fromisoformat(last) + timedelta(days=1)).isoformat()
    else:
        start = (_date.fromisoformat(latest)
                 - timedelta(days=10)).isoformat()
    if start > latest:
        return {"ok": True, "skipped": True, "latest": latest}
    return rebuild_intraday(start, latest)


def _tick_seal(df: pd.DataFrame, limit: float):
    """从 3 秒五档快照取封单额: 买一价等于板价时的买一量 x 板价."""
    last = None
    peak = None
    for r in df.itertuples(index=False):
        bid_price = getattr(r, "bidPrice", None)
        bid_vol = getattr(r, "bidVol", None)
        if bid_price is None or bid_vol is None:
            continue
        try:
            p0 = float(bid_price[0])
            v0 = float(bid_vol[0])
        except Exception:
            continue
        if v0 <= 0 or abs(p0 - limit) >= 1e-6:
            continue
        amount = v0 * 100 * limit
        last = amount
        peak = amount if peak is None else max(peak, amount)
    return last, peak


def _save_seal(rows: List[tuple]) -> int:
    if not rows:
        return 0
    conn = get_connection()
    try:
        with conn.cursor() as cur:
            execute_values(cur, f"""
                UPDATE {INTRADAY_TABLE} AS t SET
                    seal_amount_close = v.close,
                    seal_amount_max = v.peak,
                    created_at = now()
                FROM (VALUES %s) AS v(trade_date, stock_code, close, peak)
                WHERE t.trade_date = v.trade_date::date
                  AND t.stock_code = v.stock_code
            """, rows, page_size=500, template="(%s,%s,%s,%s)")
        conn.commit()
    finally:
        conn.close()
    return len(rows)


def rebuild_seal_amount(start: str = "2026-10-16",
                        end: Optional[str] = None) -> Dict[str, Any]:
    """tick 封单额: 仅最近约 20 个交易日可回补, 逐日批量读取.

    miniQMT 停用后 tick 五档无来源, 默认跳过; 需要时设
    DRAGON_TICK_SOURCE=qmt 恢复原逻辑。跳过后 seal_amount_* 保持原值,
    新行写 NULL(由 _save_intraday 的 COALESCE 保护)。
    """
    if not _tick_available():
        return {"ok": True, "skipped": True,
                "reason": "tick 数据源不可用(DRAGON_TICK_SOURCE!=qmt)"}
    from xtquant import xtdata
    ensure_tables()
    end = end or _latest_trade_date()
    days = execute_query(
        "SELECT DISTINCT trade_date::text AS d FROM dragon_limit_attempt_daily "
        "WHERE sealed IS TRUE AND trade_date BETWEEN %s AND %s ORDER BY 1",
        (start, end))
    total = 0
    for row in days:
        day = str(row["d"])[:10]
        info = execute_query(
            f"SELECT stock_code, limit_price FROM {ATTEMPT_TABLE} "
            "WHERE trade_date=%s AND sealed IS TRUE", (day,))
        limits = {str(x["stock_code"]): float(x["limit_price"])
                  for x in info if x["limit_price"] is not None}
        if not limits:
            continue
        raw = day.replace("-", "")
        codes = list(limits)
        _download(codes, "tick", raw, raw)
        frames = xtdata.get_market_data_ex(
            [], codes, period="tick", start_time=raw, end_time=raw,
            dividend_type="none", fill_data=False)
        out = []
        for code, df in frames.items():
            if code not in limits or df is None or df.empty:
                continue
            close_amt, peak_amt = _tick_seal(df, limits[code])
            if close_amt is None:
                continue
            out.append((day, code, round(close_amt, 2), round(peak_amt, 2)))
        total += _save_seal(out)
        print(f"[SEAL] {day} codes={len(codes)} rows={len(out)}", flush=True)
    return {"ok": True, "start": start, "end": end, "rows": total}


def daily_seal_amount() -> Dict[str, Any]:
    if not _tick_available():
        return {"ok": True, "skipped": True,
                "reason": "tick 数据源不可用(DRAGON_TICK_SOURCE!=qmt)"}
    latest = _latest_trade_date()
    rows = execute_query(
        f"SELECT MAX(trade_date)::text AS d FROM {INTRADAY_TABLE} "
        "WHERE seal_amount_close IS NOT NULL")
    last = str(rows[0]["d"])[:10] if rows and rows[0]["d"] else None
    start = (_date.fromisoformat(last) + timedelta(days=1)).isoformat() if last \
        else "2026-10-16"
    if start > latest:
        return {"ok": True, "skipped": True, "latest": latest}
    return rebuild_seal_amount(start, latest)
