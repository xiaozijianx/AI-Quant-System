# -*- coding: utf-8 -*-
"""记录旁车 K 线快照（`services/pa_analysis/frame_snapshot.py`）。

被测的是「存进去的帧再读出来还是同一帧」以及异常路径不能抛——
快照只服务回看展示，坏了也不能影响分析和记录本身。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from types import SimpleNamespace

from services.pa_analysis import frame_snapshot as fs


def _fake_frame(symbol: str = "600519.SH", timeframe: str = "1d", bars: int = 3):
    """构造一个够用的帧：frame_summary / candles_payload / frame_limits 只读这几个属性。"""
    base = datetime(2026, 11, 10, 0, 0)
    rows = []
    for i in range(bars):
        seq = i + 1
        close = 10.0 + i * 0.1
        rows.append(
            SimpleNamespace(
                seq=seq,
                ts_open=(base + timedelta(days=i)).timestamp() * 1000,
                open=close - 0.05,
                high=close + 0.1,
                low=close - 0.1,
                close=close,
                volume=1_000 * seq,
                closed=True,
            )
        )
    # 帧内部约定：bars 新→旧
    rows = list(reversed(rows))
    return SimpleNamespace(
        symbol=symbol,
        timeframe=timeframe,
        bars=rows,
        indicators=SimpleNamespace(ema20=[None] * bars),
        gaps=(),
        quality={"source": "postgres", "adjust": "前复权", "warnings": []},
        snapshot_ts_local_ms=int(base.timestamp() * 1000),
    )


def test_save_and_load_roundtrip(tmp_path):
    frame = _fake_frame()
    path = fs.save(tmp_path, "2026-11-10_10-00-00_600519.SH_1d", frame, as_of="2026-11-10", snapshot_id="abc123")
    assert path is not None and path.exists()
    assert path.parent.name == "frames"

    snap = fs.load(tmp_path, "2026-11-10_10-00-00_600519.SH_1d")
    assert snap is not None
    assert snap["symbol"] == "600519.SH"
    assert snap["timeframe"] == "1d"
    assert snap["bars"] == 3
    assert snap["as_of"] == "2026-11-10"
    assert snap["snapshot_id"] == "abc123"
    # K 线按「旧→新」输出给图表
    xs = [c["x"] for c in snap["candles"]]
    assert xs == sorted(xs) and len(xs) == 3
    assert snap["summary"]["bar_count"] == 3
    assert snap["summary"]["source"] == "postgres"
    assert isinstance(snap["candles"][0].get("status"), str)


def test_load_missing_and_broken_file(tmp_path):
    assert fs.load(tmp_path, "not-exists") is None
    bad = tmp_path / "frames" / "broken.json"
    bad.parent.mkdir(parents=True)
    bad.write_text("{not json", encoding="utf-8")
    assert fs.load(tmp_path, "broken") is None
    # 空 candles 也视为不可用，前端应回落 as_of 重算
    empty = tmp_path / "frames" / "empty.json"
    empty.write_text(json.dumps({"version": 1, "candles": []}), encoding="utf-8")
    assert fs.load(tmp_path, "empty") is None


def test_save_skips_blank_or_null(tmp_path):
    frame = _fake_frame()
    assert fs.save(tmp_path, "", frame) is None
    assert fs.save(tmp_path, "x", None) is None
    assert not (tmp_path / "frames").exists()


def test_save_swallows_broken_frame(tmp_path):
    # 帧缺 bars 时 candles_payload 会抛，save 只能记日志返回 None
    broken = SimpleNamespace(symbol="600519.SH", timeframe="1d")
    assert fs.save(tmp_path, "broken-frame", broken) is None


def test_loads_without_candles(tmp_path):
    fs.save(tmp_path, "rid", _fake_frame(), as_of="2026-11-10")
    meta = fs.loads(tmp_path, "rid", with_candles=False)
    assert meta is not None and "candles" not in meta and meta["candle_count"] == 3
