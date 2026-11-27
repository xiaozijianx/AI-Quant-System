# -*- coding: utf-8 -*-
"""P5 性能复测: 概览/健康/详情/时间线冷热耗时.

基线 (P0): overview 16.56s / health 14.15s / entity 2.53s / timeline 0.43s。
预算: overview <=20s, health <=20s, entity <=3s, timeline <=1s。
产物: data/performance_report.json
"""
from __future__ import annotations

import json
import statistics
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.rotation_hub.entity import build_entity, build_entity_timeline  # noqa: E402
from services.rotation_hub.health import build_health, invalidate_health_cache  # noqa: E402
from services.rotation_hub.overview import (  # noqa: E402
    build_overview,
    invalidate_overview_cache,
)
from services.rotation_hub.timeline import build_timeline  # noqa: E402

DATE = "2026-11-16"
BASELINE = {"overview": 16.56, "health": 14.15, "entity": 2.53, "timeline": 0.43}
BUDGET = {"overview": 20.0, "health": 20.0, "entity": 3.0, "timeline": 1.0}
OUT = ROOT / "data" / "performance_report.json"


def _run(fn: Callable[[], Any], runs: int = 3) -> Dict[str, Any]:
    times = []
    for _ in range(runs):
        t0 = time.perf_counter()
        fn()
        times.append(round(time.perf_counter() - t0, 3))
    return {"runs": times, "median": round(statistics.median(times), 3),
            "max": round(max(times), 3)}


def main() -> None:
    # 冷启动拆分: health 先单独冷启, 再看 overview (health 已热)
    invalidate_health_cache()
    t0 = time.perf_counter()
    build_health()
    health_cold = round(time.perf_counter() - t0, 3)
    invalidate_overview_cache()
    t0 = time.perf_counter()
    build_overview(DATE)
    overview_cold_health_warm = round(time.perf_counter() - t0, 3)
    ov = build_overview(DATE)
    code = (ov.get("top_watch") or [{}])[0].get("concept_code")
    if not code:
        code = (ov.get("top_burst_3d") or [{}])[0].get("concept_code")
    warm = {
        "overview": _run(lambda: build_overview(DATE)),
        "health": _run(build_health),
        "entity": _run(lambda: build_entity("concept", code, DATE)),
        "timeline": _run(lambda: build_timeline("concept-strength", 20, DATE)),
    }
    detail = _run(lambda: build_entity_timeline(code, 60, DATE), runs=1)
    checks = {
        "overview_cold_health_warm": {
            "value": overview_cold_health_warm, "budget": BUDGET["overview"],
            "within_budget": overview_cold_health_warm <= BUDGET["overview"]},
        "health_cold": {
            "value": health_cold, "budget": BUDGET["health"],
            "within_budget": health_cold <= BUDGET["health"]},
        "entity_cold": {
            "value": warm["entity"]["runs"][0],
            "budget": BUDGET["entity"],
            "within_budget": warm["entity"]["runs"][0] <= BUDGET["entity"]},
        "timeline_warm": {
            "value": warm["timeline"]["median"],
            "budget": BUDGET["timeline"],
            "within_budget": warm["timeline"]["median"] <= BUDGET["timeline"]},
    }
    payload = {
        "ok": True, "date": DATE, "concept": code,
        "cold": {"health": health_cold,
                 "overview_health_warm": overview_cold_health_warm},
        "warm": warm, "entity_timeline": detail,
        "checks": checks,
        "all_within_budget": all(x["within_budget"]
                                 for x in checks.values()),
    }
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(payload, ensure_ascii=False, indent=2,
                              default=str), encoding="utf-8")
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
