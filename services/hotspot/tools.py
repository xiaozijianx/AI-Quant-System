# -*- coding: utf-8 -*-
"""题材识别专用工具: submit_hotspots.

为什么不用文件 + CLI:
    框架的 file_write 单次上限 6000 字符, 32 只股票的完整结果约 10K 字符,
    模型必须分块写文件再拼接, 既浪费轮次又容易写坏 JSON。
    这里直接给模型一个结构化提交工具, 校验失败时把错误回填, 让模型修正后重提。
"""
from __future__ import annotations

from typing import Any, Dict

from agent.tools.base import BaseTool
from agent.types import AgentToolContext, AgentToolResult, ToolLifecycle

from services.hotspot.data import load_day_stocks
from services.hotspot.store import ensure_schema, save_results
from services.hotspot.validate import (
    assign_stocks,
    build_topic_rows,
    normalize_topics,
    validate_payload,
)

_EVIDENCE_SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "url": {"type": "string"},
        "date_cn": {"type": "string"},
    },
}

_TOPIC_SCHEMA = {
    "type": "object",
    "properties": {
        "name": {"type": "string", "description": "热点名, 如 机器人/减速器"},
        "parent": {"type": "string", "description": "父级题材, 没有就填空字符串"},
        "narrative": {"type": "string", "description": "一句话驱动逻辑"},
        "sub_directions": {
            "type": "array",
            "items": {"type": "string"},
            "description": "子题材, 如 减速器/灵巧手/CPO",
        },
        "stock_codes": {
            "type": "array",
            "items": {"type": "string"},
            "description": "该热点包含的当日涨停股代码",
        },
        "confidence": {"type": "number"},
        "evidence": {"type": "array", "items": _EVIDENCE_SCHEMA},
    },
    "required": ["name", "stock_codes"],
}

_ASSIGNMENT_SCHEMA = {
    "type": "object",
    "properties": {
        "stock_code": {"type": "string"},
        "topic": {"type": "string", "description": "热点名, 必须来自 topics"},
        "sub_direction": {"type": "string"},
        "reason": {"type": "string"},
        "confidence": {"type": "number"},
        "is_primary": {"type": "boolean", "description": "是否该股的主归属"},
    },
    "required": ["stock_code", "topic"],
}


class SubmitHotspotsTool(BaseTool):
    """提交当日题材识别结果: 校验 + 写库; 成功即结束 Agent 运行."""

    def __init__(self, trade_date: str) -> None:
        self._trade_date = trade_date

    @property
    def name(self) -> str:
        return "submit_hotspots"

    @property
    def description(self) -> str:
        return (
            "提交当日涨停题材识别结果。参数 topics(热点数组) + assignments(逐股归属数组)。"
            "同一只股票可以提交多条归属(每条一个题材), 用 is_primary 标出主归属。"
            "校验失败会返回错误列表且不写库, 按错误修正后重新调用; 成功后任务结束。"
        )

    @property
    def input_schema(self) -> Dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "topics": {"type": "array", "items": _TOPIC_SCHEMA},
                "assignments": {"type": "array", "items": _ASSIGNMENT_SCHEMA},
            },
            "required": ["topics", "assignments"],
        }

    @property
    def lifecycle(self) -> ToolLifecycle:
        return ToolLifecycle(completes_run=True)

    async def _execute(self, input: Dict[str, Any],
                       context: AgentToolContext) -> AgentToolResult:
        stocks = load_day_stocks(self._trade_date)
        if not stocks:
            return AgentToolResult(
                output={"ok": False, "errors": [f"{self._trade_date} 没有严格涨停股"]},
                is_error=True,
            )

        errors = validate_payload(input, stocks, self._trade_date)
        if errors:
            return AgentToolResult(
                output={"ok": False, "errors": errors},
                is_error=True,
            )

        topics = normalize_topics(input.get("topics") or [], stocks)
        assignments, coverage = assign_stocks(
            input.get("assignments") or [], stocks, topics)
        rows = build_topic_rows(topics, assignments, self._trade_date)

        ensure_schema()
        saved = save_results(self._trade_date, rows, assignments)
        return AgentToolResult(output={
            "ok": True,
            "trade_date": self._trade_date,
            "coverage": round(coverage, 4),
            "topics": [
                {
                    "rank": r["rank"],
                    "topic_name": r["topic_name"],
                    "stock_count": r["stock_count"],
                    "max_board": r["max_board"],
                    "weighted_score": r["weighted_score"],
                }
                for r in rows
            ],
            "stocks_saved": saved,
        })
