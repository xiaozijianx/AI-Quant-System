# -*- coding: utf-8 -*-
"""策略闸门、分析模式、交易倾向这三条「纯判定」链路。

它们出错时**不会报错**，只会悄悄把「极度激进」变成「保守」、把「强制增量」
变成「全量」——所以必须由测试盯住。
"""
from __future__ import annotations

from services.pa_analysis import policy
from services.pa_analysis.provider import _normalize_stance_strict
from services.pa_analysis.runner import normalize_mode


def test_normalize_mode_accepts_upstream_semantics():
    assert normalize_mode("auto") == "auto"
    assert normalize_mode("force") == "force"
    assert normalize_mode("incremental") == "force"
    assert normalize_mode("forced") == "force"
    assert normalize_mode("full") == "full"
    # 认不出来时退回「全量」——宁可多花钱，也不要在用户没要求时走增量
    assert normalize_mode(None) == "full"
    assert normalize_mode("") == "full"
    assert normalize_mode("whatever") == "full"


def test_normalize_stance_accepts_four_levels():
    for raw in ("conservative", "balanced", "aggressive", "extreme_aggressive"):
        assert _normalize_stance_strict(raw) == raw
    assert _normalize_stance_strict("保守") == "conservative"
    assert _normalize_stance_strict("极度激进") == "extreme_aggressive"


def test_normalize_stance_rejects_unknown_instead_of_downgrading():
    """历史 bug：`very_aggressive` 被悄悄降级成 conservative（最保守）。

    注意「激进」本身是合法别名（→ aggressive），不要拿它当反例；
    这里的反例必须是**任何别名都匹配不上**的值。
    """
    for bad in ("very_aggressive", "turbo", "暴击模式"):
        try:
            _normalize_stance_strict(bad)
        except ValueError as exc:
            assert "可选" in str(exc) or "balanced" in str(exc)
        else:  # pragma: no cover
            raise AssertionError(f"{bad} 应该被拒绝，而不是被降级")


def test_gate_hits_range_neutral():
    reason = policy.range_neutral_gate({"cycle_position": "trading_range",
                                        "direction": "neutral"})
    assert reason and "震荡区间" in reason


def test_gate_ignores_directional_range():
    assert policy.range_neutral_gate({"cycle_position": "trading_range",
                                      "direction": "bullish"}) is None


def test_gate_ignores_neutral_trend():
    assert policy.range_neutral_gate({"cycle_position": "broad_channel",
                                      "direction": "neutral"}) is None


def test_gate_tolerates_missing_fields():
    assert policy.range_neutral_gate({}) is None
    assert policy.range_neutral_gate({"cycle_position": None, "direction": None}) is None
