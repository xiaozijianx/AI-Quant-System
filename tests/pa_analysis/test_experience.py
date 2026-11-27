# -*- coding: utf-8 -*-
"""经验库结算（`services/pa_analysis/experience.py::settle`）。

这套规则必须与回放脚本 ``scripts/pa_replay.py::_settle`` 逐条一致——两边不一致，
「用历史案例教模型」就会教进错的东西。测试里把 PostgreSQL 换成内存 K 线。
"""
from __future__ import annotations

from datetime import date

from services.pa_analysis import experience as ex


def _patch_bars(bars: list[dict]):
    old = ex._pg_rows
    ex._pg_rows = lambda symbol, *, after, limit: bars[:limit]  # type: ignore[assignment]
    return lambda: setattr(ex, "_pg_rows", old)


def _view(*, order_type="限价单", direction="做多", entry=100.0, stop=99.0, tp1=102.0):
    return {
        "symbol": "600519.SH", "timeframe": "1d", "cycle_position": "broad_channel",
        "direction": "bullish", "detected_patterns": ["breakout_failure"],
        "order_type": order_type, "order_direction": direction,
        "entry": entry, "stop": stop, "tp1": tp1, "confidence": 60,
        "terminal_outcome": "trade",
    }


def test_settle_target():
    bars = [
        {"open": 100.0, "high": 100.4, "low": 99.9, "close": 100.2},   # 触及 100 成交
        {"open": 100.2, "high": 102.5, "low": 100.1, "close": 102.0},  # 打到 TP1 102
    ]
    restore = _patch_bars(bars)
    try:
        out = ex.settle(_view(), symbol="600519.SH", as_of=date(2026, 11, 5))
        assert out["status"] == "filled" and out["result"] == "target", out
        assert out["r"] == 2.0 and out["days_held"] == 2, out
    finally:
        restore()


def test_settle_stopped():
    bars = [
        {"open": 100.0, "high": 100.4, "low": 99.5, "close": 100.0},
        {"open": 100.0, "high": 100.2, "low": 98.5, "close": 98.8},
    ]
    restore = _patch_bars(bars)
    try:
        out = ex.settle(_view(), symbol="600519.SH", as_of=date(2026, 11, 5))
        assert out["result"] == "stopped" and out["r"] == -1.0, out
    finally:
        restore()


def test_settle_same_bar_prefers_stop_loss():
    """同一根 K 线既破止损又够 TP1 时分不清先后 —— 按先止损（宁可低估）。"""
    bars = [{"open": 100.0, "high": 103.0, "low": 98.0, "close": 100.0}]
    restore = _patch_bars(bars)
    try:
        out = ex.settle(_view(), symbol="600519.SH", as_of=date(2026, 11, 5))
        assert out["result"] == "stopped", out
    finally:
        restore()


def test_settle_not_filled_vs_no_future():
    # 三个交易日内都没回到 100（做多限价挂在下方，价格一路往上走）
    never = [{"open": 101.0, "high": 103.0, "low": 100.5, "close": 102.0} for _ in range(3)]
    restore = _patch_bars(never)
    try:
        out = ex.settle(_view(), symbol="600519.SH", as_of=date(2026, 11, 5))
        assert out["status"] == "not_filled" and out["complete"] is True, out
    finally:
        restore()

    # 未来只有 2 根 → 不能判「没成交」，只能判「数据不够」
    restore = _patch_bars(never[:2])
    try:
        out = ex.settle(_view(), symbol="600519.SH", as_of=date(2026, 11, 5))
        assert out["status"] == "no_future" and out["complete"] is False, out
    finally:
        restore()


def test_settle_bad_numbers():
    restore = _patch_bars([{"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0}])
    try:
        out = ex.settle(_view(entry=0.0), symbol="600519.SH", as_of=date(2026, 11, 5))
        assert out["status"] == "bad_numbers", out
        # 止损等于入场价，风险为 0 —— 也算坏数字，不能算出无穷 R
        out2 = ex.settle(_view(stop=100.0), symbol="600519.SH", as_of=date(2026, 11, 5))
        assert out2["status"] == "bad_numbers", out2
    finally:
        restore()


def test_settle_market_order_fills_at_open():
    bars = [
        {"open": 99.0, "high": 99.5, "low": 98.5, "close": 99.0},
        {"open": 99.0, "high": 102.5, "low": 98.9, "close": 102.0},
    ]
    restore = _patch_bars(bars)
    try:
        out = ex.settle(_view(order_type="市价单"), symbol="600519.SH", as_of=date(2026, 11, 5))
        assert out["status"] == "filled" and out["fill_price"] == 99.0, out
    finally:
        restore()


def test_settle_short_direction():
    view = _view(direction="做空", entry=100.0, stop=101.0, tp1=98.0)
    bars = [
        {"open": 100.0, "high": 100.2, "low": 99.8, "close": 100.0},
        {"open": 100.0, "high": 100.1, "low": 97.5, "close": 98.0},
    ]
    restore = _patch_bars(bars)
    try:
        out = ex.settle(view, symbol="600519.SH", as_of=date(2026, 11, 5))
        assert out["result"] == "target" and out["r"] == 2.0, out
    finally:
        restore()


def test_case_filename_keeps_upstream_timestamp_prefix():
    """上游从文件名正则取 ``YYYY-MM-DD_HH-MM-SS``，record_id 必须保留这段前缀。"""
    import re

    name = ex._case_filename("2026-11-05_15-00-00_600519.SH_1d", {"symbol": "600519.SH"})
    assert name.endswith(".json")
    assert re.search(r"\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}", name), name


def test_build_case_shape():
    view = _view()
    settled = {"status": "filled", "result": "target", "r": 2.0, "days_held": 2,
               "fill_price": 100.0, "future_bars": 5, "complete": True}
    case = ex.build_case(view=view, settled=settled, record_id="2026-11-05_15-00-00_600519.SH_1d",
                         day=date(2026, 11, 5))
    for key in ("symbol", "tf", "date", "cycle_position", "direction",
                "detected_patterns", "order_type", "order_direction", "entry",
                "stop", "tp1", "confidence", "outcome", "r", "days", "lesson",
                "record_id"):
        assert key in case, key
    assert case["tf"] == "1d"
    assert case["direction"] == "bullish"          # 上游按这个键打分
    assert isinstance(case["detected_patterns"], list)
    assert len(case["detected_patterns"]) <= 3     # 只留前 3 个形态，控制体积
    assert len(case) <= 18                         # 体积可控：整条案例进提示词


def test_gate_blocks_thin_state(monkeypatch=None):
    """同一周期位置案例 < 5 条时，一条都不注入。"""
    import tempfile
    from pathlib import Path

    import services.pa_analysis as pkg

    class _StubBase:
        def read_top5(self, cycle_position):
            return ["top5"]

        def read_for_stage2(self, cycle_position, **kwargs):
            return ["stage2"]

    with tempfile.TemporaryDirectory(prefix="pa_exp_") as tmp:
        root = Path(tmp) / "broad_channel"
        (root / "success_cases").mkdir(parents=True)
        (root / "failure_cases").mkdir(parents=True)
        for i in range(3):
            (root / "success_cases" / f"2026-11-0{i + 1}_15-00-00_x_1d.json").write_text("{}")

        old = pkg.EXPERIENCE_DIR
        pkg.EXPERIENCE_DIR = tmp
        try:
            gated = ex.GatedExperienceReader(_StubBase(), min_cases=5)
            assert gated.count("broad_channel") == 3
            assert gated.read_for_stage2("broad_channel") == []
            assert gated.read_top5("broad_channel") == []

            for i in range(3, 5):
                (root / "success_cases" / f"2026-11-0{i + 1}_15-00-00_x_1d.json").write_text("{}")
            assert gated.count("broad_channel") == 5
            assert gated.read_for_stage2("broad_channel") == ["stage2"]
        finally:
            pkg.EXPERIENCE_DIR = old
