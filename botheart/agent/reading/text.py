"""阅读子系统：纯文本处理，负责段落切分与引文截断。

本模块不依赖任何 IO、日志或配置读取，便于复用与单元测试。
"""

from __future__ import annotations

import re

# 段落分隔：一个换行 + 可选的行内空白（含空行本身）+ 一个换行。
_BLANK_LINE_RE = re.compile(r"(?:\r?\n)[^\S\r\n]*(?:\r?\n)")
# 空白序列（含换行、制表符、全角空格与不间断空格）归一为单个空格。
_WHITESPACE_RE = re.compile(r"\s+")

_TRUNCATION_MARK = "…"


def _ensure_positive(max_chars: int) -> None:
    if max_chars <= 0:
        raise ValueError(f"max_chars 必须为正整数，实际为 {max_chars}")


def split_passages(text: str, *, max_chars: int) -> list[str]:
    """按空行把文本切成段落，并保证每段长度不超过 ``max_chars``。

    - 段落之间的空行（可含空格）视为分隔符；
    - 每段去掉首尾空白，完全为空白的段落被丢弃；
    - 单段超过 ``max_chars`` 时按 ``max_chars`` 硬切，最后一段保留剩余长度，
      不在切点补空格，也不做任何智能断句。

    Args:
        text: 原始文本。
        max_chars: 单段允许的最大字符数，必须为正整数。

    Returns:
        段落列表；全空白输入返回空列表。

    Raises:
        ValueError: ``max_chars <= 0``。
    """
    _ensure_positive(max_chars)

    passages: list[str] = []
    for block in _BLANK_LINE_RE.split(text):
        block = block.strip()
        if not block:
            continue
        if len(block) <= max_chars:
            passages.append(block)
            continue
        for start in range(0, len(block), max_chars):
            passages.append(block[start : start + max_chars])
    return passages


def clip_quote(text: str, *, max_chars: int) -> str:
    """把文本归一为单行引文，超长时截断并追加省略号。

    - 连续空白压缩为单个空格，再去首尾空白；
    - 长度不超过 ``max_chars`` 时原样返回（归一后）；
    - 超过时取前 ``max_chars`` 个字符并追加 ``…``。

    长度口径：``max_chars`` 约束的是**引文内容本身**，省略号是标点而非引文，
    因此返回值总长度为 ``max_chars + 1``（内容 ≤ ``max_chars``，超出时追加 ``…``）；
    调用方不应把 ``max_chars``（如 ``reading_quote_max_chars``）当作「含省略号的
    总长上限」使用。

    Args:
        text: 原始文本。
        max_chars: 截断前保留的最大字符数，必须为正整数。

    Returns:
        归一化（必要时截断）后的引文。

    Raises:
        ValueError: ``max_chars <= 0``。
    """
    _ensure_positive(max_chars)

    normalized = _WHITESPACE_RE.sub(" ", text).strip()
    if len(normalized) <= max_chars:
        return normalized
    return normalized[:max_chars] + _TRUNCATION_MARK
