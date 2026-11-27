"""Centralised path constants for PA Agent.

All runtime directories are rooted at PROJECT_ROOT.
Import this module everywhere instead of hard-coding paths.
"""
from __future__ import annotations
import os
from pathlib import Path

# ── Root ──────────────────────────────────────────────────────────────────────
# Resolve dynamically: this file is pa_agent/config/paths.py, so go up 3 levels.
PROJECT_ROOT: Path = Path(__file__).resolve().parent.parent.parent
# 资产根：vendor_616 与 prompts_616/records_616/experience_616 同级。
ASSET_ROOT: Path = PROJECT_ROOT.parent

# ── Prompt engineering assets (read-only at runtime) ─────────────────────────
# 本地补丁：默认指向共享 prompts_616；decision_tree 等模块绕过
# PromptAssembler 的 prompt_dir 时也能读到同一份文件。
PROMPT_DIR: Path = Path(os.environ.get("PA_PROMPTS_DIR") or (ASSET_ROOT / "prompts_616"))

# Alias kept for backward compat with design doc
PA_AGENT_DIR: Path = PROJECT_ROOT

# ── Runtime write directories ─────────────────────────────────────────────────
RECORDS_PENDING_DIR: Path = Path(
    os.environ.get("PA_RECORDS_DIR") or (ASSET_ROOT / "records_616" / "pending")
)
EXPERIENCE_DIR: Path = Path(
    os.environ.get("PA_EXPERIENCE_DIR") or (ASSET_ROOT / "experience_616")
)
CONFIG_DIR: Path = PROJECT_ROOT / "config"
LOGS_DIR: Path = PROJECT_ROOT / "logs"

# ── Individual file paths ─────────────────────────────────────────────────────
FEISHU_JSON_LEGACY_PATH: Path = CONFIG_DIR / "feishu.json"
SETTINGS_JSON_PATH: Path = CONFIG_DIR / "settings.json"
LOG_FILE_PATH: Path = LOGS_DIR / "pa_agent.log"
