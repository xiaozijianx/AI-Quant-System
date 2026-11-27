# -*- coding: utf-8 -*-
"""P0 出口标准验收：5 个交易日 × 每日 3 只票，逐根核对
①时间列 ②状态列 ③质检块 —— 对照数据库原始行独立复算。

不调用大模型：验收对象是「模型看到的东西是否与事实一致」。
"""
from __future__ import annotations

import json
import re
import sys
from datetime import date, datetime, time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import psycopg2  # noqa: E402
from psycopg2.extras import RealDictCursor  # noqa: E402

from services.pa_analysis import datafeed  # noqa: E402
from services.pa_analysis import trading_calendar as cal  # noqa: E402
from pa_agent.ai.prompt_assembler import PromptAssembler  # noqa: E402

N_BARS = 150
ROW_RE = re.compile(r"^\s*(\d+)\s*\|")


def connect():
    return psycopg2.connect(connect_timeout=5, **datafeed._db_config())


def fetch_rows(conn, code: str, as_of: date, limit: int):
    sql = """
        SELECT trade_date, open_price, high_price, low_price, close_price, volume, amount
        FROM trade_stock_daily
        WHERE stock_code = %s AND trade_date <= %s
        ORDER BY trade_date DESC
        LIMIT %s
    """
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(sql, (code, as_of, limit))
        return cur.fetchall()


def limit_pct(code: str, is_st: bool = False, is_delist: bool = False,
              bar_date: date | None = None) -> float:
    """独立复算的板块限制（与 ashare_flags 各写一遍，互为对照）。

    退市整理期：沪深主板 10%、创业板/科创板 20%、北交所 30%；
    首日不设涨跌幅限制（不特殊处理，靠"封板 + 幅度在限制内"双重判定自然排除）。

    主板 ST / *ST：2026-07-06 起由 ±5% 上调为 ±10%（交易所 2026-04-24 修订《交易规则》），
    按 ``bar_date`` 逐根判；不传日期时按新规（10%）。
    """
    bare = code.split(".")[0]
    if bare.startswith(("300", "301", "688", "689")):
        return 20.0
    if bare.startswith(("8", "4", "92")):
        return 30.0
    if is_delist:
        return 10.0
    if is_st and bar_date is not None and bar_date < date(2026, 7, 6):
        return 5.0
    return 10.0


def _tol(prev_close: float) -> float:
    """一分钱对应百分比的一半（吸收四舍五入到分），下限 0.5pp、上限 2.5pp。"""
    return min(2.5, max(0.5, 0.5 * (100.0 * 0.01 / prev_close)))


def truth_status(code: str, prev_close: float | None, row, is_st: bool = False, is_delist: bool = False) -> str:
    """独立复算（不调用 ashare_flags）：封板 + 幅度落在板块限制内才算涨跌停。"""
    o = float(row["open_price"])
    h = float(row["high_price"])
    l = float(row["low_price"])
    c = float(row["close_price"])
    v = float(row["volume"] or 0)
    if v <= 0 and abs(h - l) < 1e-9 and abs(o - c) < 1e-9 and abs(o - h) < 1e-9:
        return "停牌"
    if not prev_close or prev_close <= 0:
        return ""
    bar_date = row["trade_date"]
    if isinstance(bar_date, datetime):
        bar_date = bar_date.date()
    pct = limit_pct(code, is_st, is_delist, bar_date)
    ratio = (c / prev_close - 1) * 100
    tol = _tol(prev_close)
    eps = 1e-6
    one_word = abs(h - l) < 1e-9
    if abs(h - c) < 1e-9 and (pct - tol - eps) <= ratio <= (pct + tol + eps):
        return "一字涨停" if one_word else "涨停"
    if abs(l - c) < 1e-9 and (-pct - tol - eps) <= ratio <= (-pct + tol + eps):
        return "一字跌停" if one_word else "跌停"
    return ""


def pick_one_word(conn, day: date):
    """当日一字板（high==low 且有成交）里挑一只成交额最大的。"""
    sql = """
        SELECT stock_code, close_price, amount
        FROM trade_stock_daily
        WHERE trade_date = %s AND high_price = low_price AND volume > 0
          AND stock_code NOT LIKE '%%.BJ'
        ORDER BY amount DESC NULLS LAST
        LIMIT 8
    """
    with conn.cursor(cursor_factory=RealDictCursor) as cur:
        cur.execute(sql, (day,))
        return cur.fetchall()


def parse_table(text: str):
    rows = []
    for line in text.splitlines():
        if not ROW_RE.match(line):
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 11:
            continue
        rows.append(
            {
                "seq": parts[0],
                "time": parts[1],
                "open": parts[2],
                "high": parts[3],
                "low": parts[4],
                "close": parts[5],
                "yang_yin": parts[6],
                "status": parts[7],
                "volume": parts[8],
                "ema20": parts[9],
                "atr14": parts[10],
            }
        )
    return rows


def audit_case(conn, code: str, day: date, n_bars: int = N_BARS, *, enforce_block: bool = True):
    result = {"code": code, "as_of": day.isoformat(), "n": n_bars, "checks": [], "errors": [], "info": {}}

    def check(name: str, ok: bool, detail: str = ""):
        result["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
        if not ok:
            result["errors"].append(f"{name}: {detail}")

    try:
        frame = datafeed.build_frame(code, "1d", n_bars, as_of=day, enforce_block=enforce_block)
    except Exception as exc:  # noqa: BLE001
        result["blocked"] = True
        result["block_reason"] = str(exc)
        return result

    result["blocked"] = False
    bars = list(frame.bars)
    rows = fetch_rows(conn, code, day, len(bars))
    risk = str((frame.quality or {}).get("risk") or "")
    is_st = risk == "ST"
    is_delist = risk == "退市整理"
    result["info"] = {
        "bars": len(bars),
        "suspend_ratio": (frame.quality or {}).get("suspend_ratio"),
        "adjust": (frame.quality or {}).get("adjust"),
        "name": (frame.quality or {}).get("name"),
        "risk": (frame.quality or {}).get("risk"),
    }

    check("根数", len(bars) == len(rows), f"frame={len(bars)} db={len(rows)}")

    table = PromptAssembler._render_kline_table(frame)
    trows = parse_table(table)
    check("表行数", len(trows) == len(bars), f"table={len(trows)} bars={len(bars)}")

    # 独立复算：逐根对比时间/OHLC/阴阳/状态
    bad_time, bad_ohlc, bad_yy, bad_status = [], [], [], []
    for i, (bar, row, trow) in enumerate(zip(bars, rows, trows)):
        d = row["trade_date"]
        prev = float(rows[i + 1]["close_price"]) if i + 1 < len(rows) else None
        expect_time = f"{d:%Y-%m-%d} 00:00"
        if trow["time"] != expect_time:
            bad_time.append((bar.seq, trow["time"], expect_time))
        for k, dbk in (("open", "open_price"), ("high", "high_price"), ("low", "low_price"), ("close", "close_price")):
            if abs(float(trow[k]) - float(row[dbk])) > 1e-4:
                bad_ohlc.append((bar.seq, k, trow[k], row[dbk]))
        o, c = float(row["open_price"]), float(row["close_price"])
        yy = "阳" if c > o else ("阴" if c < o else "平")
        if trow["yang_yin"].rstrip("线") != yy:
            bad_yy.append((bar.seq, trow["yang_yin"], yy))
        exp = truth_status(code, prev, row, is_st=is_st, is_delist=is_delist)
        if trow["status"] != exp:
            bad_status.append((bar.seq, str(d), trow["status"], exp))

    check("时间列", not bad_time, f"{len(bad_time)} 处不符 例:{bad_time[:3]}")
    check("OHLC", not bad_ohlc, f"{len(bad_ohlc)} 处不符 例:{bad_ohlc[:3]}")
    check("阴阳列", not bad_yy, f"{len(bad_yy)} 处不符 例:{bad_yy[:3]}")
    check("状态列", not bad_status, f"{len(bad_status)} 处不符 例:{bad_status[:3]}")

    # 指标可用性
    nan_ema = sum(1 for t in trows if t["ema20"] == "N/A")
    check("EMA20 覆盖", nan_ema == 0, f"{nan_ema} 根 N/A")

    # 质检块：用独立复算的停牌数校验文案
    my_suspend = 0
    for i, row in enumerate(rows):
        prev = float(rows[i + 1]["close_price"]) if i + 1 < len(rows) else None
        if truth_status(code, prev, row, is_st=is_st, is_delist=is_delist) == "停牌":
            my_suspend += 1
    qtext = PromptAssembler._render_frame_quality_block(frame)
    result["info"]["suspend_bars_truth"] = my_suspend
    result["info"]["quality_len"] = len(qtext)

    ratio = my_suspend / len(rows) if rows else 0
    if ratio >= 0.1:
        check("质检:停牌补行", "停牌补行" in qtext and str(my_suspend) in qtext, qtext[:120])
    else:
        check("质检:停牌补行(应无)", "停牌补行" not in qtext, qtext[:120])
    tail_lag = (frame.quality or {}).get("tail", {}).get("lag_days", 0)
    if tail_lag:
        check("质检:陈旧", "数据陈旧" in qtext and str(tail_lag) in qtext, qtext[:120])
    risk = (frame.quality or {}).get("risk") or ""
    if risk:
        check("质检:风险警示", "风险警示" in qtext, qtext[:120])
    if (frame.quality or {}).get("adjust") == "不复权":
        check("质检:复权口径", "价格口径" in qtext, qtext[:120])
    result["info"]["quality"] = qtext
    counts = {}
    for t in trows:
        counts[t["status"]] = counts.get(t["status"], 0) + 1
    result["info"]["status_counts"] = counts
    return result


def _bar_row(bar):
    return {
        "open_price": bar.open,
        "high_price": bar.high,
        "low_price": bar.low,
        "close_price": bar.close,
        "volume": bar.volume,
    }


def _prev_basis(bars, i: int, timeframe: str) -> float | None:
    """独立实现涨跌停基准：日线取上一根；分钟线取上一交易日最后一根。"""
    if i + 1 >= len(bars):
        return None
    if timeframe == "1d":
        return float(bars[i + 1].close)
    from datetime import datetime, timezone

    cur = datetime.fromtimestamp(bars[i].ts_open / 1000, tz=timezone.utc).date()
    for j in range(i + 1, len(bars)):
        day = datetime.fromtimestamp(bars[j].ts_open / 1000, tz=timezone.utc).date()
        if day < cur:
            return float(bars[j].close)
    return None


def _is_open_session_today(day_text: str) -> bool:
    """``day_text`` 是否就是「今天且尚未收盘」（A 股 15:00 收盘）。"""
    try:
        day = datetime.strptime(str(day_text)[:10], "%Y-%m-%d").date()
    except ValueError:
        return False
    now = datetime.now()
    return day == now.date() and now.time() < time(15, 0)


def audit_frame_table(
    code: str,
    timeframe: str = "1d",
    n_bars: int = 60,
    *,
    enforce_block: bool = True,
    expects: tuple = (),
    as_of: date | None = None,
):
    """不依赖 PG 原表的验收：K 线表逐行 vs 独立复算 + 时间/状态/指标。

    ``expects``：((日期, 时间或 None, 期望状态), ...)，用于钉住已知极端日。
    """
    result = {"code": code, "tf": timeframe, "as_of": str(as_of), "n": n_bars, "checks": [], "errors": [], "info": {}}

    def check(name: str, ok: bool, detail: str = ""):
        result["checks"].append({"name": name, "ok": bool(ok), "detail": detail})
        if not ok:
            result["errors"].append(f"{name}: {detail}")

    try:
        frame = datafeed.build_frame(
            code, timeframe, n_bars, as_of=as_of, enforce_block=enforce_block
        )
    except Exception as exc:  # noqa: BLE001
        result["blocked"] = True
        result["block_reason"] = str(exc)
        return result
    result["blocked"] = False

    bars = list(frame.bars)
    quality = frame.quality or {}
    risk = str(quality.get("risk") or "")
    is_st = risk == "ST"
    is_delist = risk == "退市整理"
    result["info"] = {
        "bars": len(bars),
        "name": quality.get("name"),
        "risk": risk,
        "adjust": quality.get("adjust"),
        "source": quality.get("source"),
        "suspend_bars": quality.get("suspend_bars"),
        "blocked_flag": quality.get("blocked"),
    }

    table = PromptAssembler._render_kline_table(frame)
    trows = parse_table(table)
    check("表行数", len(trows) == len(bars), f"table={len(trows)} bars={len(bars)}")

    bad_time, bad_status, bad_ohlc, bad_yy = [], [], [], []
    for i, (bar, trow) in enumerate(zip(bars, trows)):
        row = _bar_row(bar)
        prev = _prev_basis(bars, i, timeframe)
        exp = truth_status(code, prev, row, is_st=is_st, is_delist=is_delist)
        if trow["status"] != exp:
            bad_status.append((bar.seq, trow["time"], trow["status"], exp))
        for k in ("open", "high", "low", "close"):
            if abs(float(trow[k]) - float(row[f"{k}_price"])) > 1e-4:
                bad_ohlc.append((bar.seq, k, trow[k], row[f"{k}_price"]))
        yy = "阳" if row["close_price"] > row["open_price"] else ("阴" if row["close_price"] < row["open_price"] else "平")
        if trow["yang_yin"].rstrip("线") != yy:
            bad_yy.append((bar.seq, trow["yang_yin"], yy))
        # 时间列：直接用时间戳复算（不经过 datafeed 的格式化函数）
        from datetime import datetime, timezone

        dt = datetime.fromtimestamp(bar.ts_open / 1000, tz=timezone.utc)
        expect_time = dt.strftime("%Y-%m-%d 00:00" if timeframe == "1d" else "%Y-%m-%d %H:%M")
        if trow["time"] != expect_time:
            bad_time.append((bar.seq, trow["time"], expect_time))

    check("时间列", not bad_time, f"{len(bad_time)} 处不符 例:{bad_time[:3]}")
    check("OHLC", not bad_ohlc, f"{len(bad_ohlc)} 处不符 例:{bad_ohlc[:3]}")
    check("阴阳列", not bad_yy, f"{len(bad_yy)} 处不符 例:{bad_yy[:3]}")
    check("状态列", not bad_status, f"{len(bad_status)} 处不符 例:{bad_status[:3]}")

    # 分钟线：交易日历 + 时段完整性（A 股一天 4 根，10:30/11:30/14:00/15:00）
    if timeframe != "1d":
        from collections import Counter
        from datetime import datetime, timezone

        dates = [datetime.fromtimestamp(b.ts_open / 1000, tz=timezone.utc).date() for b in bars]
        clock = [datetime.fromtimestamp(b.ts_open / 1000, tz=timezone.utc).strftime("%H:%M") for b in bars]
        allowed = {"10:30", "11:30", "14:00", "15:00"}
        bad_clock = [(b.seq, c) for b, c in zip(bars, clock) if c not in allowed]
        check("分钟时段", not bad_clock, f"{len(bad_clock)} 根非标准时段 例:{bad_clock[:3]}")
        calendar_days = set(cal.trading_days(min(dates), max(dates)))
        # 当日盘中：PG 交易日历只到「已收盘录入的最后一个交易日」，
        # 今天的分钟线是实时快照，日历表里还没有今天 → 最新一天单独放行。
        live_day = max(dates) if max(dates) not in calendar_days else None
        if live_day is not None:
            last_db_day = max(calendar_days) if calendar_days else None
            if last_db_day is not None and live_day.isoformat() > last_db_day.isoformat():
                result["info"]["live_day"] = live_day.isoformat()
            else:
                live_day = None
        off_calendar = sorted({d for d in dates if d not in calendar_days and d != live_day})
        check("分钟所在日", not off_calendar, f"非交易日 {[str(d) for d in off_calendar][:3]}")
        per_day = Counter(dates)
        graded = {d: c for d, c in per_day.items() if d != live_day}
        full_days = sum(1 for c in graded.values() if c == 4)
        check(
            "每日 4 根",
            full_days >= len(graded) - 1,
            f"{full_days}/{len(graded)} 天满 4 根，例:{dict(list(graded.items())[:3])}",
        )
        result["info"]["days"] = len(per_day)

    # 指标覆盖：缺值只允许出现在表尾的最旧几根（warmup 不足的部分）
    nan_idx = [i for i, t in enumerate(trows) if t["ema20"] == "N/A"]
    tail_start = len(trows) - len(nan_idx)
    tail_ok = nan_idx == list(range(tail_start, len(trows)))
    check(
        "EMA20 覆盖",
        tail_ok and len(nan_idx) <= 50,
        f"{len(nan_idx)} 根 N/A，{'仅表尾最旧段' if tail_ok else '中间缺值'}",
    )
    result["info"]["ema_missing"] = len(nan_idx)

    # 钉住的极端日
    for item in expects:
        want_day, want_clock, want_status = item
        hit = [
            t
            for t in trows
            if t["time"].startswith(str(want_day)) and (not want_clock or want_clock in t["time"])
        ]
        got = hit[0]["status"] if hit else "<缺失>"
        if not hit and _is_open_session_today(want_day):
            # 盘中钉「今天」的日线/小时线：数据源把它标成未收盘，装配器会按规则丢弃，
            # 此时「缺失」才是正确行为（用半天数据去判形态会得出错误的封板结论）。
            check(
                f"钉住 {want_day} {want_clock or ''}",
                True,
                "今日盘中根已按「未收盘」丢弃（预期行为）",
            )
            result["info"]["dropped_today"] = True
            continue
        check(f"钉住 {want_day} {want_clock or ''}", got == want_status, f"表内={got!r} 期望={want_status!r}")

    counts = {}
    for t in trows:
        counts[t["status"]] = counts.get(t["status"], 0) + 1
    result["info"]["status_counts"] = counts
    result["info"]["quality"] = PromptAssembler._render_frame_quality_block(frame)
    return result


def main():
    conn = connect()
    today = date.today()
    days = cal.trading_days(date(today.year, 1, 1), today)[-5:]
    print("验收交易日:", [d.isoformat() for d in days])

    cases = []
    for idx, day in enumerate(days):
        picked = pick_one_word(conn, day)
        anomaly = None
        for row in picked:
            if row["stock_code"] not in ("600519.SH", "601326.SH", "688121.SH"):
                anomaly = row["stock_code"]
                break
        roster = ["600519.SH", "601326.SH"]
        if anomaly:
            roster.append(anomaly)
        else:
            roster.append("688121.SH")
        for code in roster:
            cases.append((code, day))

    # 额外：科创板 ST/退市、主板 ST（5% 限制）、必须被拒绝的样本
    cases.append(("688121.SH", days[-1]))
    cases.append(("000010.SZ", days[2]))
    cases.append(("000488.SZ", days[3]))
    cases.append(("301139.SZ", days[-1], 60))

    out = []
    for item in cases:
        code, day = item[0], item[1]
        n_bars = item[2] if len(item) > 2 else N_BARS
        res = audit_case(conn, code, day, n_bars)
        res["suite"] = "A-日线五日"
        out.append(res)
        flag = "BLOCKED" if res.get("blocked") else ("PASS" if not res["errors"] else "FAIL")
        print(f"{day} {code:<11} {flag} {res.get('block_reason', '')[:60]}")
        for err in res["errors"][:4]:
            print("    ✗", err)

    # ── 套件 B：北交所 30%（PG 无 .BJ 数据，全程走 AkShare 实时快照） ──────────
    bj_cases = [
        ("920001.BJ", 170, (("2026-03-05", None, "涨停"),)),
        ("920006.BJ", 170, (("2026-10-16", None, "涨停"),)),
        ("920007.BJ", 170, (("2026-11-05", None, "涨停"),)),
        ("920010.BJ", 170, (("2026-03-03", None, "涨停"),)),
        ("920012.BJ", 138, (("2026-04-17", None, "涨停"),)),
        ("920014.BJ", 170, (("2026-03-03", None, "涨停"),)),
    ]
    print("\n套件 B 北交所 30%")
    for code, n_bars, expects in bj_cases:
        res = audit_frame_table(code, "1d", n_bars, expects=expects)
        res["suite"] = "B-北交所"
        out.append(res)
        flag = "BLOCKED" if res.get("blocked") else ("PASS" if not res["errors"] else "FAIL")
        print(f"{code:<11} {flag} {res.get('block_reason', '')[:70]}")
        for err in res["errors"][:4]:
            print("    ✗", err)

    # ── 套件 C：60 分钟线逐根对账（时段/日历/涨跌停基准） ─────────────────────
    intraday_cases = [
        ("600519.SH", 60, ()),
        ("600584.SH", 80, (("2026-11-04", "15:00", "涨停"),)),
        ("601326.SH", 60, ()),
    ]
    print("\n套件 C 60 分钟线")
    for code, n_bars, expects in intraday_cases:
        res = audit_frame_table(code, "1h", n_bars, expects=expects)
        res["suite"] = "C-60分钟"
        out.append(res)
        flag = "BLOCKED" if res.get("blocked") else ("PASS" if not res["errors"] else "FAIL")
        print(f"{code:<11} {flag} {res.get('block_reason', '')[:70]}")
        for err in res["errors"][:4]:
            print("    ✗", err)

    # ── 套件 D：退市整理期涨跌幅规则（首日无限制 / 次日起 10%·20%） ───────────
    delist_cases = [
        (
            "002731.SZ",
            60,
            (
                ("2026-10-23", None, ""),        # 首日无涨跌幅限制（-59.74%）
                ("2026-10-26", None, "跌停"),
                ("2026-10-27", None, "跌停"),
                ("2026-10-28", None, "涨停"),    # +12.00%：0.25×1.1→0.28（四舍五入到分）
                ("2026-10-29", None, "跌停"),
            ),
        ),
        ("301139.SZ", 60, (("2026-09-30", None, ""),)),   # 创业板退市首日 -72.51%
        ("688121.SH", 60, (("2026-10-19", None, "涨停"), ("2026-10-23", None, "跌停"))),
    ]
    print("\n套件 D 退市整理期")
    for code, n_bars, expects in delist_cases:
        res = audit_frame_table(code, "1d", n_bars, enforce_block=False, expects=expects)
        res["suite"] = "D-退市整理"
        out.append(res)
        flag = "BLOCKED" if res.get("blocked") else ("PASS" if not res["errors"] else "FAIL")
        print(f"{code:<11} {flag} name={res['info'].get('name')} risk={res['info'].get('risk')}")
        for err in res["errors"][:4]:
            print("    ✗", err)

    (ROOT / "outputs" / "pa_p0_audit.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=1, default=str), encoding="utf-8"
    )
    ok = sum(1 for r in out if not r.get("blocked") and not r["errors"])
    fail = sum(1 for r in out if not r.get("blocked") and r["errors"])
    blocked = sum(1 for r in out if r.get("blocked"))
    print(f"\n合计 {len(out)}：PASS={ok} FAIL={fail} BLOCKED={blocked}")
    by_suite: dict[str, list[int]] = {}
    for r in out:
        s = by_suite.setdefault(r.get("suite", "?"), [0, 0, 0])
        if r.get("blocked"):
            s[2] += 1
        elif r["errors"]:
            s[1] += 1
        else:
            s[0] += 1
    for name, (p, f, b) in by_suite.items():
        print(f"  {name:<10} PASS={p} FAIL={f} BLOCKED={b}")
    total_bars = sum(r["info"].get("bars", 0) for r in out if not r.get("blocked"))
    stat = {}
    for r in out:
        for k, v in (r["info"].get("status_counts") or {}).items():
            stat[k] = stat.get(k, 0) + v
    print("核对 K 线根数:", total_bars, " 状态分布:", stat)
    qblocks = sum(1 for r in out if r["info"].get("quality"))
    print("非空质检块:", qblocks)
    conn.close()


if __name__ == "__main__":
    main()
