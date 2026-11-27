# -*- coding: utf-8 -*-
"""把本系统的行情数据翻译成上游 KlineFrame。

上游只认 ``KlineFrame(symbol, timeframe, bars, indicators, snapshot_ts_local_ms)``，
bars 为**新到旧**排列、带 seq 序号。本模块负责：

* ``1d``       —— 优先读 PostgreSQL ``trade_stock_daily``（本系统日 K 主库，前复权）
* ``1h/15m``   —— 优先走 miniQMT（``xtdata`` 原生周期，前复权，口径与 PG 一致）
* 任一来源失败时回落 AkShare（受权限与限额约束，只做兜底），再不行给出可读的
  错误信息，页面层直接展示

所有对外函数都返回 KlineFrame 或抛 ``DataFeedError``，不做静默降级。
"""
from __future__ import annotations

import calendar
import logging
import os
from datetime import date, datetime, time as dtime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

CN_TZ = ZoneInfo("Asia/Shanghai")

#: 北京时间相对 UTC 的固定偏移（A 股不用夏令时）
_CN_OFFSET = timedelta(hours=8)
#: A 股收盘时刻，15:00 之后当天的日 K 才算「已收盘」
_CN_CLOSE_TIME = dtime(15, 0)

#: 页面可选的周期 → 上游周期字符串
#: 本地补丁：A 股一个交易日只有 4 小时，上游的 "4h" 由 60 分钟线重采样而来，
#: 实际每天只产出 1 根，凑不满分析窗口（实测 120 根 60 分钟线仅得 32 根），
#: 因此页面不提供 4h，避免用户选到必然失败的周期。
TIMEFRAMES = {
    "1d": "日线",
    "1h": "60 分钟",
    "15m": "15 分钟",
}

#: 每个周期的默认分析根数。**刻意保留上游取值 100**（上游
#: ``GeneralSettings.analysis_bar_count`` 默认 100，对全部周期一视同仁）。
#: 「日线该多给根数」属于分析口径优化，等回放实验有证据再谈，不放在复刻默认值里。
DEFAULT_BARS_BY_TF = {"1d": 100, "1h": 100, "15m": 100}

#: 单次分析允许的 K 线根数范围。**全链路唯一真源**：
#: 路由的 Query 约束、页面的 ``bars_range``、``build_frame`` 的兜底夹取都引用这里，
#: 避免「页面允许 5000 → 这里静默夹到 500 → 摘要写着 2000」的口径分裂。
#: 上限取 500 的原因：阶段二的 K 线表要整表进提示词，根数直接乘进 token 成本，
#: 且图表一次画 500 根已是可读性上限。
MIN_BARS, MAX_BARS = 20, 500

#: 各数据源的复权口径。审核项 H1：以前写死「postgres/qmt 才是前复权，其余不复权」，
#: 但 AkShare 适配器取数是 ``adjust="qfq"``、baostock 是 ``adjustflag="2"``，都是
#: 前复权 —— 于是 AkShare 兜底的帧被标成「不复权」，模型被误导成跨源有假跳空。
ADJUST_BY_SOURCE = {
    "postgres": "前复权",
    "qmt": "前复权",
    "akshare": "前复权",  # vendor akshare_source.py:427/464 固定 adjust="qfq"
    "baostock": "前复权",  # vendor akshare_source.py:497 adjustflag="2"
}


class DataFeedError(RuntimeError):
    """行情拉取失败（无数据 / 数据不足 / 数据源不可用）。"""


# ── 代码标准化 ────────────────────────────────────────────────────────────────


def normalize_symbol(code: str) -> str:
    """'600519' → '600519.SH'；已带后缀则原样返回。"""
    raw = (code or "").strip()
    if not raw:
        raise DataFeedError("股票代码不能为空")
    try:
        from lib.stock_utils import normalize_code

        return normalize_code(raw)
    except Exception:  # noqa: BLE001 —— 兜底：只保留原值
        return raw


def to_akshare_symbol(symbol: str) -> str:
    """'600519.SH' → '600519'；指数代码保留 6 位由上游自行识别。"""
    digits = "".join(ch for ch in symbol if ch.isdigit())
    return digits[-6:] if len(digits) >= 6 else digits


def normalize_timeframe(timeframe: str) -> str:
    tf = (timeframe or "1d").strip().lower()
    alias = {
        "d": "1d",
        "day": "1d",
        "daily": "1d",
        "60m": "1h",
        "60min": "1h",
        "hour": "1h",
        "1hour": "1h",
        "15": "15m",
        "15min": "15m",
    }
    tf = alias.get(tf, tf)
    if tf not in TIMEFRAMES:
        raise DataFeedError(f"不支持的周期: {timeframe}（可选 {', '.join(TIMEFRAMES)}）")
    return tf


def _db_config() -> dict[str, Any]:
    """与 lib/backtest_data.py 使用同一套 .env 变量。

    页面进程通常已由 app.py 做过 load_dotenv，但脚本/定时任务单独调用时
    没有，这里补一次（幂等）。
    """
    try:
        from dotenv import load_dotenv

        from lib.paths import PROJECT_ROOT

        load_dotenv(PROJECT_ROOT / ".env")
    except Exception:  # noqa: BLE001 —— 缺 dotenv 或 .env 时继续用环境变量
        pass
    return {
        "host": os.environ.get("WUCAI_SQL_HOST", "localhost"),
        "user": os.environ.get("WUCAI_SQL_USERNAME", "postgres"),
        "password": os.environ.get("WUCAI_SQL_PASSWORD", ""),
        "database": os.environ.get("WUCAI_SQL_DB", "AI-Quant"),
        "port": int(os.environ.get("WUCAI_SQL_PORT", "5432")),
        "client_encoding": "UTF8",
    }


def _as_of_day(value: Any) -> date:
    """``as_of`` 归一成 date 对象（供质量检查的「参照日」使用）。"""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return datetime.strptime(str(value).strip().replace("/", "-")[:10], "%Y-%m-%d").date()


def _as_of_date(value: Any) -> str:
    """``as_of`` 归一成 ``YYYY-MM-DD`` 字符串（供 SQL 参数用）。"""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip().replace("/", "-")
    return text[:10]


def _date_to_ts_ms(day: Any) -> int:
    """交易日（date/datetime/str）→ 当日 00:00 的 epoch ms（墙钟语义，见下）。

    本地补丁：上游 `format_epoch_for_display()` 按 UTC 墙钟打印 K 线时间，
    若这里用 Asia/Shanghai 零点换算，模型看到的日线日期会整体提前一天
    （如 2026-11-03 的日线显示成 "2026-11-02 16:00"，跨周末还会出现周日）。
    因此这里按「日期当 UTC 零点」生成，与 60 分钟线（akshare 墙钟口径）保持一致。
    """
    if isinstance(day, datetime):
        dt = day
    elif isinstance(day, str):
        text = day.strip().replace("/", "-")
        dt = datetime.strptime(text[:10], "%Y-%m-%d")
    else:  # datetime.date
        dt = datetime(day.year, day.month, day.day)
    return calendar.timegm(dt.timetuple()) * 1000


# ── 数据源 ────────────────────────────────────────────────────────────────────


def load_daily_bars_from_pg(symbol: str, n_bars: int, *, as_of: Any = None) -> list[Any]:
    """从 trade_stock_daily 取最近 n 根**已收盘**日 K（新到旧）。

    ``as_of``：只取该交易日（含）之前的数据，用于历史回放/出口验收时的
    「当日视角」重建。不传则等价于 ``trade_date < CURRENT_DATE``。
    """
    from pa_agent.data.base import KlineBar  # type: ignore[import-not-found]

    try:
        import psycopg2
        from psycopg2.extras import RealDictCursor
    except Exception as exc:  # noqa: BLE001
        raise DataFeedError(f"psycopg2 不可用: {exc}") from exc

    if as_of is None:
        # 本地补丁：原来用 trade_date < CURRENT_DATE，导致「当天收盘后」也拿不到今天的 K 线，
        # 日线永远滞后一个交易日（增量分析要等到次日）。改为把今天也查出来，
        # 再按收盘时间决定是否剔除（见下面的 _daily_bar_closed_now）。
        end_day = (datetime.utcnow() + _CN_OFFSET).date()
        limit = int(n_bars) + 1
    else:
        end_day = _as_of_day(as_of)
        limit = int(n_bars)

    # trade_stock_daily 是 TimescaleDB 超表（2026-11 时 ~1360 个 chunk，按天分片）。只写
    # `trade_date <= CURRENT_DATE` 时规划器要把每个 chunk 都核一遍，光 Planning 就要 1.5~2s；
    # 给它一个明确的日期区间（参数化，别用 CURRENT_DATE）后按 chunk 裁剪，实测 1.5s → 20ms。
    # 先给「2× 日历日」的窄窗；停牌太久取不够时再放宽一档，避免长停牌票被误判成「没有数据」。
    sql = """
        SELECT trade_date, open_price, high_price, low_price, close_price, volume, amount
        FROM trade_stock_daily
        WHERE stock_code = %s AND trade_date BETWEEN %s::date AND %s::date
        ORDER BY trade_date DESC
        LIMIT %s
    """

    try:
        conn = psycopg2.connect(connect_timeout=3, **_db_config())
    except Exception as exc:  # noqa: BLE001
        raise DataFeedError(f"连不上 PostgreSQL: {exc}") from exc
    try:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            rows: list[Any] = []
            for window_days in (limit * 2 + 30, limit * 8 + 365):
                start_day = end_day - timedelta(days=window_days)
                cur.execute(
                    sql,
                    (
                        symbol,
                        start_day.isoformat(),
                        end_day.isoformat(),
                        limit,
                    ),
                )
                rows = cur.fetchall()
                if len(rows) >= min(limit, 20):
                    break
    except Exception as exc:  # noqa: BLE001
        raise DataFeedError(f"查询 trade_stock_daily 失败: {exc}") from exc
    finally:
        conn.close()

    if not rows:
        raise DataFeedError(f"{symbol} 在 trade_stock_daily 里没有日 K 数据")

    # 本地补丁：数据库可能已经有「今天」的行（盘后写入 / 盘中快照），
    # 但 15:00 之前它还不是一根已收盘的 K 线，喂给模型会造成「盘中当收盘」的误判。
    if as_of is None and rows and not _daily_bar_closed_now():
        today = (datetime.utcnow() + _CN_OFFSET).date()
        if rows[0]["trade_date"] == today:
            rows = rows[1:]
    rows = rows[: int(n_bars)]
    if not rows:
        raise DataFeedError(f"{symbol} 在 trade_stock_daily 里没有已收盘的日 K 数据")

    bars: list[Any] = []
    for row in rows:
        open_p = float(row["open_price"] or 0)
        high_p = float(row["high_price"] or 0)
        low_p = float(row["low_price"] or 0)
        close_p = float(row["close_price"] or 0)
        if min(open_p, high_p, low_p, close_p) <= 0:
            continue
        bars.append(
            KlineBar(
                seq=0,  # 交给上游 build_analysis_frame 重新编号
                ts_open=float(_date_to_ts_ms(row["trade_date"])),
                open=open_p,
                high=high_p,
                low=low_p,
                close=close_p,
                volume=float(row["volume"] or 0),
                amount=float(row["amount"] or 0),
                pct_chg=None,
                closed=True,
            )
        )
    if len(bars) < 20:
        raise DataFeedError(f"{symbol} 可用日 K 仅 {len(bars)} 根，不足以做价格行为分析")
    return bars


def _is_trading_day(day: date) -> bool:
    """``day`` 是否开市（交易日历优先，节假日推算兜底；见 trading_calendar）。"""
    try:
        from services.pa_analysis.trading_calendar import is_trading_day

        return bool(is_trading_day(day))
    except Exception as exc:  # noqa: BLE001 —— 日历不可用时不影响取数
        logger.info("交易日历不可用，按工作日推算: %s", exc)
        return day.weekday() < 5


def _daily_bar_closed_now() -> bool:
    """A 股日线是否已收盘（15:00 之后）。用北京时间墙钟判断。

    长假/周末返回 True：那两天根本不会形成新的日线，库里也不会有当日行，
    「已收盘」与「没有当日行情」在这里是同一个取数结论。旧实现只看
    ``weekday<5``，工作日放假时会把上一交易日当作「今天尚未收盘」而多留一根，
    再把那根当成未完成 K 线送进分析。
    """
    now = datetime.utcnow() + _CN_OFFSET
    if not _is_trading_day(now.date()):
        return True
    return now.time() >= _CN_CLOSE_TIME


# ── K 线收盘时钟（「等待最新 K 线收盘」用） ──────────────────────────────────
# 本地补丁：上游用 ``bar_close_wait`` 按「数据源里未收盘的那根」倒计时（MT5 会给
# 未完成根）；miniQMT 只返回已收盘的根，所以这里改成按 A 股的交易时段边界推算
# 「下一根什么时候收盘」，语义与上游一致：等当前这根走完再抓数据。
_SESSION_BOUNDARIES: dict[str, tuple[dtime, ...]] = {
    "1d": (dtime(15, 0),),
    "1h": (dtime(10, 30), dtime(11, 30), dtime(14, 0), dtime(15, 0)),
}


def _build_15m_boundaries() -> tuple[dtime, ...]:
    out: list[dtime] = []
    for start_min, end_min in ((9 * 60 + 45, 11 * 60 + 30), (13 * 60 + 15, 15 * 60)):
        cur = start_min
        while cur <= end_min:
            out.append(dtime(cur // 60, cur % 60))
            cur += 15
    return tuple(out)


_SESSION_BOUNDARIES["15m"] = _build_15m_boundaries()


def _next_trading_day(day: date) -> date:
    """下一个交易日（用库里的交易日历；查不到就按工作日休市兜底）。"""
    try:
        from services.pa_analysis.trading_calendar import trading_days

        days = trading_days(day + timedelta(days=1), day + timedelta(days=30))
        future = [d for d in days if d > day]
        if future:
            return future[0]
    except Exception as exc:  # noqa: BLE001 —— 日历不可用时不阻塞等待功能
        logger.info("交易日历不可用，按工作日推算下一交易日: %s", exc)
    nxt = day + timedelta(days=1)
    while nxt.weekday() >= 5:
        nxt += timedelta(days=1)
    return nxt


# A 股集合竞价：09:15–09:25 开盘集合竞价（09:25 撮合出开盘价），
# 14:57–15:00 收盘集合竞价（15:00 撮合出收盘价）。这两段时间里交易所不收连续竞价单，
# 但会被算进「当根 K 线」——所以判断「现在是否有正在形成的 K 线」时口径不同：
# 09:15–09:30 没有（开盘价还没出来），14:57–15:00 有（这根就是 15:00 收盘的那根）。
_AUCTION_OPEN = (dtime(9, 15), dtime(9, 25))
_AUCTION_CLOSE = (dtime(14, 57), dtime(15, 0))


def _market_phase(now_bj: datetime) -> tuple[str, str]:
    """当前处于交易日的哪个时段，返回 ``(phase, 中文说明)``。

    ``phase`` 取值：``off_day`` / ``pre_open`` / ``auction_open`` / ``pre_session`` /
    ``session`` / ``lunch`` / ``auction_close`` / ``after_close``。
    """
    if not _is_trading_day(now_bj.date()):
        return "off_day", "休市"
    t = now_bj.time()
    if t < _AUCTION_OPEN[0]:
        return "pre_open", "开盘前"
    if _AUCTION_OPEN[0] <= t < _AUCTION_OPEN[1]:
        return "auction_open", "开盘集合竞价"
    if _AUCTION_OPEN[1] <= t < dtime(9, 30):
        return "pre_session", "等待开盘"
    if dtime(9, 30) <= t < dtime(11, 30):
        return "session", "盘中"
    if dtime(11, 30) <= t < dtime(13, 0):
        return "lunch", "午间休市"
    if dtime(13, 0) <= t < _AUCTION_CLOSE[0]:
        return "session", "盘中"
    if _AUCTION_CLOSE[0] <= t < _AUCTION_CLOSE[1]:
        return "auction_close", "收盘集合竞价"
    return "after_close", "已收盘"


def _in_forming_window(tf: str, now_bj: datetime) -> bool:
    """此刻是否存在「正在形成的 K 线」。

    A 股 09:30–11:30、13:00–15:00 连续竞价；午休与收盘后没有未完成的根，此时
    「等待收盘」应立即提交（与上游「没有未收盘根就直接分析」一致）。
    非交易日（周末、法定节假日）同样没有正在形成的根。

    两处与时钟口径不同：日线从 09:15（开盘集合竞价开始）起就视为「今天这根在形成」；
    分钟线从 09:30 起算，集合竞价的委托不构成 9:30 之后那根 K 线的成交。
    """
    if not _is_trading_day(now_bj.date()):
        return False
    t = now_bj.time()
    if tf == "1d":
        # 集合竞价一开（9:15）当天的日 K 就算「在形成」，只是开盘价要等 9:25 撮合：
        # 用户在 9:20 勾了「等待收盘」，等的是今天这根，而不是拿昨天的收盘价直接分析。
        return dtime(9, 15) <= t < dtime(15, 0)
    # 分钟线没有「集合竞价那根」：9:15–9:30 的委托不进 9:30 之后的 15 分钟 K 线
    return (dtime(9, 30) <= t < dtime(11, 30)) or (dtime(13, 0) <= t < dtime(15, 0))


def _calendar_source(day: date) -> str:
    """``day`` 的交易日判定依据：``pg`` / ``exchange`` / ``estimated``。

    ``estimated`` 表示当天（通常是次年）的休市安排还没公布，只能按工作日估算；
    页面会把这句提示出来，免得用户以为「今天一定开市」。
    """
    try:
        from services.pa_analysis.trading_calendar import calendar_source

        return str(calendar_source(day))
    except Exception:  # noqa: BLE001
        return "estimated"


def bar_clock(timeframe: str = "1d", *, now: datetime | None = None) -> dict[str, Any]:
    """推算「下一根 K 线收盘」的时刻，供「等待收盘后再分析」使用。

    返回 ``{timeframe, seconds, close_at, close_at_text, next_day, already_closed,
    in_session, calendar, phase, phase_text}``。``seconds<=0`` 表示无需等待
    （已收盘 / 午休 / 非交易日）；``calendar`` 是当天交易日判定的依据
    （见 ``_calendar_source``）；``phase`` / ``phase_text`` 是当前时段
    （含开盘/收盘集合竞价，见 ``_market_phase``）。
    """
    tf = normalize_timeframe(timeframe)
    bounds = _SESSION_BOUNDARIES.get(tf) or _SESSION_BOUNDARIES["1d"]
    now_bj = now or (datetime.utcnow() + _CN_OFFSET)
    today = now_bj.date()
    phase, phase_text = _market_phase(now_bj)
    meta: dict[str, Any] = {
        "timeframe": tf,
        "next_day": False,
        "calendar": _calendar_source(today),
        "phase": phase,
        "phase_text": phase_text,
    }

    if not _in_forming_window(tf, now_bj):
        return {
            **meta,
            "seconds": 0,
            "close_at": "",
            "close_at_text": "",
            "already_closed": True,
            "in_session": False,
        }

    for bound in bounds:
        moment = datetime.combine(today, bound)
        remain = (moment - now_bj).total_seconds()
        if remain > 0:
            return {
                **meta,
                "seconds": int(remain),
                "close_at": moment.strftime("%Y-%m-%d %H:%M"),
                "close_at_text": moment.strftime("%H:%M"),
                "already_closed": False,
                "in_session": True,
            }

    # 理论上不会走到这里（15:00 后已不在形成窗口）
    return {
        **meta,
        "seconds": 0,
        "close_at": "",
        "close_at_text": "",
        "already_closed": True,
        "in_session": False,
    }


def load_bars_from_akshare(symbol: str, timeframe: str, n_bars: int) -> list[Any]:
    """走 vendor 的 AkShare 适配器（东财分钟线 / 日线）。"""
    try:
        from pa_agent.data.akshare_source import AkShareSource  # type: ignore[import-not-found]
    except Exception as exc:  # noqa: BLE001
        raise DataFeedError(f"无法加载 AkShare 适配器: {exc}") from exc

    source = AkShareSource()
    try:
        source.connect()
        source.subscribe(to_akshare_symbol(symbol), timeframe)
        return source.latest_snapshot(int(n_bars) + 60)
    except DataFeedError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise DataFeedError(f"AkShare 拉取 {symbol} {timeframe} 失败: {exc}") from exc
    finally:
        try:
            source.disconnect()
        except Exception:  # noqa: BLE001
            pass


def load_bars_from_qmt(
    symbol: str, timeframe: str, n_bars: int, *, as_of: Any = None
) -> list[Any]:
    """走 miniQMT（xtquant）：原生 1d / 1h / 15m，前复权，口径与 PG 一致。"""
    try:
        from . import xtdata_source
    except Exception as exc:  # noqa: BLE001
        raise DataFeedError(f"无法加载 miniQMT 适配器: {exc}") from exc

    try:
        return xtdata_source.load_bars(symbol, timeframe, int(n_bars), as_of=as_of)
    except xtdata_source.QmtUnavailable as exc:
        raise DataFeedError(f"miniQMT 不可用: {exc}") from exc
    except Exception as exc:  # noqa: BLE001
        raise DataFeedError(f"miniQMT 拉取 {symbol} {timeframe} 失败: {exc}") from exc


# ── 对外入口 ──────────────────────────────────────────────────────────────────


def build_frame(
    symbol: str,
    timeframe: str = "1d",
    n_bars: int = 100,
    *,
    as_of: Any = None,
    enforce_block: bool = True,
) -> Any:
    """组装一帧可供两阶段分析用的 KlineFrame。

    来源优先级（本地补丁，2026-11-05 改为以 miniQMT 为主）：

    * 日线：PostgreSQL 优先（11 年、已验收），miniQMT 次之，AkShare 兜底
    * 分钟线：miniQMT 优先（原生 1h/15m、前复权、盘中能补当日未完成根），
      AkShare 兜底
    * ``as_of``：给出历史交易日时只回放当日及之前的数据（PG 与 miniQMT 都支持）
    * ``enforce_block``：停牌占比超阈值时是否抛错。只有验收/诊断脚本会传
      False（它要检查的正是"被拒绝的那只票"的状态列），线上入口保持 True。
    """
    from pa_agent.data.snapshot import INDICATOR_WARMUP_BARS, build_analysis_frame  # type: ignore[import-not-found]

    code = normalize_symbol(symbol)
    tf = normalize_timeframe(timeframe)
    if as_of is not None and str(as_of).strip():
        try:
            _as_of_day(as_of)
        except (TypeError, ValueError) as exc:
            # 审核项 M1：非法 as_of 以前会抛 ValueError → 500
            raise DataFeedError(
                f"as_of 不是有效交易日（应形如 2026-11-12）: {as_of!r}"
            ) from exc
    # 兜底夹取（正常入口已在路由层用 MIN_BARS/MAX_BARS 校验过，这里只防脚本直调）
    n = max(MIN_BARS, min(MAX_BARS, int(n_bars)))
    fetch_n = n + INDICATOR_WARMUP_BARS + 10

    errors: list[str] = []
    # 回退链：页面要能说清「这帧数据是为什么从 A 掉到 B 的」，而不是只给一个来源名
    attempts: list[dict[str, Any]] = []
    bars: list[Any] = []
    source = ""

    if tf == "1d":
        why = ""
        try:
            bars = load_daily_bars_from_pg(code, fetch_n, as_of=as_of)
            source = "postgres" if bars else ""
            if not bars:
                why = "PG 里没有该区间日 K"
        except DataFeedError as exc:
            errors.append(str(exc))
            why = str(exc)
            logger.info("PG 日 K 不可用，回落 miniQMT: %s", exc)
        attempts.append({"source": "postgres", "ok": bool(bars), "reason": why})

    if not bars:
        why = ""
        try:
            bars = load_bars_from_qmt(code, tf, fetch_n, as_of=as_of)
            source = "qmt" if bars else ""
            if not bars:
                why = "miniQMT 返回空"
        except DataFeedError as exc:
            errors.append(str(exc))
            why = str(exc)
            logger.info("miniQMT 不可用，回落 AkShare: %s", exc)
        attempts.append({"source": "qmt", "ok": bool(bars), "reason": why})

    if not bars and as_of is None:
        why = ""
        if tf == "15m":
            # 审核项 H2：AkShare 适配器只支持 1h/4h/1d（见 akshare_source
            # _SUPPORTED_TIMEFRAMES），15m 拿不到数据。以前会静默失败并把
            # 误导性的 "Unsupported timeframe" 丢给用户。
            why = "AkShare 适配器没有 15 分钟线（仅 1h/4h/1d），15m 依赖 miniQMT"
            logger.info("15m 不做 AkShare 兜底：%s", why)
        else:
            try:
                bars = load_bars_from_akshare(code, tf, fetch_n)
                source = "akshare" if bars else ""
                if not bars:
                    why = "AkShare 返回空"
            except DataFeedError as exc:
                errors.append(str(exc))
                why = str(exc)
        attempts.append({"source": "akshare", "ok": bool(bars), "reason": why})

    if not bars:
        raise DataFeedError("；".join(errors) or f"{code} 无行情数据")

    frame = build_analysis_frame(bars, n, code, tf)
    if frame is None:
        raise DataFeedError(
            f"{code} {tf} 可用 K 线不足 {n} 根（当前 {len(bars)} 根），请减少分析根数或换周期"
        )
    frame = _attach_gaps(frame, source=source, as_of=as_of, attempts=attempts)
    quality = getattr(frame, "quality", None) or {}
    if quality.get("blocked") and enforce_block:
        raise DataFeedError(
            f"{code} 近 {len(frame.bars)} 根 K 线里有 {quality.get('suspend_bars')} 根停牌无成交"
            f"（占 {quality.get('suspend_ratio', 0):.0%}），价格行为分析需要连续可交易的 K 线，"
            f"该标的当前不具备分析条件。"
        )
    return frame


def _attach_gaps(
    frame: Any,
    *,
    source: str = "",
    as_of: Any = None,
    attempts: list[dict[str, Any]] | None = None,
) -> Any:
    """把停牌缺口与数据质检结果挂到 frame 上（缺口仅日线；失败不影响主流程）。"""
    try:
        import dataclasses

        from .trading_calendar import frame_gaps, frame_quality

        gaps = frame_gaps(frame)
        patched = dataclasses.replace(frame, gaps=tuple(gaps)) if gaps else frame
        as_of_day = None if as_of is None else _as_of_day(as_of)
        quality = frame_quality(patched, today=as_of_day)
        # 复权口径：各源都是前复权（见 ADJUST_BY_SOURCE），未知源如实标「未知」
        # 而不是猜一个；跨源对比本来就不该默认可比。
        quality["source"] = source or "unknown"
        quality["adjust"] = ADJUST_BY_SOURCE.get(source, "未知")
        # 回退链（按实际尝试顺序）：只留失败的与最终命中源，页面据此提示「已降级」
        if attempts is not None:
            quality["attempts"] = list(attempts)
            failed = [a for a in attempts if not a.get("ok")]
            quality["degraded"] = bool(failed) and bool(source)
        patched = dataclasses.replace(patched, quality=quality)
        return patched
    except Exception:  # noqa: BLE001
        # 审核项 M2：以前这里整块吞掉 → quality 直接是空 dict，页面上的
        # 数据源/复权/降级提示整块空白，看起来像「一切正常」。
        logger.warning("停牌缺口识别失败（不影响分析）", exc_info=True)
        try:
            import dataclasses

            quality = dict(getattr(frame, "quality", None) or {})
            quality.setdefault("source", source or "unknown")
            quality.setdefault("adjust", ADJUST_BY_SOURCE.get(source, "未知"))
            if attempts is not None:
                quality.setdefault("attempts", list(attempts))
                quality.setdefault("degraded", bool(source) and any(not a.get("ok") for a in attempts))
            return dataclasses.replace(frame, quality=quality)
        except Exception:  # noqa: BLE001
            return frame


def frame_summary(frame: Any) -> dict[str, Any]:
    """给前端用的轻量摘要（不含逐根明细）。"""
    bars = list(getattr(frame, "bars", []) or [])
    closes = [b.close for b in bars]
    gaps = list(getattr(frame, "gaps", ()) or ())
    return {
        "symbol": getattr(frame, "symbol", ""),
        "timeframe": getattr(frame, "timeframe", ""),
        "bar_count": len(bars),
        "last_close": round(closes[0], 4) if closes else None,
        "first_close": round(closes[-1], 4) if closes else None,
        "range_high": round(max(b.high for b in bars), 4) if bars else None,
        "range_low": round(min(b.low for b in bars), 4) if bars else None,
        "snapshot_ts_local_ms": getattr(frame, "snapshot_ts_local_ms", 0),
        # 本地补丁：停牌区间（页面提示 + 质检信息）
        "gaps": [
            {
                "start": g.start.strftime("%Y-%m-%d"),
                "end": g.end.strftime("%Y-%m-%d"),
                "days": g.days,
                "text": g.as_text(),
                "before_seq": g.before_seq,
                "after_seq": g.after_seq,
            }
            for g in gaps
        ],
        "gap_days": sum(g.days for g in gaps),
        "quality": getattr(frame, "quality", None) or {},
        "source": (getattr(frame, "quality", None) or {}).get("source", ""),
        "adjust": (getattr(frame, "quality", None) or {}).get("adjust", ""),
    }
