# -*- coding: utf-8 -*-
"""等待收盘时钟（`services/pa_analysis/datafeed.py`）。

原来只用 ``weekday() < 5`` 判断「今天会不会形成新 K 线」，工作日放假（国庆、
春节、调休）时会误判成「还在盘中」，服务端就会空等到 15:00 再抓一次没变化的
数据。这里锁住「节假日没有正在形成的 K 线」这一条。
"""
from __future__ import annotations

from datetime import date, datetime

from services.pa_analysis import datafeed as df
from services.pa_analysis import trading_calendar as cal


def _force_calendar(days: list[date]):
    """把交易日历换成固定集合，返回还原函数。

    同时把交易所日历（akshare）关掉——测试不能真去联网，也不能因为本机磁盘上
    留着 ``data/cache/trade_dates_akshare.json`` 而让结论随机器变化。
    """
    old = cal.trading_days
    old_ak = cal.exchange_trade_dates
    cal.trading_days = lambda start, end: [d for d in days if start <= d <= end]  # type: ignore[assignment]
    cal.exchange_trade_dates = lambda **_kwargs: None  # type: ignore[assignment]
    cal._day_cache.clear()
    cal._day_source.clear()

    def _restore():
        cal._day_cache.clear()
        cal._day_source.clear()
        cal.exchange_trade_dates = old_ak  # type: ignore[assignment]
        cal.trading_days = old

    return _restore


def test_holiday_has_no_forming_bar():
    """国庆 10:00：库里没有这一天，也不知道未来，按法定节假日判为休市。"""
    restore = _force_calendar([date(2026, 9, 30)])
    try:
        now = datetime(2026, 10, 1, 10, 0)
        assert df._in_forming_window("1d", now) is False
        clock = df.bar_clock("1d", now=now)
        assert clock["already_closed"] is True, clock
        assert clock["seconds"] == 0, clock
    finally:
        restore()


def test_weekend_has_no_forming_bar():
    restore = _force_calendar([date(2026, 11, 13)])
    try:
        assert df._in_forming_window("1d", datetime(2026, 11, 14, 10, 0)) is False
    finally:
        restore()


def test_trading_day_waits_until_close():
    """正常交易日 10:00 提交 → 要等到 15:00，倒计时 5 小时。"""
    restore = _force_calendar([date(2026, 11, 13), date(2026, 11, 16)])
    try:
        now = datetime(2026, 11, 16, 10, 0)
        assert df._in_forming_window("1d", now) is True
        clock = df.bar_clock("1d", now=now)
        assert clock["already_closed"] is False, clock
        assert clock["seconds"] == 5 * 3600, clock
        assert "15:00" in clock["close_at_text"], clock
    finally:
        restore()


def test_after_close_no_wait():
    restore = _force_calendar([date(2026, 11, 16)])
    try:
        clock = df.bar_clock("1d", now=datetime(2026, 11, 16, 15, 30))
        assert clock["already_closed"] is True, clock
        assert clock["seconds"] == 0, clock
    finally:
        restore()


def test_intraday_boundary_on_trading_day():
    restore = _force_calendar([date(2026, 11, 16)])
    try:
        clock = df.bar_clock("15m", now=datetime(2026, 11, 16, 10, 0))
        assert clock["seconds"] == 15 * 60, clock
    finally:
        restore()

def test_market_phase_covers_auction_windows():
    """集合竞价是 A 股特有的两段：09:15–09:25 媒体上叫「开盘竞价」，
    14:57–15:00 是收盘竞价。等待收盘/判断形成中的 K 线都要认得这两段。"""
    restore = _force_calendar([date(2026, 8, 3)])
    try:
        cases = [
            (datetime(2026, 8, 3, 9, 0), "pre_open", "开盘前"),
            (datetime(2026, 8, 3, 9, 20), "auction_open", "开盘集合竞价"),
            (datetime(2026, 8, 3, 9, 27), "pre_session", "等待开盘"),
            (datetime(2026, 8, 3, 10, 0), "session", "盘中"),
            (datetime(2026, 8, 3, 12, 0), "lunch", "午间休市"),
            (datetime(2026, 8, 3, 14, 58), "auction_close", "收盘集合竞价"),
            (datetime(2026, 8, 3, 15, 30), "after_close", "已收盘"),
            (datetime(2026, 8, 8, 10, 0), "off_day", "休市"),
        ]
        for now, phase, text in cases:
            got = df._market_phase(now)
            assert got == (phase, text), (now, got)
            assert df.bar_clock("1d", now=now)["phase"] == phase
    finally:
        restore()


def test_auction_has_no_forming_minute_bar():
    """9:15–9:30 集合竞价期间没有正在形成的分钟 K 线：这段时间的委托不构成
    9:30 之后那根 K 线的成交，等待收盘应为「无需等待」。"""
    restore = _force_calendar([date(2026, 8, 3)])
    try:
        for hh, mm in ((9, 16), (9, 24), (9, 29)):
            now = datetime(2026, 8, 3, hh, mm)
            clock = df.bar_clock("15m", now=now)
            assert clock["seconds"] == 0, (now, clock)
            assert clock["already_closed"] is True
        # 9:31 起 09:45 那根才开始形成
        clock = df.bar_clock("15m", now=datetime(2026, 8, 3, 9, 31))
        assert clock["seconds"] > 0 and clock["close_at_text"] == "09:45", clock
    finally:
        restore()


def test_closing_auction_still_forms_the_bar():
    """14:57–15:00 收盘竞价期间，日线与 15 分钟线的当根 K 线仍在形成（收盘价未定）。"""
    restore = _force_calendar([date(2026, 8, 3)])
    try:
        now = datetime(2026, 8, 3, 14, 58)
        for tf, at in (("1d", "15:00"), ("15m", "15:00")):
            clock = df.bar_clock(tf, now=now)
            assert clock["seconds"] > 0, (tf, clock)
            assert clock["close_at_text"] == at, (tf, clock)
            assert clock["phase"] == "auction_close"
    finally:
        restore()

def test_daily_waits_from_opening_auction():
    """9:15 起日线就当「今天这根在形成」：9:20 勾了等待收盘，等的是 15:00 那根，
    而不是拿昨天的收盘价直接分析（分钟线相反，见 test_auction_has_no_forming_minute_bar）。"""
    restore = _force_calendar([date(2026, 8, 3)])
    try:
        for hh, mm in ((9, 16), (9, 20), (9, 24)):
            now = datetime(2026, 8, 3, hh, mm)
            clock = df.bar_clock("1d", now=now)
            assert clock["seconds"] > 0, (now, clock)
            assert clock["close_at_text"] == "15:00", clock
            assert clock["phase"] == "auction_open"
    finally:
        restore()
