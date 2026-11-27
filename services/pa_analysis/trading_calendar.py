# -*- coding: utf-8 -*-
"""交易日历与停牌识别（本地补丁，服务层模块，不进入 vendor）。

上游 PA_Agent 面向期货/外汇连续报价：K 线一根接一根，既不会出现
「某个交易日整天没有成交」，也没有涨跌停把价格锁死。A 股两者都有。

**实测口径（2026-11-05 全库核查，影响本模块设计）**：本系统
``trade_stock_daily`` 对停牌日**不删行**，而是补一行 ``volume=0`` 且
``open==high==low==close``（沿用前收）的假 K 线——全库 1448 万行里有
23.6 万行（1.6%）是这种行，7,559 只票中「窗口内交易日数 > 实际行数」的票为 0 只。
因此停牌的主要表现是**假 K 线**而不是**缺行**：``build_analysis_frame``
照常编号，模型会把一个月停牌读成「一个月平台整理」。

本模块因此提供两套识别：
* ``frame_quality`` 里的停牌补行统计（主路径，见 ``ashare_flags.is_suspended_bar``）；
* ``detect_gaps`` 的日历差集（兜底，覆盖早期数据缺失、上市前、确实缺行的情形）。

另附尾端陈旧（``stale_tail``）与 ST/退市简称识别（``risk_name_flags``）。
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable, Sequence

#: 北京时间相对 UTC 的偏移（本机系统时区可能不是东八区，统一按墙钟加 8 小时）
_CN_OFFSET = timedelta(hours=8)

logger = logging.getLogger(__name__)

#: 交易日历缓存：(start, end) → (加载时刻, 交易日列表)
_CAL_TTL_S = 6 * 3600.0
_cal_cache: dict[tuple[date, date], tuple[float, list[date]]] = {}
_cal_lock = threading.Lock()

#: 上市日缓存：symbol → (加载时刻, 上市日)
_LISTING_TTL_S = 24 * 3600.0
_listing_cache: dict[str, tuple[float, dict[str, Any]]] = {}

#: 「今天是不是交易日」的逐日缓存：date → (加载时刻, 结论)
_DAY_CACHE_TTL_S = 6 * 3600.0
_day_cache: dict[date, tuple[float, bool]] = {}
_day_source: dict[date, str] = {}

#: 交易所日历（akshare / 新浪）缓存——覆盖 PG 里还没有的未来年份。
#: 新浪的 ``tool_trade_date_hist_sina`` 每年 1 月会把当年日程补进去，所以磁盘
#: 缓存每天刷新一次，新年度一公布就自动接上，不用改代码。
_AK_TTL_S = 24 * 3600.0
_AK_RETRY_S = 6 * 3600.0
_AK_FETCH_TIMEOUT_S = 20.0
#: 缓存位置可用环境变量 ``PA_TRADE_CAL_CACHE`` 改（容器里挂只读根目录时用）
_AK_CACHE_FILE = Path(
    os.environ.get("PA_TRADE_CAL_CACHE")
    or (Path(__file__).resolve().parents[2] / "data" / "cache" / "trade_dates_akshare.json")
)
_ak_lock = threading.Lock()
_ak_cache: tuple[float, frozenset[date]] | None = None
_ak_next_attempt: float = 0.0
_ak_write_warned = False

#: 日期固定的法定休市日（月, 日）。交易所历年都在这些日子休市，用它兜住
#: 「跨年后交易所日历还没更新」的窗口；不完整的年份仍由交易所日历补齐。
_FIXED_CLOSED_MD = frozenset({(1, 1), (5, 1), (10, 1), (10, 2), (10, 3)})

#: 缺口超过该根数才提示（1 日缺口在 A 股也常见于停牌一天，但噪声较大）
_MIN_GAP_DAYS = 1


@dataclass(frozen=True)
class Gap:
    """一段停牌缺口：start~end 之间的交易日全都没有成交。"""

    start: date
    end: date
    days: int
    before_seq: int = 0   # 缺口之前（更旧）那根 K 线的 seq，0 = 窗口内没有
    after_seq: int = 0    # 缺口之后（更新）那根 K 线的 seq，0 = 窗口内没有

    def as_text(self) -> str:
        if self.start == self.end:
            span = self.start.strftime("%Y-%m-%d")
        else:
            span = f"{self.start.strftime('%Y-%m-%d')}~{self.end.strftime('%Y-%m-%d')}"
        return f"{span}（{self.days} 个交易日）"


def _db_config() -> dict[str, Any]:
    from .datafeed import _db_config as _cfg

    return _cfg()


def _connect():
    import psycopg2

    return psycopg2.connect(connect_timeout=5, **_db_config())


def trading_days(start: date, end: date) -> list[date]:
    """区间内的全市场交易日（升序）。带 6 小时缓存。"""
    if end < start:
        return []
    key = (start, end)
    now = time.time()
    with _cal_lock:
        cached = _cal_cache.get(key)
        if cached and now - cached[0] < _CAL_TTL_S:
            return cached[1]
    try:
        conn = _connect()
    except Exception as exc:  # noqa: BLE001
        logger.warning("交易日历查询失败（连库）: %s", exc)
        return []
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT DISTINCT trade_date FROM trade_stock_daily "
                "WHERE trade_date BETWEEN %s AND %s ORDER BY 1",
                (start, end),
            )
            days = [row[0] for row in cur.fetchall()]
    except Exception as exc:  # noqa: BLE001
        logger.warning("交易日历查询失败: %s", exc)
        return []
    finally:
        conn.close()
    with _cal_lock:
        _cal_cache[key] = (now, days)
    return days


def _ak_read_cache_file() -> tuple[float, frozenset[date]] | None:
    try:
        payload = json.loads(_AK_CACHE_FILE.read_text(encoding="utf-8"))
        fetched = float(payload["fetched_at"])
        days = frozenset(date.fromisoformat(str(item)[:10]) for item in payload["days"])
    except Exception:  # noqa: BLE001  （首次运行没有文件 / 文件损坏）
        return None
    return (fetched, days) if days else None


def _ak_write_cache_file(days: frozenset[date]) -> None:
    global _ak_write_warned
    try:
        _AK_CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = _AK_CACHE_FILE.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"fetched_at": time.time(), "days": sorted(d.isoformat() for d in days)}),
            encoding="utf-8",
        )
        tmp.replace(_AK_CACHE_FILE)
    except Exception as exc:  # noqa: BLE001
        # 写不进磁盘不影响判定（内存里仍有一份），只影响重启后的首次加载速度
        if not _ak_write_warned:
            _ak_write_warned = True
            logger.warning("交易日历磁盘缓存写入失败（只影响冷启动速度）: %s", exc)


def _ak_fetch() -> frozenset[date]:
    import akshare as ak  # type: ignore[import-untyped]

    frame = ak.tool_trade_date_hist_sina()
    column = "trade_date" if "trade_date" in frame.columns else frame.columns[0]
    days: set[date] = set()
    for value in frame[column].tolist():
        if isinstance(value, datetime):
            days.add(value.date())
        elif isinstance(value, date):
            days.add(value)
        else:
            days.add(date.fromisoformat(str(value)[:10]))
    return frozenset(days)


def exchange_trade_dates(*, refresh: bool = False) -> frozenset[date] | None:
    """交易所公布的交易日集合（akshare / 新浪），取不到返回 ``None``。

    读取顺序：内存（1 天）→ 磁盘 ``data/cache/trade_dates_akshare.json``（1 天内
    直接用；过期时先返回旧值，避免判定被网络拖住）→ 联网拉取后写回磁盘。

    新浪的日历每年 1 月会把当年日程补进去，所以这里过期就重拉一次：新年度一
    公布就自动接上，不用改代码。联网放在 daemon 线程里最多等
    ``_AK_FETCH_TIMEOUT_S`` 秒，失败后 6 小时内不再重试。
    """
    global _ak_cache, _ak_next_attempt
    now = time.time()
    with _ak_lock:
        if _ak_cache and now - _ak_cache[0] < _AK_TTL_S and not refresh:
            return _ak_cache[1]
        file_hit = _ak_read_cache_file()
        if file_hit and now - file_hit[0] < _AK_TTL_S and not refresh:
            _ak_cache = file_hit
            return file_hit[1]
        if now < _ak_next_attempt and not refresh:
            return _ak_cache[1] if _ak_cache else (file_hit[1] if file_hit else None)

    box: dict[str, Any] = {}

    def _worker() -> None:
        try:
            box["days"] = _ak_fetch()
        except Exception as exc:  # noqa: BLE001
            box["err"] = exc

    thread = threading.Thread(target=_worker, name="pa-ak-calendar", daemon=True)
    thread.start()
    thread.join(_AK_FETCH_TIMEOUT_S)
    fetched = box.get("days")
    if not fetched:
        stale = _ak_cache[1] if _ak_cache else (file_hit[1] if file_hit else None)
        with _ak_lock:
            _ak_next_attempt = time.time() + _AK_RETRY_S
            if stale:
                _ak_cache = (now, stale)
        if box.get("err"):
            logger.warning("交易所日历拉取失败，先按已有日历/工作日判断: %s", box["err"])
        return stale

    _ak_write_cache_file(fetched)
    with _ak_lock:
        _ak_cache = (time.time(), fetched)
    return fetched


def _ak_verdict(day: date) -> bool | None:
    """交易所日历能给出结论就给出，超出已公布区间返回 ``None``（不知道）。"""
    days = exchange_trade_dates()
    if not days:
        return None
    if day in days:
        return True
    if day < max(days):
        # 已公布区间内却没有这一天 → 休市（长假、调休补班都不开市）
        return False
    return None


def _heuristic_trading_day(day: date) -> bool:
    """交易所日历也给不出结论时的兜底：法定节假日 + 周末推算。

    只有「明年休市安排还没公布」这种极端情况才会走到这里：``chinese_calendar``
    覆盖 2004–2026，新浪一般 1 月才补进当年日程，中间这段只能按「工作日 = 交易日」
    估。估错的代价是多等一次收盘或空跑一次分析，不会算错 K 线（行情来自 PG / miniQMT）。

    另外兜底里先挡一批**日期固定**的法定休市日（元旦、劳动节、国庆），它们在
    任何一年都不开市，不依赖任何日历数据——正好覆盖「跨年那几天日历还没更新」。
    """
    if (day.month, day.day) in _FIXED_CLOSED_MD:
        return False
    if day.weekday() >= 5:
        return False
    try:
        import chinese_calendar  # type: ignore[import-not-found]

        return bool(chinese_calendar.is_workday(day))
    except Exception:  # noqa: BLE001  （未安装 / 该年份没有数据）
        return True


def resolve_trading_day(day: date) -> tuple[bool, str]:
    """``day`` 是否交易日 + 判定依据（``pg`` / ``exchange`` / ``estimated``）。"""
    now = time.time()
    cached = _day_cache.get(day)
    if cached and now - cached[0] < _DAY_CACHE_TTL_S:
        return cached[1], _day_source.get(day, "unknown")

    verdict: bool | None = None
    source = "estimated"
    days = trading_days(day - timedelta(days=30), day)
    if days:
        if day in days:
            verdict, source = True, "pg"
        elif day < days[-1]:
            # 库里有更晚的交易日，却没有这一天 → 确实休市（长假 / 调休）
            verdict, source = False, "pg"
    if verdict is None:
        ak = _ak_verdict(day)
        if ak is not None:
            verdict, source = ak, "exchange"
    if verdict is None:
        verdict, source = _heuristic_trading_day(day), "estimated"

    _day_cache[day] = (now, verdict)
    _day_source[day] = source
    # 只留最近 60 天，避免长期运行后堆积
    if len(_day_cache) > 60:
        for old in sorted(_day_cache)[: len(_day_cache) - 60]:
            _day_cache.pop(old, None)
            _day_source.pop(old, None)
    return verdict, source


def is_trading_day(day: date) -> bool:
    """``day`` 是否为交易日（用于「今天还会不会形成新 K 线」这类实时判断）。

    判定优先级：

    1. 库里已有该日行情 → 交易日（历史最权威，且不受节假日安排变动影响）；
    2. 该日早于库里最新交易日 → 库里没有就是非交易日（含停市、长假）；
    3. 交易所日历（``exchange_trade_dates``，akshare）已覆盖该日 → 按它判；
    4. 都问不到的（明年日程还没公布）→ 法定节假日推算，再退「周一至周五」。

    逐日缓存 6 小时；连库、联网失败都不会抛异常，只会逐级降级。
    """
    return resolve_trading_day(day)[0]


def calendar_source(day: date) -> str:
    """``day`` 的判定依据：``pg``（库里有行情）/ ``exchange``（交易所日历）/
    ``estimated``（工作日估算，当年日程尚未公布）。"""
    return resolve_trading_day(day)[1]


def last_market_day(day: date | None = None) -> date | None:
    """库内最近的交易日（≤ ``day``）；查不到返回 None。"""
    end = day or (datetime.utcnow() + _CN_OFFSET).date()
    days = trading_days(end - timedelta(days=30), end)
    return days[-1] if days else None


def stock_status(symbol: str) -> dict[str, Any]:
    """``trade_stock_status`` 的上市日与名称（ST / 退市识别用）；查不到返回空字典。"""
    cached = _listing_cache.get(symbol)
    now = time.time()
    if cached and now - cached[0] < _LISTING_TTL_S:
        return cached[1] or {}
    info: dict[str, Any] = {}
    try:
        conn = _connect()
    except Exception as exc:  # noqa: BLE001
        logger.warning("股票状态查询失败（连库）: %s", exc)
        return {}
    try:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT stock_name, list_date FROM trade_stock_status WHERE stock_code = %s LIMIT 1",
                (symbol,),
            )
            row = cur.fetchone()
            if row:
                name, listed = row[0], row[1]
                info = {"name": name or "", "list_date": listed}
    except Exception as exc:  # noqa: BLE001
        logger.info("股票状态查询失败（可忽略）: %s", exc)
    finally:
        conn.close()
    _listing_cache[symbol] = (now, info)
    return info


def listing_date(symbol: str) -> date | None:
    """``trade_stock_status.list_date``；查不到返回 None（视为早已上市）。"""
    return stock_status(symbol).get("list_date")


def risk_name_flags(name: str) -> dict[str, Any]:
    """从证券简称判断 ST / 退市状态（简称是交易所最权威的风险标记）。"""
    text = (name or "").upper().replace(" ", "")
    is_st = "ST" in text
    is_delist = "退" in (name or "")
    return {
        "name": name or "",
        "is_st": is_st,
        "is_delist": is_delist,
        # 2026-07-06 起沪深主板风险警示股涨跌幅由 ±5% 调整为 ±10%（与主板一致），
        # 各板块 ST 不再单独收紧；这里只做风险提示，涨跌幅判定见 ashare_flags
        "risk": "退市整理" if is_delist else ("ST" if is_st else ""),
    }


def ts_to_date(ts_open_ms: float) -> date:
    """K 线时间戳（日线按 UTC 零点存放）→ 日期。"""
    return datetime.utcfromtimestamp(float(ts_open_ms) / 1000.0).date()


def detect_gaps(
    symbol: str,
    bar_dates: Sequence[date],
    *,
    listing: date | None = None,
) -> list[Gap]:
    """把个股日期序列与交易日历求差，还原停牌区间（按日历顺序合并连续缺口）。

    ``bar_dates`` 需按**新到旧**排列（与 frame.bars 一致）。
    """
    if not bar_dates:
        return []
    newest, oldest = bar_dates[0], bar_dates[-1]
    calendar_days = trading_days(oldest, newest)
    if not calendar_days:
        return []
    present = set(bar_dates)
    missing = [d for d in calendar_days if d not in present]
    if listing is not None:
        missing = [d for d in missing if d >= listing]
    if not missing:
        return []

    # 连续交易日合并成一段
    runs: list[list[date]] = []
    calendar_index = {d: i for i, d in enumerate(calendar_days)}
    for day in missing:
        if runs and calendar_index[day] == calendar_index[runs[-1][-1]] + 1:
            runs[-1].append(day)
        else:
            runs.append([day])

    # bar_dates 是「新到旧」，与上游 seq 一致：1 = 最新
    seq_of = {day: idx + 1 for idx, day in enumerate(bar_dates)}

    gaps: list[Gap] = []
    for run in runs:
        if len(run) < _MIN_GAP_DAYS:
            continue
        start, end = run[0], run[-1]
        after = next((d for d in bar_dates if d > end), None)      # 更新的一侧
        before = next((d for d in bar_dates if d < start), None)   # 更旧的一侧
        if before is None or after is None:
            # 只报「窗口内部」的缺口：窗口开头没有数据通常是还没有上市/不在样本内，
            # 窗口末尾没有数据属于「尾端陈旧」，另行判定（见 stale_tail）。
            continue
        gaps.append(
            Gap(
                start=start,
                end=end,
                days=len(run),
                before_seq=seq_of.get(before, 0),
                after_seq=seq_of.get(after, 0),
            )
        )
    gaps.sort(key=lambda g: g.start)
    return gaps


def stale_tail(newest_bar_date: date, *, today: date | None = None) -> dict[str, Any]:
    """最新一根 K 线比全市场最新交易日落后几天（停牌中 / 退市 / 数据未更新）。"""
    today = today or date.today()
    if today < newest_bar_date:
        return {"lag_days": 0, "last_bar": newest_bar_date.isoformat(), "market_last": None}
    market = trading_days(newest_bar_date, today)
    if not market:
        return {"lag_days": 0, "last_bar": newest_bar_date.isoformat(), "market_last": None}
    market_last = market[-1]
    lag = sum(1 for d in market if d > newest_bar_date)
    return {
        "lag_days": lag,
        "last_bar": newest_bar_date.isoformat(),
        "market_last": market_last.isoformat(),
    }


def frame_gaps(frame: Any, symbol: str | None = None) -> list[Gap]:
    """从 frame 的 bars 反推停牌缺口（仅日线有意义）。"""
    if str(getattr(frame, "timeframe", "")) != "1d":
        return []
    bars: Iterable[Any] = getattr(frame, "bars", ()) or ()
    dates = [ts_to_date(b.ts_open) for b in bars]
    if not dates:
        return []
    code = symbol or str(getattr(frame, "symbol", ""))
    return detect_gaps(code, dates, listing=listing_date(code))


#: 停牌占比阈值：超过即拒绝分析 / 超过则告警
#: 实测 301139.SZ 近 60 根里有 21 根停牌补行（35%），窗口三分之一是假 K 线，
#: 任何价格行为解读都建立在虚构的平台上，因此拒绝比告警更诚实。
_SUSPEND_BLOCK_RATIO = 0.3
_SUSPEND_WARN_RATIO = 0.1

#: A 股各周期的收盘边界（本地补丁：用于判断分钟线数据源是否已经跟上）
_INTRADAY_BOUNDARIES: dict[str, tuple[tuple[int, int], ...]] = {
    "1h": ((10, 30), (11, 30), (14, 0), (15, 0)),
    "60m": ((10, 30), (11, 30), (14, 0), (15, 0)),
}
_INTRADAY_BOUNDARIES["15m"] = tuple(
    (total // 60, total % 60)
    for start, end in ((9 * 60 + 45, 11 * 60 + 30), (13 * 60 + 15, 15 * 60))
    for total in range(start, end + 1, 15)
)


def _last_closed_boundary(tf_name: str, now_bj: datetime):
    """最近一个已经过去的周期边界（今天），用于判断分钟线是否缺了尾巴。"""
    bounds = _INTRADAY_BOUNDARIES.get(tf_name)
    if not bounds or not is_trading_day(now_bj.date()):
        return None
    passed = [t for t in bounds if now_bj.time() >= datetime(2000, 1, 1, *t).time()]
    if not passed:
        return None
    hour, minute = passed[-1]
    return datetime(now_bj.year, now_bj.month, now_bj.day, hour, minute)


def _boundaries_since(tf_name: str, bar_time, expected) -> int:
    """从 bar_time 到 expected 之间缺了几根（含 expected 这一根）。"""
    bounds = _INTRADAY_BOUNDARIES.get(tf_name) or ()
    return sum(1 for t in bounds if datetime(2000, 1, 1, *t).time() > bar_time
               and datetime(2000, 1, 1, *t).time() <= expected.time())


def frame_quality(frame: Any, *, today: date | None = None) -> dict[str, Any]:
    """数据质量快照：停牌占比、尾端陈旧天数、缺口统计。

    ``today``：判定「陈旧」的参照日。实时分析用默认值（今天），
    历史视角（as_of 回放）传当日，否则回放 10-29 的票会被误告「数据落后 4 天」。
    """
    bars = list(getattr(frame, "bars", ()) or ())
    gaps = list(getattr(frame, "gaps", ()) or ())
    quality: dict[str, Any] = {
        "gap_count": len(gaps),
        "gap_days": sum(int(g.days) for g in gaps),
        "suspend_bars": 0,
        "suspend_ratio": 0.0,
        "blocked": False,
        "warnings": [],
    }
    if not bars:
        return quality

    # 风险简称（*ST / 退市整理）：简称是交易所最权威的风险标记
    try:
        flags = risk_name_flags(stock_status(str(getattr(frame, "symbol", ""))).get("name", ""))
        quality["name"] = flags["name"]
        quality["risk"] = flags["risk"]
        if flags["risk"]:
            quality["warnings"].append(
                f"该标的简称为「{flags['name']}」，属{'退市整理期' if flags['is_delist'] else 'ST（风险警示）'}股票："
                f"涨跌幅限制与正常股票不同、面临退市风险，价格行为信号可靠性显著降低，"
                f"任何入场方案都必须把「次日无法卖出」计入风险"
            )
    except Exception:  # noqa: BLE001
        pass

    # 停牌补行（volume=0 且四价全等）统计
    try:
        from pa_agent.ai.ashare_flags import is_suspended_bar  # type: ignore[import-not-found]

        flags = [is_suspended_bar(b) for b in bars]
    except Exception:  # noqa: BLE001
        flags = [False] * len(bars)
    suspended = sum(1 for f in flags if f)
    quality["suspend_bars"] = suspended
    quality["suspend_ratio"] = round(suspended / len(bars), 4) if bars else 0.0
    # 最新一端连续停牌根数（说明当前正处于停牌中）
    tail_run = 0
    for flag in flags:
        if not flag:
            break
        tail_run += 1
    quality["suspend_tail"] = tail_run

    # 停牌占比的告警与拦截对分钟线同样成立：分钟线里停牌日通常直接没有行，
    # 一旦出现「零成交平盘根」，同样会把平台/窄幅整理误读成真实形态。
    if quality["suspend_ratio"] >= _SUSPEND_WARN_RATIO:
        quality["warnings"].append(
            f"窗口内 {suspended}/{len(bars)} 根 K 线为停牌补行（占 {quality['suspend_ratio']:.0%}），"
            f"这些行没有成交、价格沿用前收，不能当作真实形态"
        )
    if tail_run >= 3:
        quality["warnings"].append(f"最新 {tail_run} 根 K 线均为停牌，当前处于停牌状态")
    if quality["suspend_ratio"] >= _SUSPEND_BLOCK_RATIO:
        quality["blocked"] = True
        quality["warnings"].append(
            f"停牌占比 {quality['suspend_ratio']:.0%} 超过 {_SUSPEND_BLOCK_RATIO:.0%}，"
            f"价格行为分析依赖连续可交易的 K 线，该窗口不具备分析条件"
        )

    if str(getattr(frame, "timeframe", "")) != "1d":
        # 分钟线没有「交易日历缺口」的概念，但「数据源没跟上最近一根」会把历史
        # 盘中结构当成当前的用（miniQMT 客户端断开时实测会这样），必须告警。
        tf_name = str(getattr(frame, "timeframe", ""))
        try:
            bar_dt = datetime.utcfromtimestamp(float(bars[0].ts_open) / 1000.0)
            bar_day = bar_dt.date()
            now_bj = datetime.utcnow() + _CN_OFFSET
            ref = today or now_bj.date()
            if bar_day < ref and is_trading_day(ref):
                quality["warnings"].append(
                    f"分钟线最新一根停在 {bar_day}，落后今天 {ref}：数据源（miniQMT / AkShare）"
                    f"未更新到当日，本次分析看到的是历史盘中结构"
                )
            else:
                expected = _last_closed_boundary(tf_name, now_bj)
                if expected and bar_day == ref and bar_dt.time() < expected.time():
                    missing = _boundaries_since(tf_name, bar_dt.time(), expected)
                    quality["warnings"].append(
                        f"分钟线最新一根是 {bar_dt.strftime('%H:%M')}，"
                        f"按交易时段应已收在 {expected.strftime('%H:%M')}"
                        f"（缺 {missing} 根）：数据源（miniQMT / AkShare）没跟上，"
                        f"本次分析看到的结构不是最新的"
                    )
        except Exception:  # noqa: BLE001
            pass
        return quality

    tail = stale_tail(ts_to_date(bars[0].ts_open), today=today)
    quality["tail"] = tail
    if tail.get("lag_days", 0) > 0:
        quality["warnings"].append(
            f"最新一根 K 线停在 {tail['last_bar']}，全市场最新交易日为 {tail['market_last']}，"
            f"已落后 {tail['lag_days']} 个交易日（可能停牌、退市或数据未更新）"
        )
    if gaps:
        quality["warnings"].append(
            f"窗口内有 {len(gaps)} 段停牌缺口，共 {quality['gap_days']} 个交易日无成交"
        )
    return quality
