# -*- coding: utf-8 -*-
"""行情帧、快照冻结与图表负载。

从 web.py 抽出：快照缓存/指纹、根数收敛、K 线日期、帧构建、蜡烛负载、
图表帧负载与等待收盘时钟。web.py 仅保留 SSE 流程。
"""
from __future__ import annotations

import hashlib
import logging
import threading
import time
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from .datafeed import (
    DEFAULT_BARS_BY_TF,
    MAX_BARS,
    MIN_BARS,
    DataFeedError,
    build_frame,
    frame_summary,
)

logger = logging.getLogger(__name__)

#: 单次分析允许的 K 线根数范围（真源在 ``datafeed``，这里只做重导出，
#: 历史代码从本模块 import 这两个常量，路径保持不变）
#: 与上游 general.analysis_bar_count 语义一致
DEFAULT_BARS = DEFAULT_BARS_BY_TF.get("1d", 100)

#: 快照缓存 TTL（秒）—— 图表与分析共用同一帧
_FRAME_TTL = 180.0
_frame_cache: dict[tuple[str, str, int, str], tuple[float, Any]] = {}
#: 审核项 A2：快照登记表。图表拉取时生成 snapshot_id，分析必须复用同一帧，
#: 保证「用户看到的 K 线」与「模型分析的 K 线」是同一份（上游的冻结语义）。
#: 结构：sid -> (created, expires, as_of_key, frame)
_snapshots: dict[str, tuple[float, float, str, Any]] = {}
_MAX_SNAPSHOTS = 8
#: 快照在「越过下一个 K 线边界」之后，再多留一点余量（数据源收盘落库有滞后）
_SNAPSHOT_GRACE_S = 120.0
#: 用 RLock：_frame_or_build 在持锁状态下调用 _register_snapshot
_frame_lock = threading.RLock()


# ── 基础工具 ──────────────────────────────────────────────────────────────────


def _snapshot_id(frame: Any) -> str:
    """帧指纹：标的+周期+根数+最新一根的开盘时间与收盘价。"""
    bars = list(getattr(frame, "bars", []) or [])
    head = bars[0] if bars else None
    raw = "|".join(
        [
            str(getattr(frame, "symbol", "")),
            str(getattr(frame, "timeframe", "")),
            str(len(bars)),
            str(getattr(head, "ts_open", "")),
            f"{float(getattr(head, 'close', 0.0) or 0.0):.4f}",
        ]
    )
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


def _same_symbol_code(left: Any, right: Any) -> bool:
    """只比代码部分：「600519」与「600519.SH」是同一只票（后端会补后缀）。"""
    def norm(value: Any) -> str:
        return str(value or "").strip().upper().split(".")[0]

    code = norm(left)
    return bool(code) and code == norm(right)


def _snapshot_expiry(timeframe: str) -> float:
    """快照的有效截止时间：越过下一个 K 线边界之后失效。

    冻结快照的意义是「模型分析的就是用户刚看到的那一帧」，但一旦有更新的
    K 线收盘，继续复用旧帧就等于拿过时行情下结论（日线场景会整整漏掉一根）。
    这里用 K 线时钟算「下一根什么时候收盘」，收盘后再留 ``_SNAPSHOT_GRACE_S``
    的落库余量；不在形成窗口（午休/收盘后/非交易日）时按周期给保守上限。
    """
    from .datafeed import bar_clock

    now = time.time()
    try:
        seconds = int(bar_clock(timeframe).get("seconds") or 0)
    except Exception:  # noqa: BLE001 —— 时钟不可用就退化成周期上限
        logger.debug("快照到期时间：K 线时钟不可用", exc_info=True)
        seconds = 0
    if seconds > 0:
        return now + seconds + _SNAPSHOT_GRACE_S
    tf = str(timeframe or "1d")
    if tf == "1d":
        return now + 6 * 3600.0
    if tf == "1h":
        return now + 3600.0
    return now + 900.0


def _register_snapshot(frame: Any, *, as_of: str = "") -> str:
    sid = _snapshot_id(frame)
    tf = str(getattr(frame, "timeframe", "1d") or "1d")
    key = str(as_of or "").strip()[:10]
    expires = _snapshot_expiry(tf)
    with _frame_lock:
        _snapshots[sid] = (time.time(), expires, key, frame)
        if len(_snapshots) > _MAX_SNAPSHOTS:
            for old in sorted(_snapshots.items(), key=lambda kv: kv[1][0])[: len(_snapshots) - _MAX_SNAPSHOTS]:
                _snapshots.pop(old[0], None)
    return sid


def _lookup_snapshot(
    snapshot_id: str | None,
    *,
    symbol: str | None = None,
    timeframe: str | None = None,
    as_of: str | None = None,
) -> Any | None:
    """按 snapshot_id 取回冻结帧；过期或归属不符视为未命中。

    过期：越过下一个 K 线边界之后（见 ``_snapshot_expiry``）——分析耗时可远超
    3 分钟缓存，所以不能只靠帧缓存 TTL，必须按「有没有更新的收盘棒」判断。
    归属：symbol/timeframe 与请求不符时直接判未命中，避免 A 标的的 K 线被记成
    B 的分析（服务端契约不该依赖前端自觉清 snapshot_id）。
    """
    if not snapshot_id:
        return None
    now = time.time()
    with _frame_lock:
        hit = _snapshots.get(snapshot_id)
        if hit and hit[1] <= now:
            _snapshots.pop(snapshot_id, None)
            logger.info("冻结快照已过期（%.0f 秒前建立），改按当前行情重建", now - hit[0])
            hit = None
    if not hit:
        return None
    _, _, snap_as_of, frame = hit
    if symbol and not _same_symbol_code(getattr(frame, "symbol", ""), symbol):
        logger.warning(
            "快照标的与请求不符（快照 %s / 请求 %s），忽略该快照",
            getattr(frame, "symbol", ""),
            symbol,
        )
        return None
    want_tf = str(timeframe or "").strip()
    got_tf = str(getattr(frame, "timeframe", "") or "").strip()
    if want_tf and got_tf and want_tf != got_tf:
        logger.warning("快照周期与请求不符（快照 %s / 请求 %s），忽略该快照", got_tf, want_tf)
        return None
    want_as_of = str(as_of or "").strip()[:10]
    if want_as_of and snap_as_of and want_as_of != snap_as_of:
        logger.warning("快照日期与请求不符（快照 %s / 请求 %s），忽略该快照", snap_as_of, want_as_of)
        return None
    return frame


def _clamp_bars(value: Any, timeframe: str = "1d") -> int:
    """把根数收敛到合法区间；未给值时按周期取默认根数。

    默认根数见 ``datafeed.DEFAULT_BARS_BY_TF``：三个周期都是 100 根，与上游
    ``analysis_bar_count`` 的默认值一致（刻意不额外放大日线根数）。区间为
    ``[MIN_BARS, MAX_BARS]`` = [20, 500]，与路由校验、``build_frame`` 的兜底一致。
    """
    fallback = DEFAULT_BARS_BY_TF.get(timeframe, DEFAULT_BARS)
    try:
        n = int(value)
    except (TypeError, ValueError):
        return fallback
    return max(MIN_BARS, min(MAX_BARS, n))


def _bar_date(ts_ms: float) -> str:
    """K 线开盘时间（毫秒，墙钟语义）→ 可读日期/时间。

    数据源把「交易日期/北京时间」当作 UTC 墙钟存放（日线=当日 00:00，
    60 分钟线=北京墙钟整点），因此这里同样按 UTC 打印，才能与模型看到的
    时间一致；若按 Asia/Shanghai 再 +8 小时，日线会显示成当天 08:00。
    """
    try:
        dt = datetime.fromtimestamp(float(ts_ms) / 1000.0, tz=timezone.utc)
    except (ValueError, OSError, OverflowError):
        return ""
    return dt.strftime("%Y-%m-%d") if dt.hour == 0 and dt.minute == 0 else dt.strftime("%Y-%m-%d %H:%M")


def _frame_or_build(
    symbol: str, timeframe: str, bars: int, *, refresh: bool = False, as_of: Any = None
) -> Any:
    """取缓存的快照帧；过期或强制刷新时重建，并登记新的 snapshot_id。

    ``as_of``：历史视角（回看记录当日窗口用）。历史帧与最新帧按不同的 key 缓存，
    否则「同一标的/周期/根数」会互相顶掉，回看时看到的是今天的行情。
    """
    as_of_key = str(as_of or "").strip()[:10]
    key = (symbol, timeframe, bars, as_of_key)
    now = time.time()
    with _frame_lock:
        hit = _frame_cache.get(key)
        if hit and not refresh and now - hit[0] < _FRAME_TTL:
            _register_snapshot(hit[1], as_of=as_of_key)
            return hit[1]
    frame = build_frame(symbol, timeframe, bars, as_of=as_of or None)
    _register_snapshot(frame, as_of=as_of_key)
    with _frame_lock:
        _frame_cache[key] = (time.time(), frame)
        # 只留最近 8 帧，避免长时间运行后堆积
        if len(_frame_cache) > 8:
            for old_key, _ in sorted(_frame_cache.items(), key=lambda kv: kv[1][0])[: len(_frame_cache) - 8]:
                _frame_cache.pop(old_key, None)
    return frame


def _bar_statuses(frame: Any) -> list[str]:
    """逐根生成 A 股状态标记（停牌 / 涨停 / 跌停 / 一字涨停 / 一字跌停）。

    直接复用上游本地补丁 ``pa_agent.ai.ashare_flags.bar_status_flags``：提示词里
    K 线表的「状态」列就是它算的，图表必须用同一套判定，否则会出现「图上是一根
    十字星、模型却按停牌解读」。返回列表与 ``frame.bars``（新→旧）逐根对齐。
    """
    try:
        from pa_agent.ai.ashare_flags import bar_status_flags  # type: ignore[import-not-found]

        return list(bar_status_flags(frame) or [])
    except Exception:  # noqa: BLE001 —— 状态标记失败不该让图表打不开
        logger.debug("K 线状态标记不可用（降级为不标）", exc_info=True)
        return []


def frame_limits(frame: Any) -> dict[str, Any]:
    """按最后一根收盘价推算涨跌停参考价，只用于页面展示，不参与任何判定。

    口径直接复用 ``pa_agent.ai.ashare_flags.board_limit_pct``（主板 10%、创业板/
    科创板 20%、北交所 30%、主板 ST 按日期取 5%/10%），算价方式与上游
    ``lib/board_rules.limit_price`` 一致：Decimal 四舍五入到 0.01。
    取不到行情或上游依赖缺失时返回空 dict，页面据此显示「—」。
    """
    bars = list(getattr(frame, "bars", []) or [])
    if not bars:
        return {}
    try:
        from pa_agent.ai.ashare_flags import board_limit_pct  # type: ignore[import-not-found]
    except Exception:  # noqa: BLE001 —— 只影响展示，不能阻断出图
        logger.debug("涨跌停口径不可用（降级为不显示）", exc_info=True)
        return {}
    try:
        head = bars[0]
        close = float(getattr(head, "close", 0.0) or 0.0)
        if close <= 0:
            return {}
        quality = getattr(frame, "quality", None) or {}
        risk = str(quality.get("risk") or "")
        # 涨跌停按该根 K 线的交易日取当期规则（与 bar_status_flags 的做法一致）
        bar_date = None
        ts_open = getattr(head, "ts_open", None)
        if ts_open is not None:
            try:
                bar_date = datetime.fromtimestamp(float(ts_open) / 1000.0, tz=timezone.utc).date()
            except (TypeError, ValueError, OSError, OverflowError):
                bar_date = None
        pct = float(
            board_limit_pct(
                str(getattr(frame, "symbol", "") or ""),
                is_st=(risk == "ST"),
                is_delist=(risk == "退市整理"),
                bar_date=bar_date,
            )
        )
        if pct <= 0:
            return {}
        base = Decimal(str(close))
        ratio = Decimal(str(pct)) / Decimal("100")
        tick = Decimal("0.01")
        up = (base * (Decimal("1") + ratio)).quantize(tick, rounding=ROUND_HALF_UP)
        down = (base * (Decimal("1") - ratio)).quantize(tick, rounding=ROUND_HALF_UP)
        return {"limit_pct": pct, "limit_up": float(up), "limit_down": float(down)}
    except Exception:  # noqa: BLE001
        logger.warning("涨跌停参考价计算失败（降级为不显示）", exc_info=True)
        return {}


def candles_payload(frame: Any) -> list[dict[str, Any]]:
    """新到旧 → 旧到新，供 Plotly 蜡烛图 + EMA20 折线 + 成交量副图使用。"""
    bars = list(getattr(frame, "bars", []) or [])
    ema = list(getattr(getattr(frame, "indicators", None), "ema20", ()) or ())
    flags = _bar_statuses(frame)
    out: list[dict[str, Any]] = []
    for idx in range(len(bars) - 1, -1, -1):
        bar = bars[idx]
        value = ema[idx] if idx < len(ema) else None
        try:
            ema_val = None if value is None or value != value else round(float(value), 4)  # nan 过滤
        except (TypeError, ValueError):
            ema_val = None
        out.append(
            {
                "x": _bar_date(bar.ts_open),
                "seq": bar.seq,
                "open": round(float(bar.open), 4),
                "high": round(float(bar.high), 4),
                "low": round(float(bar.low), 4),
                "close": round(float(bar.close), 4),
                "volume": float(bar.volume or 0),
                "ema20": ema_val,
                # 上游图表把未收盘棒画成空心/浅色；数据源若给了形成中的棒，前端据此区分
                "closed": bool(getattr(bar, "closed", True)),
                # A 股状态：停牌 / 涨停 / 跌停 / 一字涨停 / 一字跌停 / 空串
                "status": flags[idx] if idx < len(flags) else "",
            }
        )
    return out


def frame_payload(
    symbol: str,
    timeframe: str = "1d",
    bars: Any = None,
    *,
    refresh: bool = False,
    as_of: Any = None,
) -> dict[str, Any]:
    """图表数据 + 快照摘要。页面打开/切换标的时调用。

    返回的 ``snapshot_id`` 必须带回给 `/stream`，分析端据此复用同一帧，
    否则会出现「看的是 A、分析的是 B」（审核项 A2）。

    ``bars_requested`` / ``bars_actual`` 一起返回：用户填 2000 根时页面要能说出
    「实际只分析了 500 根」，而不是摘要写 2000、模型只看到 500（旧版静默夹取）。
    ``as_of`` 非空表示这是历史视角（回看某条记录的当日窗口），页面据此显示提示。
    """
    try:
        requested = int(bars) if bars is not None else None
    except (TypeError, ValueError):
        requested = None
    n = _clamp_bars(bars, timeframe)
    # 只有用户显式点「刷新」才重建，其余走缓存，保证图表与分析共享同一帧
    frame = _frame_or_build(symbol, timeframe, n, refresh=refresh, as_of=as_of)
    summary = frame_summary(frame)
    # 只追加展示字段（limit_pct/limit_up/limit_down），不改结论与记录结构
    summary.update(frame_limits(frame))
    return {
        "summary": summary,
        "candles": candles_payload(frame),
        "snapshot_id": _snapshot_id(frame),
        "frozen": True,
        "quality": getattr(frame, "quality", None) or {},
        "bars_requested": requested,
        "bars_actual": int(summary.get("bar_count") or 0),
        "as_of": str(as_of or "")[:10],
    }

def bar_status_payload(
    symbol: str, timeframe: str = "1d", bars: Any = None, *, refresh: bool = False
) -> dict[str, Any]:
    """「等待最新 K 线收盘」的时钟面板：下一根什么时候收盘 + 数据源是否已跟上。

    ``refresh=True`` 供「持续跟踪分析」轮询使用：跳过 180s 帧缓存，确保发现
    刚收盘的新 K 线；普通页面打开仍走缓存，避免每次刷新都打数据源。
    """
    from .datafeed import bar_clock, normalize_timeframe

    tf = normalize_timeframe(timeframe)
    limit = _clamp_bars(bars, tf)
    clock = bar_clock(tf)
    payload: dict[str, Any] = {
        "symbol": symbol,
        "timeframe": tf,
        "clock": clock,
        "bars": limit,
    }
    # 数据源新鲜度：本地最新一根是否已经追到「最近一个已收盘边界」
    try:
        frame = _frame_or_build(symbol, tf, limit, refresh=refresh)
        newest = getattr(frame, "bars", []) or []
        if newest:
            head = newest[0]
            payload["latest"] = {
                "ts_open": int(getattr(head, "ts_open", 0) or 0),
                "closed": bool(getattr(head, "closed", True)),
                "bar_count": len(newest),
            }
            quality = getattr(frame, "quality", None) or {}
            payload["source"] = quality.get("source", "")
            payload["warnings"] = quality.get("warnings", []) or []
    except DataFeedError as exc:
        payload["warnings"] = [str(exc)]
    except Exception as exc:  # noqa: BLE001
        logger.exception("读取最新一根失败")
        payload["warnings"] = [f"读取最新一根失败: {exc}"]
    return payload
