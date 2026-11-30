# -*- coding: utf-8 -*-
"""题材识别 Agent 配置.

所有阈值集中在这里, 便于人工调整; 不在业务代码里散落魔法数字。
"""
from __future__ import annotations

from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
SCHEMA_FILE = PROJECT_ROOT / "scripts" / "sql" / "hotspot_schema.sql"
OUTPUT_DIR = PROJECT_ROOT / "outputs" / "hotspot"
PROVIDERS_FILE = PROJECT_ROOT / "agent_config" / "providers.yaml"

# ---------------- LLM ----------------
# 优先选模型名含该关键词的 deepseek 配置。
# deepseek-v4-pro 是推理模型, max_tokens 配小了会被 reasoning 全部吃光导致 content 为空;
# flash 在同样任务下能正常输出 JSON, 且更快更便宜。
PREFERRED_MODEL_KEYWORD = "flash"
TEMPERATURE = 0.2
# max_tokens 不再在此写死: 直接读 agent_config/providers.yaml 里该 Provider 的配置,
# 与前端 AI 助手用同一份事实。50 只涨停股时推理链很长, 该值建议不低于 32768。
# Agent 循环上限: 查库 + 多轮搜索 + 归类 + 校验修正
# 30 是安全阀而不是任务目标: 实测常规交易日 4~5 轮完成, 留足余量给复杂日
MAX_ITERATIONS = 30

# ---------------- 热点识别 ----------------
MIN_TOPICS = 3
MAX_TOPICS = 8
# 一个热点至少包含的股票数, 低于该值的降级为"未归类"
MIN_TOPIC_STOCKS = 2
# 覆盖率门槛: 已归类股票 / 当日涨停总数
MIN_COVERAGE = 0.90
# 未归类标签
UNCLASSIFIED = "未归类"

# ---------------- 检索 ----------------
# 每个热点最多检索次数 (Search API 按次计费)
MAX_SEARCH_PER_TOPIC = 1
SEARCH_COUNT = 5
# 新闻回看天数 (含当日)
NEWS_LOOKBACK_DAYS = 2
# 近 N 个交易日涨停序列 (判断题材延续)
LIMIT_UP_LOOKBACK_DAYS = 5
