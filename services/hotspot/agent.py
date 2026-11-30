# -*- coding: utf-8 -*-
"""题材识别 Agent (复用 agent 框架的 headless 运行).

固定部分:
    - 交易日、可用工具、输出 schema、校验规则
自由部分:
    - 模型自己决定先查什么、搜索哪些词、搜几轮、怎么归类

Agent 通过 `hotspot` 技能拿到任务说明, 用 run_commands 调技能脚本;
最终由 submit_hotspots.py 校验并写库。会话写入 SessionManager, 前端历史可见。
"""
from __future__ import annotations

import asyncio
import sys
from datetime import date as _date
from pathlib import Path
from typing import Any, Dict

from services.hotspot import config
from services.hotspot.data import load_day_stocks
from services.hotspot.store import ensure_schema, load_results

SKILL_FILE = config.PROJECT_ROOT / "agent_config" / "skills" / "hotspot" / "SKILL.md"


def _as_date(value: str | _date) -> str:
    if isinstance(value, _date):
        return value.isoformat()
    return str(value)


def load_llm_config() -> Dict[str, Any]:
    """读取前端选择的默认 Provider 配置; 未设置时回退到 opencode / deepseek flash."""
    from agent.default_provider import get_default_alias
    from agent.provider_settings import ProviderSettingsStore

    store = ProviderSettingsStore(config_path=config.PROVIDERS_FILE)
    alias = get_default_alias()
    cfg = store.get_provider(alias) if alias else None
    if cfg is None:
        configs = store.list_providers()
        cfg = next((c for c in configs if c.provider_id == "opencode"), None)
    if cfg is None:
        configs = store.list_providers()
        cfg = next(
            (c for c in configs
             if c.provider_id == "deepseek" and "flash" in c.model_id.lower()),
            None,
        )
    if cfg is None:
        raise RuntimeError("providers.yaml 中没有可用的模型配置")
    return {
        "alias": cfg.alias,
        "provider_id": cfg.provider_id,
        "api_key": cfg.api_key,
        "base_url": cfg.base_url,
        "model": cfg.model_id or "deepseek-v4.1-flash",
        # max_tokens 直接取 Provider 配置, 不再叠加地板值:
        # 设置页配多少就是多少, 避免界面显示与实际请求不一致
        "max_tokens": int(cfg.max_tokens),
        # 上下文窗口与思考强度跟随 Provider 配置, 与前端 AI 助手保持一致
        "context_window": cfg.context_window,
        "thinking_level": cfg.thinking_level,
    }


def _load_skill_text() -> str:
    """读取 SKILL.md 并去掉 frontmatter."""
    text = SKILL_FILE.read_text(encoding="utf-8")
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) >= 3:
            text = parts[2]
    return text.strip()


def _build_system_prompt(trade_date: str) -> str:
    # 技能里的 {python} 替换为当前解释器绝对路径, 避免 run_commands 用到别的环境
    skill_text = _load_skill_text().replace("{python}", sys.executable)
    return (
        f"你是 A 股涨停题材识别 Agent。当前交易日是 {trade_date}。\n"
        f"所有命令都在项目根目录 {config.PROJECT_ROOT} 下执行。\n"
        "下面的技能说明就是你的任务和规则, 按它执行, 不要输出与任务无关的内容。\n\n"
        f"{skill_text}"
    )


def _build_runtime(trade_date: str, session_id: str):
    """创建 headless AgentRuntime: 默认工具集 + 提交工具 + flash 模型 + 自动审批."""
    from agent.providers.factory import create_model
    from agent.runtime import AgentRuntime, AgentRuntimeConfig
    from agent.tools import create_default_tools

    from services.hotspot.tools import SubmitHotspotsTool

    cfg = load_llm_config()
    extra_headers = (
        {"x-opencode-session": f"ai-quant-{session_id}"}
        if cfg["provider_id"] == "opencode" else None
    )
    model = create_model(
        provider_id=cfg["provider_id"],
        model_id=cfg["model"],
        api_key=cfg["api_key"],
        base_url=cfg["base_url"],
        max_tokens=cfg["max_tokens"],
        extra_headers=extra_headers,
        # 思考强度只传归一化档位, 厂商参数由 factory 翻译
        thinking_level=cfg["thinking_level"],
    )
    runtime = AgentRuntime(AgentRuntimeConfig(
        model=model,
        system_prompt=_build_system_prompt(trade_date),
        max_iterations=config.MAX_ITERATIONS,
        auto_approve=True,
        session_id=session_id,
        # 热点脚本输出是结构化数据(涨停清单/历史/单股详情), 默认 8000 字符会把 JSON
        # 从中间切断, 模型只能靠缓存 URI 分段读回, 浪费轮次也容易漏股。
        # 这里放宽到单条命令的输出上限(48000), 结构化结果可以一次读完;
        # 真正的超长内容仍会被截断+缓存, 不会无限膨胀上下文。
        max_tool_result_chars=48000,
    ))

    # 与主聊天一致: 注册上下文压缩, 长任务(多轮搜索/补查)接近模型上下文上限时
    # 自动摘要旧消息, 避免请求直接超限报错。窗口大小跟随 Provider 配置的 context_window
    from agent.context import CompactionStateManager, ContextCompactor
    from agent.hooks import AgentHooks

    compactor_kwargs = {}
    if int(cfg.get("context_window") or 0) > 0:
        compactor_kwargs["max_input_tokens"] = cfg["context_window"]
    compactor = ContextCompactor(
        model=model,
        state_manager=CompactionStateManager(),
        **compactor_kwargs,
    )
    runtime.register_hooks(AgentHooks(before_model=compactor.before_model))

    for tool in create_default_tools(
        working_dir=str(config.PROJECT_ROOT),
        session_id=session_id,
    ):
        # 用 submit_hotspots 作为唯一完成工具: 它负责校验 + 写库,
        # submit_and_exit 不校验结果, 保留会让 Agent 提前结束。
        if tool.name == "submit_and_exit":
            continue
        # fetch_web_content 抓任意 URL 且不返回官方发布时间, 无法判断内容属于哪一天:
        # 回填历史日期时, 时间线类页面(微博/雪球)会把交易日之后的帖子一起带回来。
        # 联网检索统一走 web_search.py, 它只按接口返回的 date_cn 过滤。
        if tool.name == "fetch_web_content":
            continue
        runtime.register_tool(tool)
    runtime.register_tool(SubmitHotspotsTool(trade_date))
    return runtime


async def run_hotspot(trade_date: str | _date) -> Dict[str, Any]:
    """跑一个交易日的题材识别 (headless Agent).

    会话 ID 固定为 hotspot-YYYY-MM-DD, 每个交易日一条独立记录,
    前端 AI 助手的历史对话里可以直接看到完整的工具调用过程。
    """
    d = _as_date(trade_date)
    print(f"\n[hotspot] ===== {d} 题材识别 (agent) =====")
    ensure_schema()

    stocks = load_day_stocks(d)
    if not stocks:
        print("[hotspot] 当日没有严格涨停股, 跳过")
        return {"trade_date": d, "topics": 0, "stocks": 0, "skipped": True}

    session_id = f"hotspot-{d}"
    runtime = _build_runtime(d, session_id)

    # 延迟导入: 避免 CLI 独立进程启动时加载 FastAPI 路由
    from agent.server import _session_manager

    # 同一天重跑: 清空旧会话, 避免上一次失败的分析过程污染上下文
    if _session_manager.get_messages(session_id):
        _session_manager.clear(session_id)
    history = _session_manager.get_messages(session_id)
    user_message = f"执行 {d} 涨停题材识别"
    print(f"[hotspot] 涨停 {len(stocks)} 只, 会话 {session_id}")

    result = await runtime.run(user_message, messages=history)
    _session_manager.update(session_id, result.messages)
    print(f"[hotspot] Agent 结束: status={result.status} iterations={result.iterations}")

    saved = load_results(d)
    return {
        "trade_date": d,
        "session_id": session_id,
        "status": result.status,
        "iterations": result.iterations,
        "topics": len(saved.get("topics") or []),
        "stocks": sum(len(t.get("stocks") or []) for t in saved.get("topics") or []),
        "output_text": (result.output_text or "")[:500],
    }


def run_hotspot_sync(trade_date: str | _date) -> Dict[str, Any]:
    """同步入口 (CLI 使用)."""
    return asyncio.run(run_hotspot(trade_date))
