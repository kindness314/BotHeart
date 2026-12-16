"""Private CAS cookie file storage shared by the query worker and login script."""
from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
from pathlib import Path

_LIMIT = 65536
_OPEN_FLAGS = getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0) | getattr(os, 'O_BINARY', 0)


def credential_generation(path: Path) -> str:
    """Identify the CAS login credential generation by CASTGC value (or content digest).

    Avoids resetting .sync-paused / .ip-frozen guards when non-TGC session cookies rotate.
    """
    try:
        raw = read_cas_file(path)
    except FileNotFoundError:
        return 'missing'
    except (OSError, ValueError):
        return 'unreadable'
    try:
        data = json.loads(raw.decode('utf-8'))
        cookies = data.get('cookies') if isinstance(data, dict) else (data if isinstance(data, list) else None)
        if isinstance(cookies, list):
            for c in cookies:
                if isinstance(c, dict) and c.get('name') == 'CASTGC' and c.get('value'):
                    return 'tgc:' + hashlib.sha256(str(c['value']).encode('utf-8')).hexdigest()[:24]
    except (UnicodeDecodeError, ValueError, TypeError):
        pass
    return 'raw:' + hashlib.sha256(raw).hexdigest()[:24]


def read_cas_file(path: Path) -> bytes:
    with os.fdopen(os.open(path, os.O_RDONLY | _OPEN_FLAGS), 'rb') as stream:
        mode = os.fstat(stream.fileno()).st_mode
        if not stat.S_ISREG(mode) or (os.name != 'nt' and mode & 0o077):
            raise ValueError('CAS credential must be a private regular file')
        content = stream.read(_LIMIT + 1)
    if not content or len(content) > _LIMIT:
        raise ValueError('Invalid CAS credential file size')
    return content


def save_cas_file(path: Path, content: str | bytes, *, expected: bytes | None = None) -> None:
    """Save atomically if the file still matches the query's original credential."""
    raw = bytes(content) if isinstance(content, (bytes, bytearray)) else content.encode('utf-8')
    lock_path = path.with_name(f'.{path.name}.lock')
    with os.fdopen(os.open(lock_path, os.O_CREAT | os.O_RDWR | _OPEN_FLAGS, 0o600), 'r+b') as lock:
        if os.name == 'nt':
            import msvcrt

            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(lock, fcntl.LOCK_EX)
        if expected is not None and read_cas_file(path) != expected:
            return
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode='wb', dir=path.parent, prefix='.ysu-cas-', delete=False) as stream:
                temporary = Path(stream.name)
                if os.name != 'nt':
                    os.fchmod(stream.fileno(), 0o600)
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
