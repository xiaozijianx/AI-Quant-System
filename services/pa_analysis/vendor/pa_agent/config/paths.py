"""Centralised path constants for PA Agent.

All runtime directories are rooted at PROJECT_ROOT.
Import this module everywhere instead of hard-coding paths.
"""
from __future__ import annotations
from pathlib import Path

# ── Root ──────────────────────────────────────────────────────────────────────
# Resolve dynamically: this file is pa_agent/config/paths.py, so go up 3 levels.
PROJECT_ROOT: Path = Path(__file__).resolve().parent.parent.parent

# ── 本地补丁：资产目录上移到 services/pa_analysis/ ──────────────────────────
# 上游把 prompt_engineering/experience/records 放在包父目录；本系统把可维护资产
# 放在服务层根目录（services/pa_analysis/），vendor/ 内只保留代码。
_PKG_ROOT: Path = PROJECT_ROOT.parent

# ── Prompt engineering assets (read-only at runtime) ─────────────────────────
PROMPT_DIR: Path = (
    _PKG_ROOT / "prompts"
    if (_PKG_ROOT / "prompts").is_dir()
    else PROJECT_ROOT / "prompt_engineering"
)

# Alias kept for backward compat with design doc
PA_AGENT_DIR: Path = PROJECT_ROOT

# ── Runtime write directories ─────────────────────────────────────────────────
RECORDS_PENDING_DIR: Path = (
    _PKG_ROOT / "records" if (_PKG_ROOT / "records").is_dir() else PROJECT_ROOT / "records" / "pending"
)
EXPERIENCE_DIR: Path = (
    _PKG_ROOT / "experience"
    if (_PKG_ROOT / "experience").is_dir()
    else PROJECT_ROOT / "experience"
)
CONFIG_DIR: Path = PROJECT_ROOT / "config"
LOGS_DIR: Path = PROJECT_ROOT / "logs"

# ── Individual file paths ─────────────────────────────────────────────────────
FEISHU_JSON_LEGACY_PATH: Path = CONFIG_DIR / "feishu.json"
SETTINGS_JSON_PATH: Path = CONFIG_DIR / "settings.json"
LOG_FILE_PATH: Path = LOGS_DIR / "pa_agent.log"
CRASH_LOG_PATH: Path = LOGS_DIR / "crash.log"
