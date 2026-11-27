# -*- coding: utf-8 -*-
"""对比口径：native / system / custom。

版本原生差异不是“谁配置更多”，而是各自上游发布时的默认值。对比页必须
能明确选择用哪套默认值，否则 6.16 永远跑在宿主的 ``experience=0`` /
``medium`` 上，所谓“原生 6.16”只是 prompt 文件不同。

本模块只负责“解析默认值”，不碰 vendor 代码：

* ``native``：按 profile 取上游默认值；
* ``system``：宿主页面当前设置（经验库开关 / 宿主模型 effort）；
* ``custom``：在 system 基础上显式覆盖（当前只开放经验条数 / effort）。

调用方仍通过 ``provider.build_settings()`` 组装 pydantic Settings；6.16 缺的
字段由 ``_filter_kwargs()`` 过滤。
"""
from __future__ import annotations

from typing import Any

ALIGNMENTS = ("native", "system", "custom")

_LABELS = {
    "native": "原生默认",
    "system": "系统对齐",
    "custom": "自定义",
}

#: 上游发布默认值。6.24 代码默认 high/0；6.16 代码默认 max/3。
_NATIVE: dict[str, dict[str, Any]] = {
    "616": {
        "experience_max_entries": 3,
        "experience_max_chars_per_entry": 400,
        "reasoning_effort": "max",
    },
    "624": {
        "experience_max_entries": 0,
        "experience_max_chars_per_entry": 400,
        "reasoning_effort": "high",
    },
}


def normalize_profile(profile: Any) -> str:
    """把 ``6.16`` / ``pa616`` / ``616`` 收敛成 ``616``，默认 624。"""
    text = str(profile or "624").strip().lower()
    if "616" in text or "6.16" in text:
        return "616"
    return "624"


def normalize_alignment(value: Any) -> str:
    text = str(value or "system").strip().lower()
    if text in ("native", "原生", "原生默认"):
        return "native"
    if text in ("custom", "自定义"):
        return "custom"
    if text in ("system", "系统", "系统对齐", "aligned"):
        return "system"
    raise ValueError(f"未知对比口径：{value!r}；可选 {', '.join(ALIGNMENTS)}")


def resolve(
    profile: Any,
    alignment: Any = "system",
    *,
    experience_max_entries: int | None = None,
    reasoning_effort: str | None = None,
) -> dict[str, Any]:
    """返回本次分析应使用的口径值。

    ``experience_max_entries=None`` 表示“不覆盖”；``system`` 下由调用方传入
    宿主当前值（通常是 0 或 3），``native`` 下取上游默认值。
    """
    key = normalize_profile(profile)
    mode = normalize_alignment(alignment)

    if mode == "native":
        values = dict(_NATIVE[key])
    else:
        # system / custom 的基线都是宿主；经验条数由调用方传入。
        values = {
            "experience_max_entries": 0,
            "experience_max_chars_per_entry": 600,
            "reasoning_effort": "",
        }

    if experience_max_entries is not None:
        values["experience_max_entries"] = max(0, min(10, int(experience_max_entries)))
        values["experience_max_chars_per_entry"] = 600 if values["experience_max_entries"] else 400
    if reasoning_effort is not None and str(reasoning_effort).strip():
        values["reasoning_effort"] = str(reasoning_effort).strip().lower()

    return {
        "profile": key,
        "alignment": mode,
        "experience_max_entries": int(values["experience_max_entries"]),
        "experience_max_chars_per_entry": int(values["experience_max_chars_per_entry"]),
        "reasoning_effort": str(values["reasoning_effort"] or ""),
    }


def describe() -> list[dict[str, Any]]:
    """给前端/报告用的口径说明。"""
    return [
        {"id": mode, "label": _LABELS[mode]}
        for mode in ALIGNMENTS
    ]


__all__ = [
    "ALIGNMENTS",
    "describe",
    "normalize_alignment",
    "normalize_profile",
    "resolve",
]
