"""Enroll a Fedora-only encrypted credential for BotHeart CAS reauthentication."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from ysu_login import _hidden


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mfa', choices=('sms', 'cpdaily'), default='sms', help='CAS verification method (default: sms)')
    args = parser.parse_args()
    if not sys.stdin.isatty() or sys.platform != 'linux':
        parser.error('Run in your interactive Fedora terminal.')
    path = Path.home() / '.config/botheart-ysu/cas-login.cred'
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        parent_st = path.parent.stat()
        if path.parent.is_symlink() or parent_st.st_uid != os.getuid() or parent_st.st_mode & 0o077 or path.is_symlink():
            parser.error('The credential directory must be private and owned by you, and the target cannot be a symlink.')
        username = _hidden('YSU account: ').strip()
        password = _hidden('YSU password: ')
        if not username or not password:
            parser.error('Enter your account and password.')
        data = json.dumps({'username': username, 'password': password, 'method': args.mfa}).encode()
        encrypted = subprocess.run(
            ['systemd-creds', 'encrypt', '--user', '--name=botheart-ysu-login', '-', '-'],
            input=data, capture_output=True, check=True, timeout=10,
        ).stdout
        del data, password, username
        import tempfile
        fd, tmp_name = tempfile.mkstemp(prefix='.cas-login-', suffix='.tmp', dir=str(path.parent))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, 'wb') as fh:
                os.fchmod(fh.fileno(), 0o600)
                fh.write(encrypted)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, path)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
        if path.stat().st_uid != os.getuid():
            raise PermissionError('Credential owner mismatch')
    except (OSError, subprocess.SubprocessError, ValueError, EOFError, KeyboardInterrupt):
        print('Could not enroll the Fedora credential. Check terminal input and systemd-creds.', file=sys.stderr)
        return 1
    print('Fedora credential encrypted and saved. Trigger one school query from BotHeart to continue.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
