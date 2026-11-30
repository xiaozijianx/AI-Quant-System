# -*- coding: utf-8 -*-
"""DeepSeek 网页搜索 / 网页抓取封装 (Search / Fetch API).

用途:
    - AI 助手 web-search 技能 (agent_config/skills/web-search/scripts/web_search.py)
    - 题材识别 Agent 的检索工具 (查新闻/公告/驱动逻辑)
    - 任何需要"带日期约束"的联网检索

API 文档: https://api-docs.deepseek.com/zh-cn/guides/search
    Search  POST https://api.deepseek.com/v1/tools/search
    Fetch   POST https://api.deepseek.com/v1/tools/fetch

时间约束:
    DeepSeek Search 支持 query 内嵌 after:/before: 日期语法, 但模型经常写错或漏写,
    所以这里把 date_from / date_to 作为显式参数, 由代码拼进 query;
    返回的每条结果保留发布时间 (date), 调用方可据此过滤"某日发生"的证据。

鉴权:
    与 DeepSeek 模型共用同一个 API Key。优先读环境变量 DEEPSEEK_API_KEY,
    否则读 agent_config/providers.yaml 中 provider_id=deepseek 的配置。
"""
from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from datetime import date as _date
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Optional

import yaml

DEFAULT_BASE_URL = "https://api.deepseek.com"
SEARCH_PATH = "/v1/tools/search"
FETCH_PATH = "/v1/tools/fetch"
DEFAULT_TIMEOUT = 30
# A 股按北京时间判断"哪天发布"; 接口的 date 是 UTC, 直接比较会差 8 小时
CN_TZ = timezone(timedelta(hours=8))


class WebSearchError(RuntimeError):
    """搜索/抓取失败 (配置缺失、HTTP 错误、响应格式错误)."""


_CONFIG_CACHE: Optional[Dict[str, str]] = None


def _providers_yaml_path() -> Path:
    """agent_config/providers.yaml 的绝对路径 (lib/ 的上一级为项目根)."""
    return Path(__file__).resolve().parents[1] / "agent_config" / "providers.yaml"


def load_deepseek_config() -> Dict[str, str]:
    """读取 DeepSeek API Key 与 base_url.

    优先级: 环境变量 DEEPSEEK_API_KEY / DEEPSEEK_BASE_URL
             > agent_config/providers.yaml 中 provider_id=deepseek 的第一条配置。
    """
    global _CONFIG_CACHE
    if _CONFIG_CACHE is not None:
        return _CONFIG_CACHE

    api_key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    base_url = os.environ.get("DEEPSEEK_BASE_URL", "").strip()

    if not api_key:
        cfg_path = _providers_yaml_path()
        if cfg_path.exists():
            data = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
            for item in data.values():
                if not isinstance(item, dict) or item.get("provider_id") != "deepseek":
                    continue
                # P2-4：providers.yaml 的 api_key 可能是 DPAPI 密文（api_key_enc）
                try:
                    from agent.secret_store import unprotect
                    raw_key = str(item.get("api_key") or "").strip()
                    enc_key = str(item.get("api_key_enc") or "").strip()
                    api_key = unprotect(raw_key) if raw_key else unprotect(enc_key)
                except Exception:
                    api_key = str(item.get("api_key") or "").strip()
                base_url = base_url or str(item.get("base_url") or "").strip()
                if api_key:
                    break

    _CONFIG_CACHE = {
        "api_key": api_key,
        "base_url": base_url or DEFAULT_BASE_URL,
    }
    return _CONFIG_CACHE


def _post(path: str, payload: Dict[str, Any], timeout: int) -> Dict[str, Any]:
    """向 DeepSeek 工具接口发 POST 请求并返回 JSON."""
    cfg = load_deepseek_config()
    if not cfg["api_key"]:
        raise WebSearchError(
            "未配置 DeepSeek API Key: 请设置 DEEPSEEK_API_KEY, "
            "或在 AI 助手设置页配置 deepseek provider"
        )

    url = cfg["base_url"].rstrip("/") + path
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {cfg['api_key']}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        detail = e.read().decode("utf-8", errors="replace")
        raise WebSearchError(f"HTTP {e.code}: {detail}") from e
    except urllib.error.URLError as e:
        raise WebSearchError(f"网络错误: {e.reason}") from e

    try:
        return json.loads(body)
    except json.JSONDecodeError as e:
        raise WebSearchError(f"响应不是合法 JSON: {body[:200]}") from e


def search(
    query: str,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
    count: int = 10,
    need_content: bool = False,
    timeout: int = DEFAULT_TIMEOUT,
) -> Dict[str, Any]:
    """按关键词搜索网页, 返回带发布时间的结构化结果.

    Args:
        query: 搜索词 (1~128 字符), 支持 site: / lang: 等搜索语法
        date_from: 起始发布日期 YYYY-MM-DD, 拼为 query 的 after: 条件
        date_to: 截止发布日期 YYYY-MM-DD (含当天), 拼为下一天的 before: 条件
        count: 返回条数 1~50
        need_content: 是否返回网页正文 (content 字段)
        timeout: 请求超时秒数

    Returns:
        {"query": 实际查询串, "date_from":..., "date_to":...,
         "results": [{title, url, snippet, summary, content, date, authority, ...}]}

    Raises:
        WebSearchError: 参数非法、配置缺失、HTTP 错误或响应格式错误
    """
    q = (query or "").strip()
    if not q:
        raise WebSearchError("query 不能为空")
    if not 1 <= int(count) <= 50:
        raise WebSearchError("count 必须在 1~50 之间")

    if date_from:
        _parse_ymd(date_from)
        q += f" after:{date_from}"
    if date_to:
        end = _parse_ymd(date_to) + timedelta(days=1)
        q += f" before:{end.isoformat()}"

    data = _post(
        SEARCH_PATH,
        {"query": q, "count": int(count), "need_content": bool(need_content)},
        timeout,
    )
    results = data.get("results") or []
    # 给每条结果补一个北京时间的发布日期, 调用方按 date_cn 判断"哪天的新闻"
    for item in results:
        if isinstance(item, dict):
            item["date_cn"] = _cn_date(item.get("date"))
    return {
        "query": q,
        "date_from": date_from,
        "date_to": date_to,
        "results": results,
    }


def fetch(url: str, timeout: int = DEFAULT_TIMEOUT) -> Dict[str, Any]:
    """抓取单个网页, 返回 Markdown 正文.

    Returns:
        {"url":..., "title":..., "content":...}

    Raises:
        WebSearchError: url 非法、配置缺失或 HTTP 错误
    """
    target = (url or "").strip()
    if not target.startswith(("http://", "https://")):
        raise WebSearchError("url 必须是 http/https 地址")
    data = _post(FETCH_PATH, {"url": target}, timeout)
    return {
        "url": target,
        "title": data.get("title") or "",
        "content": data.get("content") or "",
    }


def _parse_ymd(value: str) -> _date:
    """校验 YYYY-MM-DD 日期格式, 返回 date 对象."""
    try:
        return _date.fromisoformat(value)
    except ValueError as e:
        raise WebSearchError(f"日期格式必须是 YYYY-MM-DD: {value}") from e


def _cn_date(value: Any) -> Optional[str]:
    """把接口返回的 UTC 时间转成北京时间的 YYYY-MM-DD; 无法解析时返回 None."""
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(CN_TZ).date().isoformat()
