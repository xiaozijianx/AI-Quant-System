# -*- coding: utf-8 -*-
"""交易日历 / 缺口 / 尾端陈旧 / 风险简称（`services/pa_analysis/trading_calendar.py`）。

这些函数平时直接打 PG，测试里把 ``trading_days`` 换成假日历——
被测的是**判定逻辑**，不是数据库。
"""
from __future__ import annotations

from datetime import date, timedelta

from services.pa_analysis import trading_calendar as cal


def _patch_calendar(days: list[date]):
    """把 trading_days 换成固定日历，返回还原函数。"""
    old = cal.trading_days
    cal.trading_days = lambda start, end: [d for d in days if start <= d <= end]  # type: ignore[assignment]
    return lambda: setattr(cal, "trading_days", old)


def _patch_exchange(days):
    """把交易所日历（akshare）换成固定集合，返回还原函数。

    测试不能真去联网：``exchange_trade_dates`` 里有磁盘缓存 + 20 秒超时，
    跑测试时被网络拖住就全乱了。``None`` 表示「拉不到」。
    """
    old = cal.exchange_trade_dates
    frozen = frozenset(days) if days is not None else None
    cal.exchange_trade_dates = lambda **_kwargs: frozen  # type: ignore[assignment]
    return lambda: setattr(cal, "exchange_trade_dates", old)


def _days(start: date, n: int) -> list[date]:
    """连续 n 个工作日。"""
    out, cur = [], start
    while len(out) < n:
        if cur.weekday() < 5:
            out.append(cur)
        cur += timedelta(days=1)
    return out


def test_detect_gaps_internal_only():
    days = _days(date(2026, 10, 1), 10)
    restore = _patch_calendar(days)
    try:
        # 缺第 4~6 个交易日（10-06 ~ 10-08），窗口内部；bar_dates 必须是「新到旧」
        kept = [days[i] for i in (0, 1, 2, 6, 7, 8, 9)]
        gaps = cal.detect_gaps("600519.SH", list(reversed(kept)))
        assert len(gaps) == 1, gaps
        gap = gaps[0]
        assert gap.days == 3, gap
        assert gap.start == days[3] and gap.end == days[5], gap
        assert gap.after_seq == 1      # 更新的一侧（10-09 是最新一根）
        assert gap.before_seq == 5     # 更旧的一侧（10-05 是第 5 根）
        text = gap.as_text()
        assert days[3].strftime("%m-%d") in text and days[5].strftime("%m-%d") in text
        assert "3 个交易日" in text
    finally:
        restore()


def test_detect_gaps_ignores_window_edges():
    """窗口开头（未上市）与窗口末尾（尾端陈旧）都不算缺口。"""
    days = _days(date(2026, 10, 1), 10)
    restore = _patch_calendar(days)
    try:
        bars = [days[i] for i in (3, 4, 5, 6, 7)]   # 前 3 天、后 2 天都不在窗口里
        assert cal.detect_gaps("600519.SH", bars) == []
    finally:
        restore()


def test_detect_gaps_empty_input():
    assert cal.detect_gaps("600519.SH", []) == []


def test_stale_tail_counts_trading_days():
    days = _days(date(2026, 10, 1), 10)
    restore = _patch_calendar(days)
    try:
        info = cal.stale_tail(days[4], today=days[9])
        assert info["lag_days"] == 5, info
        assert info["last_bar"] == days[4].isoformat()
        # 最新一根就是今天 → 不陈旧
        assert cal.stale_tail(days[9], today=days[9])["lag_days"] == 0
    finally:
        restore()


def test_risk_name_flags():
    st = cal.risk_name_flags("*ST卓然")
    assert st["is_st"] is True and st["risk"] == "ST"
    dl = cal.risk_name_flags("萃华退")
    assert dl["is_delist"] is True and dl["risk"] == "退市整理"
    normal = cal.risk_name_flags("贵州茅台")
    assert normal["is_st"] is False and normal["is_delist"] is False and normal["risk"] == ""


def test_is_trading_day_uses_calendar_first():
    """库里有日历就按日历判定（含长假后的首个交易日）。"""
    days = [date(2026, 11, 11), date(2026, 11, 12), date(2026, 11, 13)]
    restore = _patch_calendar(days)
    restore_ak = _patch_exchange(None)
    cal._day_cache.clear()
    try:
        assert cal.is_trading_day(date(2026, 11, 13)) is True
        assert cal.is_trading_day(date(2026, 11, 12)) is True   # 历史中段，不能因为不是最新就当休市
        assert cal.is_trading_day(date(2026, 11, 14)) is False  # 周六
        # 晚于库里最新交易日（今天盘中还没落库）→ 走交易所日历/节假日推算
        assert cal.is_trading_day(date(2026, 11, 16)) is True
        assert cal.calendar_source(date(2026, 11, 13)) == "pg"
    finally:
        restore()
        restore_ak()
        cal._day_cache.clear()
        cal._day_source.clear()


def test_is_trading_day_uses_exchange_calendar():
    """库里还没有的日期，用交易所日历（akshare）判——这就是 2027 年以后的来源。"""
    restore = _patch_calendar([])   # 连库失败 / 库里还没落这一年的数据
    restore_ak = _patch_exchange({date(2027, 1, 4), date(2027, 1, 5)})
    cal._day_cache.clear()
    try:
        assert cal.is_trading_day(date(2027, 1, 4)) is True
        assert cal.calendar_source(date(2027, 1, 4)) == "exchange"
        # 已公布区间内没有这一天 → 休市（2027-01-01 元旦，日历里查不到）
        assert cal.is_trading_day(date(2027, 1, 1)) is False
        assert cal.calendar_source(date(2027, 1, 1)) == "exchange"
    finally:
        restore()
        restore_ak()
        cal._day_cache.clear()
        cal._day_source.clear()


def test_is_trading_day_holiday_fallback():
    """库里、交易所日历都查不到（连库失败 / 联网失败）时用法定节假日推算。"""
    old_connect = cal._connect
    cal._connect = lambda: (_ for _ in ()).throw(RuntimeError("no db"))  # type: ignore[assignment]
    restore_ak = _patch_exchange(None)
    cal._cal_cache.clear()
    cal._day_cache.clear()
    try:
        assert cal.is_trading_day(date(2026, 10, 1)) is False   # 国庆
        assert cal.is_trading_day(date(2026, 2, 17)) is False   # 春节
        assert cal.is_trading_day(date(2026, 11, 14)) is False  # 周六
        assert cal.is_trading_day(date(2026, 11, 16)) is True   # 周一工作日
        assert cal.calendar_source(date(2026, 11, 16)) == "estimated"
    finally:
        cal._connect = old_connect  # type: ignore[assignment]
        restore_ak()
        cal._cal_cache.clear()
        cal._day_cache.clear()
        cal._day_source.clear()


def test_fixed_holidays_survive_missing_calendar():
    """跨年窗口：日历没更新也不能把元旦/劳动节/国庆当交易日。"""
    restore = _patch_calendar([])
    restore_ak = _patch_exchange(None)
    cal._day_cache.clear()
    try:
        assert cal.is_trading_day(date(2027, 1, 1)) is False     # 元旦
        assert cal.is_trading_day(date(2027, 5, 1)) is False     # 劳动节
        assert cal.is_trading_day(date(2027, 10, 1)) is False    # 国庆
        assert cal.is_trading_day(date(2027, 1, 4)) is True      # 普通周一照常估
    finally:
        restore()
        restore_ak()
        cal._day_cache.clear()
        cal._day_source.clear()


def test_ts_to_date_is_beijing_wall_clock():
    """项目约定：时间戳是「墙钟当 UTC」，所以 15:00 的日线还原成当天。"""
    from tests.pa_analysis._support import day_ms

    assert cal.ts_to_date(day_ms(date(2026, 11, 5))) == date(2026, 11, 5)
