# -*- coding: utf-8 -*-
"""PA 价格行为分析服务（复刻 third_party/PA_Agent 的两阶段分析能力）。

本包把上游 PyQt6 桌面版 PA_Agent 的**分析内核**（两阶段编排 + 提示词装配 +
JSON 契约校验 + 记录落盘）整体 vendor 到本系统的服务层，对外只暴露：

    provider  —— 把本系统 providers.yaml 的模型配置翻译成上游 Settings
    datafeed  —— 把本系统数据（PG 日 K / AkShare 分钟 K）翻译成上游 KlineFrame
    runner    —— headless 跑一次两阶段分析，返回 AnalysisRecord

页面层（routes/pa_analysis + templates/pa_analysis.html）只依赖这三个模块。

双版本（2026-11-10 起）
------------------------
6.16 / 6.24 都以顶层包名 ``pa_agent`` 发布，同一个进程不能同时导入两套。
对比模式由 ``profile_worker.py`` 为每个版本起独立子进程；子进程在 import
``services.pa_analysis`` 之前先设置 ``PA_PROFILE=616`` 并把自己的 vendor 放进
``sys.path``。本文件因此必须**尊重**该环境变量：616 时不再插入 6.24 的
``vendor``，否则会把子进程里的 616 覆盖掉。

注意：上游为 AGPL-3.0，此处仅作内部功能复刻，不得对外分发。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from . import data_paths

_HERE = Path(__file__).resolve().parent

#: 当前进程的 PA 版本。正常页面/CLI 为 624；对比 worker 由父进程显式设为 616。
PROFILE = (os.environ.get("PA_PROFILE") or "624").strip()
if PROFILE not in ("616", "624"):
    PROFILE = "624"

# 上游包以 `pa_agent` 为顶层包名，需要把 vendor 目录塞进 sys.path。
# 616 worker 在 import 本包之前已经把自己的 vendor 放进来；这里只负责 624。
if PROFILE == "624":
    _VENDOR_DIR = _HERE / "vendor"
    if str(_VENDOR_DIR) not in sys.path:
        sys.path.insert(0, str(_VENDOR_DIR))

#: 上游 prompt_engineering/*.txt 的落位（含 _reference/）。
#: 616 worker 通过 PA_PROMPTS_DIR 指到 vendor_616 对应的 prompts_616。
_default_prompts = data_paths.PROMPTS_616_DIR if PROFILE == "616" else data_paths.PROMPTS_DIR
_default_experience = (
    data_paths.EXPERIENCE_616_DIR if PROFILE == "616" else data_paths.EXPERIENCE_DIR
)
_default_records = data_paths.RECORDS_616_DIR if PROFILE == "616" else data_paths.RECORDS_DIR
PROMPT_DIR = Path(os.environ.get("PA_PROMPTS_DIR") or _default_prompts)
#: 经验库目录（experience/<市场状态>/{success_cases,failure_cases}）
EXPERIENCE_DIR = Path(os.environ.get("PA_EXPERIENCE_DIR") or _default_experience)
#: 分析记录落盘目录
RECORDS_DIR = Path(os.environ.get("PA_RECORDS_DIR") or _default_records)

for _d in (PROMPT_DIR, EXPERIENCE_DIR, RECORDS_DIR):
    try:
        _d.mkdir(parents=True, exist_ok=True)
    except OSError:
        # 只读挂载/沙箱环境不应因为目录创建失败而让整个页面 import 失败；
        # 真正写入时会由调用方给出可读错误。
        pass

__all__ = ["PROFILE", "PROMPT_DIR", "EXPERIENCE_DIR", "RECORDS_DIR"]
