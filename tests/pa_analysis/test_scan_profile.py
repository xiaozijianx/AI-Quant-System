# -*- coding: utf-8 -*-
"""6.16 扫描：profile 行映射与 payload 元数据的离线用例。"""
from __future__ import annotations

from services.pa_analysis import scan


def test_row_from_view_carries_profile_and_usage():
    row = scan._row_from_view(
        3,
        "000001.SZ",
        {
            "stage1": {"cycle_position": "broad_channel", "direction": "bullish", "gate_result": "proceed"},
            "stage2": {
                "order_type": "限价单",
                "order_direction": "做多",
                "entry_price": 11.73,
                "stop_loss_price": 11.55,
                "take_profit_price": 11.91,
                "trade_confidence": 50,
                "terminal_outcome": "trade",
            },
            "usage": {"input": 100, "cached": 40, "output": 20},
            "record_id": "r616",
        },
        10.0,
        "616",
    )
    assert row["status"] == "ok"
    assert row["profile"] == "616"
    assert row["cycle_position"] == "broad_channel"
    assert row["order_type"] == "限价单"
    assert row["input_tokens"] == 100
    assert row["cached_tokens"] == 40
    assert row["record_id"] == "r616"


def test_payload_records_profile_and_alignment():
    payload = scan._payload(
        scan_id="s1",
        pool="manual",
        timeframe="1d",
        bars=20,
        stance="balanced",
        alias=None,
        rows=[],
        profile="616",
        alignment="native",
    )
    assert payload["profile"] == "616"
    assert payload["alignment"] == "native"
    assert payload["stats"]["total"] == 0
