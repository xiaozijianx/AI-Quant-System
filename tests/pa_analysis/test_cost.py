# -*- coding: utf-8 -*-
"""成本账本（P3-3）的纯函数测试。

不连数据库、不调模型、不碰生产记录目录——全部用临时目录里的假记录。
"""
from __future__ import annotations

import json
import tempfile
from pathlib import Path

from services.pa_analysis import cost


def _record(
    root: Path,
    *,
    name: str,
    day: str,
    hour: str = "09",
    inp: int,
    cached: int,
    out: int,
    model: str = "deepseek-v4.1-flash",
    timeframe: str = "1d",
    terminal: str = "trade",
    stage2: bool = True,
    as_of: str = "",
) -> Path:
    meta = {
        "symbol": "600519.SH",
        "timeframe": timeframe,
        "bar_count": 100,
        "timestamp_local_iso": f"{day}T{hour}:30:00+08:00",
        "timestamp_local_ms": 0,
        "ai_provider": {"model": model, "provider_id": "opencode", "base_url": "x"},
    }
    if as_of:
        meta["as_of"] = as_of
    raw = {
        "meta": meta,
        "usage_total": {
            "prompt_tokens": inp,
            "cached_prompt_tokens": cached,
            "completion_tokens": out,
            "total_tokens": inp + out,
        },
        "stage2_decision": {"terminal": {"outcome": terminal}},
        "stage2_messages": [{"role": "user", "content": "x"}] if stage2 else [],
    }
    path = root / f"{name}.json"
    path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
    return path


def test_usage_falls_back_to_stage_responses():
    raw = {
        "stage1_response": {"usage": {"prompt_tokens": 100, "cached_prompt_tokens": 60, "completion_tokens": 10}},
        "stage2_response": {"usage": {"prompt_tokens": 200, "cached_prompt_tokens": 150, "completion_tokens": 20}},
    }
    assert cost._usage_of(raw) == {"input": 300, "cached": 210, "output": 30}


def test_model_of_handles_dict_and_stringified_dict():
    assert cost._model_of({"ai_provider": {"model": "m1", "provider_id": "p"}}) == ("m1", "p")
    assert cost._model_of({"ai_provider": "{'model': 'm2', 'provider_id': 'q'}"}) == ("m2", "q")
    assert cost._model_of({}) == ("未知", "")


def test_payload_excludes_historical_by_default():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _record(root, name="2026-11-09_09-00-00_a", day="2026-11-09", inp=1000, cached=600, out=100)
        _record(root, name="2026-11-09_08-00-00_b", day="2026-11-09", inp=9000, cached=8000, out=900, as_of="2026-08-01")

        real = cost.cost_payload(days=30, records_dir=root)
        assert real["total"]["records"] == 1
        assert real["total"]["input"] == 1000
        assert real["counts"]["excluded_historical"] == 1

        both = cost.cost_payload(days=30, include_historical=True, records_dir=root)
        assert both["total"]["records"] == 2
        kinds = {row["name"]: row["records"] for row in both["by_kind"]}
        assert kinds == {"real": 1, "historical": 1}


def test_finalize_math():
    bucket = {"input": 1000, "cached": 600, "output": 100, "records": 4, "signals": 2, "gate_skipped": 1}
    out = cost._finalize(dict(bucket))
    assert out["fresh"] == 400
    assert out["total"] == 1100
    assert out["cache_hit"] == 0.6
    assert out["avg_input"] == 250
    assert out["per_signal"] == 550


def test_payload_groups_and_window():
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        _record(root, name="a1", day="2026-11-09", inp=1000, cached=500, out=100, timeframe="1d")
        _record(root, name="a2", day="2026-11-08", inp=2000, cached=1500, out=200, timeframe="1h", stage2=False)
        _record(root, name="a3", day="2026-09-01", inp=5000, cached=0, out=500)

        seven = cost.cost_payload(days=7, records_dir=root)
        assert seven["total"]["records"] == 2          # 9-01 在窗口外
        assert seven["total"]["gate_skipped"] == 1     # a2 阶段二短路
        assert seven["total"]["input"] == 3000
        assert {row["name"]: row["records"] for row in seven["by_timeframe"]} == {"1d": 1, "1h": 1}
        assert len(seven["daily"]) == 7                # 时间轴补齐

        everything = cost.cost_payload(days=0, records_dir=root)
        assert everything["total"]["records"] == 3
        assert len(everything["daily"]) == 3
