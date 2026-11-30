# -*- coding: utf-8 -*-
"""工具结果会话级缓存 — 对标 Cline ToolResultCache

超长工具结果被中间截断后，全文并没有丢：存进本缓存并给模型一个虚拟 URI，
模型需要省略的中间内容时用 read_files 读取该 URI 取回。

对标 Cline: sdk/packages/core/src/session/services/tool-result-cache.ts
    - 纯内存、会话级（不落盘），虚拟 URI 不是真实文件路径
    - 上限 16MB/会话，超出按最旧条目淘汰
    - 空闲淘汰：连续 TOOL_RESULT_CACHE_IDLE_ITERATIONS 轮未被读取即删除
    - 显式读取会刷新 LRU 顺序；仅查 URI 不刷新
    - 淘汰只删内容、保留 URI 引用，避免已发出的提示被改写

设计要点:
    - 内存态：与 Cline 一致不落盘，进程重启即失效（模型会收到 cache miss 提示）
    - 会话隔离：URI 里带 session_id，读取时校验，避免跨会话串读
    - 单例注册表：runtime 写入、read_files 读取，双方按 session_id 取同一个实例
"""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass, field

logger = logging.getLogger(__name__)


# 单会话缓存字节上限 — 对标 Cline TOOL_RESULT_CACHE_MAX_BYTES
TOOL_RESULT_CACHE_MAX_BYTES = 16 * 1024 * 1024

# 空闲淘汰轮数 — 对标 Cline TOOL_RESULT_CACHE_IDLE_ITERATIONS
TOOL_RESULT_CACHE_IDLE_ITERATIONS = 5

# 缓存未命中提示 — 对标 Cline TOOL_RESULT_CACHE_MISS
TOOL_RESULT_CACHE_MISS = (
    "缓存内容已失效。如需最新结果请重新发起一次工具调用；"
    "不要为了取回输出而重复执行有副作用的操作。"
)

# 缓存 URI 前缀与格式 — 对标 Cline "cline://cache/<session>/<id>.result.txt"
CACHE_URI_SCHEME = "cache://tool-result/"
_CACHE_URI_PATTERN = re.compile(
    r"^cache://tool-result/([^/]+)/([a-f0-9-]+)\.result\.txt$"
)


def is_tool_result_cache_uri(path: str) -> bool:
    """判断路径是否是工具结果缓存 URI

    Args:
        path: 待检测的路径字符串

    Returns:
        True 表示是缓存 URI（read_files 应走缓存读取而非文件系统）
    """
    return bool(path) and path.startswith(CACHE_URI_SCHEME)


@dataclass
class _CachedResult:
    """单条缓存内容"""
    text: str
    bytes: int
    last_read_iteration: int


@dataclass
class _CacheReference:
    """工具调用 → 缓存 URI 的引用（内容淘汰后引用仍保留）"""
    entry_id: str
    uri: str


class ToolResultCache:
    """会话级工具结果缓存 — 对标 Cline ToolResultCache

    Attributes:
        session_id: 所属会话
        max_bytes: 单会话字节上限
    """

    def __init__(self, session_id: str, max_bytes: int = TOOL_RESULT_CACHE_MAX_BYTES) -> None:
        self.session_id = session_id
        self.max_bytes = max_bytes
        self._entries: dict[str, _CachedResult] = {}
        self._references_by_tool_call: dict[str, _CacheReference] = {}
        self._iteration = 0
        self._bytes = 0

    def store(self, tool_call_id: str, text: str) -> str | None:
        """存入全文并返回虚拟 URI — 对标 Cline store

        同一 tool_call_id 重复存入时先清掉旧条目；超大内容（超过单会话上限）
        直接放弃缓存并返回 None，调用方仍可正常截断展示。

        Args:
            tool_call_id: 产生该结果的工具调用 ID
            text: 完整文本

        Returns:
            可读回的虚拟 URI；内容过大无法缓存时返回 None
        """
        size = len(text.encode("utf-8"))
        previous = self._references_by_tool_call.get(tool_call_id)
        if previous is not None:
            self._remove(previous.entry_id)
        self._references_by_tool_call.pop(tool_call_id, None)
        if size > self.max_bytes:
            logger.debug(
                "ToolResultCache: 内容 %d 字节超过单会话上限 %d，放弃缓存 session=%s",
                size, self.max_bytes, self.session_id,
            )
            return None
        while self._bytes + size > self.max_bytes:
            oldest = next(iter(self._entries), None)
            if oldest is None:
                break
            self._remove(oldest)

        entry_id = uuid.uuid4().hex
        uri = f"{CACHE_URI_SCHEME}{self.session_id}/{entry_id}.result.txt"
        self._entries[entry_id] = _CachedResult(
            text=text,
            bytes=size,
            last_read_iteration=self._iteration,
        )
        self._references_by_tool_call[tool_call_id] = _CacheReference(
            entry_id=entry_id, uri=uri,
        )
        self._bytes += size
        return uri

    def uri_for(self, tool_call_id: str) -> str | None:
        """查该工具调用的缓存 URI（不刷新 LRU） — 对标 Cline uriFor"""
        reference = self._references_by_tool_call.get(tool_call_id)
        return reference.uri if reference else None

    def read(self, uri: str) -> str:
        """按 URI 读回全文 — 对标 Cline read

        显式读取会刷新 LRU 顺序。内容已被淘汰时抛 ValueError（提示模型
        重新发起调用，且不要重复副作用操作）。

        Args:
            uri: store 返回的虚拟 URI

        Returns:
            完整文本

        Raises:
            ValueError: URI 非法、跨会话或内容已淘汰
        """
        match = _CACHE_URI_PATTERN.match(uri or "")
        if not match or match.group(1) != self.session_id:
            raise ValueError("工具结果缓存 URI 无效或不属于当前会话")
        entry_id = match.group(2)
        entry = self._entries.get(entry_id)
        if entry is None:
            raise ValueError(TOOL_RESULT_CACHE_MISS)
        entry.last_read_iteration = self._iteration
        # 显式读取刷新 LRU 顺序
        self._entries.pop(entry_id)
        self._entries[entry_id] = entry
        return entry.text

    def advance_iteration(self) -> None:
        """推进轮次并淘汰空闲条目 — 对标 Cline advanceIteration"""
        self._iteration += 1
        for entry_id, entry in list(self._entries.items()):
            if self._iteration - entry.last_read_iteration >= TOOL_RESULT_CACHE_IDLE_ITERATIONS:
                self._remove(entry_id)

    def clear(self) -> None:
        """清空缓存 — 对标 Cline clear"""
        self._entries.clear()
        self._references_by_tool_call.clear()
        self._bytes = 0

    def _remove(self, entry_id: str) -> None:
        """删除内容条目（保留 URI 引用）"""
        entry = self._entries.pop(entry_id, None)
        if entry is None:
            return
        self._bytes -= entry.bytes


# ============================================================================
# 全局单例注册表 — runtime 写入、read_files 读取共用同一实例
# ============================================================================

_caches: dict[str, ToolResultCache] = {}


def get_tool_result_cache(session_id: str) -> ToolResultCache:
    """获取（必要时创建）会话的工具结果缓存

    Args:
        session_id: 会话 ID；为空时统一挂在 __default__ 下

    Returns:
        ToolResultCache 实例
    """
    key = session_id or "__default__"
    cache = _caches.get(key)
    if cache is None:
        cache = ToolResultCache(session_id=key)
        _caches[key] = cache
    return cache


def clear_tool_result_cache(session_id: str) -> None:
    """清除会话的工具结果缓存（会话被删除/清空时调用）

    Args:
        session_id: 会话 ID
    """
    key = session_id or "__default__"
    cache = _caches.pop(key, None)
    if cache is not None:
        cache.clear()