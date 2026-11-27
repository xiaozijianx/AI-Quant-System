# -*- coding: utf-8 -*-
"""``lib/board_rules.py`` 与 PA 页面链路（``ashare_flags.py``）的涨跌停口径同步。

两处各有一份涨跌幅规则：``lib/board_rules`` 给 CASE-A5 的严格涨停判定用，
``ashare_flags`` 给 PA 页面的 K 线状态标注 / 提示词用。它们算出来的百分比必须
一样，否则「图表把某根标成涨停、龙头识别却不认」这种自相矛盾就会重现。

本文件只做**常量与口径**的对照，不测两边内部实现。
"""
from __future__ import annotations

from datetime import date

from lib import board_rules as br
from services.pa_analysis.vendor.pa_agent.ai import ashare_flags as af

# 覆盖：主板 / 创业板 / 科创板 / 北交所（新老代码段）/ B 股
CODES = [
    "600519.SH",
    "000001.SZ",
    "300750.SZ",
    "301236.SZ",
    "688981.SH",
    "689009.SH",
    "920001.BJ",
    "830799.BJ",
    "430047.BJ",
    "900901.SH",
    "200011.SZ",
]


def test_st_raise_date_matches():
    """两处「主板 ST 5% → 10%」的生效日必须是同一天。"""
    assert br.ST_MAIN_RAISE_DATE == af._ST_MAIN_RAISE_DATE
    assert br.ST_MAIN_LEGACY_PCT == af._LIMIT_ST_MAIN_LEGACY


def test_limit_pct_matches_for_all_boards():
    for code in CODES:
        assert br.limit_pct(code) == af.board_limit_pct(code), code


def test_st_main_board_switch_on_raise_date():
    """主板 ST：2026-07-06 之前 5%，之后 10%，两处实现逐日对齐。"""
    before, onday, after = date(2026, 7, 3), date(2026, 7, 6), date(2026, 8, 4)
    for day, expected in ((before, 5.0), (onday, 10.0), (after, 10.0)):
        mine = br.limit_pct("600519.SH", is_st=True, bar_date=day)
        theirs = af.board_limit_pct("600519.SH", is_st=True, bar_date=day)
        assert mine == theirs == expected, (day, mine, theirs)


def test_st_on_growth_board_is_always_20():
    """创业板 / 科创板的 ST 一直是 20%，不随 ST 新规变化。"""
    for day in (date(2026, 7, 3), date(2026, 8, 4)):
        assert br.limit_pct("300750.SZ", is_st=True, bar_date=day) == 20.0
        assert af.board_limit_pct("300750.SZ", is_st=True, bar_date=day) == 20.0


def test_default_stays_ten_without_is_st():
    """不传 is_st 时口径不变（等价 2026-07-06 之后），不影响存量调用方。"""
    assert br.limit_pct("600519.SH") == 10.0
    assert br.limit_price(10.0, "600519.SH") == br._to_cents(11.0)


def test_limit_price_follows_st_rule():
    """前收 10.00 的主板 ST：5% 时代涨停价 10.50，10% 时代 11.00。"""
    assert br.limit_price(10.0, "600519.SH", is_st=True, bar_date=date(2026, 6, 30)) == br._to_cents(10.5)
    assert br.limit_price(10.0, "600519.SH", is_st=True, bar_date=date(2026, 7, 6)) == br._to_cents(11.0)


def test_strict_limit_up_respects_st_era():
    """同一根 +5% 的收盘：老规则下算涨停，新规则下不算。"""
    kwargs = dict(
        stock_code="600519.SH",
        prev_close=10.0,
        close_price=10.5,
        list_date=date(2010, 1, 4),
        is_st=True,
    )
    assert br.is_strict_limit_up(trade_date=date(2026, 6, 30), **kwargs) is True
    assert br.is_strict_limit_up(trade_date=date(2026, 8, 4), **kwargs) is False
