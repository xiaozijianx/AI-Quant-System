# -*- coding: utf-8 -*-
"""当日 1 分钟线取数: 本地 datadir 优先, 缺失时回退 pytdx(通达信免费行情).

背景: miniQMT 停用后 `xtdata.download_history_data*` 不可用, 但
`services/collection/dragon_micro.py` 的 D4(intraday) 只需要"当日触板股"
的 1 分钟线。本模块保持 `xtdata.get_market_data_ex` 的返回形态:

    {code: DataFrame(index='YYYYMMDDHHMMSS', columns=[open,high,low,close,
                                                      volume,amount])}

index 是**分钟结束时刻**(09:31 表示 09:30~09:31 这一分钟), 与 xtdata 一致,
因此 `dragon_micro._fmt_time()` 无需改动。

数据源优先级:
    1. datadir/*.DAT   —— 大QMT/miniQMT 落盘文件, 与 xtdata 同源同值;
    2. datadir 缺失时用 pytdx 现取, 并按日写入本地缓存, 当天重复运行不再请求。

pytdx 只有 (price, vol) 没有 OHLC/amount, 因此:
    open=high=low=close=price; amount = price * vol * 100 (元)。
    09:30 那根(K 线集合竞价根)由日线的 open 与 日成交额-分时成交额 补出,
    否则开盘即封板的股票首封时间会晚 1 分钟。
"""
from __future__ import annotations

import os
import pickle
import sys
import threading
import time
from datetime import date as _date, datetime, timedelta
from typing import Dict, List, Optional

import pandas as pd

CODE_DIR = os.environ.get("QMT_CODE_DIR") or r"E:\jikeAI\code"
if CODE_DIR not in sys.path:
    sys.path.insert(0, CODE_DIR)

_PYTDX_VENDOR = os.path.join(CODE_DIR, "vendor_py", "pytdx-1.72")
if os.path.isdir(_PYTDX_VENDOR) and _PYTDX_VENDOR not in sys.path:
    sys.path.insert(0, _PYTDX_VENDOR)

# 已实测可用的通达信行情服务器(2026-11 探测, 24/103 可握手, 按延迟排序)
TDX_HOSTS = [
    ("117.34.114.13", 7709), ("117.34.114.14", 7709), ("117.34.114.15", 7709),
    ("117.34.114.16", 7709), ("117.34.114.17", 7709), ("117.34.114.18", 7709),
    ("117.34.114.20", 7709), ("117.34.114.27", 7709), ("180.153.18.170", 7709),
    ("180.153.18.172", 7709), ("115.238.90.165", 7709), ("218.75.126.9", 7709),
    ("60.12.136.250", 7709), ("183.60.224.177", 7709), ("183.60.224.178", 7709),
]

CACHE_DIR = os.environ.get("QMT_INTRADAY_CACHE") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)))), "data", "cache", "intraday")

_TLS = threading.local()


# ---------------------------------------------------------------- 通用工具
def _market_of(code: str) -> int:
    """QMT 代码 -> pytdx market (0=深, 1=沪)."""
    c = code.split(".")[0]
    suffix = code.split(".")[-1].upper() if "." in code else ""
    if suffix in ("SH", "BJ") or c.startswith(("6", "9", "5", "8", "4")):
        return 1 if suffix != "BJ" else 2
    return 0


def _pure(code: str) -> str:
    return code.split(".")[0]


def _bar_times(day: str) -> List[str]:
    """09:31..11:30 + 13:01..15:00, 共 240 个 'YYYYMMDDHHMMSS'."""
    d = _date(int(day[:4]), int(day[4:6]), int(day[6:8]))
    am = datetime(d.year, d.month, d.day, 9, 30)
    pm = datetime(d.year, d.month, d.day, 13, 0)
    out = []
    for i in range(120):
        out.append((am + timedelta(minutes=i + 1)).strftime("%Y%m%d%H%M%S"))
    for i in range(120):
        out.append((pm + timedelta(minutes=i + 1)).strftime("%Y%m%d%H%M%S"))
    return out


# ---------------------------------------------------------------- 本地 datadir
def _local_frames(codes: List[str], day: str) -> Dict[str, pd.DataFrame]:
    try:
        from qmt_local import QmtLocal  # noqa: WPS433
    except Exception:
        return {}
    try:
        local = QmtLocal()
        return local.get_market_data_ex(
            ["open", "high", "low", "close", "volume", "amount"],
            list(codes), period="1m", start_time=day, end_time=day,
            dividend_type="none", fill_data=False) or {}
    except Exception:
        return {}


def _local_daily(codes: List[str], day: str) -> Dict[str, dict]:
    try:
        from qmt_local import QmtLocal  # noqa: WPS433
    except Exception:
        return {}
    try:
        local = QmtLocal()
        frames = local.get_market_data_ex(
            ["open", "close", "volume", "amount"], list(codes),
            period="1d", start_time=day, end_time=day,
            dividend_type="none", fill_data=False) or {}
        out = {}
        for code, df in frames.items():
            if df is None or df.empty:
                continue
            r = df.iloc[-1]
            out[code] = {"open": float(r.get("open") or 0),
                         "volume": float(r.get("volume") or 0),
                         "amount": float(r.get("amount") or 0)}
        return out
    except Exception:
        return {}


# ---------------------------------------------------------------- pytdx
def _api():
    """每线程复用一个连接, 失败时换下一条服务器."""
    api = getattr(_TLS, "api", None)
    if api is not None:
        return api
    from pytdx.hq import TdxHq_API
    last = None
    for host, port in TDX_HOSTS:
        a = TdxHq_API()
        try:
            if a.connect(host, port, time_out=5):
                _TLS.api = a
                _TLS.host = host
                return a
        except Exception as e:  # noqa: BLE001
            last = e
            try:
                a.disconnect()
            except Exception:
                pass
    raise RuntimeError(f"pytdx 无可用服务器: {last}")


def _reset_api():
    api = getattr(_TLS, "api", None)
    if api is not None:
        try:
            api.disconnect()
        except Exception:
            pass
    _TLS.api = None


def _fetch_one(code: str, day: str) -> Optional[pd.DataFrame]:
    mkt = _market_of(code)
    pure = _pure(code)
    for attempt in range(3):
        try:
            api = _api()
            rows = api.get_history_minute_time_data(mkt, pure, int(day))
            if not rows:
                return None
            idx = _bar_times(day)
            n = min(len(rows), len(idx))
            prices = [float(r.get("price") or 0) for r in rows[:n]]
            vols = [float(r.get("vol") or 0) for r in rows[:n]]
            df = pd.DataFrame({
                "open": prices, "high": prices, "low": prices,
                "close": prices, "volume": vols,
                "amount": [p * v * 100.0 for p, v in zip(prices, vols)],
            }, index=idx[:n])
            df.index.name = "time"
            df = df[df["close"] > 0]
            return df if not df.empty else None
        except Exception:
            _reset_api()
            if attempt == 2:
                return None
            time.sleep(0.2)
    return None


def _pytdx_frames(codes: List[str], day: str) -> Dict[str, pd.DataFrame]:
    if not codes:
        return {}
    from concurrent.futures import ThreadPoolExecutor
    workers = int(os.environ.get("QMT_INTRADAY_WORKERS") or 8)
    out: Dict[str, pd.DataFrame] = {}
    with ThreadPoolExecutor(max_workers=workers) as ex:
        for code, df in zip(codes, ex.map(lambda c: _fetch_one(c, day), codes)):
            if df is not None and not df.empty:
                out[code] = df
    return out


# ---------------------------------------------------------------- 缓存
def _cache_path(day: str) -> str:
    return os.path.join(CACHE_DIR, f"{day}.pkl")


def _cache_load(day: str) -> Dict[str, pd.DataFrame]:
    path = _cache_path(day)
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "rb") as fh:
            data = pickle.load(fh)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _cache_save(day: str, frames: Dict[str, pd.DataFrame]) -> None:
    if not frames:
        return
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        with open(_cache_path(day), "wb") as fh:
            pickle.dump(frames, fh, protocol=4)
    except Exception:
        pass


# ---------------------------------------------------------------- 对外接口
def fetch(codes: List[str], day: str, use_local: bool = True
          ) -> Dict[str, pd.DataFrame]:
    """取某交易日全部代码的 1 分钟线.

    parameters
    ----------
    codes: ['600519.SH', ...]
    day:   'YYYYMMDD'
    """
    codes = [c for c in dict.fromkeys(codes or []) if c]
    if not codes:
        return {}
    day = str(day).replace("-", "")[:8]

    frames: Dict[str, pd.DataFrame] = {}
    if use_local:
        frames = {k: v for k, v in _local_frames(codes, day).items()
                  if v is not None and not v.empty}

    missing = [c for c in codes if c not in frames]
    if not missing:
        return frames

    cached = _cache_load(day)
    for code in list(missing):
        df = cached.get(code)
        if df is not None and not df.empty:
            frames[code] = df
            missing.remove(code)

    fresh = _pytdx_frames(missing, day) if missing else {}
    if fresh:
        daily = _local_daily(list(fresh), day)
        for code, df in fresh.items():
            frames[code] = _prepend_open_bar(code, df, daily.get(code))
        _cache_save(day, fresh)
    return frames


def _prepend_open_bar(code: str, df: pd.DataFrame,
                      daily: Optional[dict]) -> pd.DataFrame:
    """用日线补 09:30 集合竞价根, 使开盘即封板的股票首封为 09:30:00."""
    if daily is None:
        return df
    op = float(daily.get("open") or 0)
    if op <= 0:
        return df
    first = df.index[0]
    idx = f"{str(first)[:8]}093000"
    if idx in df.index:
        return df
    amt = max(0.0, float(daily.get("amount") or 0) - float(df["amount"].sum()))
    vol = max(0.0, float(daily.get("volume") or 0) - float(df["volume"].sum()))
    bar = pd.DataFrame({
        "open": [op], "high": [op], "low": [op], "close": [op],
        "volume": [vol], "amount": [amt],
    }, index=[idx])
    bar.index.name = df.index.name
    return pd.concat([bar, df])


def warm(codes: List[str], day: str) -> Dict[str, int]:
    """预取并写缓存, 供手工验证/补数用."""
    frames = fetch(codes, day)
    return {"day": day, "codes": len(codes), "got": len(frames)}
