# -*- coding: utf-8 -*-
"""接口契约：路由存在、返回结构不变、页面还能渲染。

这些用例**不调模型、不拉行情**（只碰 /config、/experience、页面），
但它们能在重构时第一时间发现「某个路由被删了/字段改名了」——
前端是 Alpine + 手写 fetch，字段改名不会报错，只会静默变空白。
"""
from __future__ import annotations

from fastapi.testclient import TestClient

from app import api

CLIENT = TestClient(api)

EXPECTED_ROUTES = {
    "/api/pa-analysis/config",
    "/api/pa-analysis/frame",
    "/api/pa-analysis/stream",
    "/api/pa-analysis/records",
    "/api/pa-analysis/incremental",
    "/api/pa-analysis/bar-status",
    "/api/pa-analysis/chat/open",
    "/api/pa-analysis/chat/send",
    "/api/pa-analysis/demo/records",
    "/api/pa-analysis/demo/open",
    "/api/pa-analysis/demo/stream",
    "/api/pa-analysis/notify/config",
    "/api/pa-analysis/notify/send",
    "/api/pa-analysis/provider",
    "/api/pa-analysis/policy",
    "/api/pa-analysis/validation",
    "/api/pa-analysis/experience",
    "/api/pa-analysis/scan/pools",
    "/api/pa-analysis/scan/stream",
    "/api/pa-analysis/scan/config",
    "/api/pa-analysis/writeback",
    "/api/pa-analysis/incremental",
    "/api/pa-analysis/records/{record_id}/resume-plan",
    "/api/pa-analysis/records/{record_id}/resume",
}


def test_routes_registered():
    paths = set(api.openapi()["paths"])
    missing = {p for p in EXPECTED_ROUTES if p not in paths}
    assert not missing, f"路由缺失：{sorted(missing)}"


def test_config_payload_shape():
    resp = CLIENT.get("/api/pa-analysis/config")
    assert resp.status_code == 200, resp.text[:300]
    data = resp.json()
    for key in ("configured", "provider", "timeframes", "defaults", "stances",
                "bars_by_timeframe", "data_sources", "policy", "validation",
                "experience", "incremental_threshold"):
        assert key in data, key
    assert data["defaults"]["bars"] == 100          # 与上游 analysis_bar_count 一致
    assert [t["value"] for t in data["timeframes"]] == ["1d", "1h", "15m"]
    assert data["policy"]["range_neutral_gate"] in (True, False)
    assert data["validation"]["coherence_checks"] in (True, False)
    assert "usable" in data["experience"]
    assert isinstance(data["experience"]["ready_states"], list)


def test_experience_status_shape():
    resp = CLIENT.get("/api/pa-analysis/experience")
    assert resp.status_code == 200, resp.text[:300]
    body = resp.json()
    assert body.get("ok") is True
    data = body["experience"]
    for key in ("enabled", "usable", "total", "min_cases_per_state", "ready_states"):
        assert key in data, key
    assert isinstance(data["ready_states"], list)


def test_page_renders_key_markers():
    resp = CLIENT.get("/pa-analysis")
    assert resp.status_code == 200
    html = resp.text
    # 只要这几个特征在，说明模板没被改坏、静态资源引用没断
    for marker in ("paApp()", "pa_analysis/app.js", "增量分析", "批量扫描",
                   "交易者方程", "严格一致性校验", "不构成投资建议",
                   "未达统计显著"):
        assert marker in html, marker


def test_config_post_roundtrip_is_persisted():
    """设置类接口必须能写回并读出来（写的是 agent_config/pa_analysis.json）。"""
    before = CLIENT.get("/api/pa-analysis/config").json()["policy"]["range_neutral_gate"]
    try:
        current = before
        flipped = not before
        resp = CLIENT.post("/api/pa-analysis/policy", json={"range_neutral_gate": flipped})
        assert resp.status_code == 200, resp.text[:300]
        assert resp.json()["policy"]["range_neutral_gate"] is flipped
        assert CLIENT.get("/api/pa-analysis/config").json()["policy"]["range_neutral_gate"] is flipped
    finally:
        CLIENT.post("/api/pa-analysis/policy", json={"range_neutral_gate": current})
    assert CLIENT.get("/api/pa-analysis/config").json()["policy"]["range_neutral_gate"] is current
