# -*- coding: utf-8 -*-
"""6.16 页面级 worker 代理的静态契约测试（不调模型）。"""
from __future__ import annotations

from services.pa_analysis import profile_stream, profiles


def test_profile_616_uses_vendor_and_own_records():
    spec = profiles.get_profile("6.16")
    assert spec.id == "616"
    assert spec.source == "vendor"
    assert spec.vendor_dir.name == "vendor_616"
    assert spec.prompt_dir.name == "prompts_616"
    assert spec.records_dir.name == "records_616"


def test_worker_command_carries_profile_and_dirs():
    cmd, env = profile_stream._worker_command("616")
    assert "--profile" in cmd
    assert cmd[cmd.index("--profile") + 1] == "616"
    assert env["PA_PROFILE"] == "616"
    assert env["PA_RECORDS_DIR"].endswith("records_616")
    assert env["PA_PROMPTS_DIR"].endswith("prompts_616")


def test_alignment_native_616_keeps_upstream_defaults():
    from services.pa_analysis.alignment import resolve

    policy = resolve("616", "native")
    assert policy["experience_max_entries"] == 3
    assert policy["experience_max_chars_per_entry"] == 400
    assert policy["reasoning_effort"] == "max"


def test_alignment_native_624_keeps_upstream_defaults():
    from services.pa_analysis.alignment import resolve

    policy = resolve("624", "native")
    assert policy["experience_max_entries"] == 0
    assert policy["experience_max_chars_per_entry"] == 400
    assert policy["reasoning_effort"] == "high"
