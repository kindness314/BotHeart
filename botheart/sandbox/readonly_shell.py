"""Parse a small read-only shell syntax into operations without executing it."""

import re
import shlex
from urllib.parse import urlsplit


_MAX_INPUT = 8192
_DEFAULT_LIMIT = 1048576
_MAX_HEAD = 65536
_TOKEN = re.compile(r'''(?P<word>"[^"\\]*"|'[^'\\]*'|[^\s;|'"\\]+)(?=$|[\s;|])|(?P<operator>[;|])''')


def parse_public_shell(commands: str) -> list[tuple[str, str, int]] | None:
    """Return a bounded fetch/echo plan, or None for unsupported shell syntax."""
    if not isinstance(commands, str) or len(commands) > _MAX_INPUT:
        return None
    # Never interpret shell substitutions, escapes, globbing, or control operators.
    if any(char in commands for char in '\r\n\\$`*[]<>&'):
        return None
    if any(not char.isprintable() and char != '\t' for char in commands):
        return None

    tokens: list[tuple[str, str]] = []
    position = 0
    while position < len(commands):
        if commands[position] in ' \t':
            position += 1
            continue
        match = _TOKEN.match(commands, position)
        if match is None:
            return None
        raw = match.group()
        position = match.end()
        if match.group('operator'):
            tokens.append(('operator', raw))
            continue
        quoted = raw[0] in "\"'"
        if any(char in raw for char in ';|(){}') or (not quoted and any(char in raw for char in '?#~!')):
            return None
        try:
            parts = shlex.split(raw, comments=False, posix=True)
        except ValueError:
            return None
        if len(parts) != 1:
            return None
        tokens.append((raw[0] if quoted else 'word', parts[0]))

    operations: list[tuple[str, str, int]] = []
    fetches = 0
    index = 0
    while index < len(tokens):
        kind, command = tokens[index]
        if kind != 'word':
            return None
        index += 1
        if command == 'echo':
            literal = ''
            if index < len(tokens) and tokens[index][0] != 'operator':
                literal = tokens[index][1]
                if literal.startswith('-'):
                    return None
                index += 1
            operations.append(('echo', literal, 0))
        elif command == 'curl':
            if index + 1 >= len(tokens) or tokens[index] not in (
                ('word', '-s'), ('word', '-sS'), ('word', '--silent')
            ):
                return None
            url_kind, url = tokens[index + 1]
            if url_kind not in ('word', '"') or any(char.isspace() for char in url):
                return None
            try:
                parsed = urlsplit(url)
                if parsed.scheme != 'https' or not parsed.netloc or not parsed.hostname:
                    return None
            except ValueError:
                return None
            index += 2
            limit = _DEFAULT_LIMIT
            if index < len(tokens) and tokens[index] == ('operator', '|'):
                if index + 3 >= len(tokens) or tokens[index + 1:index + 3] != [('word', 'head'), ('word', '-c')]:
                    return None
                number_kind, number = tokens[index + 3]
                if number_kind != 'word' or not re.fullmatch(r'[0-9]+', number):
                    return None
                number = number.lstrip('0')
                if not number or len(number) > 5:
                    return None
                limit = int(number)
                if not 1 <= limit <= _MAX_HEAD:
                    return None
                index += 4
            operations.append(('fetch', url, limit))
            fetches += 1
        else:
            return None
        if len(operations) > 8 or fetches > 4:
            return None
        if index < len(tokens):
            if tokens[index] != ('operator', ';'):
                return None
            index += 1
    return operations if fetches else None
