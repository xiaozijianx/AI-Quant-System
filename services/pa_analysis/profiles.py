# -*- coding: utf-8 -*-
"""PA 双版本 profile 注册表（6.16 / 6.24）。

设计约束
--------
- 本模块**不 import** `pa_agent`，只描述路径与能力；所有版本相关 import 都发生在
  `profile_worker.py` 子进程里，避免两套同名顶层包在同一进程内冲突。
- 6.24 走 `services/pa_analysis/vendor/pa_agent`（现有 vendor）；
- 6.16 走 `services/pa_analysis/vendor_616/pa_agent`（2026-11-10 已完成落位），
  prompts/experience 分别在 `prompts_616/`、`experience_616/`，记录单独放
  `records_616/`。两套包只在各自 worker 子进程里 import，不在父进程混用。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:  # 兼容 scripts/pa_profile_spike.py 把本目录直接塞进 sys.path 的用法
    from . import data_paths
except ImportError:  # pragma: no cover - 仅独立脚本
    import data_paths  # type: ignore[no-redef]

_HERE = Path(__file__).resolve().parent
_CASE_ROOT = _HERE.parents[1]

#: 624 的 vendor 根目录（内含 `pa_agent/`）。
_VENDOR_624 = _HERE / "vendor"
#: 616 的 vendor 根目录（内含 `pa_agent/`）。
_VENDOR_616 = _HERE / "vendor_616"

#: 对比记录根（P1 使用）；单版本 616 记录单独放 records_616。
_COMPARE_DIR = data_paths.COMPARE_DIR


@dataclass(frozen=True)
class ProfileSpec:
    """一个可运行的上游版本描述。路径均为绝对路径，不做存在性强校验。"""

    id: str
    label: str
    version: str
    source: str
    project_root: Path
    vendor_dir: Path
    prompt_dir: Path
    experience_dir: Path
    records_dir: Path
    default_stance: str = "balanced"
    capabilities: dict[str, Any] = field(default_factory=dict)

    def public(self) -> dict[str, Any]:
        """给前端/诊断接口的 JSON 摘要。"""
        return {
            "id": self.id,
            "label": self.label,
            "version": self.version,
            "source": self.source,
            "vendor_dir": str(self.vendor_dir),
            "prompt_dir": str(self.prompt_dir),
            "experience_dir": str(self.experience_dir),
            "records_dir": str(self.records_dir),
            "available": self.available(),
            "capabilities": dict(self.capabilities),
        }

    def available(self) -> bool:
        return (self.vendor_dir / "pa_agent" / "__init__.py").is_file() and self.prompt_dir.is_dir()

    def validate(self) -> list[str]:
        errors: list[str] = []
        if not (self.vendor_dir / "pa_agent" / "__init__.py").is_file():
            errors.append(f"vendor 缺少 pa_agent/__init__.py: {self.vendor_dir}")
        if not self.prompt_dir.is_dir():
            errors.append(f"prompt_dir 不存在: {self.prompt_dir}")
        if not self.experience_dir.exists():
            errors.append(f"experience_dir 不存在: {self.experience_dir}")
        return errors


_PROFILES: dict[str, ProfileSpec] = {
    "624": ProfileSpec(
        id="624",
        label="6.24 激进但机会多",
        version="6.24",
        source="vendor",
        project_root=_HERE,
        vendor_dir=_VENDOR_624,
        prompt_dir=data_paths.PROMPTS_DIR,
        experience_dir=data_paths.EXPERIENCE_DIR,
        records_dir=data_paths.RECORDS_DIR,
        capabilities={
            "extra_gate": True,
            "structure_flip": True,
            "pattern_files_23_28": True,
            "next_cycle_prediction": True,
            "native_prompt_set": "6.24",
            "vendor_layout": "services/pa_analysis/vendor",
        },
    ),
    "616": ProfileSpec(
        id="616",
        label="6.16 稳但机会少",
        version="6.16",
        source="vendor",
        project_root=_VENDOR_616,
        vendor_dir=_VENDOR_616,
        prompt_dir=data_paths.PROMPTS_616_DIR,
        experience_dir=data_paths.EXPERIENCE_616_DIR,
        records_dir=data_paths.RECORDS_616_DIR,
        capabilities={
            "extra_gate": False,
            "structure_flip": False,
            "pattern_files_23_28": False,
            "next_cycle_prediction": True,
            "native_prompt_set": "6.16",
            "vendor_layout": "services/pa_analysis/vendor_616",
        },
    ),
}

_ALIASES = {
    "6.24": "624",
    "624": "624",
    "pa624": "624",
    "6.16": "616",
    "616": "616",
    "pa616": "616",
}


def available_profiles() -> tuple[str, ...]:
    """返回当前磁盘上可用的 profile id（按 616、624 固定顺序）。"""
    return tuple(pid for pid in ("616", "624") if _PROFILES[pid].available())


def get_profile(profile_id: str | None) -> ProfileSpec:
    """按 id/别名取 profile；未知 id 抛 ValueError。"""
    key = (profile_id or "624").strip().lower()
    pid = _ALIASES.get(key)
    if pid is None:
        raise ValueError(f"未知 PA profile: {profile_id!r}；可用: {', '.join(_PROFILES)}")
    return _PROFILES[pid]


def describe_profiles() -> list[dict[str, Any]]:
    return [_PROFILES[pid].public() for pid in ("616", "624")]


def compare_dir() -> Path:
    """对比记录根目录（P1 使用；P0 不创建）。"""
    return _COMPARE_DIR


__all__ = [
    "ProfileSpec",
    "available_profiles",
    "get_profile",
    "describe_profiles",
    "compare_dir",
]
