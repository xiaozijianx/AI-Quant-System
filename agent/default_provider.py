# -*- coding: utf-8 -*-
"""全局默认 Provider alias 持久化.

AI 助手前端选择的模型写在这里; 每日热点 Agent 读取同一个默认值,
保证后台任务和手动对话使用同一套模型配置。
"""
from __future__ import annotations

import json
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_FILE = PROJECT_ROOT / "agent_config" / "provider_default.json"


def get_default_alias() -> str:
    """读取默认 Provider alias; 未配置时返回空字符串."""
    if not DEFAULT_FILE.exists():
        return ""
    try:
        data = json.loads(DEFAULT_FILE.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return ""
    return str(data.get("alias") or "")


def set_default_alias(alias: str) -> None:
    """保存默认 Provider alias."""
    DEFAULT_FILE.parent.mkdir(parents=True, exist_ok=True)
    DEFAULT_FILE.write_text(
        json.dumps({"alias": alias}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
