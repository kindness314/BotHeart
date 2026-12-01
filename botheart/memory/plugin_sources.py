"""Plugin operations belong to conversation history, outside personal evidence."""
from __future__ import annotations

import re
from typing import Any

_JOIN_COMMAND = re.compile(r"^/?加入开发部\s*[A-Za-z0-9][A-Za-z0-9-]{0,38}[。！!]*$|^/?加入github\s+[A-Za-z0-9][A-Za-z0-9-]{0,38}$", re.IGNORECASE)
_LEADING_MENTION = re.compile(r"^@\S+\s+")


def is_plugin_instruction(text: str) -> bool:
    text = _LEADING_MENTION.sub('', text.strip(), count=1)
    return bool(re.match(r'^/[^/\s]', text) or _JOIN_COMMAND.fullmatch(text))


def is_plugin_source(message: dict[str, Any]) -> bool:
    return bool(message.get('plugin_derived')) or (
        message.get('role') in {'user', 'human'} and is_plugin_instruction(message.get('content') or '')
    )
