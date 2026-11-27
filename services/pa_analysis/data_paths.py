# -*- coding: utf-8 -*-
"""PA 数据/配置目录的唯一事实源。

默认值与历史行为完全一致（全部在 `services/pa_analysis` 下，trade/scan 仍在项目根），
只想迁移时设置环境变量即可：

    PA_DATA_DIR       prompts/experience/records 的根（默认 services/pa_analysis）
    PA_PROMPTS_DIR    单版本覆盖
    PA_EXPERIENCE_DIR
    PA_RECORDS_DIR
    PA_CONFIG_DIR     agent_config（默认项目根/agent_config）
    PA_TRADE_DIR      trade_records（默认项目根/trade_records）
    PA_SCAN_DIR       outputs/pa_scan（默认项目根/outputs/pa_scan）
"""
from __future__ import annotations

import os
from pathlib import Path

_HERE = Path(__file__).resolve().parent
PROJECT_ROOT = _HERE.parents[1]


def _root(default: Path) -> Path:
    raw = (os.environ.get("PA_DATA_DIR") or "").strip()
    return Path(raw) if raw else default


DATA_ROOT = _root(_HERE)

PROMPTS_DIR = Path(os.environ.get("PA_PROMPTS_DIR") or (DATA_ROOT / "prompts"))
PROMPTS_616_DIR = Path(os.environ.get("PA_PROMPTS_616_DIR") or (DATA_ROOT / "prompts_616"))
EXPERIENCE_DIR = Path(os.environ.get("PA_EXPERIENCE_DIR") or (DATA_ROOT / "experience"))
EXPERIENCE_616_DIR = Path(
    os.environ.get("PA_EXPERIENCE_616_DIR") or (DATA_ROOT / "experience_616")
)
RECORDS_DIR = Path(os.environ.get("PA_RECORDS_DIR") or (DATA_ROOT / "records"))
RECORDS_616_DIR = Path(os.environ.get("PA_RECORDS_616_DIR") or (DATA_ROOT / "records_616"))
COMPARE_DIR = Path(os.environ.get("PA_COMPARE_DIR") or (RECORDS_DIR / "compare"))

CONFIG_DIR = Path(os.environ.get("PA_CONFIG_DIR") or (PROJECT_ROOT / "agent_config"))
TRADE_RECORDS_DIR = Path(os.environ.get("PA_TRADE_DIR") or (PROJECT_ROOT / "trade_records"))
SCAN_OUTPUT_DIR = Path(os.environ.get("PA_SCAN_DIR") or (PROJECT_ROOT / "outputs" / "pa_scan"))

__all__ = [
    "DATA_ROOT",
    "PROMPTS_DIR",
    "PROMPTS_616_DIR",
    "EXPERIENCE_DIR",
    "EXPERIENCE_616_DIR",
    "RECORDS_DIR",
    "RECORDS_616_DIR",
    "COMPARE_DIR",
    "CONFIG_DIR",
    "TRADE_RECORDS_DIR",
    "SCAN_OUTPUT_DIR",
]
