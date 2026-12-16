"""Interactively refresh a BotHeart CAS cookie file for your own YSU account."""
from __future__ import annotations

import argparse
import getpass
import os
import sys
import tempfile
import warnings
from pathlib import Path


def _hidden(prompt: str) -> str:
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        return getpass.getpass(prompt)


def _captcha(challenge) -> str:
    with tempfile.TemporaryDirectory(prefix="ysu-captcha-") as directory:
        path = Path(directory) / "challenge.png"
        path.write_bytes(challenge.image_png)
        print(f"Open this image locally, then return to the terminal: {path}")
        return _hidden("CAPTCHA answer: ").strip()


def _save(path: Path, contents: str) -> None:
    # Direct invocation from any directory must import the adjacent checkout.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from botheart.ysu.cas_storage import save_cas_file

    save_cas_file(path, contents)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path, help="CAS cookie file in a private local directory")
    parser.add_argument('--mfa', choices=('sms', 'cpdaily'), default='sms', help='CAS verification method (default: sms)')
    args = parser.parse_args()
    if not sys.stdin.isatty():
        parser.error("run the command in an interactive local terminal")
    if sys.version_info < (3, 12):
        parser.error("ysu-sdk requires Python 3.12 or newer")
    try:
        from ysu_sdk.cas import CASClient
    except ImportError:
        parser.error("install the pinned ysu-sdk from docs/YSU_PLUGIN.md first")
    path = args.output.expanduser().absolute()
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        parent_lstat = path.parent.lstat()
        if path.parent.is_symlink() or (
            os.name != "nt" and (parent_lstat.st_uid != os.getuid() or parent_lstat.st_mode & 0o077)
        ):
            parser.error("the CAS directory must be a private directory owned/accessible only by you")
        if path.is_symlink() or (path.exists() and not path.is_file()):
            parser.error("choose a regular file for the CAS credential")
        username = _hidden("YSU account: ").strip()
        password = _hidden("YSU password: ")
        if not username or not password:
            parser.error("enter your account and password in the terminal")
        client = CASClient(timeout=20)
        try:
            credential = client.login(
                username, password, captcha_solver=_captcha, mfa_method=args.mfa,
                mfa_handler=lambda _: _hidden("CAS verification code: ").strip(),
            )
        finally:
            client.session.close()
        if not any(cookie.name == "CASTGC" and cookie.value for cookie in credential.cookies):
            print("CAS did not issue the expected login cookie.", file=sys.stderr)
            return 1
        _save(path, credential.to_json())
    except (KeyboardInterrupt, EOFError):
        print("\nLogin canceled.", file=sys.stderr)
        return 1
    except Exception:
        print("CAS login or local credential save failed. Check the account, verification method, network and file access.",
              file=sys.stderr)
        return 1
    print("Saved the CAS cookie file. Keep it private and use its path in BOTHEART_YSU_CREDENTIAL_FILE.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
