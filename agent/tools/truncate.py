# -*- coding: utf-8 -*-
"""公共输出截断工具 — P2-8 新增，对标 Cline head+tail 截断策略

提供统一的 head+tail 截断函数，供 read_files / search_codebase /
run_commands / web_tool 等工具引用，避免各工具重复实现截断逻辑。

设计说明:
    - Cline 源码位置: sdk/packages/core/src/extensions/tools/executors/output-limits.ts
    - 超过上限时保留首尾各一半（max_chars/2），中间用省略标记连接
    - 相比仅保留头部，首尾各一半能让 LLM 看到输出的开头和结尾（含错误信息）
"""


def truncate_output(text: str, max_chars: int = 48000) -> str:
    """head+tail 截断策略 — 对标 Cline

    超过 max_chars 时保留首尾各一半（max_chars/2），中间用省略标记连接。
    未超过则原样返回。

    Args:
        text: 原始输出文本
        max_chars: 字符上限，默认 48000

    Returns:
        截断后的文本（可能含中间省略标记）
    """
    if len(text) <= max_chars:
        return text
    half = max_chars // 2
    return text[:half] + f"\n\n[...输出已截断，原始长度 {len(text)} 字符...]\n\n" + text[-half:]


def truncate_middle_by_chars(text: str, max_chars: int, make_marker) -> str:
    """中间截断 — 对标 Cline truncateMiddleByChars

    与 truncate_output 的区别：本函数把标记文本自身的长度也算进预算，
    保证最终结果不超过 max_chars（工具层截断不保证包含标记后仍不超限）。

    标记长度依赖被裁掉的字数、而被裁字数又依赖标记长度，因此分两趟计算:
    第一趟用试探标记推出被裁字数，第二趟用真实标记算出最终保留长度。

    Args:
        text: 原始文本
        max_chars: 字符上限（含标记）
        make_marker: 标记构造函数，签名 (removed_chars: int) -> str

    Returns:
        截断后的文本；未超限时原样返回
    """
    if len(text) <= max_chars:
        return text
    tentative_marker = make_marker(len(text) - max_chars)
    tentative_keep = max(0, (max_chars - len(tentative_marker)) // 2)
    removed = max(0, len(text) - tentative_keep * 2)
    marker = make_marker(removed)
    keep = max(0, (max_chars - len(marker)) // 2)
    start = text[:keep]
    end = text[-keep:] if keep > 0 else ""
    return f"{start}{marker}{end}"


def make_middle_truncate_marker(removed_chars: int) -> str:
    """默认中间截断标记 — 对标 Cline TRUNCATE_MARKER_DEFAULT

    Args:
        removed_chars: 被裁掉的字符数

    Returns:
        形如 "\\n\\n...[已截断 N 字符]...\\n\\n" 的标记
    """
    return f"\n\n...[已截断 {removed_chars} 字符]...\n\n"
