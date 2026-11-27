# -*- coding: utf-8 -*-
"""miniQMT（xtquant）行情适配器 —— A 股分钟线 / 日线的本地数据源。

本项目原有的日线来自 PostgreSQL ``trade_stock_daily``（前复权、11 年），
分钟线走 AkShare（受权限与每日限额约束）。本模块把分钟线换成 miniQMT：

* ``xtdata`` 原生提供 ``1d / 1h / 15m / 5m``，不需要自己重采样；
* ``dividend_type="front"`` 与本系统 PG 的前复权口径**逐元一致**
  （实测 600519.SH 2026-11-04：四根 60 分钟线 volume 合计 65,434 = PG 日线
  volume，amount 9,536,447,975 完全相同）；
* 时间戳：QMT 返回的是标准 epoch 毫秒（北京 10:30 = UTC 02:30），而全项目
  内部约定是「墙钟当 UTC 存放」（见 ``datafeed._date_to_ts_ms``）。因此这里
  统一 **+8 小时**，让 10:30 的 K 线存成「10:30 UTC 标签」，渲染与模型看到
  的时间才是 10:30 而不是 02:30。
* 单位：volume 为**手**、amount 为**元**，与 PG 一致，不做换算。

已知约束：

* 本地历史深度约 1.3 年（15m/1h 自 2025-07-18；1m 自 2025-11-04），
  且不会自动追新——必须 ``download_history_data2(..., end_time=今天)``
  才会把最近的数据补齐，否则拿到的是「停在几个月前」的陈旧序列。
* 只有 ``get_market_data_ex`` 返回 ``{代码: DataFrame}``；``get_market_data``
  结构不同，直接下标会 KeyError。
"""
from __future__ import annotations

import calendar
import logging
import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable

logger = logging.getLogger(__name__)

#: 北京墙钟 → 「墙钟当 UTC」内部约定的偏移
_TZ_OFFSET_MS = 8 * 3600 * 1000

#: 内部周期 → QMT 周期
_PERIOD_MAP = {"1d": "1d", "1h": "1h", "60m": "1h", "15m": "15m", "5m": "5m"}

#: 每个周期一根 K 线覆盖的时长（秒），用于判断最后一根是否还没走完
_PERIOD_SECONDS = {"1d": 0, "1h": 3600, "15m": 900, "5m": 300}

#: 同一 (代码, 周期) 两次补数据的最小间隔（秒）；页面帧缓存 180 秒，这里更短
_REFRESH_TTL = 90.0

#: 一天最多补多少天的历史（首次拿 150 根 60 分钟线 ≈ 40 个交易日，留足余量）
_HISTORY_DAYS = 400

_connect_lock = threading.Lock()
_connected = False
_download_lock = threading.Lock()
_downloaded_at: dict[tuple[str, str], float] = {}
# 每个 (代码, 周期) 只做一次「深历史」下载；之后只补当日，避免每次刷新都拉 400 天
_deep_downloaded: dict[tuple[str, str], bool] = {}


class QmtUnavailable(RuntimeError):
    """xtquant 不可用 / 未连接 / 取数失败。"""


# ── 连接 ──────────────────────────────────────────────────────────────────────


def _client() -> Any:
    """惰性导入并连接 xtdata（进程内单例）。"""
    global _connected
    with _connect_lock:
        try:
            from xtquant import xtdata  # type: ignore[import-not-found]
        except Exception as exc:  # noqa: BLE001
            raise QmtUnavailable(f"xtquant 未安装或导入失败: {exc}") from exc
        if not _connected:
            try:
                xtdata.enable_hello = False  # 抑制「连接成功」横幅
            except Exception:  # noqa: BLE001
                pass
            try:
                xtdata.connect()
            except Exception as exc:  # noqa: BLE001
                raise QmtUnavailable(
                    f"连不上 miniQMT（请确认 QMT 客户端已登录）: {exc}"
                ) from exc
            _connected = True
        return xtdata


def is_available() -> bool:
    """轻量探活：能连上就 True（不抛异常）。"""
    try:
        _client()
        return True
    except Exception:  # noqa: BLE001
        return False


# ── 时间换算 ──────────────────────────────────────────────────────────────────


def _day_to_ts_ms(qmt_ms: float) -> int:
    """QMT 日线时间戳（北京 00:00）→「日期当 UTC 零点」的内部约定。"""
    beijing = datetime.fromtimestamp(float(qmt_ms) / 1000.0, tz=timezone.utc) + timedelta(
        hours=8
    )
    return calendar.timegm(datetime(beijing.year, beijing.month, beijing.day).timetuple()) * 1000


def _bar_ts_ms(qmt_ms: float, period: str) -> int:
    if period == "1d":
        return _day_to_ts_ms(qmt_ms)
    return int(float(qmt_ms)) + _TZ_OFFSET_MS


def _beijing_now() -> datetime:
    """北京墙钟时间（naive，与「墙钟当 UTC」的内部约定一致）。"""
    return datetime.utcnow() + timedelta(hours=8)


# ── 补数据 ────────────────────────────────────────────────────────────────────


def _refresh_history(xtdata: Any, code: str, period: str, *, force: bool = False) -> None:
    """把最近一段历史补到本地（否则可能读到停在几个月前的陈旧序列）。

    盘中还有一个坑：宽区间下载**不会补当天未完成的 K 线**（实测 14:30 时
    ``download_history_data2(end_time=今天)`` 读到的最后一根仍停在 11:30），
    必须再用「只下载今天」的那次调用才会带出下午的根。因此分钟线每次刷新
    都额外补一次当日。
    """
    key = (code, period)
    now = time.time()
    with _download_lock:
        last = _downloaded_at.get(key, 0.0)
        if not force and now - last < _REFRESH_TTL:
            return
        today = _beijing_now()
        start = (today - timedelta(days=_HISTORY_DAYS)).strftime("%Y%m%d")
        today_text = today.strftime("%Y%m%d")
        deep_done = _deep_downloaded.get(key, False)
        if not deep_done:
            _download_with_budget(
                xtdata, code, period, start, today_text,
                label=f"{code} {period} 历史",
            )
            _deep_downloaded[key] = True

        if period != "1d":
            # 宽区间下载不会把今天的分钟线带出来，必须单独补一次当日（实测）
            _download_with_budget(
                xtdata, code, period, today_text, today_text,
                label=f"{code} {period} 当日",
            )
        _downloaded_at[key] = time.time()


def _download_with_budget(
    xtdata: Any, code: str, period: str, start: str, end: str, *, label: str, budget_s: float = 25.0
) -> None:
    """补数据带时间预算：QMT 的下载调用是同步 C++ 调用，深层补历史时可能卡住几十秒。

    放在守护线程里等 ``budget_s`` 秒，超时就直接用本地已有数据（后台线程继续跑完，
    下一次调用就能读到），避免页面「点了没反应」。
    """

    def _work() -> None:
        try:
            if hasattr(xtdata, "download_history_data2"):
                xtdata.download_history_data2([code], period=period, start_time=start, end_time=end)
            else:  # 老版本兜底
                xtdata.download_history_data(code, period=period, start_time=start, end_time=end)
        except Exception as exc:  # noqa: BLE001 —— 补数据失败时仍允许读本地已有数据
            logger.info("QMT 补数据失败(读本地缓存) %s: %s", label, exc)

    worker = threading.Thread(target=_work, name="qmt-download", daemon=True)
    worker.start()
    worker.join(budget_s)
    if worker.is_alive():
        logger.info("QMT 补数据超时 %.0fs，先用本地已有数据：%s", budget_s, label)


# ── 对外接口 ──────────────────────────────────────────────────────────────────


def load_bars(
    symbol: str,
    timeframe: str,
    n_bars: int,
    *,
    as_of: Any = None,
    dividend_type: str = "front",
) -> list[Any]:
    """取 ``n_bars`` 根已收盘 K 线（新到旧），返回 ``KlineBar`` 列表。

    ``as_of``：只保留该交易日（含）之前的数据，供历史回放使用。
    """
    from pa_agent.data.base import KlineBar  # type: ignore[import-not-found]

    period = _PERIOD_MAP.get(str(timeframe).strip().lower())
    if period is None:
        raise QmtUnavailable(f"miniQMT 不支持的周期: {timeframe}")

    xtdata = _client()
    _refresh_history(xtdata, symbol, period)

    want = max(int(n_bars), 20)
    try:
        payload = xtdata.get_market_data_ex(
            field_list=[],
            stock_list=[symbol],
            period=period,
            dividend_type=dividend_type,
            count=want + 80,  # 多取一些，供指标预热与过滤未收盘根
        )
    except Exception as exc:  # noqa: BLE001
        raise QmtUnavailable(f"miniQMT 取数失败: {exc}") from exc

    frame = payload.get(symbol) if isinstance(payload, dict) else None
    if frame is None or len(frame) == 0:
        raise QmtUnavailable(f"miniQMT 没有 {symbol} 的 {period} 数据")

    as_of_day = None
    as_of_ts: float | None = None
    if as_of is not None:
        as_of_day, as_of_ts = _as_of_bounds(as_of)

    now_bj = _beijing_now()
    bars: list[Any] = []
    for row in frame.itertuples(index=False):
        raw_ms = float(getattr(row, "time"))
        ts_ms = _bar_ts_ms(raw_ms, period)
        open_p = float(getattr(row, "open") or 0)
        high_p = float(getattr(row, "high") or 0)
        low_p = float(getattr(row, "low") or 0)
        close_p = float(getattr(row, "close") or 0)
        if min(open_p, high_p, low_p, close_p) <= 0:
            continue

        bar_day = datetime.utcfromtimestamp(ts_ms / 1000.0).date()
        # 本地补丁：as_of 原来只按「日」过滤，分钟线拿不到盘中视角（回放/增量实验需要
        # 精确到时刻）。给了 datetime 就按毫秒卡；只给日期则视为该日收盘后。
        if as_of_ts is not None and ts_ms > as_of_ts + 1e-6:
            continue
        if as_of_ts is None and as_of_day is not None and bar_day > as_of_day:
            continue

        # 未收盘根：miniQMT 分钟线的 ``time`` 是**这根 K 线的收盘时刻**
        # （实测 1h = 10:30 / 11:30 / 14:00 / 15:00，15m = …14:15 / 14:30），
        # 所以「标签晚于此刻」才是未完成/占位根；标签已过即代表这根已经收盘。
        # 2026-11-05 修正：此前按「time 是开盘时刻」判断，会把刚收盘的最新根
        # 误标成未收盘而丢弃，盘中分析永远慢一根。
        label_bj = datetime.utcfromtimestamp(ts_ms / 1000.0)
        if period != "1d" and label_bj > now_bj + timedelta(seconds=1):
            continue  # 未来/未完成根（QMT 偶尔给当日的收盘占位行）

        closed = True
        if period == "1d":
            if bar_day == now_bj.date() and now_bj.time() < datetime(2000, 1, 1, 15, 0).time():
                closed = False

        bars.append(
            KlineBar(
                seq=0,
                ts_open=float(ts_ms),
                open=open_p,
                high=high_p,
                low=low_p,
                close=close_p,
                volume=float(getattr(row, "volume") or 0),
                amount=float(getattr(row, "amount") or 0),
                pct_chg=None,
                closed=closed,
            )
        )

    bars.sort(key=lambda b: b.ts_open, reverse=True)  # 新到旧，与 PG 口径一致
    if not bars:
        raise QmtUnavailable(f"miniQMT 未返回 {symbol} {period} 的可用 K 线")
    return bars[:want]


def _as_date(value: Any) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return datetime.strptime(str(value).strip().replace("/", "-")[:10], "%Y-%m-%d").date()


def _as_of_bounds(value: Any) -> tuple[date, float | None]:
    """把 as_of 解析成（日期, 毫秒界）。

    * 只给日期  → 视为该日收盘之后，毫秒界为 None（按日过滤）
    * 给了时刻  → 毫秒界按「墙钟当 UTC」换算，可精确到某根分钟线
    """
    if isinstance(value, datetime):
        day = value.date()
        if value.hour == 0 and value.minute == 0 and value.second == 0:
            return day, None
        return day, float(calendar.timegm(value.timetuple())) * 1000.0
    if isinstance(value, date):
        return value, None
    text = str(value).strip().replace("/", "-")
    day = datetime.strptime(text[:10], "%Y-%m-%d").date()
    if len(text) > 10 and text[10] in " T":
        try:
            moment = datetime.strptime(text[11:19].strip(), "%H:%M" if len(text[11:19].strip()) <= 5 else "%H:%M:%S")
        except ValueError:
            return day, None
        return day, float(calendar.timegm(moment.replace(year=day.year, month=day.month, day=day.day).timetuple())) * 1000.0
    return day, None


def describe() -> dict[str, Any]:
    """给 /config 用的探活与能力描述（不抛异常）。"""
    info: dict[str, Any] = {"available": False, "periods": list(_PERIOD_MAP.keys())}
    try:
        xtdata = _client()
        info["available"] = True
        try:
            info["data_dir"] = str(getattr(xtdata, "get_data_dir", lambda: "")())
        except Exception:  # noqa: BLE001
            pass
    except Exception as exc:  # noqa: BLE001
        info["error"] = str(exc)
    return info
