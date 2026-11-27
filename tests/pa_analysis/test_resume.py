# -*- coding: utf-8 -*-
"""P3-4：断点续跑（只重跑阶段二）的只读判定与落盘收口。

这些用例都不调模型：``resume_plan`` / ``is_resumable_summary`` 只读 JSON，
``_save_in_place`` / ``_delta`` 用桩替代 PendingWriter。
"""
from __future__ import annotations

import json

from services.pa_analysis import resume
from tests.pa_analysis._support import TempRecords, fake_record


def _partial(payload: dict, *, stage: str = "stage2", typ: str = "network_error") -> dict:
    """把一条完整记录改成「阶段 N 失败」的形状。"""
    out = json.loads(json.dumps(payload))
    out["stage2_decision"] = {}
    out["stage2_response"] = {}
    out["stage2_messages"] = [{"role": "user", "content": "阶段二提示词"}]
    out["exception"] = {"type": typ, "stage": stage, "message": "模拟中断"}
    out["_partial_reason"] = typ
    return out


def test_plan_resumable_when_stage2_failed():
    rec = _partial(fake_record())
    with TempRecords() as tmp:
        name = "2026-11-05_15-00-00_600519.SH_1d.json"
        tmp.write(name, rec)
        plan = resume.resume_plan(tmp.path, name[:-5])
        assert plan["resumable"] is True
        assert plan["from_stage"] == "stage2"
        assert plan["prompt_cached"] is True
        assert plan["symbol"] == "600519.SH"
        assert plan["exception_stage"] == "stage2"


def test_plan_rejects_completed_record():
    with TempRecords() as tmp:
        name = "2026-11-05_15-00-00_600519.SH_1d.json"
        tmp.write(name, fake_record())
        plan = resume.resume_plan(tmp.path, name[:-5])
        assert plan["resumable"] is False
        assert "已经完整" in plan["reason"]


def test_plan_rejects_stage1_failure():
    rec = _partial(fake_record(), stage="stage1", typ="validation_error")
    rec["stage1_diagnosis"] = {}
    with TempRecords() as tmp:
        name = "2026-11-05_15-00-00_600519.SH_1d.json"
        tmp.write(name, rec)
        plan = resume.resume_plan(tmp.path, name[:-5])
        assert plan["resumable"] is False
        assert "阶段一" in plan["reason"]


def test_plan_rejects_insufficient_data():
    rec = _partial(fake_record(), stage="preflight", typ="insufficient_data")
    with TempRecords() as tmp:
        name = "2026-11-05_15-00-00_600519.SH_1d.json"
        tmp.write(name, rec)
        plan = resume.resume_plan(tmp.path, name[:-5])
        assert plan["resumable"] is False
        assert "数据不足" in plan["reason"]


def test_plan_rejects_bad_record_id():
    with TempRecords() as tmp:
        for bad in ("../etc/passwd", "a/b", "a\\b", ""):
            try:
                resume.resume_plan(tmp.path, bad)
            except resume.ResumeUnavailable as exc:
                assert exc.reason in {"bad_id", "record_missing"}
            else:  # pragma: no cover
                raise AssertionError(f"应当拒绝非法 id：{bad!r}")


def test_plan_missing_record():
    with TempRecords() as tmp:
        try:
            resume.resume_plan(tmp.path, "2026-01-01_00-00-00_000001.SZ_1d")
        except resume.ResumeUnavailable as exc:
            assert exc.reason == "record_missing"
            assert "找不到" in str(exc)
        else:  # pragma: no cover
            raise AssertionError("应当抛 ResumeUnavailable")


def test_is_resumable_summary_matches_plan():
    rec = _partial(fake_record())
    with TempRecords() as tmp:
        name = "2026-11-05_15-00-00_600519.SH_1d.json"
        tmp.write(name, rec)
        assert resume.is_resumable_summary(rec) is True
        assert resume.resume_plan(tmp.path, name[:-5])["resumable"] is True
    assert resume.is_resumable_summary(fake_record()) is False
    assert resume.is_resumable_summary({}) is False


def test_save_in_place_folds_renamed_file_back():
    """老记录（文件名带 %m 月份 bug）续跑后必须收回原文件，不能多出一条。"""
    with TempRecords() as tmp:
        rid = "2026-11-05_11-11-28_600584.SH_1h"
        source = tmp.write(f"{rid}.json", _partial(fake_record()))
        renamed = tmp.write("2026-11-05_11-46-28_600584.SH_1h.json", fake_record())

        class StubWriter:
            def save_full(self, record):  # noqa: ANN001
                return str(renamed)

        out = resume._save_in_place(StubWriter(), None, tmp.path, rid)
        assert out == source
        assert not renamed.exists()
        assert json.loads(source.read_text(encoding="utf-8"))["stage2_decision"]


def test_save_in_place_does_not_delete_colliding_record():
    """续跑产物不能覆盖/删除同时间戳的另一条真实记录。"""
    with TempRecords() as tmp:
        rid = "2026-11-05_11-11-28_600584.SH_1h"
        source = tmp.write(f"{rid}.json", _partial(fake_record()))
        collision = tmp.write(
            "2026-11-05_11-46-28_600584.SH_1h.json",
            {"meta": {"symbol": "600584.SH"}, "marker": "do-not-delete"},
        )
        original = collision.read_text(encoding="utf-8")

        class StubWriter:
            _pending_dir = tmp.path

            def save_full(self, record):  # noqa: ANN001
                path = self._pending_dir / "2026-11-05_11-46-28_600584.SH_1h.json"
                path.write_text(json.dumps(fake_record(), ensure_ascii=False), encoding="utf-8")
                return str(path)

        out = resume._save_in_place(StubWriter(), None, tmp.path, rid)
        assert out == source
        assert json.loads(source.read_text(encoding="utf-8"))["stage2_decision"]
        assert collision.exists()
        assert collision.read_text(encoding="utf-8") == original


def test_save_in_place_keeps_same_path():
    with TempRecords() as tmp:
        rid = "2026-11-05_11-11-28_600584.SH_1h"
        source = tmp.write(f"{rid}.json", fake_record())

        class StubWriter:
            def save_full(self, record):  # noqa: ANN001
                return str(source)

        assert resume._save_in_place(StubWriter(), None, tmp.path, rid) == source
        assert source.exists()


def test_delta_counts_retry_calls():
    before = {"prompt_tokens": 157028, "cached_prompt_tokens": 114688, "completion_tokens": 17509}
    after = {"prompt_tokens": 364323, "cached_prompt_tokens": 214272, "completion_tokens": 21571}
    delta = resume._delta(after, before)
    assert delta["prompt_tokens"] == 207295
    assert delta["cached_prompt_tokens"] == 99584
    assert delta["completion_tokens"] == 4062


def test_sidecar_records_before_state():
    with TempRecords() as tmp:
        rid = "2026-11-05_11-11-28_600584.SH_1h"
        payload = _partial(fake_record())
        tmp.write(f"{rid}.json", payload)
        before = {"prompt_tokens": 100, "cached_prompt_tokens": 40, "completion_tokens": 10}
        after = {"prompt_tokens": 150, "cached_prompt_tokens": 60, "completion_tokens": 20}
        resume._note_resume(
            tmp.path, rid, before=payload, usage_before=before,
            usage_after=after, skipped_stage1=True, calls=2,
        )
        side = tmp.path / resume.RESUME_DIRNAME / f"{rid}.json"
        data = json.loads(side.read_text(encoding="utf-8"))
        assert data["skipped_stage1"] is True
        assert data["calls"] == 2
        assert data["usage_delta"]["prompt_tokens"] == 50
        assert data["exception_before"]["type"] == "network_error"
