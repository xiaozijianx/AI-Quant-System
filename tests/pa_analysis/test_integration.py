"""集成层：用真编排器跑完整两阶段，模型用「回放的假客户端」替掉。

单测层（46→67 例）验证的是每个函数自己算得对不对；这一层验证**装配**对不对：
提示词装配 → 模型 → schema 校验 → 定向重试 → 记录落盘 → 用量累加，全在进程内、
不联网、0 token。

做法：从一条真实记录里取 `kline_data` 复原 KlineFrame，再取这条记录的
`stage1_response.content` / `stage2_response.content` 当「模型回复」，
用 `PARunner._build()` 建出真的 assembler / validator / writer，然后把
`orchestrator._client` 换成回放假客户端。

意图：以后谁改了装配逻辑、换了校验规则、动了落盘字段，这里会先红。
"""

from __future__ import annotations

import json
import shutil
import tempfile
from pathlib import Path

from tests.pa_analysis._support import PROD_RECORDS_DIR

RECORD_ID = "2026-11-05_18-11-05_600519.SH_1h"


class _Reply:
    """DeepSeekClient.stream_chat 的返回值形状（用上游的 AIUsage 数据结构）。"""

    def __init__(self, content: str, *, model: str = "fake-model") -> None:
        from pa_agent.ai.deepseek_client import AIUsage

        self.id = "fake-" + str(abs(hash(content)) % 10**8)
        self.model = model
        self.content = content
        self.reasoning_content = ""
        self.usage = AIUsage(
            prompt_tokens=1000,
            cached_prompt_tokens=200,
            completion_tokens=50,
            total_tokens=1050,
        )
        self.latency_ms = 12
        # 调试 tab 与落盘会直接存 raw（上游把整个响应当调试素材）
        self.raw = {
            "id": self.id,
            "model": model,
            "choices": [{"message": {"role": "assistant", "content": content}}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 50, "total_tokens": 1050},
        }


class _FakeClient:
    """按顺序回放给定的 content；超出的调用抛错，避免测试悄悄多调。"""

    def __init__(self, contents: list[str]) -> None:
        self.contents = list(contents)
        self.calls: list[list[dict]] = []

    def stream_chat(self, messages, *, on_reasoning_token=None, on_content_token=None,
                    cancel_token=None, thinking=True, reasoning_effort="high"):
        self.calls.append(list(messages))
        if on_reasoning_token:
            on_reasoning_token("（假客户端，无思考流）")
        if not self.contents:
            raise AssertionError(f"假客户端内容不够用：第 {len(self.calls)} 次调用没有可回放的内容")
        text = self.contents.pop(0)
        if on_content_token:
            for i in range(0, len(text), 4000):
                on_content_token(text[i:i + 4000])
        return _Reply(text)

    def update_provider(self, provider) -> None:  # 网络回退路径会调；测试里不该走到
        raise AssertionError("测试不应触发模型回退")


def _load_record():
    path = PROD_RECORDS_DIR / f"{RECORD_ID}.json"
    if not path.exists():
        raise AssertionError(f"缺真实记录做回放素材：{path}")
    return json.loads(path.read_text(encoding="utf-8"))


def _frame_from(raw):
    from services.pa_analysis.demo import frame_from_record

    return frame_from_record(raw)


def _make_runner(records_dir: Path):
    from services.pa_analysis.runner import PARunner

    runner = PARunner(records_dir=str(records_dir))
    return runner


def _run(orchestrator, frame):
    from pa_agent.util.threading import CancelToken

    events = []
    record = orchestrator.submit(
        frame,
        CancelToken(),
        lambda ev: events.append(getattr(ev, "name", str(ev))),
    )
    return record, events


def test_full_two_stage_offline():
    """真编排器 + 回放假客户端：两阶段跑完、记录结构完整、用量被累加。"""
    raw = _load_record()
    frame = _frame_from(raw)
    tmp = Path(tempfile.mkdtemp(prefix="pa_it_"))
    try:
        runner = _make_runner(tmp)
        orch = runner._build()
        client = _FakeClient([raw["stage1_response"]["content"], raw["stage2_response"]["content"]])
        orch._client = client

        record, events = _run(orch, frame)

        assert len(client.calls) == 2, f"应只调两次模型，实际 {len(client.calls)}"
        # 阶段一提示词是 system+user，阶段二是链式（data）或 continuation
        assert client.calls[0][0]["role"] == "system"
        assert record.stage1_diagnosis is not None
        assert record.stage2_decision is not None
        assert record.exception is None

        files = list(tmp.glob("*.json"))
        assert len(files) == 1, f"应只落一条记录，实际 {[f.name for f in files]}"
        saved = json.loads(files[0].read_text(encoding="utf-8"))
        for key in ("meta", "kline_data", "stage1_diagnosis", "stage2_decision", "usage_total"):
            assert key in saved, f"落盘记录缺 {key}"
        # stage1_response 存的是上游 raw 响应（调试素材），正文在 choices 里
        raw_s1 = saved["stage1_response"]
        assert isinstance(raw_s1, dict) and raw_s1.get("choices"), "stage1_response 应保留原始响应"
        assert saved["stage1_diagnosis"].get("gate_result"), "落盘的诊断里应有 gate_result"
        assert saved["stage2_decision"].get("decision"), "落盘的决策里应有 decision 段"
        assert record.usage_total is not None
        assert record.usage_total["prompt_tokens"] >= 2000, record.usage_total
        assert record.meta.symbol == raw["meta"]["symbol"]
        assert "Stage2Done" in events, events
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_validation_retry_offline():
    """阶段一回一个坏 JSON：应触发定向重试，第二次成功，重试次数进记录。"""
    raw = _load_record()
    frame = _frame_from(raw)
    tmp = Path(tempfile.mkdtemp(prefix="pa_it_retry_"))
    try:
        runner = _make_runner(tmp)
        orch = runner._build()
        bad = '{"stage": "stage1", "market_diagnosis": '  # 截断，必失败
        client = _FakeClient([bad, raw["stage1_response"]["content"], raw["stage2_response"]["content"]])
        orch._client = client

        record, events = _run(orch, frame)

        assert len(client.calls) >= 3, f"坏 JSON 应触发重试，实际只调 {len(client.calls)} 次"
        assert record.stage1_diagnosis is not None
        assert record.stage2_decision is not None
        retry_events = [e for e in events if "Retry" in str(e)]
        assert retry_events, f"应出现 Stage1Retry 类事件，实际 {events}"
        # 重试的提示词里要带纠正意见
        retry_prompt = json.dumps(client.calls[1], ensure_ascii=False)
        assert ("校验" in retry_prompt) or ("错误" in retry_prompt) or ("修复" in retry_prompt), \
            "定向重试的提示词里应包含上一次的错误说明"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_cancel_before_call_writes_nothing_or_partial():
    """提交前就取消：不应调用模型，返回的记录带取消信息。"""
    raw = _load_record()
    frame = _frame_from(raw)
    tmp = Path(tempfile.mkdtemp(prefix="pa_it_cancel_"))
    try:
        from pa_agent.util.threading import CancelToken

        runner = _make_runner(tmp)
        orch = runner._build()
        client = _FakeClient([])
        orch._client = client
        token = CancelToken()
        token.set()
        record = orch.submit(frame, token, lambda ev: None)
        assert client.calls == [], "已取消不应再调模型"
        assert record.stage2_decision is None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
