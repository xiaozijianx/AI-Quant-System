# -*- coding: utf-8 -*-
"""P1 对比后端：差异摘要与帧序列化的离线用例。"""
from __future__ import annotations

from types import SimpleNamespace

from services.pa_analysis import alignment, compare


def test_alignment_native_defaults_follow_upstream_release():
    p616 = alignment.resolve("616", "native")
    assert p616["experience_max_entries"] == 3
    assert p616["experience_max_chars_per_entry"] == 400
    assert p616["reasoning_effort"] == "max"

    p624 = alignment.resolve("6.24", "native")
    assert p624["profile"] == "624"
    assert p624["experience_max_entries"] == 0
    assert p624["reasoning_effort"] == "high"

    custom = alignment.resolve("616", "custom", experience_max_entries=1, reasoning_effort="low")
    assert custom["experience_max_entries"] == 1
    assert custom["experience_max_chars_per_entry"] == 600
    assert custom["reasoning_effort"] == "low"


def test_alignment_rejects_unknown_mode():
    try:
        alignment.normalize_alignment("strict")
    except ValueError as exc:
        assert "native" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("unknown alignment must raise")


def test_compare_views_marks_different_and_same():
    results = {
        "616": {
            "stage1": {"cycle_position": "tight_channel", "direction": "bullish"},
            "stage2": {"order_type": "限价单", "trade_confidence": 60},
        },
        "624": {
            "stage1": {"cycle_position": "broad_channel", "direction": "bullish"},
            "stage2": {"order_type": "限价单", "trade_confidence": 72},
        },
    }
    diff = compare.compare_views(results)
    by_field = {item["field"]: item for item in diff}
    assert by_field["stage1.cycle_position"]["kind"] == "different"
    assert by_field["stage1.direction"]["kind"] == "same"
    assert by_field["stage2.trade_confidence"]["kind"] == "different"
    assert by_field["stage1.cycle_position"]["left_profile"] == "616"
    assert by_field["stage1.cycle_position"]["right_profile"] == "624"


def test_compare_views_single_profile_has_no_diff():
    assert compare.compare_views({"624": {"stage1": {"cycle_position": "spike"}}}) == []


def test_compare_metrics_counts_deltas_and_panes():
    results = {
        "616": {
            "stage1": {"cycle_position": "tight_channel", "direction": "bullish", "gate_result": "proceed"},
            "stage2": {"order_type": "限价单", "order_direction": "做多", "trade_confidence": 60,
                       "terminal": {"outcome": "trade"}},
            "equation": {"rr": 1.2, "win_rate": 52, "passed": True},
        },
        "624": {
            "stage1": {"cycle_position": "broad_channel", "direction": "bullish", "gate_result": "proceed"},
            "stage2": {"order_type": "不下单", "order_direction": "", "trade_confidence": 52,
                       "terminal": {"outcome": "reject"}},
            "equation": {"rr": 0.9, "win_rate": 48, "passed": False},
        },
    }
    metrics = compare.compare_metrics(results)
    summary = metrics["summary"]
    assert summary["profiles"] == ["616", "624"]
    assert summary["different"] >= 2
    assert summary["same"] >= 2
    assert summary["decision_changed"] is True
    assert summary["direction_changed"] is False
    assert summary["confidence_delta"] == 8
    assert summary["rr_delta"] == 0.3
    assert metrics["panes"]["616"]["order_type"] == "限价单"
    assert metrics["panes"]["624"]["equation_passed"] is False


def test_compare_metrics_single_profile_is_empty_summary():
    metrics = compare.compare_metrics({"624": {"stage1": {"cycle_position": "spike"}}})
    assert metrics["summary"]["total"] == 0
    assert metrics["summary"]["decision_changed"] is False
    assert metrics["panes"]["624"]["cycle_position"] == "spike"


def test_render_report_contains_metrics_and_diff():
    from services.pa_analysis import compare

    session = compare.CompareSession(
        compare_id="cmp_test",
        profiles=["616", "624"],
        frame={"bars": []},
        frame_id="f" * 64,
        dir=None,
        symbol="000001.SZ",
        timeframe="1d",
        stance="balanced",
        provider_alias="",
        as_of="2026-11-05",
        status="done",
        results={
            "616": {
                "stage1": {"cycle_position": "tight_channel", "direction": "bullish", "gate_result": "proceed"},
                "stage2": {"order_type": "限价单", "trade_confidence": 60},
                "equation": {"rr": 1.2, "passed": True},
            },
            "624": {
                "stage1": {"cycle_position": "broad_channel", "direction": "bullish", "gate_result": "proceed"},
                "stage2": {"order_type": "不下单", "trade_confidence": 52},
                "equation": {"rr": 0.9, "passed": False},
            },
        },
        metrics=compare.compare_metrics({
            "616": {
                "stage1": {"cycle_position": "tight_channel", "direction": "bullish", "gate_result": "proceed"},
                "stage2": {"order_type": "限价单", "trade_confidence": 60},
                "equation": {"rr": 1.2, "passed": True},
            },
            "624": {
                "stage1": {"cycle_position": "broad_channel", "direction": "bullish", "gate_result": "proceed"},
                "stage2": {"order_type": "不下单", "trade_confidence": 52},
                "equation": {"rr": 0.9, "passed": False},
            },
        }),
    )
    report = compare.render_report(session)
    assert "# PA 双版本对比报告" in report
    assert "2026-11-05" in report
    assert "stage1.cycle_position" in report
    assert "信心差" in report


def test_frame_payload_preserves_bar_order_and_fields():
    bars = [
        SimpleNamespace(
            seq=1,
            ts_open=1.0,
            open=10.0,
            high=11.0,
            low=9.5,
            close=10.5,
            volume=100.0,
            amount=1050.0,
            pct_chg=5.0,
            closed=True,
        ),
        SimpleNamespace(
            seq=2,
            ts_open=0.0,
            open=9.0,
            high=10.0,
            low=8.5,
            close=10.0,
            volume=90.0,
            amount=900.0,
            pct_chg=None,
            closed=True,
        ),
    ]
    frame = SimpleNamespace(
        symbol="000001.SZ",
        timeframe="1d",
        bars=bars,
        indicators=SimpleNamespace(ema20=[10.1, 9.9], atr14=[0.5, 0.6]),
        snapshot_ts_local_ms=123,
        gaps=(),
        quality=None,
    )
    payload = compare.frame_to_payload(frame)
    assert payload["symbol"] == "000001.SZ"
    assert payload["timeframe"] == "1d"
    assert [b["seq"] for b in payload["bars"]] == [1, 2]
    assert payload["bars"][1]["pct_chg"] is None
    assert payload["indicators"]["ema20"] == [10.1, 9.9]


def test_pump_after_result_keeps_session_clean():
    """result 之后不再引用已移除的 stderr_thread；单侧成功不应记 error。"""
    import asyncio
    import os
    import shutil
    import sys
    import tempfile
    from pathlib import Path

    workdir = Path(tempfile.mkdtemp(prefix="pa_pump_", dir=os.getcwd()))
    session = compare.CompareSession(
        compare_id="pump-test",
        profiles=["624"],
        frame={"bars": []},
        frame_id="frame",
        dir=workdir,
        symbol="TEST",
        timeframe="1d",
        stance="balanced",
        provider_alias="",
    )
    queue: "asyncio.Queue[tuple[str, str, object]]" = asyncio.Queue()
    code = (
        "import json,sys\n"
        "json.loads(sys.stdin.readline())\n"
        "print(json.dumps({'type':'result','view':{'record_id':'r1'}}))\n"
    )
    command = ([sys.executable, "-c", code], os.environ.copy())
    original = compare._worker_command
    compare._worker_command = lambda pid: command
    try:
        asyncio.run(compare._pump(session, "624", queue))
    finally:
        compare._worker_command = original
        shutil.rmtree(workdir, ignore_errors=True)

    kinds = []
    while not queue.empty():
        kinds.append(queue.get_nowait()[0])
    assert session.errors == {}
    assert "624" in session.results
    assert kinds[-1] == "profile"
