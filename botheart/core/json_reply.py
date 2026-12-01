"""Decode structured objects returned by a language model."""
from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterator
from typing import Any


_FENCED_BLOCK = re.compile(
    r"^[ \t]*```(?P<language>[\w+-]*)[ \t]*\r?\n"
    r"(?P<body>.*?)^[ \t]*```[ \t]*(?=\r?$)",
    re.MULTILINE | re.DOTALL,
)
_FENCE_START = re.compile(r"^[ \t]*```(?:json)?[ \t]*(?=\r?$)", re.MULTILINE | re.IGNORECASE)
_JSON_START = re.compile(
    r'"(?:[^"\\\r\n]|\\.)*"|[{}]|\[(?=\s*(?:[\[{"\]0-9-]|true\b|false\b|null\b|NaN\b|Infinity\b))'
)
_DECODER = json.JSONDecoder()


def _prose_candidates(text: str) -> Iterator[tuple[str, Any]]:
    if _FENCE_START.search(text):
        raise ValueError("Incomplete JSON code fence in reply")
    offset = 0
    while match := _JSON_START.search(text, offset):
        offset = match.end()
        if not match[0].startswith('"'):
            value, offset = _DECODER.raw_decode(text, match.start())
            yield text[match.start():offset], value


def _wrapped_candidates(text: str) -> Iterator[tuple[str, Any, bool]]:
    offset = 0
    for fence in _FENCED_BLOCK.finditer(text):
        for body, value in _prose_candidates(text[offset:fence.start()]):
            yield body, value, True
        if fence["language"].lower() in {"", "json"}:
            body = fence["body"].strip()
            value, end = _DECODER.raw_decode(body)
            if body[end:].strip():
                raise ValueError("JSON code fence contains multiple values or trailing content")
            yield body, value, fence.span() != (0, len(text))
        offset = fence.end()
    for body, value in _prose_candidates(text[offset:]):
        yield body, value, True


def parse_json_object(
    raw: str,
    *,
    object_pairs_hook: Callable[[list[tuple[str, Any]]], dict] | None = None,
    prose_required_keys: tuple[str, ...] = (),
) -> dict:
    """Decode one object, allowing a Markdown fence and surrounding prose.

    Callers may require explicit fields when extracting an object from prose.
    The optional pairs hook runs only on the selected object, including its nested objects.
    """
    if not isinstance(raw, str):
        raise TypeError("JSON reply must be text")
    text = raw.strip()
    try:
        value = _DECODER.decode(text)
    except json.JSONDecodeError:
        candidates = _wrapped_candidates(text)
        try:
            body, value, surrounded = next(candidates)
        except StopIteration:
            raise ValueError("JSON reply contains no object") from None
        if next(candidates, None) is not None:
            raise ValueError("JSON reply contains multiple structured values")
    else:
        body, surrounded = text, False
    if not isinstance(value, dict):
        raise ValueError("JSON reply must be an object")
    if surrounded and any(key not in value for key in prose_required_keys):
        raise ValueError("JSON object surrounded by prose is missing required fields")
    if object_pairs_hook is not None:
        return json.loads(body, object_pairs_hook=object_pairs_hook)
    return value
