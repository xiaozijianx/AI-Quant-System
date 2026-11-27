# -*- coding: utf-8 -*-
"""测试共用工具：路径、假 K 线、假记录、假日历。

设计原则（P3-5）
----------------
1. **零 token**：所有测试只跑纯函数 / 本地文件 / 内存里的 FastAPI 应用，不碰模型。
2. **零外部依赖**：不装 pytest 也能跑——``python scripts/pa_run_tests.py`` 会自己收集
   本目录下 ``test_*.py`` 里的 ``test_*`` 函数并逐条执行。装了 pytest 也能直接
   ``pytest tests/pa_analysis``（函数式、只用 assert，没有 fixture 魔法）。
3. **不碰生产数据**：需要记录目录的测试一律用 ``tempfile`` 建临时目录。
"""
from __future__ import annotations

import json
import sys
import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.pa_analysis import RECORDS_DIR  # noqa: E402  （顺带把 vendor 插进 sys.path）

# 全市场统一使用的「墙钟当 UTC」时间戳（与 datafeed._date_to_ts_ms 同口径）
def day_ms(day: date) -> float:
    return float((day - date(1970, 1, 1)).days * 86_400_000)


def make_bars(rows: Iterable[tuple[date, float, float, float, float, float]]) -> list[Any]:
    """按 (日期, 开, 高, 低, 收, 量) 造 KlineBar 列表（新到旧）。"""
    from pa_agent.data.base import KlineBar

    bars = []
    for day, o, h, l, c, v in sorted(rows, key=lambda r: r[0], reverse=True):
        bars.append(KlineBar(
            seq=0, ts_open=day_ms(day), open=float(o), high=float(h),
            low=float(l), close=float(c), volume=float(v), amount=0.0,
            pct_chg=None, closed=True,
        ))
    return bars


def make_frame_ms(rows: Iterable[tuple[float, float, float, float, float, float]],
                  symbol: str = "600519.SH", timeframe: str = "1d"):
    """按 (ts_ms, 开, 高, 低, 收, 量) 造帧——分钟线测试用，时间戳自己给。"""
    from pa_agent.data.base import KlineBar
    from pa_agent.data.snapshot import build_analysis_frame

    bars = []
    for ts, o, h, l, c, v in sorted(rows, key=lambda r: r[0], reverse=True):
        bars.append(KlineBar(seq=0, ts_open=float(ts), open=float(o), high=float(h),
                             low=float(l), close=float(c), volume=float(v), amount=0.0,
                             pct_chg=None, closed=True))
    frame = build_analysis_frame(bars, len(bars), symbol, timeframe)
    assert frame is not None
    return frame


def make_frame(rows, symbol: str = "600519.SH", timeframe: str = "1d"):
    """用给定 K 线造一个带 EMA20/ATR14 的 KlineFrame。"""
    from pa_agent.data.snapshot import build_analysis_frame

    bars = make_bars(rows)
    frame = build_analysis_frame(bars, len(bars), symbol, timeframe)
    assert frame is not None, "build_analysis_frame 返回 None（K 线不足？）"
    return frame


def trading_days_between(start: date, end: date) -> list[date]:
    """假的交易日历：只跳周末，够测试用。"""
    out, cur = [], start
    while cur <= end:
        if cur.weekday() < 5:
            out.append(cur)
        cur += timedelta(days=1)
    return out


def fake_record(*, symbol: str = "600519.SH", timeframe: str = "1d",
                cycle: str = "broad_channel", direction: str = "bearish",
                outcome: str = "trade", order_type: str = "限价单",
                entry: float = 100.0, stop: float = 101.0, tp1: float = 98.0,
                ts: datetime | None = None, as_of: str = "",
                patterns: list[str] | None = None) -> dict[str, Any]:
    """造一份与真实落盘结构一致的最小记录（字段名对齐 upstream schema）。"""
    ts = ts or datetime(2026, 11, 5, 15, 0, 0)
    meta = {
        "symbol": symbol,
        "timeframe": timeframe,
        "bar_count": 100,
        "timestamp_local_ms": int(ts.timestamp() * 1000),
        "timestamp_local_iso": ts.isoformat(),
    }
    if as_of:
        meta["as_of"] = as_of
    return {
        "meta": meta,
        "kline_data": [{"seq": 1, "ts_open": int(ts.timestamp() * 1000)}],
        "stage1_diagnosis": {
            "cycle_position": cycle,
            "direction": direction,
            "detected_patterns": patterns or ["breakout_failure"],
            "diagnosis_confidence": 60,
        },
        "stage2_decision": {
            "decision": {
                "order_type": order_type,
                "order_direction": "做空" if direction == "bearish" else "做多",
                "entry_price": entry,
                "stop_loss_price": stop,
                "take_profit_price": tp1,
                "trade_confidence": 55,
                "reasoning": "测试用",
            },
            "terminal": {"node_id": "n1", "outcome": outcome, "label": "下单"},
        },
        "strategy_files_used": ["上涨通道分析识别与策略.txt"],
    }


class TempRecords:
    """上下文管理器：临时记录目录 + 写入若干假记录。"""

    def __init__(self, records: Iterable[dict[str, Any]] = ()) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="pa_test_records_")
        self.path = Path(self._tmp.name)
        for i, rec in enumerate(records):
            name = f"2026-11-0{i + 1}_15-00-00_{rec['meta']['symbol']}_{rec['meta']['timeframe']}.json"
            (self.path / name).write_text(
                json.dumps(rec, ensure_ascii=False, indent=2), encoding="utf-8"
            )

    def write(self, filename: str, payload: dict[str, Any]) -> Path:
        p = self.path / filename
        p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return p

    def __enter__(self) -> "TempRecords":
        return self

    def __exit__(self, *exc: Any) -> None:
        self._tmp.cleanup()


def isolation() -> Any:
    """把会读生产目录的函数临时指到临时目录（用于经验库/写回类测试）。"""
    return tempfile.TemporaryDirectory(prefix="pa_test_iso_")


PROD_RECORDS_DIR = RECORDS_DIR
