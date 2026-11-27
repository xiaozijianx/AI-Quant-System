# -*- coding: utf-8 -*-
"""记录检索（P2-6）与「写进交易计划」（P2-5 写向）。

两者都直接动用户的资产：一个决定「能不能找到那条结论」，一个决定
「会不会把同一句话写进计划两次」。所以用临时目录，不碰生产 records。
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from tests.pa_analysis._support import TempRecords, fake_record

from services.pa_analysis import writeback


def _runner(tmp: Path):
    from pa_agent.config.settings import Settings

    from services.pa_analysis.runner import PARunner

    return PARunner(settings=Settings(), records_dir=tmp)


def _facet(out: dict, key: str) -> dict[str, int]:
    return {row["value"]: row["count"] for row in out["facets"].get(key, [])}


def test_search_records_filters_and_facets():
    recs = [
        fake_record(symbol="600519.SH", cycle="broad_channel", direction="bullish",
                    order_type="限价单", ts=datetime(2026, 11, 3, 15, 0)),
        fake_record(symbol="600519.SH", cycle="trading_range", direction="neutral",
                    order_type="不下单", outcome="wait", ts=datetime(2026, 11, 4, 15, 0)),
        fake_record(symbol="000001.SZ", cycle="broad_channel", direction="bearish",
                    order_type="限价单", ts=datetime(2026, 11, 5, 15, 0)),
    ]
    with TempRecords(recs) as tmp:
        runner = _runner(tmp.path)
        all_rows = runner.search_records(limit=50)
        assert all_rows["total"] == 3, all_rows["total"]
        # facets 是全量计数，不随过滤变化
        assert _facet(all_rows, "cycle_position")["broad_channel"] == 2
        assert _facet(all_rows, "order_type")["不下单"] == 1
        assert _facet(all_rows, "direction")["bearish"] == 1

        only_hq = runner.search_records(limit=50, symbol="600519")
        assert only_hq["total"] == 2, only_hq["total"]
        assert _facet(only_hq, "cycle_position")["trading_range"] == 1

        waits = runner.search_records(limit=50, order_type="不下单")
        assert waits["total"] == 1 and waits["items"][0]["symbol"] == "600519.SH"

        by_range = runner.search_records(limit=50, date_from="2026-11-04", date_to="2026-11-05")
        assert by_range["total"] == 2, by_range["total"]

        paged = runner.search_records(limit=1, offset=1)
        assert paged["total"] == 3 and len(paged["items"]) == 1

        kw = runner.search_records(limit=50, keyword="600519")
        assert kw["total"] == 2, kw["total"]


def test_search_records_excludes_historical_on_demand():
    recs = [
        fake_record(symbol="600519.SH", ts=datetime(2026, 11, 3, 15, 0)),
        fake_record(symbol="600519.SH", ts=datetime(2026, 11, 4, 15, 0), as_of="2026-11-04"),
    ]
    with TempRecords(recs) as tmp:
        (tmp.path / "validation").mkdir()
        files = sorted(tmp.path.glob("*.json"))
        # 第二份记录挂上 as_of 旁车（真实链路就是这么标的）
        (tmp.path / "validation" / f"{files[1].stem}.json").write_text(
            json.dumps({"as_of": "2026-11-04"}), encoding="utf-8")

        runner = _runner(tmp.path)
        assert runner.search_records(limit=50)["total"] == 2
        only_live = runner.search_records(limit=50, include_historical=False)
        assert only_live["total"] == 1, only_live["total"]
        assert only_live["items"][0]["historical"] is False


def test_insert_note_into_existing_section():
    raw = (
        "# 600519.SH 交易计划\n\n"
        "## 当前观点\n看多。\n\n"
        "## 说明\n- 2026-11-01 人工：先观察\n\n"
        "## 仓位计划\n半仓\n"
    )
    note = "- 2026-11-09 PA（1d｜spike）限价单 做多 入场 1422.00（记录 x）"
    out = writeback.insert_note(raw, note)
    assert out.count("## 说明") == 1
    assert note in out
    # 追加在「## 说明」段落末尾，不越到下一节
    assert out.index(note) < out.index("## 仓位计划")
    assert out.index("先观察") < out.index(note)
    # 其它段落逐字保留
    assert "看多。" in out and "半仓" in out


def test_insert_note_creates_section_when_missing():
    raw = "# 600519.SH 交易计划\n\n## 当前观点\n看多。\n"
    note = "- 2026-11-09 PA（1d｜trading_range）不下单：区间内无方向（wait）"
    out = writeback.insert_note(raw, note)
    assert "## 说明" in out and note in out
    assert out.index("## 说明") > out.index("## 当前观点")


def test_render_note_order_and_wait():
    """render_note 吃的是 record_to_view 的形状（stage1/stage2/equation 分层）。"""
    view = {
        "symbol": "600519.SH",
        "timeframe": "1d",
        "stage1": {"cycle_position": "spike", "direction": "bullish"},
        "stage2": {"order_type": "限价单", "order_direction": "做多",
                   "terminal_outcome": "trade", "trade_confidence": 48},
        "equation": {"entry": 1422.0, "stop": 1412.0, "tp1": 1435.1, "tp2": 1474.52,
                     "rr": 1.31, "passed": True},
    }
    note = writeback.render_note(view, "2026-11-09_10-00-00_600519.SH_1d")
    assert note.startswith("- ") and "PA" in note
    assert "1422.00" in note and "1412.00" in note and "1435.10" in note
    assert "2026-11-09_10-00-00_600519.SH_1d" in note
    assert "\n" not in note            # 一行，不破坏 markdown 结构

    wait_view = {
        "symbol": "600519.SH", "timeframe": "1d",
        "stage1": {"cycle_position": "trading_range", "direction": "neutral"},
        "stage2": {"order_type": "不下单", "terminal_outcome": "wait",
                   "reasoning": "波动率过高，等待更好的二次入场"},
        "equation": {},
    }
    wait_note = writeback.render_note(wait_view, "rid-wait")
    assert "不下单" in wait_note and len(wait_note) < 200


def test_render_note_is_idempotent_marker():
    """幂等靠 note 里带 record_id —— 写库函数据此判断是否已写过。"""
    view = {"symbol": "x", "timeframe": "1d",
            "stage1": {"cycle_position": "spike"},
            "stage2": {"order_type": "不下单", "terminal_outcome": "wait"},
            "equation": {}}
    a = writeback.render_note(view, "rid-abc")
    b = writeback.render_note(view, "rid-abc")
    assert a == b and "rid-abc" in a
