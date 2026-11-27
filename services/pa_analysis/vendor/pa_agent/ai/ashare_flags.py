"""A 股涨跌停 / 一字板 / 停牌标记（本地补丁）。

上游 PA_Agent 面向期货·外汇的 5 分钟图，K 线里不存在「封板」「停牌」这种状态；
A 股日线上涨跌停（尤其一字板）会被几何特征判成 flat / doji，
模型据此会把「封死无法成交」误读成「平台整理或十字星」。

本模块只做一件事：按板块涨跌幅限制 + 成交量判定每根 K 线的状态，
供 K 线表多渲染一列「状态」，让模型能区分「极限棒」「普通窄幅棒」「当日根本没交易」。

停牌口径（实测本系统 `trade_stock_daily` 的存储约定）：
停牌日**不是缺行**，而是补一行 `volume=0` 且 `O=H=L=C` 的平盘 K 线
（全库 235,886 / 14,485,344 行，占 1.6%，全部满足该特征）。
这类行几何上必然被判成 doji/flat，若不标注，「停牌」会被读成「十字星」或「窄幅整理」。
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Any, Sequence

#: 板块涨跌幅限制（%）。与 lib/board_rules.py 口径保持一致：
#: 主板 10%，创业板/科创板 20%，北交所 30%；
#: 主板风险警示股（ST/*ST）在 2026-07-06 前为 5%，新规实施后与主板一致 10%。
_LIMIT_MAIN = 10.0
_LIMIT_ST_MAIN_LEGACY = 5.0
_LIMIT_GROWTH = 20.0
_LIMIT_BSE = 30.0

#: 沪深主板风险警示股涨跌幅由 5% 上调至 10% 的生效日
#: （交易所 2026-04-24 发布修订《交易规则》，2026-07-06 正式实施）。
#: 判定按「每根 K 线的交易日」取当期规则，跨新规的窗口不会整段用错口径。
_ST_MAIN_RAISE_DATE = date(2026, 7, 6)

#: 停牌判定：成交量为 0 且四价全等（本系统日 K 库的补行约定）
_SUSPEND_VOLUME_EPS = 1e-9

#: 幅度比较的浮点容差（百分点），只吸收 float 舍入，不放大判定窗口
_RATIO_EPS = 1e-6


def is_suspended_bar(bar: Any) -> bool:
    """当日是否无成交（停牌补行）。"""
    try:
        volume = float(getattr(bar, "volume", 0.0) or 0.0)
        o = float(getattr(bar, "open", 0.0) or 0.0)
        h = float(getattr(bar, "high", 0.0) or 0.0)
        l = float(getattr(bar, "low", 0.0) or 0.0)
        c = float(getattr(bar, "close", 0.0) or 0.0)
    except Exception:  # noqa: BLE001
        return False
    if volume > _SUSPEND_VOLUME_EPS:
        return False
    return abs(h - l) < 1e-9 and abs(o - c) < 1e-9 and abs(o - h) < 1e-9


def board_limit_pct(
    symbol: str,
    *,
    is_st: bool = False,
    is_delist: bool = False,
    bar_date: date | None = None,
) -> float:
    """按证券代码 + 交易日推断涨跌幅限制（%）。

    规则表（2026-11-16 按交易所新规更新；历史样本见 docs/价格行为分析-P0出口验收.md 附录 B）：

    ==========  ==========  ==================================  ==================
    板块        常规        ST / *ST                            退市整理期（次日起）
    ==========  ==========  ==================================  ==================
    沪深主板    ±10%        ±5%（<2026-07-06）→ ±10%           ±10%
    创业板      ±20%        ±20%                                ±20%
    科创板      ±20%        ±20%                                ±20%
    北交所      ±30%        不区分                              ±30%
    ==========  ==========  ==================================  ==================

    沪深主板风险警示股（ST/*ST）的 5% 限制已于 2026-07-06 起上调为 10%
    （交易所 2026-04-24 发布修订《交易规则》，与主板普通股一致）。
    涨跌停按**每根 K 线的交易日**取当期规则，因此跨新规的窗口不会整段用错口径：
    ``bar_date`` 缺省（None）按「当前规则」处理。

    退市整理期**首个交易日不设涨跌幅限制**（实测 002731.SZ -59.74%、
    301139.SZ -72.51%），该日由「封板 + 幅度落在限制内」的双重判定天然排除，
    不需要单独分支；这里只解决「退市整理期的 ST 股仍是 10%/20%，不是 5%」。

    ``is_st`` / ``is_delist`` 由调用方从 ``frame.quality["risk"]`` 给出
    （"ST" / "退市整理"），缺省按正常股票处理。
    """
    code = (symbol or "").strip().upper()
    for suffix in (".SH", ".SZ", ".BJ"):
        if code.endswith(suffix):
            code = code[: -len(suffix)]
            break
    if not code.isdigit() or len(code) != 6:
        return _LIMIT_MAIN
    if code.startswith(("300", "301", "688", "689")):
        return _LIMIT_GROWTH
    if code.startswith(("8", "4", "92")):
        return _LIMIT_BSE
    if is_delist:
        # 退市整理期：主板恢复 10%（简称形如「萃华退」，不是 5%）
        return _LIMIT_MAIN
    if is_st:
        # 主板（600/601/603/605 与 000/001/002/003）风险警示股：
        # 新规（2026-07-06）前 5%，之后与普通股一致 10%
        if bar_date is not None and bar_date < _ST_MAIN_RAISE_DATE:
            return _LIMIT_ST_MAIN_LEGACY
        return _LIMIT_MAIN
    return _LIMIT_MAIN


def _bar_day(ts_open_ms: Any) -> Any:
    """K 线时间戳 → 交易日（与 trading_calendar.ts_to_date 同口径：UTC 零点）。"""
    try:
        return datetime.utcfromtimestamp(float(ts_open_ms) / 1000.0).date()
    except Exception:  # noqa: BLE001
        return None


def _prev_trading_day_close(bars: Sequence[Any], index: int) -> float:
    """分钟线专用：取「上一个交易日最后一根」的收盘价作为涨跌停基准。

    A 股日线的涨跌幅限制以**前收盘**为基准，分钟线里相邻两根只隔 1 小时，
    拿上一根分钟线的收盘去算 10% 会永远算不出涨跌停（2026-11-05 修正）。
    bars 为新→旧，因此第一根日期更早的 bar 就是上一交易日的收盘。
    """
    if index + 1 >= len(bars):
        return 0.0
    current = _bar_day(getattr(bars[index], "ts_open", 0))
    if current is None:
        return 0.0
    for j in range(index + 1, len(bars)):
        day = _bar_day(getattr(bars[j], "ts_open", 0))
        if day is not None and day < current:
            return float(getattr(bars[j], "close", 0.0) or 0.0)
    return 0.0


def bar_status_flags(frame: Any) -> list[str]:
    """为 frame.bars（新→旧）逐根生成状态标记。

    取值：停牌 / 涨停 / 跌停 / 一字涨停 / 一字跌停 / 空串。

    判定口径（2026-11-05 由出口验收修正，2026-11-16 按新规更新板块/ST 口径，
    见 docs/价格行为分析-P0出口验收.md）：
    * 停牌优先：零成交平盘行既不是涨停也不是十字星；
    * **封板**才叫涨跌停：收盘价必须贴在当日最高/最低（``high == close`` /
      ``low == close``），只是盘中触板、收盘又打开的不算；
    * 涨跌幅限制按**板块**取：主板 10%、创业板/科创板 20%、北交所 30%；
      主板 ST/*ST 在 2026-07-06 前 5%、之后 10%，按**该根 K 线的交易日**判断；
    * 涨跌幅基准：日线用上一根，**分钟线用上一交易日最后一根**；
    * 幅度容差按「半个最小价位」动态计算：低价股（如退市整理期 0.25 元的
      ±10% 限制，四舍五入到分后是 +12.00%）固定容差必然漏判；
    * 幅度明显超出板块限制（如退市整理期首日无涨跌幅限制的 -59%/-72%）不标记，
      否则会把无限制的暴跌当成跌停。
    """
    bars: Sequence[Any] = getattr(frame, "bars", ()) or ()
    quality = getattr(frame, "quality", None) or {}
    risk = str(quality.get("risk") or "")
    is_st = risk == "ST"
    is_delist = risk == "退市整理"
    symbol = getattr(frame, "symbol", "")
    intraday = str(getattr(frame, "timeframe", "1d") or "1d") != "1d"
    # 默认按当前规则；逐根判定时用该根的交易日重新取，跨「主板 ST 5%→10%」新规的窗口不会整段错配
    pct_now = board_limit_pct(symbol, is_st=is_st, is_delist=is_delist)
    flags: list[str] = []
    for i, bar in enumerate(bars):
        if is_suspended_bar(bar):
            flags.append("停牌")
            continue
        if i + 1 >= len(bars):
            flags.append("")
            continue
        pct = pct_now
        if is_st and not is_delist:
            bar_day = _bar_day(getattr(bar, "ts_open", 0))
            if bar_day is not None:
                pct = board_limit_pct(symbol, is_st=True, bar_date=bar_day)
        if intraday:
            prev_close = _prev_trading_day_close(bars, i)
        else:
            prev_close = float(getattr(bars[i + 1], "close", 0.0) or 0.0)
        close = float(getattr(bar, "close", 0.0) or 0.0)
        high = float(getattr(bar, "high", 0.0) or 0.0)
        low = float(getattr(bar, "low", 0.0) or 0.0)
        if prev_close <= 0 or close <= 0:
            flags.append("")
            continue
        ratio = (close / prev_close - 1.0) * 100.0
        # 一分钱对应的百分比，取一半作为「四舍五入到分」的容差；
        # 下限 0.5pp 兜住复权/北交所少量数据源的漂移，上限 2.5pp 兜住低价股。
        tick_pct = 100.0 * 0.01 / prev_close
        tol = min(2.5, max(0.5, 0.5 * tick_pct))
        one_word = high > 0 and abs(high - low) < 1e-9
        # 双边判定：幅度必须落在「限制 ± 舍入误差」内。只判下界会把
        # 超出限制的异常日（退市整理首日、除权错位）误标成跌停。
        # _RATIO_EPS 吸收浮点误差：0.28/0.25 算出来是 12.000000000000001%，
        # 正好卡在 +12.00% 的边界上会被漏判（实测 002731.SZ 2026-10-28）。
        lo_up, hi_up = pct - tol - _RATIO_EPS, pct + tol + _RATIO_EPS
        lo_dn, hi_dn = -pct - tol - _RATIO_EPS, -pct + tol + _RATIO_EPS
        sealed_up = abs(high - close) < 1e-9 and lo_up <= ratio <= hi_up
        sealed_down = abs(low - close) < 1e-9 and lo_dn <= ratio <= hi_dn
        if sealed_up:
            flags.append("一字涨停" if one_word else "涨停")
        elif sealed_down:
            flags.append("一字跌停" if one_word else "跌停")
        else:
            flags.append("")
    return flags
