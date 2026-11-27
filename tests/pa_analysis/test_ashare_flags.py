# -*- coding: utf-8 -*-
"""A 股涨跌停 / 一字板 / 停牌 判定（`vendor/pa_agent/ai/ashare_flags.py`）。

这些规则是整个数据可信层的根：判错一条，模型就会把「触板未封」读成「涨停」，
把「一字跌停」读成「十字星」。
"""
from __future__ import annotations

from datetime import date, timedelta

from tests.pa_analysis._support import make_frame

from services.pa_analysis.vendor.pa_agent.ai.ashare_flags import (
    bar_status_flags,
    board_limit_pct,
    is_suspended_bar,
)


def test_board_limit_by_market():
    assert board_limit_pct("600519.SH") == 10.0        # 主板
    assert board_limit_pct("000001.SZ") == 10.0        # 主板（深）
    assert board_limit_pct("300750.SZ") == 20.0        # 创业板
    assert board_limit_pct("688121.SH") == 20.0        # 科创板
    assert board_limit_pct("920001.BJ") == 30.0        # 北交所
    # 主板 ST：2026-07-06 起由 ±5% 上调为 ±10%，与主板普通股一致
    assert board_limit_pct("600519.SH", is_st=True) == 10.0
    assert board_limit_pct("600519.SH", is_st=True, bar_date=date(2026, 7, 3)) == 5.0
    assert board_limit_pct("600519.SH", is_st=True, bar_date=date(2026, 7, 6)) == 10.0
    assert board_limit_pct("300750.SZ", is_st=True) == 20.0           # 创业板 ST 不吃主板 ST 档
    assert board_limit_pct("002731.SZ", is_st=True, is_delist=True) == 10.0  # 退市整理


def test_st_limit_rule_switches_on_2026_07_06():
    """同一 +5% 幅度：新规前是涨停，新规后不再是涨停（5% 板已取消）。"""
    import dataclasses

    def st_frame(new_day: date, prev_close: float = 9.52):
        # 新→旧：先铺一段平淡日线，再放「+5.04% 封板」与它的前一根
        rows = _filler() + [
            (new_day, prev_close, round(prev_close * 1.05, 2),
             prev_close, round(prev_close * 1.05, 2), 1000.0),
            (new_day - timedelta(days=3), prev_close, prev_close, prev_close, prev_close, 1000.0),
        ]
        frame = make_frame(rows, symbol="600519.SH")
        # KlineFrame 是 frozen dataclass，风险标记只能重建
        return dataclasses.replace(frame, quality={"risk": "ST"})

    old = bar_status_flags(st_frame(date(2026, 6, 30)))
    new = bar_status_flags(st_frame(date(2026, 8, 4)))
    # 新→旧：0 是填充段最新一根，-2 是「+5% 那根」，-1 是它的前一根
    assert old[-2] == "涨停", old
    assert new[-2] == "", new


def test_suspended_bar():
    from pa_agent.data.base import KlineBar

    zero = KlineBar(seq=1, ts_open=0.0, open=10.0, high=10.0, low=10.0, close=10.0,
                    volume=0.0, amount=0.0, pct_chg=0.0, closed=True)
    assert is_suspended_bar(zero) is True
    flat_but_traded = KlineBar(seq=1, ts_open=0.0, open=10.0, high=10.0, low=10.0,
                               close=10.0, volume=1000.0, amount=1e4,
                               pct_chg=0.0, closed=True)
    assert is_suspended_bar(flat_but_traded) is False


def _filler(n: int = 30) -> list:
    """指标需要暖机，先铺一段平淡的日线（价格恒定、有成交）。"""
    from datetime import date as _d

    return [(_d(2026, 9, 1) + timedelta(days=i), 10.0, 10.1, 9.9, 10.0, 1000.0)
            for i in range(n)]


def _two_bars(prev_close: float, o: float, h: float, l: float, c: float,
              *, symbol: str = "600519.SH"):
    d1, d0 = date(2026, 11, 4), date(2026, 11, 5)
    return make_frame(_filler() + [
        (d0, o, h, l, c, 1000.0),
        (d1, prev_close, prev_close, prev_close, prev_close, 1000.0),
    ], symbol=symbol)


def test_limit_up_sealed():
    # 主板 10%：前收 10.00 → 涨停价 11.00，收在 11.00 且最高 11.00 = 封住
    frame = _two_bars(10.0, 10.8, 11.0, 10.8, 11.0)
    flags = bar_status_flags(frame)
    assert flags[0] in ("涨停", "一字涨停"), flags


def test_limit_up_touched_but_not_sealed():
    # 触板未封：最高摸到 11.00，但收 10.95 → 不能算涨停（这是回放里出现过的误报）
    frame = _two_bars(10.0, 10.8, 11.0, 10.8, 10.95)
    flags = bar_status_flags(frame)
    assert flags[0] == "", flags


def test_limit_down_sealed():
    frame = _two_bars(10.0, 9.5, 9.6, 9.0, 9.0)
    assert bar_status_flags(frame)[0] in ("跌停", "一字跌停")


def test_one_word_limit_up():
    # 一字板：开=高=低=收=涨停价
    frame = _two_bars(10.0, 11.0, 11.0, 11.0, 11.0)
    assert bar_status_flags(frame)[0] == "一字涨停"


def _intraday_rows(days: int, sessions_close, start=date(2026, 10, 20)):
    from tests.pa_analysis._support import day_ms

    sessions = ((10.5, sessions_close[0]), (11.5, sessions_close[1]),
                (14.0, sessions_close[2]), (15.0, sessions_close[3]))
    rows = []
    for i in range(days):
        day = start + timedelta(days=i)
        for hour, close in sessions:
            rows.append((day_ms(day) + hour * 3600_000, close - 0.05, close,
                         close - 0.05, close, 100.0))
    return rows, start + timedelta(days=days)


def test_intraday_uses_previous_day_close():
    """分钟线要用「上一交易日最后一根收盘」做基准，而不是上一根分钟线。"""
    from tests.pa_analysis._support import day_ms, make_frame_ms

    rows, nxt = _intraday_rows(12, (9.90, 9.95, 9.98, 10.00))
    # 次日第一根即一字涨停：前收 10.00 → 11.00，开=高=低=收
    rows.append((day_ms(nxt) + 10.5 * 3600_000, 11.0, 11.0, 11.0, 11.0, 100.0))

    flags = bar_status_flags(make_frame_ms(rows, timeframe="1h"))
    assert flags[0] == "一字涨停", flags


def test_intraday_limit_up_not_recounted():
    """同一交易日第二根不能再算一次涨停（基准是上一交易日收盘，不是上一根）。"""
    from tests.pa_analysis._support import day_ms, make_frame_ms

    rows, nxt = _intraday_rows(12, (9.90, 9.95, 9.98, 10.00))
    rows.append((day_ms(nxt) + 10.5 * 3600_000, 10.60, 11.00, 10.60, 11.00, 100.0))
    rows.append((day_ms(nxt) + 11.5 * 3600_000, 11.00, 12.10, 11.00, 12.10, 100.0))

    flags = bar_status_flags(make_frame_ms(rows, timeframe="1h"))
    assert flags[1] == "涨停", flags          # 第一根封在涨停价上
    assert flags[0] not in ("涨停", "一字涨停"), flags  # 第二根是「已封死后继续走高」


def test_suspended_flagged_first():
    frame = make_frame([
        (date(2026, 11, 5), 10.0, 10.0, 10.0, 10.0, 0.0),
        (date(2026, 11, 4), 10.1, 10.2, 10.0, 10.1, 1000.0),
    ])
    assert bar_status_flags(frame)[0] == "停牌"
