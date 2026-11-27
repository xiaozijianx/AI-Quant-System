# -*- coding: utf-8 -*-
"""
板块规则共享工具（CASE-AI 量化系统 / CASE-A5 共用）

用途:
    统一维护 A 股各板块的涨跌幅限制规则，供 CASE-A5 龙头数据准备的
    "严格涨停"判定使用（dragon_limit_up_daily.limit_pct / is_strict_limit_up）。

规则表（按股票代码前缀）:
    主板  main     600 / 601 / 603 / 605 / 000 / 001 / 002 / 003   涨跌幅限制 10%
    创业板 chinext 300 / 301                                      涨跌幅限制 20%
    科创板 star    688 / 689                                      涨跌幅限制 20%
    北交所 bse     8x / 4x / 920 开头                             涨跌幅限制 30%
    B   股 b       900 / 200 开头                                 涨跌幅限制 10%

关于 ST 股:
    沪深主板风险警示股票（ST / *ST）的涨跌幅限制，自 2026-07-06 起由 5% 上调
    至 10%（交易所 2026-04-24 发布修订《交易规则》，与主板普通股一致）；
    创业板 / 科创板 ST 一直为 20%，北交所 ST 按 30% 处理。
    本模块默认**不区分 ST**，等价于 2026-07-06 之后的口径（实测 `ST标准` +10.05%、
    `ST西王` +10.07% 均落在 10% 涨停价上）。回算更早行情或做逐根标注时，传
    ``is_st=True`` 并给出该根 K 线的交易日 ``bar_date``，2026-07-06 之前的主板 ST
    会自动按 5% 处理：
        limit_pct("600519.SH", is_st=True, bar_date=date(2026, 6, 30))   # 5.0
        limit_pct("600519.SH", is_st=True, bar_date=date(2026, 7, 6))    # 10.0
    PA 页面那条链路的同款规则在
    services/pa_analysis/vendor/pa_agent/ai/ashare_flags.py::board_limit_pct，两处
    常量必须保持一致（tests/pa_analysis/test_board_rules_ashare_sync.py 守着）。
    ``bar_date`` 为空时按当前规则（10%）处理——宁可少判涨停，也不要把涨幅当真。

关于新股 / 次新股:
    上市初期的个股（上市首日及随后数日）涨跌幅规则与常态不同，
    为避免把新股上市初期的异常波动误判为严格涨停，本模块将其排除。
    常量 NEW_STOCK_EXCLUDE_DAYS = 5：当 list_date 与 trade_date 的间隔
    天数 <= 5 时直接返回 False。此处间隔采用"自然日数"（trade_date - list_date），
    与交易日历无关，简单确定且可复现。

判定方式（严格按价格，不用涨跌幅百分比）:
    limit_price = 昨收 × (1 + 涨跌幅限制)，四舍五入到分（逢五进一）
    close_price 与 limit_price 在"分"这一级完全相等才算严格涨停。
    用价格而非近似涨跌幅，可避免前复权换算与百分比舍入带来的误判；
    用 Decimal + ROUND_HALF_UP 而非 Python float 的 round()，是因为
    1.45×1.1=1.595 这类边界在二进制浮点下会算成 1.5949999...，
    被 round() 截成 1.59（交易所口径为 1.60），低价股会成批误判。
"""
from __future__ import annotations

from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

# 新股 / 次新股排除窗口：list_date 距 trade_date 的自然日数 <= 该值时不算严格涨停
NEW_STOCK_EXCLUDE_DAYS = 5

# 主板 ST / *ST 涨跌幅：2026-07-06 起由 5% 上调为 10%（与主板普通股一致）。
# 与 ashare_flags.py 的 _ST_MAIN_RAISE_DATE / _LIMIT_ST_MAIN_LEGACY 同步。
ST_MAIN_LEGACY_PCT = 5.0
ST_MAIN_RAISE_DATE = date(2026, 7, 6)

# "分"这一级的量化单位
_CENT = Decimal("0.01")
_ONE = Decimal("1")
_HUNDRED = Decimal("100")

# 板块代码前缀（按板块定义的优先级顺序排列）
_MAIN_PREFIXES = ("600", "601", "603", "605", "000", "001", "002", "003")
_CHINEXT_PREFIXES = ("300", "301")
_STAR_PREFIXES = ("688", "689")
_BSE_PREFIX = "920"          # 北交所新代码段
_B_PREFIXES = ("900", "200")  # 沪市 B 股 900 / 深市 B 股 200


def _bare_code(stock_code: str) -> str:
    """去掉交易所后缀（如 300466.SZ -> 300466），只保留 6 位数字代码部分。"""
    return stock_code.split(".", 1)[0].strip()


def board_of(stock_code: str) -> str:
    """
    返回股票所属板块标识。

    取值: main / chinext / star / bse / b / other
    """
    code = _bare_code(stock_code)

    if code.startswith(_BSE_PREFIX):
        return "bse"
    if code.startswith(_B_PREFIXES):
        return "b"
    if code.startswith(_CHINEXT_PREFIXES):
        return "chinext"
    if code.startswith(_STAR_PREFIXES):
        return "star"
    if code.startswith(_MAIN_PREFIXES):
        return "main"
    if code.startswith("8") or code.startswith("4"):
        # 北交所 8x / 4x 代码段
        return "bse"
    return "other"


def limit_pct(stock_code: str,
              *,
              is_st: bool = False,
              bar_date: Optional[date] = None) -> float:
    """
    返回该股当日涨跌幅限制（单位: %）。

    主板 / B 股 10.0，创业板 / 科创板 20.0，北交所 30.0。
    主板 ST / *ST：2026-07-06 之前 5.0，之后 10.0；``bar_date`` 缺省按当前规则。
    其它板块按主板 10.0 处理。
    """
    board = board_of(stock_code)
    if board in ("chinext", "star"):
        return 20.0
    if board == "bse":
        return 30.0
    if is_st and bar_date is not None and bar_date < ST_MAIN_RAISE_DATE:
        return ST_MAIN_LEGACY_PCT
    return 10.0


def _to_cents(value) -> Decimal:
    """把价格数值规范到"分"这一级（Decimal + 四舍五入，逢五进一）。"""
    return Decimal(str(value)).quantize(_CENT, rounding=ROUND_HALF_UP)


def limit_price(prev_close, stock_code: str, *, is_st: bool = False,
                bar_date: Optional[date] = None) -> Decimal:
    """
    计算该股当日理论涨停价（按交易所口径，四舍五入到分）。

    参数:
        prev_close: 上一交易日收盘价
        stock_code: 股票代码（可带 .SH / .SZ / .BJ 后缀）
        is_st:      主板 ST / *ST 才需要传 True（2026-07-06 前按 5%）
        bar_date:   该根 K 线的交易日，用于判断 ST 涨跌幅适用哪套规则

    返回:
        涨停价的 Decimal（已量化到 0.01）
    """
    pct = limit_pct(stock_code, is_st=is_st, bar_date=bar_date)
    raw = Decimal(str(prev_close)) * (_ONE + Decimal(str(pct)) / _HUNDRED)
    return raw.quantize(_CENT, rounding=ROUND_HALF_UP)


def is_strict_limit_up(stock_code: str,
                       prev_close: Optional[float],
                       close_price: Optional[float],
                       list_date: Optional[date] = None,
                       trade_date: Optional[date] = None,
                       is_st: bool = False) -> bool:
    """
    判断是否为严格涨停（按价格精确判定）。

    参数:
        stock_code:  股票代码（可带 .SH / .SZ / .BJ 后缀）
        prev_close:  上一交易日收盘价（应为前复权口径，与 close_price 一致）
        close_price: 当日收盘价
        list_date:   上市日期；缺失视为不确定 -> 返回 False
        trade_date:  交易日期；缺失无法判断次新 -> 返回 False
        is_st:       主板 ST / *ST 标记；2026-07-06 之前按 5% 判涨跌停价

    返回:
        True 表示严格涨停；数据不足或处于新股排除窗口时返回 False。
    """
    if prev_close is None or close_price is None:
        return False
    if list_date is None or trade_date is None:
        # 不确定就不算严格，不做任何猜测
        return False

    # 新股 / 次新排除：自然日数 <= NEW_STOCK_EXCLUDE_DAYS 直接不算
    gap_days = (trade_date - list_date).days
    if gap_days <= NEW_STOCK_EXCLUDE_DAYS:
        return False

    # 收盘价与理论涨停价在"分"这一级完全相等才算严格涨停
    return _to_cents(close_price) == limit_price(
        prev_close, stock_code, is_st=is_st, bar_date=trade_date
    )
